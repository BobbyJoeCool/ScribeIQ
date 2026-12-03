"""Tests for scribeiq/config.py: .env loading and defaults.

Run with:  python -m unittest discover tests
"""

import importlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scribeiq import config

KEYS = ("SCRIBEIQ_HOME", "SCRIBEIQ_RECORDER", "SCRIBEIQ_MY_NAME", "SCRIBEIQ_LANGUAGE",
        "ELEVENLABS_API_KEY", "SCRIBEIQ_ELEVENLABS_MODEL",
        "SCRIBEIQ_ELEVENLABS_CREDITS_PER_MINUTE", "SCRIBEIQ_ELEVENLABS_RESERVE_MINUTES")


class DotenvTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = Path(self.tmp.name) / ".env"

    def load(self, text, environ=None):
        self.env.write_text(text)
        with mock.patch.dict(os.environ, environ or {}, clear=True):
            config.load_dotenv(self.env)
            return dict(os.environ)

    def test_reads_keys_and_strips_quotes(self):
        env = self.load("# comment\n\nHF_TOKEN=abc\nNAME = 'Bob B'\nQ=\"x=y\"\nnot a line\n")
        self.assertEqual(env, {"HF_TOKEN": "abc", "NAME": "Bob B", "Q": "x=y"})

    def test_real_environment_wins(self):
        self.assertEqual(self.load("HF_TOKEN=file", {"HF_TOKEN": "shell"})["HF_TOKEN"], "shell")

    def test_missing_file_is_fine(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            config.load_dotenv(Path(self.tmp.name) / "nope.env")
            self.assertEqual(dict(os.environ), {})


class DefaultsTests(unittest.TestCase):
    def reload(self, **env):
        """Re-import config with only `env` set (and no .env file), then restore."""
        clean = {k: v for k, v in os.environ.items() if k not in KEYS}
        with mock.patch.dict(os.environ, {**clean, **env}, clear=True), \
                mock.patch.object(Path, "exists", lambda self: False if self.name == ".env"
                                  else os.path.exists(self)):
            module = importlib.reload(config)
            values = {k: getattr(module, k) for k in ("DATA_DIR", "RECORDINGS_DIR",
                                                      "TRANSCRIPTS_DIR", "RECORDER_BIN",
                                                      "MY_NAME", "LANGUAGE",
                                                      "ELEVENLABS_API_KEY", "ELEVENLABS_MODEL",
                                                      "ELEVENLABS_CREDITS_PER_MINUTE",
                                                      "ELEVENLABS_RESERVE_MINUTES")}
        importlib.reload(config)
        return values

    def test_defaults(self):
        v = self.reload()
        self.assertEqual(v["DATA_DIR"], config.PROJECT_ROOT / "Outputs")
        self.assertEqual(v["RECORDINGS_DIR"], v["DATA_DIR"] / "recordings")
        self.assertEqual(v["TRANSCRIPTS_DIR"], v["DATA_DIR"] / "transcripts")
        self.assertEqual(v["RECORDER_BIN"],
                         config.PROJECT_ROOT / "recorder" / "bin" / "scribe-recorder")
        self.assertEqual((v["MY_NAME"], v["LANGUAGE"]), ("Me", "en"))
        self.assertEqual((v["ELEVENLABS_API_KEY"], v["ELEVENLABS_MODEL"]), ("", "scribe_v3"))
        self.assertEqual((v["ELEVENLABS_CREDITS_PER_MINUTE"],
                          v["ELEVENLABS_RESERVE_MINUTES"]), (66.7, 5))

    def test_overrides(self):
        v = self.reload(SCRIBEIQ_HOME="~/Calls", SCRIBEIQ_RECORDER="/opt/rec",
                        SCRIBEIQ_MY_NAME="Bob", SCRIBEIQ_LANGUAGE="  ES ")
        self.assertEqual(v["DATA_DIR"], Path.home() / "Calls")
        self.assertEqual(v["TRANSCRIPTS_DIR"], Path.home() / "Calls" / "transcripts")
        self.assertEqual(v["RECORDER_BIN"], Path("/opt/rec"))
        self.assertEqual((v["MY_NAME"], v["LANGUAGE"]), ("Bob", "es"))

    def test_elevenlabs_overrides(self):
        v = self.reload(ELEVENLABS_API_KEY=" key ", SCRIBEIQ_ELEVENLABS_MODEL="scribe_v2",
                        SCRIBEIQ_ELEVENLABS_CREDITS_PER_MINUTE="33.5",
                        SCRIBEIQ_ELEVENLABS_RESERVE_MINUTES="0")
        self.assertEqual((v["ELEVENLABS_API_KEY"], v["ELEVENLABS_MODEL"]), ("key", "scribe_v2"))
        self.assertEqual((v["ELEVENLABS_CREDITS_PER_MINUTE"],
                          v["ELEVENLABS_RESERVE_MINUTES"]), (33.5, 0))

    def test_unreadable_numbers_fall_back_to_defaults(self):
        v = self.reload(SCRIBEIQ_ELEVENLABS_CREDITS_PER_MINUTE="lots",
                        SCRIBEIQ_ELEVENLABS_RESERVE_MINUTES="")
        self.assertEqual((v["ELEVENLABS_CREDITS_PER_MINUTE"],
                          v["ELEVENLABS_RESERVE_MINUTES"]), (66.7, 5))


if __name__ == "__main__":
    unittest.main()
