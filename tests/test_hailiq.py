"""Tests for scribeiq/hailiq.py (cloud transcription through HailIQ) and the cloud path of
calls.transcribe_call. Nothing is sent anywhere: the HTTP layer is a fake, and the tests that
need ffmpeg make their own short tone and silence and skip when ffmpeg isn't installed.

Run with:  python -m unittest discover tests
"""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import requests

from scribeiq import calls, hailiq, pipeline

HAVE_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


class FakeResponse:
    def __init__(self, status=200, body=None, text=None):
        self.status_code = status
        self.body = body
        self.text = text

    def json(self):
        if self.body is None:
            raise ValueError("not JSON")
        return self.body


class FakeHttp:
    """Stands in for the requests module: records each post, answers with `response`."""

    def __init__(self, response=None, error=None):
        self.response = response or FakeResponse(200, {"segments": [], "model": "m"})
        self.error = error
        self.posts = []

    def post(self, url, *, data, files, headers, timeout):
        name, f, mime = files["file"]
        self.posts.append({"url": url, "data": data, "name": name, "bytes": f.read(),
                           "mime": mime, "headers": headers, "timeout": timeout})
        if self.error:
            raise self.error
        return self.response


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.audio = Path(self.tmp.name) / "audio.ogg"
        self.audio.write_bytes(b"opus")

    def client(self, http, language="en"):
        return hailiq.Client("http://hailiq.test/v1/", "sk-scribeiq", language=language,
                             http=http)

    def test_groq_upload(self):
        http = FakeHttp()
        self.client(http).transcribe(self.audio, "groq", diarize=True, num_speakers=3)
        post = http.posts[0]
        self.assertEqual(post["url"], "http://hailiq.test/v1/audio/transcriptions")
        self.assertEqual(post["data"], {"model": "whisper", "response_format": "verbose_json",
                                        "timestamp_granularities[]": ["segment"],
                                        "language": "en"})  # Groq never gets diarize
        self.assertEqual((post["name"], post["bytes"], post["mime"]),
                         ("audio.ogg", b"opus", "audio/ogg"))
        self.assertEqual(post["headers"], {"Authorization": "Bearer sk-scribeiq"})
        self.assertEqual(post["timeout"], hailiq.UPLOAD_TIMEOUT)

    def test_elevenlabs_upload_asks_for_speakers(self):
        http = FakeHttp()
        self.client(http).transcribe(self.audio, "elevenlabs", diarize=True, num_speakers=3)
        data = http.posts[0]["data"]
        self.assertEqual((data["model"], data["diarize"], data["num_speakers"]),
                         ("scribe", "true", "3"))

    def test_elevenlabs_speaker_count_is_kept_in_range(self):
        http = FakeHttp()
        self.client(http).transcribe(self.audio, "elevenlabs", diarize=True, num_speakers=99)
        self.assertEqual(http.posts[0]["data"]["num_speakers"], "32")

    def test_elevenlabs_without_speakers_or_count(self):
        http = FakeHttp()
        self.client(http).transcribe(self.audio, "elevenlabs", diarize=True)
        self.client(http).transcribe(self.audio, "elevenlabs")
        self.assertNotIn("num_speakers", http.posts[0]["data"])
        self.assertNotIn("diarize", http.posts[1]["data"])

    def test_auto_language_is_left_to_the_model(self):
        http = FakeHttp()
        self.client(http, language="auto").transcribe(self.audio, "groq")
        self.assertNotIn("language", http.posts[0]["data"])

    def test_hailiq_down_offers_local(self):
        for error in (requests.ConnectionError("refused"), requests.Timeout("slow")):
            with self.assertRaises(hailiq.HailIQError) as caught:
                self.client(FakeHttp(error=error)).transcribe(self.audio, "groq")
            self.assertIn("Couldn't reach HailIQ at http://hailiq.test/v1", str(caught.exception))
            self.assertTrue(caught.exception.offer_local)
            self.assertIsNone(caught.exception.status)

    def test_unreadable_reply(self):
        for response in (FakeResponse(200, None), FakeResponse(200, {"text": "hi"}),
                         FakeResponse(200, ["segments"])):
            with self.assertRaisesRegex(hailiq.HailIQError, "couldn't read"):
                self.client(FakeHttp(response)).transcribe(self.audio, "groq")

    def test_reply_is_returned(self):
        body = {"segments": [{"start": 0, "end": 1, "text": "Hi"}], "model": "groq/x"}
        self.assertEqual(self.client(FakeHttp(FakeResponse(200, body))).transcribe(
            self.audio, "groq"), body)


