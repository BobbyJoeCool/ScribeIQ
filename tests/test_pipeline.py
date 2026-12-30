"""Tests for scribeiq/pipeline.py: audio prep, speaker assignment and the
transcript formats. Whisper, pyannote and the network are stubbed; no model is
loaded and nothing is downloaded.

Run with:  python -m unittest discover tests
"""

import os
import shutil
import sys
import tempfile
import types
import unittest
import wave
from pathlib import Path
from unittest import mock

from scribeiq import hailiq, pipeline

GOLDEN = Path(__file__).with_name("golden")


def write_wav(path: Path, seconds: float = 0.1, rate: int = 8000, channels: int = 2) -> Path:
    """Write a generated PCM WAV fixture.

    Args:
        path: Destination path.
        seconds: Audio duration in seconds.
        rate: Sample rate in hertz.
        channels: Number of channels.

    Returns:
        The fixture path.

    Raises:
        OSError: The fixture file could not be written.
    """
    with wave.open(str(path), "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x00\x00" * channels * int(rate * seconds))
    return path


# A call with grouped turns, a pause marker, and an hour-plus timestamp.
CALL = [
    {"start": 0.0, "end": 2.0, "text": "Hi there.", "speaker": "Bob"},
    {"start": 2.2, "end": 3.0, "text": "Can you hear me?", "speaker": "Bob"},
    {"start": 3.5, "end": 5.0, "text": "Loud and clear.", "speaker": "Speaker 1"},
    {"start": 65.0, "end": 65.0, "text": "", "speaker": "", "marker": "recording paused for 1m 05s"},
    {"start": 70.0, "end": 72.0, "text": "Back again.", "speaker": "Speaker 1"},
    {"start": 3725.0, "end": 3730.0, "text": "Wrapping up.", "speaker": "Bob"},
]


class NameTests(unittest.TestCase):
    """Cover audio source naming and unique output paths."""
    def test_is_url(self):
        """Recognize HTTP and HTTPS sources while leaving local paths as files."""
        self.assertTrue(pipeline.is_url("https://x.com/a.mp3"))
        self.assertTrue(pipeline.is_url("http://x.com/a.mp3"))
        self.assertFalse(pipeline.is_url("ftp://x.com/a.mp3"))
        self.assertFalse(pipeline.is_url("/Users/bob/a.mp3"))
        self.assertFalse(pipeline.is_url(""))

    def test_source_name(self):
        """Choose readable output names for URLs and paths."""
        self.assertEqual(pipeline.source_name("https://x.com/p/My%20Talk.mp3?x=1"), "My Talk")
        self.assertEqual(pipeline.source_name("~/clip.m4a"), "clip")
        self.assertEqual(pipeline.source_name("https://x.com/"), "transcript")
        self.assertEqual(pipeline.source_name(""), "transcript")

    def test_unique_path(self):
        """Bump the filename suffix when an output path already exists."""
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "out"
            first = pipeline.unique_path(folder, "a/b", ".txt")
            self.assertEqual(first.name, "a-b.txt")
            first.write_text("x")
            self.assertEqual(pipeline.unique_path(folder, "a/b", ".txt").name, "a-b (2).txt")
            self.assertEqual(pipeline.unique_path(folder, "  ", ".txt").name, "transcript.txt")


