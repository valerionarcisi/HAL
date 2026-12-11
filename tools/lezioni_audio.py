#!/usr/bin/env python3
"""Download the not-yet-completed lessons of an online course as audio files.

Runs on your own computer: it reuses the login you already have in Chrome
(or another browser), reads the course page, skips the lessons marked as
done and asks yt-dlp to extract only the audio of each remaining lesson.

Requirements: Python 3.9+, yt-dlp (`pip install -U yt-dlp`) and ffmpeg.

Examples:
    python3 lezioni_audio.py --solo-elenco          # list lessons, download nothing
    python3 lezioni_audio.py                        # download missing lessons
    python3 lezioni_audio.py --cookies cookies.txt  # use an exported cookies file
"""

import argparse
import http.cookiejar
import os
import re
import shutil
import subprocess
import sys
import urllib.parse
import urllib.request
from html.parser import HTMLParser

DEFAULT_COURSE_URL = "https://comesiscriveunagrandestoria.com/area-membri?corso=scrivere-per-il-cinema"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)

DONE_MARKERS = re.compile(
    r"(?<![a-z])(complete|completed|completat[aoei]|is-complete|done|fatt[aoei]|"
    r"finished|watched|vist[aoei]|checked|tick)(?![a-z])|[✓✔☑✅]",
    re.IGNORECASE,
)
NOT_DONE_MARKERS = re.compile(r"(?<![a-z])(incomplete|not-complete|uncompleted|da-fare|todo)(?![a-z])", re.IGNORECASE)
LESSON_HINT = re.compile(r"lezion|lesson|modul|video|capitol|episod", re.IGNORECASE)
NAV_NOISE = re.compile(r"logout|esci|account|profilo|profile|login|privacy|cookie|carrello|cart|#$", re.IGNORECASE)
EMBED_SRC = re.compile(
    r"""(?:src|data-src)=["']([^"']*(?:vimeo\.com|wistia|youtube\.com|youtu\.be|"""
    r"""bunny|mediadelivery|vidyard|jwplayer|\.m3u8|\.mp4)[^"']*)["']""",
    re.IGNORECASE,
)
VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}


class Node:
    def __init__(self, tag, attrs, parent):
        self.tag = tag
        self.attrs = dict(attrs)
        self.parent = parent
        self.children = []
        self.text = []

    def all_text(self):
        parts = list(self.text)
        for child in self.children:
            parts.append(child.all_text())
        return " ".join(p for p in parts if p).strip()

    def all_attr_values(self):
        values = [f"{k}={v}" for k, v in self.attrs.items() if v is not None]
        if self.tag == "input" and self.attrs.get("type") == "checkbox" and "checked" in self.attrs:
            values.append("checked")
        for child in self.children:
            values.extend(child.all_attr_values())
        return values

    def walk(self):
        yield self
        for child in self.children:
            yield from child.walk()


