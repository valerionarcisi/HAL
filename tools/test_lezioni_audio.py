import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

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



class TestSync(unittest.TestCase):
    VTT = "WEBVTT\n\n00:00:01.000 --> 00:00:03.000\nCiao a tutti.\n"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.audio = os.path.join(self.tmp.name, "audio")
        self.text = os.path.join(self.tmp.name, "testo")
        os.makedirs(self.audio)
        os.makedirs(self.text)

    def tearDown(self):
        self.tmp.cleanup()

    def lesson(self, number=23, done=False):
        return {"number": number, "title": "Lezione 16: Il finale", "done": done, "vimeo_id": "1", "vimeo_hash": "h"}

    def fake_download(self, lesson, referer, out_base, fmt):
        open(f"{out_base}.{fmt}", "wb").write(b"mp3")
        return None

    def run_sync(self, lesson, subtitles=VTT, whisper=None, nas="nas:lezioni", on_nas=False):
        seen = {}

        def fake_push(path, target):
            seen["pushed"] = (os.path.basename(path), os.path.exists(path))
            return True

        with mock.patch.object(la, "download_audio", side_effect=self.fake_download) as download, \
                mock.patch.object(la, "fetch_subtitles", return_value=subtitles), \
                mock.patch.object(la, "whisper_vtt", return_value=whisper) as transcribe, \
                mock.patch.object(la, "nas_has_lesson", return_value=on_nas), \
                mock.patch.object(la, "push_to_nas", side_effect=fake_push) as push:
            changes = la.sync_lesson(lesson, "https://example.test/", self.audio, self.text, nas, "model.bin")
        self.pushed = seen.get("pushed")
        return changes, download, transcribe, push

    def test_new_lesson_goes_to_the_nas_without_a_copy_on_the_mac(self):
        changes, _, _, push = self.run_sync(self.lesson())
        self.assertEqual(changes, ["audio", "trascrizione", "HAL"])
        self.assertEqual(self.pushed, ("23 - Lezione 16 Il finale.mp3", True))
        self.assertEqual(push.call_args.args[1], "nas:lezioni")
        self.assertEqual(os.listdir(self.audio), [])
        with open(la.find_numbered(self.text, 23, "md"), encoding="utf-8") as f:
            self.assertIn("[0:00:01] Ciao a tutti.", f.read())

    def test_lesson_already_on_the_nas_is_not_downloaded(self):
        open(os.path.join(self.text, "23 - x.md"), "w").write("x")
        changes, download, _, push = self.run_sync(self.lesson(), on_nas=True)
        self.assertEqual(changes, [])
        download.assert_not_called()
        push.assert_not_called()

    def test_new_lesson_without_subtitles_is_transcribed_from_the_same_download(self):
        changes, download, transcribe, _ = self.run_sync(self.lesson(), subtitles=None, whisper=self.VTT)
        self.assertEqual(changes, ["audio", "trascrizione", "HAL"])
        self.assertEqual(download.call_count, 1)
        self.assertTrue(transcribe.call_args.args[0].endswith("23 - Lezione 16 Il finale.mp3"))

    def test_without_nas_the_audio_stays_in_the_folder(self):
        changes, _, _, push = self.run_sync(self.lesson(), nas=None)
        self.assertEqual(changes, ["audio", "trascrizione"])
        self.assertTrue(la.find_numbered(self.audio, 23, "mp3"))
        push.assert_not_called()
        changes, download, _, _ = self.run_sync(self.lesson(), nas=None)
        self.assertEqual(changes, [])
        download.assert_not_called()

    def test_done_lesson_only_gets_transcript(self):
        changes, download, _, push = self.run_sync(self.lesson(done=True))
        self.assertEqual(changes, ["trascrizione"])
        download.assert_not_called()
        push.assert_not_called()

    def test_done_lesson_without_subtitles_uses_whisper_on_a_temporary_audio(self):
        changes, download, transcribe, _ = self.run_sync(self.lesson(done=True), subtitles=None, whisper=self.VTT)
        self.assertEqual(changes, ["trascrizione"])
        self.assertTrue(download.called)
        self.assertEqual(os.listdir(self.audio), [])

    def test_retitled_lesson_is_matched_by_number(self):
        open(os.path.join(self.text, "23 - Vecchio titolo.md"), "w").write("x")
        changes, _, _, _ = self.run_sync(self.lesson(done=True))
        self.assertEqual(changes, [])

    def test_no_transcript_raises_and_writes_nothing(self):
        with self.assertRaises(OSError):
            self.run_sync(self.lesson(done=True), subtitles=None, whisper=None)
        self.assertEqual(os.listdir(self.text), [])

    def test_temporary_files_are_not_lessons(self):
        open(os.path.join(self.audio, "23 - x.temp.mp3"), "w").write("x")
        self.assertIsNone(la.find_numbered(self.audio, 23, "mp3"))

    def test_push_skips_same_size_and_quotes_names(self):
        path = os.path.join(self.audio, "07 - L'eroe (1).mp3")
        open(path, "wb").write(b"abc")
        calls = []

        def fake_ssh(host, command, data=None):
            calls.append(command)
            return mock.Mock(stdout=b"3\n" if len(calls) == 1 and self.same else b"", returncode=0)

        with mock.patch.object(la, "ssh", side_effect=fake_ssh):
            self.same = True
            self.assertFalse(la.push_to_nas(path, "nas:lezioni"))
            calls.clear()
            self.same = False
            self.assertTrue(la.push_to_nas(path, "nas:lezioni"))
        self.assertIn("lezioni/'07 - L'\"'\"'eroe (1).mp3'", calls[1])

    def test_nas_lookup_by_number(self):
        with mock.patch.object(la, "ssh", return_value=mock.Mock(returncode=0, stdout=b"found\n")) as call:
            self.assertTrue(la.nas_has_lesson(7, "nas:arr/hal/lezioni"))
        self.assertIn("arr/hal/lezioni/07\\ -\\ *.mp3", call.call_args.args[1])
        with mock.patch.object(la, "ssh", return_value=mock.Mock(returncode=0, stdout=b"")):
            self.assertFalse(la.nas_has_lesson(7, "nas:arr/hal/lezioni"))
        with mock.patch.object(la, "ssh", return_value=mock.Mock(returncode=255, stdout=b"")), self.assertRaises(OSError):
            la.nas_has_lesson(7, "nas:arr/hal/lezioni")

    def test_sync_reports_site_done_lessons_to_hal(self):
        args = mock.Mock(cartella=self.audio, trascrizioni_in=self.text, nas="nas:lezioni", whisper_modello=None)
        lessons = [self.lesson(1, done=True), self.lesson(2), dict(self.lesson(3, done=True), vimeo_id=None)]
        with mock.patch.object(la, "sync_lesson", return_value=[]), \
                mock.patch.object(la, "write_site_done") as done, mock.patch.object(la, "notify") as notice:
            la.sync(lessons, "https://example.test/", args)
        self.assertEqual(done.call_args.args[0], {1, 3})
        notice.assert_not_called()

    def test_sync_failure_notifies_and_exits(self):
        args = mock.Mock(cartella=self.audio, trascrizioni_in=self.text, nas=None, whisper_modello=None)
        with mock.patch.object(la, "sync_lesson", side_effect=OSError("boom https://x.test/secret")), \
                mock.patch.object(la, "notify") as notice, self.assertRaises(SystemExit):
            la.sync([self.lesson()], "https://example.test/", args)
        self.assertIn("log", notice.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
