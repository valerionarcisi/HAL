import json
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lezioni_audio as la

ORIGIN = "https://example.test"
KEY = "sb-ref-auth-token"
FULL_KEY = b"_" + ORIGIN.encode() + b"\x00\x01" + KEY.encode()


def field(data):
    size, out = len(data), bytearray()
    while size >= 0x80:
        out.append(size & 0x7F | 0x80)
        size >>= 7
    out.append(size)
    return bytes(out) + data


def log_file(sequence, value):
    op = b"\x00" + field(FULL_KEY) if value is None else b"\x01" + field(FULL_KEY) + field(value)
    batch = sequence.to_bytes(8, "little") + (1).to_bytes(4, "little") + op
    out, first = b"", True
    while True:
        room = la.LOG_BLOCK_SIZE - len(out) % la.LOG_BLOCK_SIZE - 7
        chunk, batch = batch[:room], batch[room:]
        kind = (1 if not batch else 2) if first else (4 if not batch else 3)
        out += b"\0" * 4 + len(chunk).to_bytes(2, "little") + bytes([kind]) + chunk
        first = False
        if not batch:
            return out


class TestSnappy(unittest.TestCase):
    def test_literal(self):
        self.assertEqual(la.snappy_decompress(b"\x03\x08abc"), b"abc")

    def test_overlapping_copy(self):
        self.assertEqual(la.snappy_decompress(b"\x08\x04ab\x09\x02"), b"abababab")

    def test_corrupt_offset(self):
        with self.assertRaises(ValueError):
            la.snappy_decompress(b"\x08\x04ab\x09\x09")


class TestSession(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.chrome = tmp.name
        self.leveldb = os.path.join(tmp.name, "Default", "Local Storage", "leveldb")
        os.makedirs(self.leveldb)

    def write(self, name, sequence, value):
        with open(os.path.join(self.leveldb, name), "wb") as f:
            f.write(log_file(sequence, value))

    def write_session(self, expires_in, padding=0):
        session = {"access_token": "t" + "x" * padding, "user": {"id": "u"}, "expires_at": time.time() + expires_in}
        self.write("1.log", 5, b"\x01" + json.dumps(session).encode())

    def test_newest_value_wins(self):
        self.write("1.log", 9, b"\x01new")
        self.write("2.log", 5, b"\x01old")
        self.assertEqual(la.local_storage_value(self.leveldb, ORIGIN, KEY), "new")

    def test_deleted_value_is_missing(self):
        self.write("1.log", 5, b"\x01old")
        self.write("2.log", 9, None)
        self.assertIsNone(la.local_storage_value(self.leveldb, ORIGIN, KEY))

    def test_utf16_value(self):
        self.write("1.log", 1, b"\x00" + "perché".encode("utf-16-le"))
        self.assertEqual(la.local_storage_value(self.leveldb, ORIGIN, KEY), "perché")

    def test_session_spanning_log_blocks(self):
        self.write_session(3600, padding=70000)
        self.assertEqual(len(la.load_session(ORIGIN, KEY, self.chrome)["access_token"]), 70001)

    def test_expired_session(self):
        self.write_session(-10)
        with self.assertRaisesRegex(SystemExit, "scaduto"):
            la.load_session(ORIGIN, KEY, self.chrome)

    def test_missing_session(self):
        with self.assertRaisesRegex(SystemExit, "Non trovo il tuo accesso"):
            la.load_session(ORIGIN, KEY, self.chrome)


class TestLessons(unittest.TestCase):
    ROWS = [
        {"id": "b", "title": "Second", "position": 2, "vimeo_id": None},
        {"id": "a", "title": "First ", "position": 1, "vimeo_id": "1", "vimeo_hash": "abc"},
    ]

    def test_order_and_done(self):
        lessons = la.build_lessons(self.ROWS, [{"lesson_id": "a", "completed": True}])
        self.assertEqual([l["title"] for l in lessons], ["First", "Second"])
        self.assertEqual([la.lesson_status(l) for l in lessons], ["fatta", "senza video"])

    def test_started_but_not_completed_is_not_done(self):
        lessons = la.build_lessons(self.ROWS, [{"lesson_id": "a", "completed": False}])
        self.assertEqual(la.lesson_status(lessons[0]), "da fare")

    def test_video_url(self):
        self.assertEqual(la.video_url({"vimeo_id": "1", "vimeo_hash": "abc"}), "https://player.vimeo.com/video/1?h=abc")
        self.assertEqual(la.video_url({"vimeo_id": "1", "vimeo_hash": None}), "https://player.vimeo.com/video/1")

    def test_errors_never_show_urls(self):
        self.assertEqual(la.redact("ERROR: https://x.test/v?h=secret failed\n"), "ERROR: [url] failed")

    def test_site_config(self):
        bundle = 'a="https://x-prod.lovable.cloud",b="sb_publishable_k-1";f({storageKey:"sb-ref-auth-token"})'
        self.assertEqual(
            la.find_site_config(bundle),
            {"api": "https://x-prod.lovable.cloud", "key": "sb_publishable_k-1", "storage_key": "sb-ref-auth-token"},
        )

    def test_site_config_missing(self):
        with self.assertRaises(SystemExit):
            la.find_site_config("nothing here")


class TestTranscript(unittest.TestCase):
    def test_cues_become_timestamped_paragraphs(self):
        vtt = (
            "WEBVTT\n\n1\n00:00:01.000 --> 00:00:03.000\nCiao a <i>tutti</i>.\n\n"
            "2\n00:00:03.000 --> 00:00:04.000\nOggi\nparliamo.\n\n"
            "3\n01:02:03.500 --> 01:02:05.000\nSeconda parte.\n"
        )
        self.assertEqual(la.vtt_to_paragraphs(vtt), "[0:00:01] Ciao a tutti. Oggi parliamo.\n\n[1:02:03] Seconda parte.")

    def test_missing_punctuation_still_gets_paragraphs(self):
        vtt = "".join(f"00:{m:02d}:00.000 --> 00:{m:02d}:50.000\nparola {m}\n\n" for m in range(5))
        starts = [p[:9] for p in la.vtt_to_paragraphs(vtt).split("\n\n")]
        self.assertEqual(starts, ["[0:00:00]", "[0:02:00]", "[0:04:00]"])

    def test_repeated_cue_appears_once(self):
        vtt = "00:01.000 --> 00:02.000\nEcco.\n\n00:02.000 --> 00:03.000\nEcco.\n"
        self.assertEqual(la.vtt_to_paragraphs(vtt), "[0:00:01] Ecco.")

    def test_empty(self):
        self.assertEqual(la.vtt_to_paragraphs("WEBVTT\n"), "")


if __name__ == "__main__":
    unittest.main()
