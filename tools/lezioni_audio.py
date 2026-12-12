#!/usr/bin/env python3
"""Download the not-yet-completed lessons of an online course as audio files.

Runs on your own Mac. The course site is a JavaScript app backed by Supabase:
the login lives in Chrome's localStorage (not in cookies) and the lesson list
comes from a JSON API. This script reads that one site's session from Chrome's
files, keeps it in memory only, asks the API for lessons and progress, and lets
yt-dlp extract the audio of the Vimeo videos. It only reads from the site.

Requirements: Python 3.9+, yt-dlp and ffmpeg (`brew install yt-dlp ffmpeg`).

Examples:
    python3 lezioni_audio.py --solo-elenco    # list lessons, download nothing
    python3 lezioni_audio.py --lezione 4      # download a single lesson
    python3 lezioni_audio.py                  # download all missing lessons
    python3 lezioni_audio.py --trascrizioni --cartella DIR  # save transcripts instead
    python3 lezioni_audio.py --sincronizza --cartella AUDIO --trascrizioni-in DIR \
        --nas HOST:DIR --whisper-modello MODEL --apri-chrome   # what the nightly job runs
"""

import argparse
import glob
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_COURSE_URL = "https://comesiscriveunagrandestoria.com/area-membri?corso=scrivere-per-il-cinema"
CHROME_DIR = os.path.expanduser("~/Library/Application Support/Google/Chrome")
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)
LOG_BLOCK_SIZE = 32768
TABLE_FOOTER_SIZE = 48
TABLE_MAGIC = bytes.fromhex("57fb808b247547db")


# --- Chrome localStorage (LevelDB), read-only ------------------------------