class TreeBuilder(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = Node("root", [], None)
        self.current = self.root

    def handle_starttag(self, tag, attrs):
        node = Node(tag, attrs, self.current)
        self.current.children.append(node)
        if tag not in VOID_TAGS:
            self.current = node

    def handle_startendtag(self, tag, attrs):
        self.current.children.append(Node(tag, attrs, self.current))

    def handle_endtag(self, tag):
        node = self.current
        while node is not None and node.tag != tag:
            node = node.parent
        if node is not None and node.parent is not None:
            self.current = node.parent

    def handle_data(self, data):
        if data.strip():
            self.current.text.append(data.strip())


def parse_html(html):
    builder = TreeBuilder()
    builder.feed(html)
    return builder.root


def normalise_url(href, base_url):
    absolute = urllib.parse.urljoin(base_url, href)
    return urllib.parse.urldefrag(absolute)[0]


def is_candidate_lesson(url, text, course_url, lesson_pattern):
    course = urllib.parse.urlparse(course_url)
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or parsed.netloc != course.netloc:
        return False
    if url.rstrip("/") == course_url.rstrip("/"):
        return False
    if NAV_NOISE.search(url) or NAV_NOISE.search(text or ""):
        return False
    if lesson_pattern:
        return re.search(lesson_pattern, url, re.IGNORECASE) is not None
    return LESSON_HINT.search(url) is not None


def lesson_row(anchor, lesson_urls, base_url):
    """Largest ancestor that still contains only this lesson's link: that is the
    row where the platform draws the 'done' tick, often outside the <a> itself."""
    own_url = normalise_url(anchor.attrs.get("href", ""), base_url)
    row = anchor
    node = anchor.parent
    while node is not None and node.tag != "root":
        urls_inside = {
            normalise_url(n.attrs.get("href", ""), base_url)
            for n in node.walk()
            if n.tag == "a" and n.attrs.get("href")
        } & lesson_urls
        if urls_inside - {own_url}:
            break
        row = node
        node = node.parent
    return row


def is_marked_done(row):
    attrs = " ".join(row.all_attr_values())
    text = row.all_text()
    if NOT_DONE_MARKERS.search(attrs):
        return False
    return bool(DONE_MARKERS.search(attrs) or re.search(r"[✓✔☑✅]", text))


def find_lessons(html, course_url, lesson_pattern=None):
    root = parse_html(html)
    anchors = [n for n in root.walk() if n.tag == "a" and n.attrs.get("href")]
    candidates = []
    for anchor in anchors:
        url = normalise_url(anchor.attrs["href"], course_url)
        if is_candidate_lesson(url, anchor.all_text(), course_url, lesson_pattern):
            candidates.append((anchor, url))
    lesson_urls = {url for _, url in candidates}

    lessons, seen = [], {}
    for anchor, url in candidates:
        title = anchor.all_text() or anchor.attrs.get("title") or url
        done = is_marked_done(lesson_row(anchor, lesson_urls, course_url))
        if url in seen:
            existing = lessons[seen[url]]
            existing["done"] = existing["done"] or done
            if len(title) > len(existing["title"]):
                existing["title"] = title
            continue
        seen[url] = len(lessons)
        lessons.append({"url": url, "title": " ".join(title.split()), "done": done})
    return lessons


def load_cookies(browser, cookies_file):
    if cookies_file:
        jar = http.cookiejar.MozillaCookieJar(cookies_file)
        jar.load(ignore_discard=True, ignore_expires=True)
        return jar
    try:
        from yt_dlp.cookies import extract_cookies_from_browser
    except ImportError:
        sys.exit("Manca yt-dlp per Python: installalo con  pip install -U yt-dlp")
    try:
        return extract_cookies_from_browser(browser)
    except Exception as e:
        sys.exit(
            f"Non riesco a leggere i cookie di {browser} ({type(e).__name__}: {e}).\n"
            "Su Windows chiudi Chrome e riprova; se non basta esporta i cookie con "
            "l'estensione 'Get cookies.txt LOCALLY' e usa  --cookies file.txt"
        )


def fetch(url, cookie_jar, referer=None):
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cookie_jar))
    headers = {"User-Agent": USER_AGENT, "Accept-Language": "it-IT,it;q=0.9"}
    if referer:
        headers["Referer"] = referer
    with opener.open(urllib.request.Request(url, headers=headers), timeout=30) as resp:
        charset = resp.headers.get_content_charset() or "utf-8"
        return resp.geturl(), resp.read().decode(charset, errors="replace")


def looks_logged_out(final_url, html):
    return bool(re.search(r"login|accedi|sign-?in", final_url, re.I)) or (
        'type="password"' in html and not LESSON_HINT.search(html)
    )


def embedded_media_urls(html, page_url):
    found = []
    for src in EMBED_SRC.findall(html):
        url = normalise_url(src.replace("&amp;", "&"), page_url)
        if url not in found:
            found.append(url)
    return found


def safe_filename(text, limit=90):
    cleaned = re.sub(r'[\\/:*?"<>|\n\r\t]+', " ", text)
    return " ".join(cleaned.split())[:limit].strip() or "lezione"


def ytdlp_command():
    if shutil.which("yt-dlp"):
        return ["yt-dlp"]
    return [sys.executable, "-m", "yt_dlp"]


