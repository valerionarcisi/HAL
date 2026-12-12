import datetime
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sesame_trascrivi as st


def touch(path, age=1000):
    with open(path, "w") as f:
        f.write("x")
    old = time.time() - age
    os.utime(path, (old, old))


class TestPending(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.downloads = os.path.join(self.tmp.name, "dl")
        self.inbox = os.path.join(self.tmp.name, "inbox")
        os.makedirs(self.downloads)
        os.makedirs(self.inbox)

    def tearDown(self):
        self.tmp.cleanup()

    def names(self):
        files = st.pending_files([self.downloads, self.inbox, "/does/not/exist"], {self.downloads})
        return sorted(os.path.basename(p) for p in files)

    def test_only_extension_files_in_downloads_and_any_media_in_inbox(self):
        touch(os.path.join(self.downloads, "sesame_2026-12-12_153000_maya.webm"))
        touch(os.path.join(self.downloads, "holiday.mp4"))
        touch(os.path.join(self.downloads, "sesame_2026-12-12_153000_maya.webm.crdownload"))
        touch(os.path.join(self.inbox, "RPReplay_Final.MP4"))
        touch(os.path.join(self.inbox, "notes.txt"))
        touch(os.path.join(self.inbox, ".hidden.m4a"))
        self.assertEqual(self.names(), ["RPReplay_Final.MP4", "sesame_2026-12-12_153000_maya.webm"])

    def test_extension_files_leave_downloads_at_once(self):
        touch(os.path.join(self.downloads, "sesame_2026-12-12_153000_maya.webm"), age=1)
        touch(os.path.join(self.downloads, "sesame_2026-12-12_160000_maya.webm.crdownload"), age=1)
        touch(os.path.join(self.downloads, "holiday.mp4"), age=1)
        self.assertEqual(st.collect([self.downloads, "/does/not/exist"], self.inbox), 1)
        self.assertEqual(sorted(os.listdir(self.downloads)), ["holiday.mp4", "sesame_2026-12-12_160000_maya.webm.crdownload"])
        self.assertEqual(os.listdir(self.inbox), ["sesame_2026-12-12_153000_maya.webm"])

    def test_files_still_being_written_wait(self):
        touch(os.path.join(self.inbox, "fresh.m4a"), age=10)
        self.assertEqual(self.names(), [])
        self.assertEqual(len(st.pending_files([self.inbox], set(), settle=0)), 1)


class TestTranscriptText(unittest.TestCase):
    def test_word_times_trust_the_end_of_stretched_words(self):
        vtt = ("WEBVTT\n\n00:00:00.000 --> 00:00:00.000\n\n\n00:00:00.000 --> 00:00:04.360\n Oh\n\n"
               "00:00:04.360 --> 00:00:05.580\n nice.\n\n01:02:03.500 --> 01:02:03.900\n ok\n")
        words = st.parse_words(vtt)
        self.assertEqual([w for _, w in words], ["Oh", "nice.", "ok"])
        self.assertAlmostEqual(words[0][0], 3.56)
        self.assertAlmostEqual(words[1][0], 4.78)
        self.assertAlmostEqual(words[2][0], 3723.5)

    def test_turns_interleave_by_time_and_drop_silence_hallucinations(self):
        text = st.merge_turns({"Valerio": [(0, "Hi."), (2, "I"), (2, "am"), (2, "fine."), (70, "Bye!")],
                               "Maya": [(4, "Great."), (6.2, "What's"), (6.5, "new?"), (71, "Thanks"), (71.3, "for"), (71.5, "watching!")]})
        self.assertEqual(text.split("\n\n"), [
            "**Valerio** [0:00:00]: Hi. I am fine.",
            "**Maya** [0:00:04]: Great. What's new?",
            "**Valerio** [0:01:10]: Bye!",
        ])

    def test_empty(self):
        self.assertEqual(st.merge_turns({"A": [], "B": []}), "")

    def test_describe_sesame_name(self):
        when, who = st.describe("/x/sesame_2026-12-12_153005_miles.webm")
        self.assertEqual((when, who), (datetime.datetime(2026, 12, 12, 15, 30), "Miles"))


class TestProcess(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.out = os.path.join(self.tmp.name, "out")
        os.makedirs(self.out)
        self.trash = os.path.join(self.tmp.name, "trash")
        os.makedirs(self.trash)
        self.audio = os.path.join(self.tmp.name, "sesame_2026-12-12_153000_maya.webm")
        touch(self.audio)

    def tearDown(self):
        self.tmp.cleanup()

    def run_process(self, text):
        with mock.patch.object(st, "transcribe", return_value=text), \
                mock.patch.object(st.os.path, "expanduser", return_value=self.trash):
            return st.process(self.audio, self.out, "model", "Valerio")

    def test_writes_markdown_and_trashes_audio(self):
        target = self.run_process("**Valerio** [0:00:00]: Hi.")
        self.assertEqual(os.path.basename(target), "2026-12-12 15.30 - Maya.md")
        with open(target, encoding="utf-8") as f:
            self.assertTrue(f.read().startswith("# Conversazione con Maya — 12/12/2026 15:30"))
        self.assertFalse(os.path.exists(self.audio))
        self.assertEqual(os.listdir(self.trash), [os.path.basename(self.audio)])

    def test_same_minute_does_not_overwrite(self):
        open(os.path.join(self.out, "2026-12-12 15.30 - Maya.md"), "w").close()
        self.assertTrue(self.run_process("x").endswith("Maya (2).md"))

    def test_nothing_understood_keeps_audio(self):
        self.assertIsNone(self.run_process(None))
        self.assertTrue(os.path.exists(self.audio))
        self.assertEqual(os.listdir(self.out), [])


if __name__ == "__main__":
    unittest.main()
