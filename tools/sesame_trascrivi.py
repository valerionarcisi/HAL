#!/usr/bin/env python3
"""Transcribe Sesame and Nuance Labs conversations (and any English audio) into Markdown, locally.

Picks up recordings from inbox folders: the stereo files saved by the
`sesame-recorder` Chrome extension (left = you, right = the AI voice) and any audio or
video dropped in by hand, e.g. an iPhone screen recording. whisper.cpp runs on
this Mac; nothing is uploaded. A transcribed recording is deleted: only the text is kept.

Requirements: Python 3.9+, ffmpeg and whisper-cpp (`brew install ffmpeg whisper-cpp`).

Example:
    python3 sesame_trascrivi.py --da ~/Downloads --da INBOX --in OUT --whisper-modello MODEL --nome Valerio
"""

import argparse
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lezioni_audio import notify as notify_with_title, vtt_to_paragraphs  # noqa: E402

MEDIA_EXTENSIONS = (".webm", ".m4a", ".mp3", ".mp4", ".mov", ".wav", ".ogg", ".aac", ".caf")
RECORDING_NAME = re.compile(
    r"^(?P<site>sesame|nuance)_(\d{4})-(\d\d)-(\d\d)_(\d\d)(\d\d)(\d\d)_(?P<voice>\w+)\.webm$")
SITE_TITLES = {"sesame": "Sesame", "nuance": "Nuance Labs"}
SETTLE_SECONDS = 120
# whisper fills silence with these when one side of the call is quiet. Only phrases nobody
# says in a chat, so a real "thank you" or "bye" is kept.
HALLUCINATIONS = re.compile(
    r"^((thank you|thanks) (so much )?for watching|subtitles by .*|\[.*\]|\(.*\)|♪+)[.!]?$", re.IGNORECASE)


def notify(message):
    notify_with_title(message, "Conversazioni Sesame")


def collect(from_folders, inbox):
    """Move the extension's recordings out of Downloads into the inbox at once.
    Chrome gives a download its final name only when it is complete."""
    moved = 0
    for folder in from_folders:
        try:
            names = os.listdir(folder)
        except OSError:
            continue
        for name in names:
            if RECORDING_NAME.match(name) and not os.path.exists(os.path.join(inbox, name)):
                shutil.move(os.path.join(folder, name), os.path.join(inbox, name))
                moved += 1
    return moved


def pending_files(folders, only_sesame_in, now=None, settle=SETTLE_SECONDS):
    """Finished recordings, oldest first. In only_sesame_in folders (Downloads) only the extension's files count."""
    now = now or time.time()
    found = []
    for folder in folders:
        try:
            names = os.listdir(folder)
        except FileNotFoundError:
            continue
        except OSError as e:
            # Usually macOS privacy: the job may not read this folder. Say so in the log.
            print(f"✘ non posso leggere {folder}: {e.strerror}", flush=True)
            continue
        for name in names:
            path = os.path.join(folder, name)
            if folder in only_sesame_in and not RECORDING_NAME.match(name):
                continue
            if name.startswith(".") or not name.lower().endswith(MEDIA_EXTENSIONS) or not os.path.isfile(path):
                continue
            if now - os.path.getmtime(path) < settle:
                continue
            found.append(path)
    return sorted(found, key=os.path.getmtime)


def _seconds(text):
    parts = text.split(":")
    return sum(float(p) * 60 ** i for i, p in enumerate(reversed(parts)))


def parse_words(vtt):
    """One-word VTT cues as (seconds, word). whisper stretches a word's start over the
    silence before it, so trust its end: a spoken word lasts well under a second."""
    words, previous = [], 0.0
    for match in re.finditer(r"([\d:]+\.\d+) --> ([\d:]+\.\d+)[^\n]*\n(.*)", vtt.replace("\r\n", "\n")):
        start, end, text = _seconds(match.group(1)), _seconds(match.group(2)), match.group(3).strip()
        if text:
            # Never before the previous word, or sorting would shuffle the sentence.
            previous = max(previous, start, end - 0.8)
            words.append((previous, text))
    return words


def clock(seconds):
    seconds = int(seconds)
    return f"{seconds // 3600}:{seconds // 60 % 60:02d}:{seconds % 60:02d}"


def merge_turns(sides):
    """Interleave two speakers' words by time; a turn lasts until the other one speaks."""
    words = sorted((at, speaker, index, word) for speaker, side in sides.items() for index, (at, word) in enumerate(side))
    turns = []
    for at, speaker, _, word in words:
        if turns and turns[-1][1] == speaker:
            turns[-1][2].append(word)
        else:
            turns.append((at, speaker, [word]))
    lines = []
    for at, speaker, texts in turns:
        text = " ".join(texts)
        if not HALLUCINATIONS.match(text):
            lines.append(f"**{speaker}** [{clock(at)}]: {text}")
    return "\n\n".join(lines)


def run_quiet(command):
    return subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0


def whisper(wav, model, tmp, name, word_level=False):
    base = os.path.join(tmp, name)
    command = ["nice", "-n", "10", "whisper-cli", "-m", model, "-l", "en", "-np", "-sns", "-mc", "0", "-ovtt", "-of", base, wav]
    if word_level:
        command[-4:-4] = ["-ml", "1", "-sow"]
    if not run_quiet(command):
        return None
    with open(base + ".vtt", encoding="utf-8") as f:
        return f.read()