class HttpErrorTests(unittest.TestCase):
    def error(self, status, message=None, name="ElevenLabs"):
        body = {"error": {"message": message}} if message else None
        return hailiq.http_error(FakeResponse(status, body), name)

    def test_bad_key(self):
        e = self.error(401, "Invalid key")
        self.assertIn("HAILIQ_KEY", str(e))
        self.assertEqual((e.status, e.offer_local), (401, True))

    def test_out_of_credits_uses_hailiq_message(self):
        e = self.error(402, "ElevenLabs has 120 credits left; this file needs 400.")
        self.assertEqual(str(e), "ElevenLabs has 120 credits left; this file needs 400.")
        self.assertTrue(e.offer_local)
        self.assertIn("no credits left", str(self.error(402)))

    def test_refused_by_policy(self):
        e = self.error(403, "Key 'scribeiq' may not use paid models.")
        self.assertEqual(str(e), "HailIQ won't let ScribeIQ use ElevenLabs. HailIQ said: "
                                 "Key 'scribeiq' may not use paid models.")
        self.assertTrue(e.offer_local)

    def test_too_large(self):
        self.assertIn("too large", str(self.error(413)))

    def test_provider_unavailable(self):
        for status in (429, 500, 502, 503, 504):
            e = self.error(status, name="Groq")
            self.assertIn(f"Groq isn't available through HailIQ right now (HTTP {status})",
                          str(e))
            self.assertTrue(e.offer_local)

    def test_other_errors_do_not_offer_local(self):
        e = self.error(400, "Unsupported audio")
        self.assertIn("(HTTP 400). HailIQ said: Unsupported audio", str(e))
        self.assertFalse(e.offer_local)

    def test_reply_without_json_body(self):
        self.assertNotIn("HailIQ said", str(self.error(500)))


class DefaultClientTests(unittest.TestCase):
    def test_needs_a_key(self):
        with mock.patch.object(hailiq.config, "HAILIQ_KEY", ""):
            self.assertIsNone(hailiq.default_client())

    def test_from_config(self):
        with mock.patch.object(hailiq.config, "HAILIQ_KEY", "sk-x"), \
                mock.patch.object(hailiq.config, "HAILIQ_URL", "http://h/v1"):
            client = hailiq.default_client()
        self.assertEqual((client.url, client.key), ("http://h/v1", "sk-x"))


