#!/usr/bin/env python3
"""ScribeIQ server for the Playwright E2E suite (frontend/e2e/).

Runs the real FastAPI app and the built front end, with the fake recorder
helper (tests/fake_recorder.py), stubbed transcription, and a throwaway output
folder. Nothing records audio, loads a model, or touches the network.

It refuses to start unless SCRIBEIQ_E2E=1 is set, so it can't stand in for
the real app by accident. Playwright starts it (see frontend/playwright.config.ts):

    SCRIBEIQ_E2E=1 python tests/e2e_server.py --port 8799

Stubs:
- Recording a call returns a fixed transcript: your name, then "Them" (one
  person on the other end) or "Speaker 1" and "Speaker 2" (more than one),
  plus a marker for every pause taken while recording.
- Transcribing a file returns two speakers (or plain lines without speaker
  identification). A file or link whose name contains "bad" fails the way an
  unreadable file does.
- HailIQ is "set up" with a fake client, so the cloud engines are
  offered, but nothing reaches HailIQ: the stubs answer for them. A file (or a
  call whose "your name" is) containing "nocredits" fails the way HailIQ's 402
  does; one containing "offline" fails as if HailIQ can't be reached. Both offer
  "Use Local instead". One containing "notoken" fails on Gemini as long audio does
  when HF_TOKEN is missing.
- Two transcripts are saved at startup so History is never empty.
"""

import argparse
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scribeiq import api, calls, config, hailiq, pipeline  # noqa: E402
from scribeiq.transcripts import TranscriptStore  # noqa: E402

FAKE_RECORDER = Path(__file__).with_name("fake_recorder.py")
ENABLE_VAR = "SCRIBEIQ_E2E"
STEP_DELAY = 0.5  # seconds per stubbed step, so progress is visible


class NotEnabled(SystemExit):
    """Indicate that the test server was invoked without its opt-in flag."""
    pass


def require_enabled(environ=os.environ) -> None:
    """Check for explicit opt-in before starting the stubbed server.

    Args:
        environ: Environment mapping to inspect.

    Raises:
        NotEnabled: SCRIBEIQ_E2E is absent or differs from "1".
    """
    if environ.get(ENABLE_VAR) != "1":
        raise NotEnabled(f"The E2E server uses a fake recorder and fake transcription. "
                         f"Set {ENABLE_VAR}=1 to run it; for real use run app.py.")


MODELS = {"groq": "groq/whisper-large-v3-turbo", "gemini": "gemini/gemini-transcribe-1",
          "elevenlabs": "elevenlabs/scribe_v3", "deepgram": "deepgram/nova-3"}


class FakeHailIQ:
    """Turns the cloud engines on. The stubs never call it."""

    url = "http://hailiq.e2e/v1"


def cloud_failure(name: str, engine: str):
    """The HailIQ failures the E2E suite checks, picked by a word in the name.

    Args:
        name: Lowercase fixture name that may contain a failure trigger.
        engine: Cloud engine used by the job.

    Returns:
        The simulated failure, or None for an ordinary fixture name.
    """
    if "nocredits" in name:
        return hailiq.http_error(_Reply402(), hailiq.NAMES[engine])
    if "notoken" in name and engine == "gemini":
        return pipeline.PipelineError(pipeline.GEMINI_NEEDS_TOKEN)
    if "offline" in name:
        return hailiq.HailIQError(f"Couldn't reach HailIQ at {FakeHailIQ.url} "
                                  "(ConnectionError). Is it running, and is this Mac on "
                                  "Tailscale?", offer_local=True)
    return None


class _Reply402:
    """Supply a fixed out-of-credits response to the real HailIQ error parser."""
    status_code = 402

    @staticmethod
    def json():
        """Return the fixture response body.

        Returns:
            A gateway error with the available and required credits.
        """
        return {"error": {"message": "ElevenLabs has 120 credits left this month; this file "
                                     "needs about 2,000."}}


def stub_call(me_wav, them_wav, *, my_name, their_count, model, session_path, progress,
              engine="local", client=None):
    """Simulate the call pipeline with progress updates, fixed dialogue, and any recorded
    pause markers.

    Args:
        me_wav: Microphone WAV path accepted to match the production runner.
        them_wav: Remote WAV path accepted to match the production runner.
        my_name: Name to use for the microphone speaker. Also supplies cloud failure
            triggers.
        their_count: Expected remote speaker count, used to choose the fixture labels.
        model: Whisper model accepted to match the production runner.
        session_path: Optional path to session metadata containing pause markers.
        progress: Callback receiving completion fraction and status text.
        engine: Engine to simulate.
        client: Optional gateway client accepted to match the production runner.

    Returns:
        Fixed segments for Local, or a pipeline.Result for a cloud engine.

    Raises:
        hailiq.HailIQError: The speaker name triggers a simulated gateway failure.
    """
    via = hailiq.NAMES.get(engine)
    steps = (((0.05, f"Sending {my_name} to {via}..."), (0.45, "Sending the other side..."))
             if via else
             ((0.1, "Preparing audio..."), (0.45, f"Transcribing {my_name}..."),
              (0.8, "Transcribing the other side...")))
    for fraction, step in steps:
        progress(fraction, step)
        time.sleep(STEP_DELAY)
        failure = via and cloud_failure(my_name.lower(), engine)
        if failure:
            raise failure
    them = ["Them", "Them"] if their_count == 1 else ["Speaker 1", "Speaker 2"]
    mine = [{"start": 0.0, "end": 0.4, "text": "Hi, can you hear me?", "speaker": my_name}]
    theirs = [{"start": 0.5, "end": 0.9, "text": "Loud and clear.", "speaker": them[0]},
              {"start": 600.0, "end": 602.0, "text": "Let's get started.", "speaker": them[1]}]
    pauses = calls.load_session(session_path).get("pauses", [])
    merged = calls.merge_tracks(mine, theirs, calls.pause_markers(pauses))
    return pipeline.Result(merged, MODELS[engine]) if via else merged