def read_varint(data, pos):
    result = shift = 0
    while True:
        byte = data[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, pos
        shift += 7


def read_bytes(data, pos):
    size, pos = read_varint(data, pos)
    return data[pos : pos + size], pos + size


def snappy_decompress(data):
    size, pos = read_varint(data, 0)
    out = bytearray()
    while pos < len(data):
        tag = data[pos]
        pos += 1
        kind = tag & 3
        if kind == 0:
            length = tag >> 2
            if length >= 60:
                extra = length - 59
                length = int.from_bytes(data[pos : pos + extra], "little")
                pos += extra
            length += 1
            out += data[pos : pos + length]
            pos += length
            continue
        if kind == 1:
            length = ((tag >> 2) & 7) + 4
            offset = ((tag >> 5) << 8) | data[pos]
            pos += 1
        else:
            width = 2 if kind == 2 else 4
            length = (tag >> 2) + 1
            offset = int.from_bytes(data[pos : pos + width], "little")
            pos += width
        if not 0 < offset <= len(out):
            raise ValueError("corrupt snappy data")
        # Copies may overlap their own output, so go byte by byte.
        for _ in range(length):
            out.append(out[-offset])
    if len(out) != size:
        raise ValueError("corrupt snappy data")
    return bytes(out)


def table_block(data, offset, size):
    raw = data[offset : offset + size]
    return snappy_decompress(raw) if data[offset + size] == 1 else raw


def block_entries(block):
    end = len(block) - 4 - 4 * int.from_bytes(block[-4:], "little")
    pos, key = 0, b""
    while pos < end:
        shared, pos = read_varint(block, pos)
        unshared, pos = read_varint(block, pos)
        value_size, pos = read_varint(block, pos)
        key = key[:shared] + block[pos : pos + unshared]
        pos += unshared
        yield key, block[pos : pos + value_size]
        pos += value_size


def table_records(data):
    """Yield (sequence, key, value) from an .ldb file; value is None if deleted."""
    if len(data) < TABLE_FOOTER_SIZE or data[-8:] != TABLE_MAGIC:
        return
    footer = data[-TABLE_FOOTER_SIZE:]
    _, pos = read_varint(footer, 0)
    _, pos = read_varint(footer, pos)
    index_offset, pos = read_varint(footer, pos)
    index_size, pos = read_varint(footer, pos)
    for _, handle in block_entries(table_block(data, index_offset, index_size)):
        offset, pos = read_varint(handle, 0)
        size, pos = read_varint(handle, pos)
        for key, value in block_entries(table_block(data, offset, size)):
            trailer = int.from_bytes(key[-8:], "little")
            yield trailer >> 8, key[:-8], value if trailer & 0xFF else None


def log_batches(data):
    pending = b""
    for start in range(0, len(data), LOG_BLOCK_SIZE):
        block = data[start : start + LOG_BLOCK_SIZE]
        pos = 0
        while pos + 7 <= len(block):
            size = int.from_bytes(block[pos + 4 : pos + 6], "little")
            kind = block[pos + 6]
            chunk = block[pos + 7 : pos + 7 + size]
            pos += 7 + size
            if kind == 0 or len(chunk) < size:
                break
            # 1 = full record, 2/3/4 = first/middle/last fragment
            pending = chunk if kind in (1, 2) else pending + chunk
            if kind in (1, 4):
                yield pending
                pending = b""


def log_records(data):
    for batch in log_batches(data):
        sequence = int.from_bytes(batch[:8], "little")
        pos = 12
        while pos < len(batch):
            kind = batch[pos]
            key, pos = read_bytes(batch, pos + 1)
            value = None
            if kind == 1:
                value, pos = read_bytes(batch, pos)
            yield sequence, key, value
            sequence += 1


def local_storage_value(leveldb_dir, origin, name):
    wanted = b"_" + origin.encode() + b"\x00\x01" + name.encode("latin-1")
    newest, found = -1, None
    for pattern, reader in (("*.ldb", table_records), ("*.log", log_records)):
        for path in glob.glob(os.path.join(glob.escape(leveldb_dir), pattern)):
            try:
                with open(path, "rb") as f:
                    for sequence, key, value in reader(f.read()):
                        if key == wanted and sequence > newest:
                            newest, found = sequence, value
            except (OSError, IndexError, ValueError):
                # Chrome may be compacting or still writing this file.
                continue
    if not found:
        return None
    return found[1:].decode("utf-16-le" if found[0] == 0 else "latin-1")


def load_session(origin, storage_key, chrome_dir=CHROME_DIR):
    sessions = []
    for path in glob.glob(os.path.join(glob.escape(chrome_dir), "*", "Local Storage", "leveldb")):
        raw = local_storage_value(path, origin, storage_key)
        try:
            session = json.loads(raw) if raw else None
        except ValueError:
            continue
        if isinstance(session, dict) and session.get("access_token") and session.get("user"):
            sessions.append(session)
    if not sessions:
        sys.exit(f"Non trovo il tuo accesso in Chrome: apri {origin}, fai il login e riprova.")
    session = max(sessions, key=lambda s: s.get("expires_at") or 0)
    # Never use the refresh token: it is single-use, so it would log Chrome out.
    if (session.get("expires_at") or 0) < time.time() + 30:
        sys.exit("L'accesso salvato in Chrome è scaduto: ricarica la pagina del corso in Chrome e riprova.")
    return session


# --- Site API --------------------------------------------------------------


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib would forward the Authorization header to the redirect target."""

    def redirect_request(self, *args, **kwargs):
        return None


def fetch_text(url):
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=30) as resp:
        return resp.read().decode("utf-8", errors="replace")


def find_site_config(bundle):
    """Public backend address and key that the site ships to every visitor."""
    api = re.search(r'"(https://[\w.-]+\.(?:lovable\.cloud|supabase\.co))"', bundle)
    key = re.search(r'"(sb_publishable_[\w-]+)"', bundle)
    storage = re.search(r'storageKey:"(sb-\w+-auth-token)"', bundle)
    if not (api and key and storage):
        sys.exit("Il sito è cambiato: non trovo più l'indirizzo della sua API.")
    return {"api": api.group(1), "key": key.group(1), "storage_key": storage.group(1)}


def load_site_config(course_url):
    page = fetch_text(course_url)
    script = re.search(r'<script[^>]+src="(/assets/index-[^"]+\.js)"', page)
    if not script:
        sys.exit("Il sito è cambiato: non trovo più il suo programma principale.")
    return find_site_config(fetch_text(urllib.parse.urljoin(course_url, script.group(1))))


def api_call(config, session, path, body=None):
    request = urllib.request.Request(
        f"{config['api']}/rest/v1/{path}",
        data=None if body is None else json.dumps(body).encode(),
        headers={
            "apikey": config["key"],
            "Authorization": f"Bearer {session['access_token']}",
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
        },
    )
    try:
        with urllib.request.build_opener(NoRedirect).open(request, timeout=30) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as e:
        sys.exit(f"Il sito ha rifiutato la richiesta ({path.split('?')[0]}: errore {e.code}).")


def build_lessons(rows, progress):
    done_ids = {p["lesson_id"] for p in progress if p.get("completed")}
    return [
        {
            "number": number,
            "title": " ".join(row["title"].split()),
            "minutes": row.get("duration_minutes"),
            "done": row["id"] in done_ids,
            "vimeo_id": row.get("vimeo_id"),
            "vimeo_hash": row.get("vimeo_hash"),
        }
        for number, row in enumerate(sorted(rows, key=lambda r: r["position"]), 1)
    ]


def load_lessons(config, session, slug):
    quoted = urllib.parse.quote(slug, safe="")
    courses = api_call(config, session, f"courses?select=id&slug=eq.{quoted}")
    if not courses:
        sys.exit("Non trovo questo corso tra quelli del sito.")
    course_id = courses[0]["id"]
    rows = api_call(config, session, "rpc/get_my_lessons_full", {"_course_ids": [course_id]})
    progress = api_call(
        config,
        session,
        "lesson_progress?select=lesson_id,completed"
        f"&course_id=eq.{course_id}&user_id=eq.{session['user']['id']}",
    )
    return build_lessons(rows, progress)


# --- Download --------------------------------------------------------------


def video_url(lesson):
    url = f"https://player.vimeo.com/video/{lesson['vimeo_id']}"
    return f"{url}?h={lesson['vimeo_hash']}" if lesson["vimeo_hash"] else url


def safe_filename(text, limit=150):
    cleaned = re.sub(r'[\\/:*?"<>|\n\r\t]+', " ", text)
    return " ".join(cleaned.split())[:limit].strip() or "lezione"


def redact(text):
    return re.sub(r"https?://\S+", "[url]", text).strip()


def download_audio(lesson, referer, out_base, audio_format):
    """Return None on success, otherwise yt-dlp's error without URLs."""
    result = subprocess.run(
        [
            "yt-dlp", "--ignore-config", "--quiet", "--no-warnings", "--progress",
            "--referer", referer,
            "--no-playlist",
            "-x", "--audio-format", audio_format, "--audio-quality", "5",
            "-o", out_base.replace("%", "%%") + ".%(ext)s",
            "--batch-file", "-",
        ],
        # The URL carries a private hash: stdin keeps it out of the process list.
        input=video_url(lesson),
        stderr=subprocess.PIPE,
        text=True,
    )
    if result.returncode == 0:
        return None
    return redact(result.stderr) or f"yt-dlp exit code {result.returncode}"


# --- Transcripts -----------------------------------------------------------


def vtt_to_paragraphs(vtt, seconds_per_paragraph=60):
    """Join short subtitle cues into paragraphs that start with a timestamp."""
    paragraphs, words, start, last = [], [], None, None
    for block in re.split(r"\n\s*\n", vtt.replace("\r\n", "\n")):
        match = re.search(r"(?:(\d+):)?(\d\d):(\d\d)\.\d+ -->[^\n]*\n(.+)", block, re.DOTALL)
        if not match:
            continue
        hours, minutes, seconds, text = match.groups()
        at = int(hours or 0) * 3600 + int(minutes) * 60 + int(seconds)
        text = " ".join(re.sub(r"<[^>]+>", "", text).split())
        if not text or text == last:
            continue
        elapsed = at - start if words else 0
        # Automatic transcripts may lose punctuation for minutes: cut anyway at twice the length.
        sentence_ended = bool(words) and re.search(r"[.?!…]$", words[-1])
        if elapsed >= 2 * seconds_per_paragraph or (elapsed >= seconds_per_paragraph and sentence_ended):
            paragraphs.append((start, " ".join(words)))
            words = []
        if not words:
            start = at
        words.append(text)
        last = text
    if words:
        paragraphs.append((start, " ".join(words)))
    return "\n\n".join(f"[{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}] {text}" for s, text in paragraphs)


def fetch_subtitles(lesson, referer):
    """Italian subtitles of the video as VTT text, or None when it has none."""
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run(
            [
                "yt-dlp", "--ignore-config", "--quiet", "--no-warnings", "--skip-download",
                "--referer", referer, "--write-subs", "--write-auto-subs", "--sub-langs", "it.*",
                "--sub-format", "vtt", "-o", os.path.join(tmp, "lesson"), "--batch-file", "-",
            ],
            input=video_url(lesson),
            stderr=subprocess.DEVNULL,
            text=True,
        )
        for path in sorted(glob.glob(os.path.join(tmp, "*.vtt"))):
            with open(path, encoding="utf-8") as f:
                return f.read()
    return None


def lesson_name(lesson):
    return f"{lesson['number']:02d} - {safe_filename(lesson['title'])}"


def find_numbered(folder, number, ext):
    """The lesson's file in folder, matched by number so a retitled lesson is not fetched twice."""
    for path in sorted(glob.glob(os.path.join(glob.escape(folder), f"{number:02d} - *.{ext}"))):
        if not path.endswith((f".temp.{ext}", f".part.{ext}")):
            return path
    return None


def write_transcript(path, title, text):
    with open(path + ".part", "w", encoding="utf-8") as f:
        f.write(f"# {title}\n\nTrascrizione automatica: nomi e termini possono essere sbagliati.\n\n{text}\n")
    os.replace(path + ".part", path)


def whisper_vtt(audio_path, model, language="it"):
    """Transcribe locally with whisper.cpp; None when it fails."""
    with tempfile.TemporaryDirectory() as tmp:
        wav, base = os.path.join(tmp, "audio.wav"), os.path.join(tmp, "audio")
        steps = [
            ["ffmpeg", "-v", "error", "-i", audio_path, "-ac", "1", "-ar", "16000", wav],
            ["nice", "-n", "10", "whisper-cli", "-m", model, "-l", language, "-np", "-mc", "0", "-ovtt", "-of", base, wav],
        ]
        for step in steps:
            if subprocess.run(step, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode:
                return None
        try:
            with open(base + ".vtt", encoding="utf-8") as f:
                return f.read()
        except OSError:
            return None


def save_transcripts(lessons, referer, folder):
    missing = []
    for lesson in lessons:
        name = lesson_name(lesson)
        if find_numbered(folder, lesson["number"], "md"):
            continue
        vtt = fetch_subtitles(lesson, referer)
        text = vtt_to_paragraphs(vtt) if vtt else ""
        if not text:
            missing.append(name)
            continue
        write_transcript(os.path.join(folder, name + ".md"), lesson["title"], text)
        print(f"✔ {name}")
    if missing:
        print("\nSenza sottotitoli sul sito:\n  " + "\n  ".join(missing))


# --- Nightly sync ----------------------------------------------------------


def ssh(host, command, data=None):
    return subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", host, command],
        input=data, stdin=None if data is not None else subprocess.DEVNULL,
        capture_output=True, timeout=1800,
    )


def push_to_nas(local, target):
    """Copy a file into HOST:DIR unless the same size is already there; atomic on the NAS side."""
    host, folder = target.split(":", 1)
    remote, incoming = f"{folder}/{shlex.quote(os.path.basename(local))}", f"{folder}/.incoming"
    size = os.path.getsize(local)
    if ssh(host, f"stat -c %s {remote} 2>/dev/null").stdout.decode().strip() == str(size):
        return False
    with open(local, "rb") as f:
        result = ssh(host, f'cat > {incoming} && [ "$(stat -c %s {incoming})" = {size} ] && mv {incoming} {remote}', f.read())
    if result.returncode:
        raise OSError(f"copia sul NAS non riuscita (exit {result.returncode})")
    return True


def write_site_done(numbers, target):
    """HAL hides these lessons: they are ticked on the course site."""
    host, folder = target.split(":", 1)
    data = json.dumps(sorted(numbers)).encode()
    if ssh(host, f"cat > {folder}/.fatte-sito.json.tmp && mv {folder}/.fatte-sito.json.tmp {folder}/.fatte-sito.json", data).returncode:
        raise OSError("non riesco ad aggiornare le lezioni fatte sul NAS")


def notify(message, title="Lezioni del corso"):
    subprocess.run(
        ["osascript", "-e", "on run argv", "-e", "display notification (item 1 of argv) with title (item 2 of argv)",
         "-e", "end run", message, title],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def nas_has_lesson(number, target):
    host, folder = target.split(":", 1)
    script = f'for f in {folder}/{number:02d}\\ -\\ *.mp3; do [ -f "$f" ] && echo found; done; true'
    result = ssh(host, script)
    if result.returncode:
        raise OSError("non riesco a leggere le lezioni sul NAS")
    return b"found" in result.stdout


def sync_lesson(lesson, referer, audio_dir, transcript_dir, nas, model):
    """Bring one lesson up to date; return what changed, for the final notice.

    With a NAS the audio lives only there: it is downloaded to a temporary folder,
    copied to the NAS and never kept on this Mac. Without one it stays in audio_dir."""
    name, changes = lesson_name(lesson), []
    with tempfile.TemporaryDirectory() as tmp:
        if nas:
            folder, audio = tmp, None
            want_audio = not lesson["done"] and not nas_has_lesson(lesson["number"], nas)
        else:
            folder, audio = audio_dir, find_numbered(audio_dir, lesson["number"], "mp3")
            want_audio = not lesson["done"] and not audio
        if want_audio:
            error = download_audio(lesson, referer, os.path.join(folder, name), "mp3")
            if error:
                raise OSError(f"audio non scaricato: {error}")
            audio = find_numbered(folder, lesson["number"], "mp3")
            changes.append("audio")
        if not find_numbered(transcript_dir, lesson["number"], "md"):
            vtt = fetch_subtitles(lesson, referer)
            if not vtt and model:
                source = audio
                if not source:
                    error = download_audio(lesson, referer, os.path.join(tmp, "lesson"), "mp3")
                    if error:
                        raise OSError(f"audio per la trascrizione non scaricato: {error}")
                    source = os.path.join(tmp, "lesson.mp3")
                vtt = whisper_vtt(source, model)
            text = vtt_to_paragraphs(vtt) if vtt else ""
            if not text:
                raise OSError("trascrizione non riuscita")
            write_transcript(os.path.join(transcript_dir, name + ".md"), lesson["title"], text)
            changes.append("trascrizione")
        if nas and want_audio and audio:
            push_to_nas(audio, nas)
            changes.append("HAL")
    return changes


def sync(lessons, referer, args):
    if not args.nas:
        os.makedirs(args.cartella, exist_ok=True)
    os.makedirs(args.trascrizioni_in, exist_ok=True)
    new, failed = [], []
    for lesson in (l for l in lessons if l["vimeo_id"]):
        try:
            changes = sync_lesson(lesson, referer, args.cartella, args.trascrizioni_in, args.nas, args.whisper_modello)
        except (OSError, subprocess.SubprocessError) as e:
            failed.append(lesson["number"])
            print(f"✘ {lesson_name(lesson)}: {redact(str(e))}", flush=True)
            if re.search(r"\bDRM\b", str(e)):
                break
            continue
        if changes:
            new.append(lesson)
            print(f"✔ {lesson_name(lesson)}: {', '.join(changes)}", flush=True)
    if args.nas:
        try:
            write_site_done({l["number"] for l in lessons if l["done"]}, args.nas)
        except (OSError, subprocess.SubprocessError) as e:
            failed.append(0)
            print(f"✘ {e}")
    if new:
        titles = "; ".join(f"{l['number']}. {l['title']}" for l in new[:3])
        notify(f"Aggiornate {len(new)} lezioni: {titles}")
    if failed:
        notify("Qualcosa non è andato: guarda il log in ~/Library/Logs/lezioni-corso.log")
        sys.exit(1)
    print(f"{time.strftime('%Y-%m-%d %H:%M')} sincronizzazione finita: {len(new)} lezioni aggiornate")


def load_session_opening_chrome(course_url, origin, storage_key):
    """An expired login comes back by itself once the course page runs in Chrome."""
    try:
        return load_session(origin, storage_key)
    except SystemExit:
        subprocess.run(["open", "-g", "-a", "Google Chrome", course_url])
        time.sleep(90)
        try:
            return load_session(origin, storage_key)
        except SystemExit:
            notify("Non riesco a entrare nel sito del corso: aprilo in Chrome e fai il login.")
            raise


def lesson_status(lesson):
    if lesson["done"]:
        return "fatta"
    return "da fare" if lesson["vimeo_id"] else "senza video"


def main():
    ap = argparse.ArgumentParser(description="Scarica in audio le lezioni del corso non ancora fatte.")
    ap.add_argument("url", nargs="?", default=DEFAULT_COURSE_URL, help="pagina del corso")
    ap.add_argument("--cartella", default="lezioni-audio", help="dove salvare gli audio")
    ap.add_argument("--formato", default="mp3", choices=["mp3", "m4a", "opus"], help="formato audio")
    ap.add_argument("--solo-elenco", action="store_true", help="mostra le lezioni trovate senza scaricare")
    ap.add_argument("--anche-fatte", action="store_true", help="scarica anche le lezioni segnate come fatte")
    ap.add_argument("--trascrizioni", action="store_true", help="salva le trascrizioni (anche delle lezioni fatte), senza audio")
    ap.add_argument("--lezione", type=int, help="scarica solo la lezione con questo numero")
    ap.add_argument("--sincronizza", action="store_true",
                    help="trascrizioni di tutte le lezioni, audio solo di quelle da fare, e copia su HAL")
    ap.add_argument("--trascrizioni-in", help="cartella delle trascrizioni per --sincronizza")
    ap.add_argument("--nas", help="HOST:CARTELLA dove HAL legge gli audio, per --sincronizza")
    ap.add_argument("--whisper-modello", help="modello whisper.cpp per le lezioni senza sottotitoli")
    ap.add_argument("--apri-chrome", action="store_true", help="se l'accesso è scaduto, apri il corso in Chrome e riprova")
    args = ap.parse_args()
    if args.sincronizza and not args.trascrizioni_in:
        ap.error("--sincronizza vuole --trascrizioni-in")

    if not args.solo_elenco:
        for tool in ("yt-dlp", "ffmpeg"):
            if not shutil.which(tool):
                sys.exit(f"Manca {tool}: installalo con  brew install {tool}")

    parsed = urllib.parse.urlparse(args.url)
    slug = urllib.parse.parse_qs(parsed.query).get("corso", [""])[0]
    if not slug:
        sys.exit("L'indirizzo del corso deve contenere  ?corso=nome-del-corso")
    origin = f"{parsed.scheme}://{parsed.netloc}"

    config = load_site_config(args.url)
    if args.apri_chrome:
        session = load_session_opening_chrome(args.url, origin, config["storage_key"])
    else:
        session = load_session(origin, config["storage_key"])
    lessons = load_lessons(config, session, slug)
    if args.sincronizza:
        sync(lessons, origin + "/", args)
        return

    todo = [l for l in lessons if l["vimeo_id"] and (args.anche_fatte or not l["done"])]
    if args.lezione is not None:
        todo = [l for l in todo if l["number"] == args.lezione]

    print(f"\nLezioni trovate: {len(lessons)}  (fatte: {sum(l['done'] for l in lessons)}, da scaricare: {len(todo)})\n")
    for lesson in lessons:
        minutes = f"{lesson['minutes']} min" if lesson["minutes"] else ""
        print(f"{lesson['number']:3d}. {lesson_status(lesson):11}  {minutes:>7}  {lesson['title'][:80]}")
    if args.solo_elenco:
        return

    os.makedirs(args.cartella, exist_ok=True)
    if args.trascrizioni:
        with_video = [l for l in lessons if l["vimeo_id"] and args.lezione in (None, l["number"])]
        save_transcripts(with_video, origin + "/", args.cartella)
        return
    failed = []
    for lesson in todo:
        name = f"{lesson['number']:02d} - {safe_filename(lesson['title'])}"
        out_base = os.path.join(args.cartella, name)
        if os.path.exists(f"{out_base}.{args.formato}"):
            print(f"\n= {name}: già scaricata")
            continue
        print(f"\n▶ {name}", flush=True)
        error = download_audio(lesson, origin + "/", out_base, args.formato)
        if error:
            print(f"  non riuscita: {error}")
            failed.append(name)
            if re.search(r"\bDRM\b", error):
                print("  Il video è protetto da DRM: mi fermo.")
                break

    print(f"\nFinito. Audio in: {os.path.abspath(args.cartella)}")
    if failed:
        print("Non riuscite:\n  " + "\n  ".join(failed))
        sys.exit(1)


if __name__ == "__main__":
    main()