class CacheTests(unittest.TestCase):
    """Cover URL downloads and cache behavior without using the network."""
    def setUp(self):
        """Replace the shared download cache with a temporary directory."""
        self.tmp = tempfile.TemporaryDirectory()
        patcher = mock.patch.object(pipeline, "AUDIO_CACHE", Path(self.tmp.name))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    def test_cached_path_drops_query_string(self):
        """Keep URL query parameters out of cached filenames."""
        self.assertEqual(pipeline.cached_audio_path("https://x.com/a/ep.mp3?token=1").name, "ep.mp3")

    def test_clear_removes_downloads_only(self):
        """Delete only downloaded cache files and preserve local inputs."""
        url = "https://x.com/ep.mp3"
        cached = pipeline.cached_audio_path(url)
        cached.write_bytes(b"x")
        local = write_wav(Path(self.tmp.name) / "mine.wav")
        pipeline.clear_cached_audio(str(local))
        self.assertTrue(local.exists())
        pipeline.clear_cached_audio(url)
        self.assertFalse(cached.exists())
        pipeline.clear_cached_audio(url)  # already gone: no error

    def test_cached_download_is_reused_without_network(self):
        """Return an existing download without issuing a network request."""
        url = "https://x.com/ep.mp3"
        pipeline.cached_audio_path(url).write_bytes(b"x")
        with mock.patch.object(pipeline.requests, "get") as get, \
                mock.patch("builtins.print"):
            self.assertEqual(pipeline.fetch_url(url), pipeline.cached_audio_path(url))
        get.assert_not_called()

    def test_web_page_instead_of_audio_is_refused(self):
        """Reject HTML content in place of an audio download."""
        response = mock.MagicMock(status_code=200, headers={"Content-Type": "text/html"})
        response.__enter__.return_value = response
        with mock.patch.object(pipeline.requests, "get", return_value=response), \
                mock.patch("builtins.print"):
            with self.assertRaisesRegex(pipeline.PipelineError, "web page"):
                pipeline.fetch_url("https://x.com/player")

    def test_download_writes_file(self):
        """Store the downloaded bytes under the completed cache filename."""
        response = mock.MagicMock(status_code=200, headers={"Content-Type": "audio/mpeg",
                                                            "Content-Length": "6"})
        response.__enter__.return_value = response
        response.iter_content.return_value = [b"abc", b"def"]
        with mock.patch.object(pipeline.requests, "get", return_value=response), \
                mock.patch("builtins.print"):
            path = pipeline.fetch_url("https://x.com/ep.mp3")
        self.assertEqual(path.read_bytes(), b"abcdef")
        self.assertFalse(path.with_name("ep.mp3.part").exists())

    def test_download_progress_line(self):
        """Show download size, speed, percentage, and estimated time remaining."""
        self.assertEqual(pipeline.download_progress(5e6, 10e6, 5e6, 10),
                         "  5.0 / 10.0 MB (50%) at 500 KB/s, about 0m10s left")
        self.assertEqual(pipeline.download_progress(5e6, None, 0, 0), "  5.0 MB at 0 KB/s")