def stub_file(source, *, model, identify_speakers, num_speakers, progress, engine="local",
              client=None):
    """Simulate file transcription with timed progress and deterministic dialogue.

    Args:
        source: File path or URL whose name controls the test output.
        model: Whisper model shown in Local progress text.
        identify_speakers: Whether to include speaker labels in the fixture.
        num_speakers: Speaker count accepted to match the production runner.
        progress: Callback receiving completion fraction and status text.
        engine: Engine to simulate.
        client: Optional gateway client accepted to match the production runner.

    Returns:
        Fixed segments for Local, or a pipeline.Result for a cloud engine.

    Raises:
        pipeline.PipelineError: The source name triggers an unreadable-audio or gateway
            failure.
    """
    name = Path(source).name
    via = hailiq.NAMES.get(engine)
    if via:
        steps = ((0.05, "Preparing audio..."),
                 (0.15, f"Transcribing with {via} (this can take a few minutes)..."))
    else:
        steps = ((0.05, "Preparing audio..."), (0.15, f"Transcribing with {model}..."),
                 (0.7, "Identifying speakers..."))
    for fraction, step in steps:
        progress(fraction, step)
        time.sleep(STEP_DELAY)
        if "bad" in name:
            raise pipeline.PipelineError(f"Couldn't read {name} as audio "
                                         "(Invalid data found when processing input).")
        failure = via and cloud_failure(name.lower(), engine)
        if failure:
            raise failure
    welcome = f"Welcome to {name}" + (f", via {via}." if via else ".")
    segments = [{"start": 0.0, "end": 3.0, "text": welcome},
                {"start": 3.5, "end": 6.0, "text": "Thanks for having me."}]
    if identify_speakers:
        segments = [{**s, "speaker": f"Speaker {i + 1}"} for i, s in enumerate(segments)]
    return pipeline.Result(segments, MODELS[engine]) if via else segments


def seed(store: TranscriptStore) -> None:
    """Write one call and one file transcript so History has deterministic entries.

    Args:
        store: Store in the isolated test directory.

    Raises:
        OSError: The seed files could not be written.
    """
    store.save("Seeded team call", [
        {"start": 0.0, "end": 2.0, "text": "Morning, everyone.", "speaker": "Me"},
        {"start": 2.5, "end": 4.0, "text": "Morning!", "speaker": "Speaker 1"},
    ], labeled=True, kind="call", duration=1800, source="us.zoom.xos")
    store.save("Seeded lecture", [{"start": 0.0, "end": 5.0, "text": "Today we cover sorting."}],
               labeled=False, kind="file")


FAKE_HF_TOKEN = "e2e-not-a-real-token"


def build_app(data_dir: Path):
    """Configure the app to use test credentials, a fake helper, and stubbed
    transcription. Seed transcripts in the test directory before serving requests.

    Args:
        data_dir: Root for recordings, transcripts, and Trash created during the test.

    Returns:
        The FastAPI app for Playwright.

    Raises:
        OSError: The seed files could not be written.
    """
    # Always the fake: .env may leave HF_TOKEN blank or hold a real one (#6).
    os.environ["HF_TOKEN"] = FAKE_HF_TOKEN  # group calls pass the check
    # .env may still hold the old ELEVENLABS_API_KEY; its one-time notice would be an extra toast.
    config.LEGACY_ELEVENLABS_KEY = False
    os.environ["FAKE_RECORDER_LIST_GONE"] = "1"
    transcripts = data_dir / "transcripts"
    seed(TranscriptStore(transcripts))
    return api.create_app(recorder_bin=FAKE_RECORDER, recordings_dir=data_dir / "recordings",
                          transcripts_dir=transcripts, trash_dir=data_dir / "Trash",
                          call_runner=stub_call, file_runner=stub_file,
                          hailiq_client=FakeHailIQ())


def main(argv=None) -> None:
    """Start the loopback test server with disposable output directories.

    Args:
        argv: Arguments to parse, taken from the command line when omitted.

    Raises:
        SystemExit: Test mode is disabled, arguments are invalid, the frontend needs
            building, or the server fails to start.
    """
    require_enabled()
    parser = argparse.ArgumentParser(description="ScribeIQ server for E2E tests.")
    parser.add_argument("--port", type=int, default=8799)
    args = parser.parse_args(argv)
    if not api.frontend_built():
        sys.exit("Build the front end first: cd frontend && npm run build")

    import uvicorn

    with tempfile.TemporaryDirectory(prefix="scribeiq_e2e_") as tmp:
        app = build_app(Path(tmp))
        print(f"E2E server on http://127.0.0.1:{args.port} (data in {tmp})", flush=True)
        uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