def channel_count(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=channels",
                          "-of", "json", path], capture_output=True, text=True).stdout
    try:
        return int(json.loads(out)["streams"][0]["channels"])
    except (ValueError, KeyError, IndexError):
        return 0


def transcribe(path, model, me):
    """Markdown body of the conversation, or None when nothing was understood."""
    match = RECORDING_NAME.match(os.path.basename(path))
    with tempfile.TemporaryDirectory() as tmp:
        if match and channel_count(path) == 2:
            sides = {}
            for channel, speaker in ((0, me), (1, describe(path)[1])):
                wav = os.path.join(tmp, f"{channel}.wav")
                if not run_quiet(["ffmpeg", "-v", "error", "-i", path, "-af", f"pan=mono|c0=c{channel}", "-ar", "16000", wav]):
                    return None
                sides[speaker] = parse_words(whisper(wav, model, tmp, str(channel), word_level=True) or "")
            return merge_turns(sides) or None
        wav = os.path.join(tmp, "all.wav")
        if not run_quiet(["ffmpeg", "-v", "error", "-i", path, "-vn", "-ac", "1", "-ar", "16000", wav]):
            return None
        return vtt_to_paragraphs(whisper(wav, model, tmp, "all") or "") or None


def describe(path):
    """(when, who, site) for the title and file name; site is None for a file dropped in by hand."""
    match = RECORDING_NAME.match(os.path.basename(path))
    if match:
        site, year, month, day, hour, minute, second, voice = match.groups()
        when = datetime.datetime(int(year), int(month), int(day), int(hour), int(minute))
        # A voice the extension could not name is saved under the site's own name.
        who = SITE_TITLES[site] if voice == site else voice.capitalize()
        return when, who, site
    return datetime.datetime.fromtimestamp(os.path.getmtime(path)), "Sesame", None


def output_path(folder, when, who):
    base = os.path.join(folder, f"{when:%Y-%m-%d %H.%M} - {who}")
    path, n = base + ".md", 2
    while os.path.exists(path):
        path, n = f"{base} ({n}).md", n + 1
    return path


def process(path, out_folder, model, me):
    text = transcribe(path, model, me)
    if not text:
        return None
    when, who, site = describe(path)
    target = output_path(out_folder, when, who)
    # Sesame's titles stay as they were; other sites say where the call took place.
    title = who if site in (None, "sesame") or who == SITE_TITLES[site] else f"{who} ({SITE_TITLES[site]})"
    with open(target + ".part", "w", encoding="utf-8") as f:
        f.write(f"# Conversazione con {title} — {when:%d/%m/%Y %H:%M}\n\n"
                "Trascrizione automatica: parole e nomi possono essere sbagliati.\n\n"
                f"{text}\n")
    os.replace(target + ".part", target)
    # Only once the transcript is safely written; a failed one keeps its recording.
    os.remove(path)
    return target


def main():
    ap = argparse.ArgumentParser(description="Trascrive in inglese le conversazioni con Sesame e Nuance Labs.")
    ap.add_argument("--da", action="append", required=True, help="cartella da cui prendere le registrazioni (ripetibile)")
    ap.add_argument("--solo-sesame", action="append", default=[], help="cartella in cui considerare solo i file dell'estensione (Sesame e Nuance)")
    ap.add_argument("--in", dest="out", required=True, help="cartella delle trascrizioni")
    ap.add_argument("--whisper-modello", required=True)
    ap.add_argument("--nome", default="Io", help="come chiamarti nella trascrizione")
    ap.add_argument("--non-riuscite", help="dove spostare le registrazioni che non riesce a trascrivere")
    args = ap.parse_args()
    os.makedirs(args.out, exist_ok=True)
    inbox = os.path.expanduser(args.da[0])
    collect([os.path.expanduser(f) for f in args.solo_sesame], inbox)
    folders = [os.path.expanduser(f) for f in args.da + args.solo_sesame]
    only_sesame = {os.path.expanduser(f) for f in args.solo_sesame}
    done, failed = [], []
    # Started by launchd when a watched folder changes, never on a timer: a file still being
    # written (or synced from the iPhone) is waited for here, up to ten minutes.
    for _ in range(10):
        if len(pending_files(folders, only_sesame, settle=0)) == len(pending_files(folders, only_sesame)):
            break
        time.sleep(60)
    for path in pending_files(folders, only_sesame):
        try:
            target = process(path, args.out, args.whisper_modello, args.nome)
        except OSError as e:
            target = None
            print(f"✘ {os.path.basename(path)}: {e}", flush=True)
        (done if target else failed).append(os.path.basename(target or path))
        if not target and args.non_riuscite:
            # Out of the inbox, so a broken file is not retried (and notified) every run.
            os.makedirs(args.non_riuscite, exist_ok=True)
            shutil.move(path, os.path.join(args.non_riuscite, os.path.basename(path)))
        print(f"{'✔' if target else '✘'} {os.path.basename(path)}", flush=True)
    if done:
        notify(f"Trascritte {len(done)} conversazioni in English: {', '.join(done[:2])}")
    if failed:
        notify(f"Non riesco a trascrivere: {', '.join(failed[:2])}. Lo trovi in «Non riuscite».")
        sys.exit(1)


if __name__ == "__main__":
    main()