class PrepareAudioTests(unittest.TestCase):
    """Exercise audio conversion, PCM loading, and error reporting."""
    def setUp(self):
        """Create a temporary directory for audio fixtures."""
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def test_missing_file(self):
        """Report a missing input before running conversion."""
        with self.assertRaisesRegex(pipeline.PipelineError, "File not found"):
            pipeline.prepare_audio(str(self.dir / "nope.wav"))

    def test_missing_ffmpeg(self):
        """Explain that audio preparation requires ffmpeg."""
        wav = write_wav(self.dir / "a.wav")
        with mock.patch.object(pipeline.shutil, "which", return_value=None):
            with self.assertRaisesRegex(pipeline.PipelineError, "brew install ffmpeg"):
                pipeline.prepare_audio(str(wav))

    def test_ffmpeg_is_asked_for_16khz_mono(self):
        """Request the sample rate and channel count required by local models."""
        wav = write_wav(self.dir / "a.wav")
        with mock.patch.object(pipeline.shutil, "which", return_value="/bin/ffmpeg"), \
                mock.patch.object(pipeline.subprocess, "run") as run:
            out = pipeline.prepare_audio(str(wav))
        self.addCleanup(out.unlink, missing_ok=True)
        args = run.call_args.args[0]
        self.assertEqual(args[args.index("-i") + 1], str(wav))
        self.assertEqual(args[args.index("-ar") + 1], "16000")
        self.assertEqual(args[args.index("-ac") + 1], "1")
        self.assertEqual(args[-1], str(out))

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not installed")
    def test_real_conversion_of_a_fixture_wav(self):
        """Convert a generated WAV with ffmpeg and check its format."""
        out = pipeline.prepare_audio(str(write_wav(self.dir / "a.wav")))
        self.addCleanup(out.unlink, missing_ok=True)
        with wave.open(str(out)) as w:
            self.assertEqual((w.getframerate(), w.getnchannels()), (16000, 1))

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not installed")
    def test_unreadable_audio_is_a_pipeline_error_and_leaves_no_temp_file(self):
        """Turn a failed conversion into a readable error and remove the temporary WAV."""
        bad = self.dir / "bad.m4a"
        bad.write_text("not audio")
        before = set(Path(tempfile.gettempdir()).glob("scribeiq_*.wav"))
        with self.assertRaises(pipeline.PipelineError) as ctx:
            pipeline.prepare_audio(str(bad))
        self.assertEqual(str(ctx.exception), "Couldn't read bad.m4a as audio "
                                             "(Invalid data found when processing input).")
        self.assertEqual(set(Path(tempfile.gettempdir()).glob("scribeiq_*.wav")), before)

    def test_ffmpeg_reason(self):
        """Extract a short reason from ffmpeg stderr or fall back to the exit code."""
        self.assertEqual(pipeline.ffmpeg_reason(
            "[in#0] moov atom not found\nError opening input files: Invalid data\n\n", 183),
            "Invalid data")
        self.assertEqual(pipeline.ffmpeg_reason("", 1), "ffmpeg exited with code 1")
        self.assertEqual(pipeline.ffmpeg_reason(None, 1), "ffmpeg exited with code 1")

    def test_load_waveform_reads_pcm(self):
        """Read integer PCM as normalized samples for pyannote."""
        try:
            import numpy  # noqa: F401
            import torch  # noqa: F401
        except ImportError:
            self.skipTest("numpy/torch not installed")
        result = pipeline.load_waveform(write_wav(self.dir / "a.wav", seconds=0.5, rate=16000))
        self.assertEqual(result["sample_rate"], 16000)
        self.assertEqual(tuple(result["waveform"].shape), (2, 8000))


class AudioDurationTests(unittest.TestCase):
    """Check ffprobe results and duration lookup errors."""
    def setUp(self):
        """Create a temporary WAV for duration checks."""
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    @unittest.skipUnless(shutil.which("ffprobe"), "ffprobe not installed")
    def test_length_of_a_fixture_wav(self):
        """Use ffprobe to measure a generated WAV."""
        wav = write_wav(self.dir / "a.wav", seconds=1.5)
        self.assertAlmostEqual(pipeline.audio_duration(wav), 1.5, places=2)

    @unittest.skipUnless(shutil.which("ffprobe"), "ffprobe not installed")
    def test_unreadable_file(self):
        """Report unreadable input when ffprobe fails."""
        bad = self.dir / "bad.m4a"
        bad.write_text("not audio")
        with self.assertRaisesRegex(pipeline.PipelineError, "Couldn't read bad.m4a as audio"):
            pipeline.audio_duration(bad)

    def test_missing_ffprobe(self):
        """Explain that duration measurement needs ffprobe."""
        with mock.patch.object(pipeline.shutil, "which", return_value=None):
            with self.assertRaisesRegex(pipeline.PipelineError, "brew install ffmpeg"):
                pipeline.audio_duration(self.dir / "a.wav")

    def test_no_duration_reported(self):
        """Reject a probe result without a usable duration value."""
        done = mock.Mock(stdout="N/A\n")
        with mock.patch.object(pipeline.shutil, "which", return_value="/bin/ffprobe"), \
                mock.patch.object(pipeline.subprocess, "run", return_value=done):
            with self.assertRaisesRegex(pipeline.PipelineError, "Couldn't tell how long"):
                pipeline.audio_duration(self.dir / "a.wav")