class SilenceTests(unittest.TestCase):
    def test_parse_silences(self):
        log = ("[silencedetect @ 0x1] silence_start: 0\n"
               "[silencedetect @ 0x1] silence_end: 4.5 | silence_duration: 4.5\n"
               "[silencedetect @ 0x1] silence_start: -0.01\n"  # rounding below zero
               "[silencedetect @ 0x1] silence_end: 1 | silence_duration: 1\n"
               "[silencedetect @ 0x1] silence_start: 30.25\n")  # runs to the end
        self.assertEqual(hailiq.parse_silences(log, 40.0),
                         [(0.0, 4.5), (0.0, 1.0), (30.25, 40.0)])

    def test_parse_nothing(self):
        self.assertEqual(hailiq.parse_silences("", 10.0), [])

    def test_keep_regions_pads_each_cut(self):
        self.assertEqual(hailiq.keep_regions(60.0, [(10.0, 20.0), (40.0, 45.0)], pad=0.5),
                         [(0.0, 10.5), (19.5, 40.5), (44.5, 60.0)])

    def test_silence_at_the_edges(self):
        self.assertEqual(hailiq.keep_regions(30.0, [(0.0, 5.0), (25.0, 30.0)], pad=0.25),
                         [(4.75, 25.25)])

    def test_all_silence_keeps_nothing(self):
        self.assertEqual(hailiq.keep_regions(30.0, [(0.0, 30.0)], pad=0.25), [])

    def test_short_silence_is_kept(self):
        self.assertEqual(hailiq.keep_regions(10.0, [(4.0, 4.4)], pad=0.25), [(0.0, 10.0)])

    def test_to_original(self):
        regions = [(0.0, 10.0), (20.0, 30.0), (50.0, 60.0)]
        self.assertEqual(hailiq.to_original(5.0, regions), 5.0)
        self.assertEqual(hailiq.to_original(10.0, regions), 10.0)
        self.assertEqual(hailiq.to_original(12.5, regions), 22.5)
        self.assertEqual(hailiq.to_original(25.0, regions), 55.0)
        self.assertEqual(hailiq.to_original(99.0, regions), 60.0)  # past the end: clamp
        self.assertEqual(hailiq.to_original(3.0, []), 3.0)


class ReplySegmentsTests(unittest.TestCase):
    def test_speaker_label(self):
        self.assertEqual([hailiq.speaker_label(s) for s in
                          ("speaker_0", "speaker_12", "SPEAKER_03", None, "", "narrator")],
                         ["SPEAKER_00", "SPEAKER_12", "SPEAKER_03", "UNKNOWN", "UNKNOWN",
                          "UNKNOWN"])

    def test_offsets_speakers_and_junk(self):
        reply = {"segments": [
            {"start": 0, "end": 1.5, "text": " Hello. ", "speaker": "speaker_1"},
            {"start": 2, "end": 3, "text": "   "},  # empty: dropped
            {"start": "x", "end": 3, "text": "Bad time."},  # unreadable: dropped
            {"end": 3, "text": "No start."},
            {"start": 3, "end": 4, "text": "Bye."},
        ]}
        self.assertEqual(hailiq.reply_segments(reply, offset=100.0, speakers=True), [
            {"start": 100.0, "end": 101.5, "text": "Hello.", "speaker": "SPEAKER_01"},
            {"start": 103.0, "end": 104.0, "text": "Bye.", "speaker": "UNKNOWN"}])
        self.assertNotIn("speaker", hailiq.reply_segments(reply)[0])

    def test_no_segments(self):
        self.assertEqual(hailiq.reply_segments({}), [])
        self.assertEqual(hailiq.reply_segments({"segments": None}), [])


class FakeClient:
    """Stands in for hailiq.Client: records uploads and answers from `replies`."""

    def __init__(self, replies=None, error=None):
        self.replies = list(replies or [])
        self.error = error
        self.uploads = []

    def transcribe(self, audio, engine, *, diarize=False, num_speakers=None):
        self.uploads.append({"audio": Path(audio), "size": Path(audio).stat().st_size,
                             "engine": engine, "diarize": diarize,
                             "num_speakers": num_speakers})
        if self.error:
            raise self.error
        if self.replies:
            return self.replies.pop(0)
        return {"segments": [{"start": 0.5, "end": 1.0, "text": "Part."}], "model": "m"}


def make_audio(path: Path, pattern: list) -> Path:
    """A WAV of tone and silence: pattern is [(seconds, loud)]."""
    inputs, labels = [], []
    for i, (seconds, loud) in enumerate(pattern):
        source = (f"sine=frequency=440:duration={seconds}" if loud
                  else f"anullsrc=r=16000:cl=mono:d={seconds}")
        inputs += ["-f", "lavfi", "-i", source]
        labels.append(f"[{i}:a]")
    graph = (f"{''.join(labels)}concat=n={len(pattern)}:v=0:a=1,"
             "aformat=sample_rates=16000:channel_layouts=mono[out]")
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *inputs,
                    "-filter_complex", graph, "-map", "[out]", str(path)], check=True)
    return path