def download_audio(target_url, referer, out_template, cookie_args, audio_format):
    cmd = ytdlp_command() + cookie_args + [
        "--referer", referer,
        "--no-playlist",
        "-x", "--audio-format", audio_format, "--audio-quality", "5",
        "--no-overwrites",
        "-o", out_template,
        target_url,
    ]
    return subprocess.run(cmd).returncode == 0


def main():
    ap = argparse.ArgumentParser(description="Scarica in audio le lezioni del corso non ancora fatte.")
    ap.add_argument("url", nargs="?", default=DEFAULT_COURSE_URL, help="pagina del corso con l'elenco delle lezioni")
    ap.add_argument("--browser", default="chrome", help="browser da cui leggere il login (chrome, firefox, edge, safari, brave)")
    ap.add_argument("--cookies", help="file cookies.txt esportato, al posto del browser")
    ap.add_argument("--cartella", default="lezioni-audio", help="dove salvare gli audio")
    ap.add_argument("--formato", default="mp3", choices=["mp3", "m4a", "opus"], help="formato audio")
    ap.add_argument("--solo-elenco", action="store_true", help="mostra le lezioni trovate senza scaricare")
    ap.add_argument("--anche-fatte", action="store_true", help="scarica anche le lezioni segnate come fatte")
    ap.add_argument("--filtro", help="regex sull'URL per riconoscere i link delle lezioni")
    args = ap.parse_args()

    if not args.solo_elenco and not shutil.which("ffmpeg"):
        sys.exit("Manca ffmpeg: serve a yt-dlp per estrarre l'audio (brew install ffmpeg / winget install ffmpeg).")

    os.makedirs(args.cartella, exist_ok=True)
    jar = load_cookies(args.browser, args.cookies)
    final_url, html = fetch(args.url, jar)
    with open(os.path.join(args.cartella, "_pagina-corso.html"), "w", encoding="utf-8") as f:
        f.write(html)

    if looks_logged_out(final_url, html):
        sys.exit(f"Sembra che il sito non ti veda loggato: apri {args.url} in {args.browser}, fai l'accesso e riprova.")

    lessons = find_lessons(html, final_url, args.filtro)
    if not lessons:
        sys.exit(
            "Non ho trovato link alle lezioni. Ho salvato la pagina in "
            f"{args.cartella}/_pagina-corso.html: mandala a Claude per adattare lo script, "
            "oppure prova con  --filtro 'parte-comune-degli-url'."
        )

    todo = [l for l in lessons if args.anche_fatte or not l["done"]]
    print(f"\nLezioni trovate: {len(lessons)}  (fatte: {sum(l['done'] for l in lessons)}, da scaricare: {len(todo)})\n")
    for i, lesson in enumerate(lessons, 1):
        mark = "✔ fatta " if lesson["done"] else "  da fare"
        print(f"{i:3d}. {mark}  {lesson['title'][:70]}")
    if args.solo_elenco:
        print("\nSe le spunte non corrispondono a quelle del sito, manda a Claude il file _pagina-corso.html.")
        return

    cookie_args = ["--cookies", args.cookies] if args.cookies else ["--cookies-from-browser", args.browser]
    failed = []
    for lesson in todo:
        number = lessons.index(lesson) + 1
        name = f"{number:02d} - {safe_filename(lesson['title'])}"
        out_template = os.path.join(args.cartella, name + ".%(ext)s")
        if os.path.exists(os.path.join(args.cartella, f"{name}.{args.formato}")):
            print(f"\n= {name}: già scaricata")
            continue
        print(f"\n▶ {name}")
        try:
            _, page = fetch(lesson["url"], jar, referer=final_url)
        except Exception as e:
            print(f"  pagina non raggiungibile ({type(e).__name__})")
            failed.append(name)
            continue
        targets = embedded_media_urls(page, lesson["url"]) or [lesson["url"]]
        if not any(download_audio(t, lesson["url"], out_template, cookie_args, args.formato) for t in targets):
            failed.append(name)

    print(f"\nFatto. Audio in: {os.path.abspath(args.cartella)}")
    if failed:
        print("Non riuscite:\n  " + "\n  ".join(failed))
        print("Manda a Claude l'errore di yt-dlp di una di queste per capire cosa usa il sito.")


if __name__ == "__main__":
    main()
