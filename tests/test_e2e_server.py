"""The E2E server's test mode is off unless SCRIBEIQ_E2E=1 is set, and when on
it wires in only fakes.

Run with:  python -m unittest discover tests
"""

import os
import tempfile
import time
import unittest
import warnings
from pathlib import Path
from unittest import mock

warnings.filterwarnings("ignore", message="Using `httpx`")
from fastapi.testclient import TestClient  # noqa: E402

from tests import e2e_server  # noqa: E402


class EnableTests(unittest.TestCase):
    """Check explicit opt-in and isolation from the normal server."""
    def test_refuses_without_the_env_var(self):
        """Refuse startup unless SCRIBEIQ_E2E is exactly 1."""
        for env in ({}, {"SCRIBEIQ_E2E": ""}, {"SCRIBEIQ_E2E": "0"}, {"SCRIBEIQ_E2E": "true"}):
            with self.subTest(env=env), mock.patch.dict(os.environ, env, clear=True):
                with self.assertRaises(SystemExit) as ctx:
                    e2e_server.main([])
                self.assertIn("SCRIBEIQ_E2E=1", str(ctx.exception.code))

    def test_allows_with_the_env_var(self):
        """Accept explicit opt-in to the test server."""
        e2e_server.require_enabled({"SCRIBEIQ_E2E": "1"})

    def test_real_app_never_uses_the_fakes(self):
        """Keep production app setup independent of the test fakes."""
        from scribeiq import api, calls, hailiq, pipeline
        app = api.create_app(serve_frontend=False)
        self.assertNotEqual(app.state.studio.recorder_bin, e2e_server.FAKE_RECORDER)
        self.assertIsNot(calls.transcribe_call, e2e_server.stub_call)
        self.assertIsNot(pipeline.transcribe_source, e2e_server.stub_file)
        self.assertNotIsInstance(hailiq.default_client(), e2e_server.FakeHailIQ)