class SpeakerTests(unittest.TestCase):
    """Cover speaker assignment, display names, and token validation."""
    def test_assign_speakers_by_largest_overlap(self):
        """Assign each speech segment to the speaker with the most shared time."""
        segments = [{"start": 0, "end": 4, "text": "a"}, {"start": 10, "end": 11, "text": "b"}]
        turns = [{"start": 0, "end": 1, "speaker": "SPEAKER_00"},
                 {"start": 1, "end": 4, "speaker": "SPEAKER_01"}]
        merged = pipeline.assign_speakers(segments, turns)
        self.assertEqual([s["speaker"] for s in merged], ["SPEAKER_01", "UNKNOWN"])

    def test_friendly_names_keep_unknown(self):
        """Preserve unknown speaker labels while numbering identified speakers."""
        merged = [{"speaker": "SPEAKER_03"}, {"speaker": "UNKNOWN"}, {"speaker": "SPEAKER_00"}]
        self.assertEqual([s["speaker"] for s in pipeline.friendly_speaker_names(merged)],
                         ["Speaker 1", "UNKNOWN", "Speaker 2"])

    def test_require_hf_token(self):
        """Reject missing speaker identification credentials and accept a configured
        token.
        """
        with mock.patch.dict(os.environ, {"HF_TOKEN": ""}):
            with self.assertRaisesRegex(pipeline.PipelineError, "HF_TOKEN"):
                pipeline.require_hf_token()
        with mock.patch.dict(os.environ, {"HF_TOKEN": "abc"}):
            self.assertEqual(pipeline.require_hf_token(), "abc")


class FormatTests(unittest.TestCase):
    """Check formatted transcripts against fixtures and speaker paragraph boundaries."""
    def test_format_timestamp(self):
        """Render timestamps with hours, minutes, and seconds."""
        self.assertEqual(pipeline.format_timestamp(0), "00:00:00")
        self.assertEqual(pipeline.format_timestamp(59.9), "00:00:59")
        self.assertEqual(pipeline.format_timestamp(3725), "01:02:05")

    def test_txt_matches_golden_file(self):
        """Match the speaker-labeled plain-text fixture."""
        self.assertEqual(pipeline.format_transcript(CALL), (GOLDEN / "call.txt").read_text())

    def test_md_matches_golden_file(self):
        """Match the Markdown transcript fixture."""
        self.assertEqual(pipeline.format_markdown(CALL, "Weekly sync"),
                         (GOLDEN / "call.md").read_text())

    def test_plain_matches_golden_file(self):
        """Match the unlabeled plain-text fixture."""
        plain = [{k: v for k, v in s.items() if k != "speaker"} for s in CALL if not s.get("marker")]
        self.assertEqual(pipeline.format_plain_transcript(plain), (GOLDEN / "plain.txt").read_text())

    def test_empty_transcripts(self):
        """Render empty input with each export format's expected structure."""
        self.assertEqual(pipeline.format_transcript([]), "\n")
        self.assertEqual(pipeline.format_markdown([], "T"), "# T\n")
        self.assertEqual(pipeline.format_plain_transcript([]), "")

    def test_markdown_puts_each_speaker_in_its_own_paragraph(self):
        """Separate speaker turns with blank lines so Markdown renders them separately."""
        md = pipeline.format_markdown(CALL, "T")
        paragraphs = md.split("\n\n")
        self.assertIn("Hi there. Can you hear me?", paragraphs)
        self.assertIn("**Speaker 1** `00:00:03`", paragraphs)
        self.assertFalse(any(line.endswith(" ") for line in md.splitlines()))


def fake_whisper(segments):
    """Build an import patch and mock Whisper module for local transcription tests.

    Args:
        segments: Segment records the mock should return.

    Returns:
        A sys.modules patch and the fake module.
    """
    module = types.ModuleType("mlx_whisper")
    module.transcribe = mock.Mock(return_value={"segments": segments})
    return mock.patch.dict(sys.modules, {"mlx_whisper": module}), module