@unittest.skipUnless(HAVE_FFMPEG, "needs ffmpeg")
class TranscribeAudioTests(unittest.TestCase):
    """transcribe_audio with real ffmpeg on generated audio and a fake client."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def test_compresses_to_opus_and_returns_the_model(self):
        audio = make_audio(self.dir / "a.wav", [(3, True)])
        client = FakeClient([{"segments": [{"start": 0, "end": 2, "text": "Hi.",
                                            "speaker": "speaker_2"}],
                              "model": "elevenlabs/scribe_v3"}])
        steps = []
        reply = hailiq.transcribe_audio(client, audio, "elevenlabs", diarize=True,
                                        num_speakers=2,
                                        progress=lambda f, s: steps.append((f, s)))
        upload = client.uploads[0]
        self.assertEqual(upload["audio"].suffix, ".ogg")
        self.assertLess(upload["size"], audio.stat().st_size)
        self.assertEqual((upload["engine"], upload["diarize"], upload["num_speakers"]),
                         ("elevenlabs", True, 2))
        self.assertEqual(reply.model, "elevenlabs/scribe_v3")
        self.assertEqual(reply.segments, [{"start": 0.0, "end": 2.0, "text": "Hi.",
                                           "speaker": "SPEAKER_02"}])
        self.assertEqual(steps, [(0.2, "Transcribing with ElevenLabs (this can take a few "
                                       "minutes)...")])
        self.assertFalse(upload["audio"].exists())  # the work folder is cleaned up

    def test_groq_never_gets_speaker_labels(self):
        audio = make_audio(self.dir / "a.wav", [(2, True)])
        client = FakeClient([{"segments": [{"start": 0, "end": 1, "text": "Hi.",
                                            "speaker": "speaker_0"}]}])
        reply = hailiq.transcribe_audio(client, audio, "groq", diarize=True)
        self.assertNotIn("speaker", reply.segments[0])
        self.assertIsNone(reply.model)

    def test_trimmed_silence_maps_back_to_the_original_time(self):
        # 2 s tone, 10 s silence, 2 s tone: about 9.5 s is cut out of the middle.
        audio = make_audio(self.dir / "a.wav", [(2, True), (10, False), (2, True)])
        client = FakeClient([{"segments": [{"start": 0.5, "end": 1.0, "text": "First."},
                                           {"start": 3.0, "end": 4.0, "text": "Second."}]}])
        reply = hailiq.transcribe_audio(client, audio, "groq", trim_silence=True)
        trimmed = pipeline.audio_duration(self.dir / "a.wav") - 10 + 2 * hailiq.SILENCE_PAD
        self.assertLess(client.uploads[0]["size"], 30_000)  # only ~4.5 s sent
        first, second = reply.segments
        self.assertAlmostEqual(first["start"], 0.5, delta=0.1)
        self.assertGreater(second["start"], 11.5)  # after the silence, on the original clock
        self.assertLess(second["end"], 14.1)
        self.assertLess(trimmed, 5)

    def test_all_silent_track_sends_nothing(self):
        audio = make_audio(self.dir / "a.wav", [(4, False)])
        client = FakeClient()
        reply = hailiq.transcribe_audio(client, audio, "groq", trim_silence=True)
        self.assertEqual((reply.segments, client.uploads), ([], []))

    def test_groq_splits_a_file_too_big_for_one_upload(self):
        audio = make_audio(self.dir / "a.wav", [(12, True)])
        client = FakeClient()
        steps = []
        with mock.patch.object(hailiq, "MAX_UPLOAD", 20_000):
            reply = hailiq.transcribe_audio(client, audio, "groq",
                                            progress=lambda f, s: steps.append(s))
        self.assertGreater(len(client.uploads), 1)
        self.assertTrue(all(u["size"] <= 20_000 for u in client.uploads))
        count = len(client.uploads)
        self.assertIn(f"(part 1 of {count})", steps[0])
        starts = [s["start"] for s in reply.segments]
        self.assertEqual(starts, sorted(starts))  # each part offset onto the file's clock
        self.assertAlmostEqual(starts[-1], 0.5 + 12 * (count - 1) / count, delta=0.2)

    def test_an_oversized_part_is_cut_again(self):
        # 2 s of silence then 10 s of noise: the even split by the file's average leaves
        # the noisy second half over the limit, so it has to be cut again.
        audio = self.dir / "a.wav"
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                        "-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono:d=6",
                        "-f", "lavfi", "-i", "anoisesrc=r=16000:d=6:a=0.5",
                        "-filter_complex", "[0:a][1:a]concat=n=2:v=0:a=1[out]",
                        "-map", "[out]", str(audio)], check=True)
        compressed = hailiq.encode(audio, self.dir / "c.ogg")
        size = compressed.stat().st_size
        work = self.dir / "work"
        work.mkdir()
        with mock.patch.object(hailiq, "MAX_UPLOAD", int(size * 0.6)):
            parts = hailiq.split(compressed, work, size)
            self.assertGreater(len(parts), 2)  # the even split alone would give 2
            self.assertTrue(all(p.stat().st_size <= hailiq.MAX_UPLOAD for p, _ in parts))
        offsets = [o for _, o in parts]
        self.assertEqual(offsets, sorted(offsets))
        self.assertEqual(offsets[0], 0.0)

    def test_elevenlabs_never_splits(self):
        audio = make_audio(self.dir / "a.wav", [(12, True)])
        client = FakeClient()
        with mock.patch.object(hailiq, "MAX_UPLOAD", 20_000), \
                self.assertRaises(hailiq.HailIQError) as caught:
            hailiq.transcribe_audio(client, audio, "elevenlabs")
        self.assertIn("Use Local or Groq instead", str(caught.exception))
        self.assertEqual((caught.exception.status, caught.exception.offer_local), (413, True))
        self.assertEqual(client.uploads, [])

    def test_not_audio(self):
        bad = self.dir / "a.wav"
        bad.write_text("not audio")
        with self.assertRaisesRegex(pipeline.PipelineError, "Couldn't read a.wav"):
            hailiq.transcribe_audio(FakeClient(), bad, "groq")

    def test_unknown_engine(self):
        with self.assertRaisesRegex(pipeline.PipelineError, "Unknown cloud engine"):
            hailiq.transcribe_audio(FakeClient(), self.dir / "a.wav", "local")


class CloudCallTests(unittest.TestCase):
    """calls.transcribe_call with a cloud engine: hailiq.transcribe_audio is stubbed."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.me, self.them = self.dir / "c_me.wav", self.dir / "c_them.wav"
        self.client = object()
        self.sent = []

        def fake(client, path, engine, *, trim_silence=False, diarize=False,
                 num_speakers=None, progress=None, step=None):
            self.sent.append({"path": path, "engine": engine, "trim": trim_silence,
                              "diarize": diarize, "num_speakers": num_speakers})
            if path == self.me:
                return hailiq.Reply([{"start": 0.0, "end": 1.0, "text": "Hi."}], None)
            seg = {"start": 2.0, "end": 3.0, "text": "Hello."}
            if diarize:
                return hailiq.Reply([{**seg, "speaker": "SPEAKER_04"},
                                     {"start": 4.0, "end": 5.0, "text": "Hey.",
                                      "speaker": "SPEAKER_02"}], f"{engine}/model")
            return hailiq.Reply([seg, {"start": 4.0, "end": 5.0, "text": "Hey."}],
                                f"{engine}/model")

        patcher = mock.patch.object(hailiq, "transcribe_audio", side_effect=fake)
        patcher.start()
        self.addCleanup(patcher.stop)

    def call(self, engine, their_count=1):
        return calls.transcribe_call(self.me, self.them, my_name="Bob", their_count=their_count,
                                     model="large-v3", engine=engine, client=self.client)

    def test_one_to_one_on_groq_trims_both_tracks(self):
        with mock.patch.dict(os.environ, {"HF_TOKEN": ""}):
            result = self.call("groq")
        self.assertEqual([(s["path"], s["trim"], s["diarize"]) for s in self.sent],
                         [(self.me, True, False), (self.them, True, False)])
        self.assertEqual([(s["speaker"], s["text"]) for s in result.segments],
                         [("Bob", "Hi."), ("Them", "Hello."), ("Them", "Hey.")])
        self.assertEqual(result.model, "groq/model")

    def test_group_call_on_groq_runs_pyannote_on_the_other_side(self):
        wav = self.dir / "them16k.wav"
        wav.write_bytes(b"wav")
        turns = [{"start": 1.5, "end": 3.5, "speaker": "SPEAKER_01"},
                 {"start": 3.5, "end": 6.0, "speaker": "SPEAKER_00"}]
        with mock.patch.dict(os.environ, {"HF_TOKEN": "hf"}), \
                mock.patch.object(pipeline, "prepare_audio", return_value=wav), \
                mock.patch.object(pipeline, "diarize", return_value=turns) as diarize:
            result = self.call("groq", their_count=2)
        diarize.assert_called_once_with(wav, 2)
        self.assertFalse(wav.exists())
        self.assertFalse(self.sent[1]["diarize"])
        self.assertEqual([s["speaker"] for s in result.segments],
                         ["Bob", "Speaker 1", "Speaker 2"])

    def test_group_call_on_groq_needs_the_hf_token_first(self):
        with mock.patch.dict(os.environ, {"HF_TOKEN": ""}), \
                self.assertRaisesRegex(pipeline.PipelineError, "HF_TOKEN"):
            self.call("groq", their_count=3)
        self.assertEqual(self.sent, [])

    def test_group_call_on_elevenlabs_uses_its_speakers(self):
        with mock.patch.dict(os.environ, {"HF_TOKEN": ""}), \
                mock.patch.object(pipeline, "diarize") as diarize:
            result = self.call("elevenlabs", their_count=2)
        diarize.assert_not_called()
        self.assertEqual([(s["trim"], s["diarize"], s["num_speakers"]) for s in self.sent],
                         [(False, False, None), (False, True, 2)])
        self.assertEqual([s["speaker"] for s in result.segments],
                         ["Bob", "Speaker 1", "Speaker 2"])
        self.assertEqual(result.model, "elevenlabs/model")

    def test_one_to_one_on_elevenlabs_does_not_diarize(self):
        result = self.call("elevenlabs")
        self.assertFalse(self.sent[1]["diarize"])
        self.assertEqual(result.segments[-1]["speaker"], "Them")

    def test_pause_markers_still_merge_in(self):
        session = self.dir / "c_session.json"
        session.write_text('{"pauses": [{"at": 3.5, "length": 12}]}')
        result = calls.transcribe_call(self.me, self.them, my_name="Bob", their_count=1,
                                       model="large-v3", session_path=session,
                                       engine="groq", client=self.client)
        self.assertTrue(any(s.get("marker") for s in result.segments))

    def test_not_set_up(self):
        with mock.patch.object(hailiq, "default_client", return_value=None), \
                self.assertRaisesRegex(pipeline.PipelineError, "HAILIQ_KEY"):
            calls.transcribe_call(self.me, self.them, my_name="Bob", their_count=1,
                                  model="large-v3", engine="groq")


if __name__ == "__main__":
    unittest.main()