class StubAppTests(unittest.TestCase):
    """Exercise the fake recorder and transcription routes Playwright depends on."""
    def setUp(self):
        """Build the test app in a temporary directory with progress delays disabled."""
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = mock.patch.dict(os.environ, {})
        env.start()
        self.addCleanup(env.stop)
        delay = mock.patch.object(e2e_server, "STEP_DELAY", 0)
        delay.start()
        self.addCleanup(delay.stop)
        self.client = TestClient(e2e_server.build_app(Path(self.tmp.name)),
                                 base_url="http://127.0.0.1")

    def wait(self, job_id):
        """Poll the test job until it reaches a terminal state.

        Args:
            job_id: ID of the test job to poll.

        Returns:
            The completed or failed job payload.

        Raises:
            AssertionError: The job did not finish within the polling window.
        """
        for _ in range(250):
            job = self.client.get(f"/api/jobs/{job_id}").json()
            if job["status"] != "running":
                return job
            time.sleep(0.02)
        self.fail("job did not finish")

    def test_seeded_history(self):
        """Expose the two seed transcripts in History."""
        titles = [t["title"] for t in self.client.get("/api/transcripts").json()]
        self.assertEqual(sorted(titles), ["Seeded lecture", "Seeded team call"])

    def test_app_list_offers_one_that_is_gone(self):
        """Advertise the fixture app that vanishes before capture begins."""
        apps = {a["id"] for a in self.client.get("/api/apps").json()["apps"]}
        self.assertIn("com.example.gone", apps)
        r = self.client.post("/api/session/record", json={"name": "x", "app": "com.example.gone"})
        self.assertEqual(r.status_code, 400)

    def test_call_with_pause_and_two_speakers(self):
        """Return two remote speakers and a recorded pause marker for the fixture call."""
        self.client.post("/api/session/record", json={"name": "call", "app": "us.zoom.xos"})
        self.client.post("/api/session/pause")
        self.client.post("/api/session/resume")
        self.client.post("/api/session/stop")
        job = self.client.post("/api/session/finish",
                               json={"my_name": "Bob", "their_count": 2}).json()
        self.assertEqual(self.wait(job["id"])["status"], "done")
        t = self.client.get("/api/transcripts/call").json()
        self.assertEqual(t["speakers"], ["Bob", "Speaker 1", "Speaker 2"])
        self.assertTrue(any(s.get("marker", "").startswith("recording paused") for s in t["segments"]))

    def test_bad_file_fails_like_unreadable_audio(self):
        """Expose the same user-facing failure as unreadable production audio."""
        r = self.client.post("/api/files/transcribe",
                             files={"file": ("bad.m4a", b"x", "audio/mp4")},
                             data={"identify_speakers": "false"})
        job = self.wait(r.json()["id"])
        self.assertEqual(job["status"], "failed")
        self.assertIn("Couldn't read bad.m4a as audio", job["error"])

    def test_cloud_engines_are_offered(self):
        """Offer every engine using the fake gateway."""
        self.assertEqual(self.client.get("/api/config").json()["engines"],
                         ["local", "groq", "gemini", "elevenlabs", "deepgram"])

    def test_cloud_file_records_the_engine_and_model(self):
        """Persist the cloud engine and fixture model for a file job."""
        for engine, name, model in (("groq", "Groq", "groq/whisper-large-v3-turbo"),
                                    ("elevenlabs", "ElevenLabs", "elevenlabs/scribe_v3"),
                                    ("deepgram", "Deepgram", "deepgram/nova-3"),
                                    ("gemini", "Gemini", "gemini/gemini-transcribe-1")):
            r = self.client.post("/api/files/transcribe",
                                 files={"file": ("ep.mp3", b"x", "audio/mpeg")},
                                 data={"engine": engine})
            job = self.wait(r.json()["id"])
            transcript = self.client.get(f"/api/transcripts/{job['transcript_id']}").json()
            self.assertEqual((transcript["engine"], transcript["model"]), (engine, model))
            self.assertEqual(transcript["segments"][0]["text"], f"Welcome to ep.mp3, via {name}.")

    def test_out_of_credits_offers_local(self):
        """Offer Local when a fixture upload runs out of credits."""
        r = self.client.post("/api/files/transcribe",
                             files={"file": ("nocredits.mp3", b"x", "audio/mpeg")},
                             data={"engine": "elevenlabs"})
        job = self.wait(r.json()["id"])
        self.assertEqual(job["status"], "failed")
        self.assertIn("ElevenLabs has 120 credits left", job["error"])
        self.assertTrue(job["offer_local"])

    def test_hailiq_down_on_a_call_offers_local(self):
        """Offer Local when a simulated cloud outage affects call transcription."""
        self.client.post("/api/session/record", json={"name": "call", "app": "us.zoom.xos"})
        self.client.post("/api/session/stop")
        job = self.client.post("/api/session/finish",
                               json={"my_name": "Offline Bob", "engine": "groq"}).json()
        job = self.wait(job["id"])
        self.assertEqual(job["status"], "failed")
        self.assertIn("Couldn't reach HailIQ", job["error"])
        self.assertTrue(job["offer_local"])

    def test_local_failure_does_not_offer_local(self):
        """Keep the Local fallback hidden for a failed Local job."""
        r = self.client.post("/api/files/transcribe",
                             files={"file": ("bad.m4a", b"x", "audio/mp4")},
                             data={"identify_speakers": "false"})
        self.assertFalse(self.wait(r.json()["id"])["offer_local"])


class FakeTokenTests(unittest.TestCase):
    """The test server uses its own fake HF_TOKEN, even when .env leaves it blank
    (#6) or holds a real one."""

    def test_replaces_a_blank_or_real_token(self):
        """Use the fake token regardless of the existing token value."""
        for value in ("", "hf_real_token"):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as tmp, \
                    mock.patch.dict(os.environ, {"HF_TOKEN": value}), \
                    mock.patch.object(e2e_server, "STEP_DELAY", 0):
                client = TestClient(e2e_server.build_app(Path(tmp)), base_url="http://127.0.0.1")
                self.assertEqual(os.environ["HF_TOKEN"], e2e_server.FAKE_HF_TOKEN)
                r = client.post("/api/files/transcribe",
                                files={"file": ("talk.m4a", b"x", "audio/mp4")},
                                data={"identify_speakers": "true"})
                self.assertEqual(r.status_code, 202, r.text)


    def test_ignores_an_old_elevenlabs_key_in_env(self):
        """Suppress the legacy credential notice in the test server."""
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {}), \
                mock.patch("scribeiq.config.LEGACY_ELEVENLABS_KEY", True):
            client = TestClient(e2e_server.build_app(Path(tmp)), base_url="http://127.0.0.1")
            self.assertFalse(client.get("/api/config").json()["legacy_elevenlabs_key"])


if __name__ == "__main__":
    unittest.main()