class TranscribeSourceTests(unittest.TestCase):
    """transcribe_source end to end with every slow step stubbed."""

    def setUp(self):
        """Prepare a dummy WAV and patch audio preparation to return it."""
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.wav = Path(self.tmp.name) / "prepared.wav"
        self.wav.write_bytes(b"x")
        patcher = mock.patch.object(pipeline, "prepare_audio", return_value=self.wav)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_without_speakers(self):
        """Transcribe the source without invoking the speaker model."""
        patch, whisper = fake_whisper([{"start": 0, "end": 1, "text": " Hi. "},
                                       {"start": 1, "end": 2, "text": "   "}])
        steps = []
        with patch:
            segments = pipeline.transcribe_source("a.wav", model="turbo", identify_speakers=False,
                                                  progress=lambda f, s: steps.append(s))
        self.assertEqual(segments, [{"start": 0, "end": 1, "text": "Hi."}])
        self.assertEqual(whisper.transcribe.call_args.kwargs["path_or_hf_repo"],
                         pipeline.MODEL_REPOS["turbo"])
        self.assertEqual(steps, ["Preparing audio...", "Transcribing with turbo..."])
        self.assertFalse(self.wav.exists(), "the temp WAV is deleted afterwards")

    def test_with_speakers(self):
        """Attach speaker labels when local diarization is enabled."""
        patch, _ = fake_whisper([{"start": 0, "end": 1, "text": "Hi."},
                                 {"start": 2, "end": 3, "text": "Yo."}])
        turns = [{"start": 0, "end": 1, "speaker": "SPEAKER_01"},
                 {"start": 2, "end": 3, "speaker": "SPEAKER_00"}]
        with patch, mock.patch.dict(os.environ, {"HF_TOKEN": "x"}), \
                mock.patch.object(pipeline, "diarize", return_value=turns) as diarize:
            segments = pipeline.transcribe_source("a.wav", num_speakers=2)
        diarize.assert_called_once_with(self.wav, 2)
        self.assertEqual([s["speaker"] for s in segments], ["Speaker 1", "Speaker 2"])

    def test_missing_token_fails_before_any_work(self):
        """Require a token before starting audio preparation for speaker identification."""
        with mock.patch.dict(os.environ, {"HF_TOKEN": ""}):
            with self.assertRaises(pipeline.PipelineError):
                pipeline.transcribe_source("a.wav")
        pipeline.prepare_audio.assert_not_called()

    def test_temp_wav_is_deleted_when_whisper_fails(self):
        """Remove the temporary WAV even when the transcription model fails."""
        module = types.ModuleType("mlx_whisper")
        module.transcribe = mock.Mock(side_effect=RuntimeError("boom"))
        with mock.patch.dict(sys.modules, {"mlx_whisper": module}):
            with self.assertRaises(RuntimeError):
                pipeline.transcribe_source("a.wav", identify_speakers=False)
        self.assertFalse(self.wav.exists())

    def test_unknown_engine(self):
        """Validate the engine before attempting local transcription."""
        with self.assertRaisesRegex(pipeline.PipelineError, "Unknown engine 'cloud'"):
            pipeline.transcribe_source("a.wav", engine="cloud")


class CloudSourceTests(unittest.TestCase):
    """transcribe_source with a cloud engine: hailiq.transcribe_audio is stubbed, so nothing
    is encoded or sent, and pyannote is stubbed where Groq needs it."""

    def setUp(self):
        """Create fixture audio and install a cloud upload stub that records its calls."""
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.audio = Path(self.tmp.name) / "ep.mp3"
        self.audio.write_bytes(b"mp3")
        self.client = object()
        self.sent = []

        def fake_transcribe(client, source, engine, *, diarize, num_speakers, progress, step):
            """Capture upload settings and return predetermined cloud segments.

            Args:
                client: Client passed by the caller.
                source: Input path selected for the upload.
                engine: Engine used to name the fixture model.
                diarize: Whether to return fixture speaker labels.
                num_speakers: Expected speaker count supplied by the caller.
                progress: Progress callback accepted to match the production signature.
                step: Progress range accepted to match the production signature.

            Returns:
                The fixture Reply for the requested options.
            """
            self.sent.append((client, source, engine, diarize, num_speakers))
            seg = {"start": 0.0, "end": 1.0, "text": "Hi."}
            segments = ([{**seg, "speaker": "SPEAKER_03"},
                         {**seg, "start": 1.0, "end": 2.0, "speaker": "SPEAKER_01"}]
                        if diarize else [seg, {**seg, "start": 1.0, "end": 2.0}])
            return hailiq.Reply(segments, f"{engine}-model")

        patcher = mock.patch.object(hailiq, "transcribe_audio", side_effect=fake_transcribe)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_source(self, source=None, **kwargs):
        """Run the source pipeline with the fake client.

        Args:
            source: Optional source override for the default fixture.
            kwargs: Transcription settings forwarded to the source pipeline.

        Returns:
            Transcript segments and model metadata from the selected runner.

        Raises:
            pipeline.PipelineError: Validation or setup fails for the supplied options.
        """
        return pipeline.transcribe_source(source or str(self.audio), client=self.client,
                                          **kwargs)

    def test_elevenlabs_labels_its_own_speakers(self):
        """Use ElevenLabs labels without requiring local diarization."""
        with mock.patch.dict(os.environ, {"HF_TOKEN": ""}), \
                mock.patch.object(pipeline, "prepare_audio") as prepare:
            result = self.run_source(engine="elevenlabs", num_speakers=3)
        prepare.assert_not_called()  # no WAV, no pyannote
        self.assertEqual(self.sent, [(self.client, self.audio, "elevenlabs", True, 3)])
        self.assertIsInstance(result, pipeline.Result)
        self.assertEqual(result.model, "elevenlabs-model")
        self.assertEqual([s["speaker"] for s in result.segments], ["Speaker 1", "Speaker 2"])

    def test_groq_speakers_come_from_pyannote_on_this_mac(self):
        """Apply local pyannote labels to segments received from Groq."""
        wav = Path(self.tmp.name) / "ep.wav"
        wav.write_bytes(b"wav")
        turns = [{"start": 0.0, "end": 1.0, "speaker": "SPEAKER_00"},
                 {"start": 1.0, "end": 2.0, "speaker": "SPEAKER_01"}]
        with mock.patch.dict(os.environ, {"HF_TOKEN": "hf"}), \
                mock.patch.object(pipeline, "prepare_audio", return_value=wav), \
                mock.patch.object(pipeline, "diarize", return_value=turns) as diarize:
            result = self.run_source(engine="groq", num_speakers=2)
        self.assertEqual(self.sent[0][2:], ("groq", False, 2))  # Groq is never asked to diarize
        diarize.assert_called_once_with(wav, 2)
        self.assertFalse(wav.exists())  # the WAV for pyannote is cleaned up
        self.assertEqual([s["speaker"] for s in result.segments], ["Speaker 1", "Speaker 2"])
        self.assertEqual(result.model, "groq-model")

    def test_groq_with_speakers_needs_the_hf_token_before_uploading(self):
        """Validate the token before uploading a Groq file with speaker identification."""
        with mock.patch.dict(os.environ, {"HF_TOKEN": ""}):
            with self.assertRaisesRegex(pipeline.PipelineError, "HF_TOKEN"):
                self.run_source(engine="groq")
        self.assertEqual(self.sent, [])

    def test_deepgram_and_short_gemini_label_their_own_speakers(self):
        """Use the provider's labels without a token or pyannote."""
        with mock.patch.dict(os.environ, {"HF_TOKEN": ""}), \
                mock.patch.object(hailiq, "audio_duration", return_value=600.0), \
                mock.patch.object(pipeline, "prepare_audio") as prepare:
            for engine in ("deepgram", "gemini"):
                result = self.run_source(engine=engine)
                self.assertEqual([s["speaker"] for s in result.segments],
                                 ["Speaker 1", "Speaker 2"])
        prepare.assert_not_called()
        self.assertEqual([c[3] for c in self.sent], [True, True])

    def test_long_gemini_speakers_come_from_pyannote(self):
        """Transcribe with Gemini and label on this Mac past the 15-minute limit."""
        wav = Path(self.tmp.name) / "ep.wav"
        wav.write_bytes(b"wav")
        turns = [{"start": 0.0, "end": 1.0, "speaker": "SPEAKER_00"},
                 {"start": 1.0, "end": 2.0, "speaker": "SPEAKER_01"}]
        with mock.patch.dict(os.environ, {"HF_TOKEN": "hf"}), \
                mock.patch.object(hailiq, "audio_duration", return_value=3600.0), \
                mock.patch.object(pipeline, "prepare_audio", return_value=wav), \
                mock.patch.object(pipeline, "diarize", return_value=turns):
            result = self.run_source(engine="gemini")
        self.assertFalse(self.sent[0][3])
        self.assertEqual([s["speaker"] for s in result.segments], ["Speaker 1", "Speaker 2"])

    def test_long_gemini_without_a_token_sends_nothing(self):
        """Explain why a long file needs the token before uploading it."""
        with mock.patch.dict(os.environ, {"HF_TOKEN": ""}), \
                mock.patch.object(hailiq, "audio_duration", return_value=3600.0), \
                self.assertRaisesRegex(pipeline.PipelineError, "up to 15 minutes.*HF_TOKEN"):
            self.run_source(engine="gemini")
        self.assertEqual(self.sent, [])

    def test_without_speakers_no_labels_and_no_token_needed(self):
        """Allow cloud transcription without speaker labels or a local model token."""
        with mock.patch.dict(os.environ, {"HF_TOKEN": ""}):
            for engine in ("groq", "elevenlabs"):
                result = self.run_source(engine=engine, identify_speakers=False)
                self.assertTrue(all("speaker" not in s for s in result.segments))
        self.assertEqual([c[3] for c in self.sent], [False, False])

    def test_link_is_downloaded_then_the_copy_deleted(self):
        """Use the downloaded copy for cloud transcription and remove it afterward."""
        url = "https://example.com/ep.mp3"
        with mock.patch.object(pipeline, "fetch_url", return_value=self.audio), \
                mock.patch.object(pipeline, "clear_cached_audio") as clear:
            self.run_source(url, engine="elevenlabs")
        self.assertEqual(self.sent[0][1], self.audio)
        clear.assert_called_once_with(url)

    def test_missing_file(self):
        """Fail early when the file to upload does not exist."""
        with self.assertRaisesRegex(pipeline.PipelineError, "File not found"):
            self.run_source(str(self.audio) + ".nope", engine="elevenlabs")

    def test_not_set_up(self):
        """Fail early when the requested cloud engine has no gateway configured."""
        with mock.patch.object(hailiq, "default_client", return_value=None):
            with self.assertRaisesRegex(pipeline.PipelineError, "HAILIQ_KEY"):
                pipeline.transcribe_source(str(self.audio), engine="groq")

    def test_unknown_engine(self):
        """Reject unsupported engine values before calling a runner."""
        with self.assertRaisesRegex(pipeline.PipelineError, "Unknown engine 'openai'"):
            self.run_source(engine="openai")

    def test_unpack(self):
        """Normalize Local segments and cloud results to the same output pair."""
        segs = [{"start": 0.0, "end": 1.0, "text": "Hi."}]
        self.assertEqual(pipeline.unpack(segs, "turbo"), (segs, "turbo"))
        self.assertEqual(pipeline.unpack(pipeline.Result(segs, "scribe_v3"), "turbo"),
                         (segs, "scribe_v3"))


if __name__ == "__main__":
    unittest.main()
