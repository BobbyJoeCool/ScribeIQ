"""Core transcription pipeline: audio in, timestamped (and optionally
speaker-labeled) text out. Runs on-device by default.

- Transcription: MLX Whisper (Metal-accelerated on Apple Silicon).
- Speaker identification: pyannote.audio (needs a free Hugging Face token).
- Optional cloud engines through HailIQ (see hailiq.py): "groq" (Groq's hosted Whisper,
  speakers still from pyannote here), "gemini" (Gemini labels speakers up to 15 minutes,
  pyannote beyond that), "elevenlabs" and "deepgram" (both label the speakers themselves).

Models are loaded one at a time and released between steps, so a long file
never holds Whisper and pyannote in memory together.
"""

import os
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlparse

import requests

from . import config

AUDIO_CACHE = Path(tempfile.gettempdir()) / "scribeiq_audio"
STALL_TIMEOUT = 60      # seconds with no data before treating a download as dropped
MAX_ATTEMPTS = 8        # download attempts (each resumes where the last stopped)
PROGRESS_EVERY = 10     # seconds between download progress lines

MODEL_REPOS = {
    "large-v3": "mlx-community/whisper-large-v3-mlx",   # best accuracy, ~10GB, needs 16GB+
    "turbo": "mlx-community/whisper-large-v3-turbo",    # 6-9x faster, ~1.6GB, tiny accuracy hit
}


class PipelineError(RuntimeError):
    """A problem the user can fix (missing file, missing token, bad URL...)."""


@dataclass
class Result:
    """A cloud transcription: the segments, and the model that answered (from HailIQ)."""

    segments: list
    model: str | None = None


def is_url(source: str) -> bool:
    """Recognize HTTP and HTTPS audio sources.

    Args:
        source: Local path or remote source string.

    Returns:
        True for a source starting with http:// or https://.
    """
    return str(source).startswith(("http://", "https://"))


def source_name(url_or_path: str) -> str:
    """Default output name: the audio's filename without its extension.
    ".../My%20Talk.mp3?x=1" -> "My Talk", "~/clip.m4a" -> "clip".

    Args:
        url_or_path: Remote audio URL or local path.

    Returns:
        The decoded filename stem, or "transcript" when the source has no name.

    Raises:
        ValueError: The URL could not be parsed.
    """
    if is_url(url_or_path):
        name = unquote(Path(urlparse(url_or_path).path).name)
    else:
        name = Path(url_or_path).name
    return Path(name).stem or "transcript"


def cached_audio_path(url: str) -> Path:
    """Choose the cache path for an audio download.

    Args:
        url: Remote audio URL, whose query is ignored when naming the file.

    Returns:
        Path to the completed download in the cache.
    """
    return AUDIO_CACHE / (Path(url.split("?")[0]).name or "audio.mp3")


def clear_cached_audio(url_or_path: str) -> None:
    """Delete a downloaded file once its transcript is written. Local files
    the user passed in are never touched.

    Args:
        url_or_path: Source URL or local path.

    Raises:
        OSError: The downloaded file could not be removed.
    """
    if is_url(url_or_path):
        cached_audio_path(url_or_path).unlink(missing_ok=True)


def fetch_url(url: str) -> Path:
    """Download url into AUDIO_CACHE and return the file path.

    Large audio hosts can be slow or stall mid-file, so this treats
    STALL_TIMEOUT seconds of silence as a dropped connection and resumes with an
    HTTP Range request instead of hanging or starting over.

    Args:
        url: Audio URL to download.

    Returns:
        Path to the downloaded or previously cached file.

    Raises:
        PipelineError: The response is not audio or the retries are exhausted.
        requests.HTTPError: The server returned an unsuccessful status.
        OSError: The cache or partial file could not be accessed.
        ValueError: The server returned an invalid content length.
    """
    AUDIO_CACHE.mkdir(parents=True, exist_ok=True)
    done = cached_audio_path(url)
    if done.exists():
        print(f"Using cached audio {done}")
        return done
    # Stash incomplete bytes separately so later runs can resume without treating them as audio.
    part = done.with_name(done.name + ".part")

    print(f"Downloading audio from {url} ...", flush=True)
    for attempt in range(1, MAX_ATTEMPTS + 1):
        have = part.stat().st_size if part.exists() else 0
        headers = {"Range": f"bytes={have}-"} if have else {}
        try:
            with requests.get(url, stream=True, headers=headers,
                              timeout=(15, STALL_TIMEOUT)) as resp:
                if resp.status_code == 416:  # range starts at the end: already complete
                    break
                resp.raise_for_status()
                content_type = resp.headers.get("Content-Type", "")
                if not content_type.startswith("audio/") and "octet-stream" not in content_type:
                    raise PipelineError(
                        f"Expected an audio file but the URL returned '{content_type}'. "
                        "The link probably points to a web page with a player on it "
                        "rather than the audio file itself.")
                if have and resp.status_code != 206:
                    have = 0  # server ignored the Range header; start over
                total = have + int(resp.headers.get("Content-Length", 0)) or None
                got, started = have, time.time()
                last = started
                with open(part, "ab" if have else "wb") as f:
                    for chunk in resp.iter_content(chunk_size=1 << 16):
                        f.write(chunk)
                        got += len(chunk)
                        now = time.time()
                        if now - last >= PROGRESS_EVERY:
                            last = now
                            print(download_progress(got, total, got - have, now - started),
                                  flush=True)
                if total is None or got >= total:
                    break
                print(f"Connection closed early at {got / 1e6:.1f} MB; retrying...", flush=True)
        except (requests.ConnectionError, requests.Timeout,
                requests.exceptions.ChunkedEncodingError) as e:
            print(f"Download interrupted ({type(e).__name__}); retrying...", flush=True)
        if attempt == MAX_ATTEMPTS:
            raise PipelineError(f"Download failed after {MAX_ATTEMPTS} attempts. Try again "
                                f"to resume; the partial file is kept at {part}")
        # Give a stalled host more time after each failed attempt, up to 30 seconds.
        time.sleep(min(2 ** attempt, 30))

    part.rename(done)
    return done


def download_progress(got, total, fetched, elapsed):
    """Format a line for a download in progress.

    Args:
        got: Total bytes on disk, including any bytes saved before this attempt.
        total: Expected total bytes, when known.
        fetched: Bytes transferred during this attempt.
        elapsed: Seconds spent receiving this attempt.

    Returns:
        Download size, speed, and an estimate of time left when available.
    """
    speed = fetched / elapsed if elapsed else 0
    line = f"  {got / 1e6:.1f}"
    line += f" / {total / 1e6:.1f} MB ({100 * got / total:.0f}%)" if total else " MB"
    line += f" at {speed / 1e3:.0f} KB/s"
    if total and speed:
        m, s = divmod(int((total - got) / speed), 60)
        line += f", about {m}m{s:02d}s left"
    return line


def prepare_audio(url_or_path: str) -> Path:
    """Return a 16kHz mono WAV copy of the audio (downloading it first if it's
    a URL) in a fresh temp file. The caller deletes it when done.

    Transcoding matters beyond format: pyannote's own decoder honors an MP3's
    gapless-playback header and trims ~1105 samples that pyannote's chunk math
    doesn't expect, which makes it error out. A plain WAV sidesteps that.

    Args:
        url_or_path: Source URL or local file path.

    Returns:
        Path to the temporary mono WAV.

    Raises:
        PipelineError: The input is missing, ffmpeg is unavailable, or conversion failed.
        requests.HTTPError: An audio download failed with an HTTP error.
        OSError: The input or generated file could not be accessed.
    """
    raw = fetch_url(url_or_path) if is_url(url_or_path) else Path(url_or_path).expanduser()
    if not raw.exists():
        raise PipelineError(f"File not found: {raw}")
    if not shutil.which("ffmpeg"):
        raise PipelineError("ffmpeg not found. Install it with: brew install ffmpeg")

    fd, tmp = tempfile.mkstemp(prefix="scribeiq_", suffix=".wav")
    os.close(fd)
    try:
        subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
             "-i", str(raw), "-ar", "16000", "-ac", "1", tmp],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
        )
    except subprocess.CalledProcessError as e:
        Path(tmp).unlink(missing_ok=True)
        raise PipelineError(f"Couldn't read {raw.name} as audio "
                            f"({ffmpeg_reason(e.stderr, e.returncode)}).") from None
    return Path(tmp)


def audio_duration(path: Path) -> float:
    """Length of an audio (or video) file in seconds, read with ffprobe.

    Args:
        path: Path to the media to inspect.

    Returns:
        Duration in seconds.

    Raises:
        PipelineError: ffprobe is missing or could not determine the duration.
    """
    path = Path(path)
    if not shutil.which("ffprobe"):
        raise PipelineError("ffprobe not found. Install it with: brew install ffmpeg")
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
            check=True, capture_output=True, text=True,
        )
        return float(result.stdout.strip())
    except subprocess.CalledProcessError as e:
        raise PipelineError(f"Couldn't read {path.name} as audio "
                            f"({ffmpeg_reason(e.stderr, e.returncode)}).") from None
    except ValueError:
        raise PipelineError(f"Couldn't tell how long {path.name} is; "
                            "it may not be an audio file.") from None


def ffmpeg_reason(stderr: str | None, returncode: int) -> str:
    """The useful part of ffmpeg's last error line: "Error opening input files:
    Invalid data found when processing input" -> "Invalid data found when
    processing input".

    Args:
        stderr: Stderr from ffmpeg or ffprobe.
        returncode: Process exit code for errors with no stderr.

    Returns:
        A short reason suitable for a user-facing error.
    """
    lines = [line.strip() for line in (stderr or "").splitlines() if line.strip()]
    if not lines:
        return f"ffmpeg exited with code {returncode}"
    return lines[-1].rsplit(": ", 1)[-1]


def transcribe(audio_path: Path, model: str = "large-v3", call_track: bool = False,
               language: str | None = None) -> list:
    """Transcribe with MLX Whisper. Returns [{"start", "end", "text"}, ...].

    call_track=True is for one side of a recorded call, which is mostly
    silence while the other person talks. Whisper tends to invent text in long
    silences, so this skips silent stretches (hallucination_silence_threshold)
    and stops each segment from being primed by the previous one.

    language defaults to config.LANGUAGE; "auto" (or empty) lets Whisper guess.

    Args:
        audio_path: Prepared audio path.
        model: Name of the configured MLX Whisper model.
        call_track: Whether to use silence handling for one side of a call.
        language: Optional language code, or "auto" to let Whisper guess.

    Returns:
        Nonempty segments with start and end times in seconds and cleaned text.

    Raises:
        ImportError: MLX Whisper is unavailable.
        KeyError: The model name is unknown.
    """
    import mlx_whisper

    options = {}
    language = (language or config.LANGUAGE or "auto").lower()
    if language != "auto":
        options["language"] = language
    if call_track:
        options |= {"word_timestamps": True, "hallucination_silence_threshold": 2.0,
                    "condition_on_previous_text": False}
    result = mlx_whisper.transcribe(str(audio_path), path_or_hf_repo=MODEL_REPOS[model],
                                    **options)
    return [
        {"start": seg["start"], "end": seg["end"], "text": seg["text"].strip()}
        for seg in result["segments"]
        if seg["text"].strip()
    ]


def load_waveform(wav_path: Path) -> dict:
    """Read a 16-bit PCM WAV into the in-memory form pyannote accepts.

    Passing pyannote a path makes it decode with torchcodec, whose macOS wheels
    often can't find Homebrew's FFmpeg libraries. A preloaded waveform skips it.

    Args:
        wav_path: WAV file containing 16-bit PCM samples.

    Returns:
        A tensor in channel-by-frame order and its sample rate.

    Raises:
        OSError: The input WAV could not be opened or read.
        wave.Error: The file is not a readable PCM WAV.
    """
    import wave

    import numpy as np
    import torch

    with wave.open(str(wav_path), "rb") as w:
        channels = w.getnchannels()
        sample_rate = w.getframerate()
        pcm = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
    # Separate interleaved channels and scale signed 16-bit samples for pyannote.
    samples = pcm.reshape(-1, channels).T.astype(np.float32) / 32768.0
    return {"waveform": torch.from_numpy(samples), "sample_rate": sample_rate}


def require_hf_token() -> str:
    """Read the Hugging Face token before running local speaker identification.

    Returns:
        The configured token.

    Raises:
        PipelineError: No token is set.
    """
    token = os.environ.get("HF_TOKEN")
    if not token:
        raise PipelineError("Identifying speakers needs HF_TOKEN set in .env or your "
                            "shell (see README).")
    return token


def diarize(audio_path: Path, num_speakers=None) -> list:
    """Load pyannote and run local speaker identification on the prepared WAV. The
    pretrained model may be downloaded on first use.

    Args:
        audio_path: Prepared WAV to analyze.
        num_speakers: Optional expected number of speakers.

    Returns:
        Timestamped turns with raw speaker IDs.

    Raises:
        PipelineError: No Hugging Face token is set.
        ImportError: The model runtime is unavailable.
        OSError: The model or input audio could not be loaded.
    """
    import torch
    from pyannote.audio import Pipeline

    pipeline = Pipeline.from_pretrained("pyannote/speaker-diarization-3.1",
                                        token=require_hf_token())
    device = torch.device("mps" if torch.backends.mps.is_available() else "cpu")
    pipeline.to(device)

    kwargs = {"num_speakers": num_speakers} if num_speakers else {}
    result = pipeline(load_waveform(audio_path), **kwargs)
    # pyannote.audio 4.x wraps the result; older versions return the Annotation.
    annotation = getattr(result, "speaker_diarization", result)
    return [
        {"start": turn.start, "end": turn.end, "speaker": speaker}
        for turn, _, speaker in annotation.itertracks(yield_label=True)
    ]


def assign_speakers(segments: list, turns: list) -> list:
    """Give each segment the speaker whose turn overlaps it most.

    Args:
        segments: Timestamped transcript segments.
        turns: Timestamped speaker turns from diarization.

    Returns:
        Copies of the segments labeled by their best overlap, or UNKNOWN where no turn
            overlaps.
    """
    merged = []
    for seg in segments:
        best_speaker, best_overlap = "UNKNOWN", 0.0
        for turn in turns:
            # A negative overlap means the turn and segment are separated in time.
            overlap = min(seg["end"], turn["end"]) - max(seg["start"], turn["start"])
            if overlap > best_overlap:
                best_overlap, best_speaker = overlap, turn["speaker"]
        merged.append({**seg, "speaker": best_speaker})
    return merged


def friendly_speaker_names(merged: list, prefix: str = "Speaker") -> list:
    """Replace pyannote's SPEAKER_00 labels with Speaker 1, Speaker 2, ... in
    order of who talks first.

    Args:
        merged: Segments with raw speaker IDs.
        prefix: Display prefix for numbered speakers.

    Returns:
        Copies with friendly names for diarized speakers and other labels preserved.
    """
    names = {}
    for seg in merged:
        label = seg["speaker"]
        if label not in names and label.startswith("SPEAKER_"):
            names[label] = f"{prefix} {len(names) + 1}"
    return [{**seg, "speaker": names.get(seg["speaker"], seg["speaker"])} for seg in merged]


def format_timestamp(seconds: float) -> str:
    """Drop fractional seconds from a timestamp for display.

    Args:
        seconds: Elapsed seconds on the audio timeline.

    Returns:
        An HH:MM:SS timestamp.
    """
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def format_transcript(merged: list) -> str:
    """One timestamped header per speaker turn, with that speaker's
    consecutive segments flowing together underneath it. Segments marked
    {"marker": text} render as a standalone note (e.g. a pause).

    Args:
        merged: Chronological segments with speaker labels and optional pause markers.

    Returns:
        Plain-text transcript with timestamped speaker turns.
    """
    out, current = [], None
    for seg in merged:
        if seg.get("marker"):
            out.append(f"\n\n[{format_timestamp(seg['start'])}] ({seg['marker']})")
            current = None
            continue
        if seg["speaker"] != current:
            out.append(f"\n\n[{format_timestamp(seg['start'])}] {seg['speaker']}:\n")
            current = seg["speaker"]
        out.append(f"{seg['text']} ")
    lines = "".join(out).strip().split("\n")
    return "\n".join(line.rstrip() for line in lines) + "\n"


def format_markdown(merged: list, title: str) -> str:
    """Same layout as format_transcript, as Markdown. Every heading, turn and
    marker is its own paragraph, so each speaker renders separately.

    Args:
        merged: Chronological segments with speaker labels and optional pause markers.
        title: Display title for the heading.

    Returns:
        Markdown transcript.
    """
    blocks, current = [f"# {title}"], None
    for seg in merged:
        if seg.get("marker"):
            blocks.append(f"*[{format_timestamp(seg['start'])}] {seg['marker']}*")
            current = None
            continue
        if seg["speaker"] != current:
            blocks.append(f"**{seg['speaker']}** `{format_timestamp(seg['start'])}`")
            blocks.append(seg["text"])
            current = seg["speaker"]
        else:
            # The last block holds the current speaker's dialogue paragraph.
            blocks[-1] += f" {seg['text']}"
    return "\n\n".join(block.strip() for block in blocks) + "\n"


def format_plain_transcript(segments: list) -> str:
    """No speaker labels: one timestamped line per segment.

    Args:
        segments: Chronological segments with text and timestamps.

    Returns:
        A line of timestamped text per segment.
    """
    return "".join(f"[{format_timestamp(seg['start'])}] {seg['text']}\n" for seg in segments)


def unique_path(folder: Path, name: str, suffix: str) -> Path:
    """Choose an unused output path, creating the destination directory if necessary.

    Args:
        folder: Directory to hold the output.
        name: Proposed filename stem.
        suffix: Extension or other suffix to append.

    Returns:
        A free path, with a numbered suffix if needed.

    Raises:
        OSError: The output directory could not be created or checked.
    """
    name = name.strip().replace("/", "-").replace("\\", "-") or "transcript"
    folder.mkdir(parents=True, exist_ok=True)
    path, n = folder / f"{name}{suffix}", 2
    while path.exists():
        path, n = folder / f"{name} ({n}){suffix}", n + 1
    return path


ENGINES = ("local", "groq", "gemini", "elevenlabs", "deepgram")
CLOUD_ENGINES = ENGINES[1:]
ALWAYS_PYANNOTE = ("local", "groq")  # speakers need HF_TOKEN whatever the audio's length


def unpack(result, model: str) -> tuple[list, str | None]:
    """Normalize the local and cloud runner results.

    Args:
        result: Segment list from a local runner, or a Result from a cloud runner.
        model: Requested Whisper model to use for a local result.

    Returns:
        Transcript segments and the answering model, if known.
    """
    if isinstance(result, Result):
        return result.segments, result.model
    return result, model


def check_engine(engine: str) -> None:
    """Validate a transcription engine ID.

    Args:
        engine: Requested engine ID.

    Raises:
        PipelineError: The engine ID is unsupported.
    """
    if engine not in ENGINES:
        raise PipelineError(f"Unknown engine '{engine}'. Choose one of: {', '.join(ENGINES)}.")


GEMINI_NEEDS_TOKEN = ("Gemini labels speakers only on audio up to 15 minutes. Longer audio is "
                      "labeled on this Mac, which needs HF_TOKEN in .env (see README). Add it, "
                      "or use ElevenLabs or Deepgram.")


def require_token_for(engine: str) -> None:
    """Check HF_TOKEN before an upload whose speakers pyannote will label on this Mac.

    Args:
        engine: Cloud engine ID.

    Raises:
        PipelineError: The token is missing. For Gemini the message explains why this
            audio needs one when shorter audio doesn't.
    """
    if engine == "gemini" and not os.environ.get("HF_TOKEN"):
        raise PipelineError(GEMINI_NEEDS_TOKEN)
    require_hf_token()


def transcribe_source(source: str, *, model: str = "large-v3", identify_speakers: bool = True,
                      num_speakers: int | None = None, progress=None,
                      engine: str = "local", client=None) -> "list | Result":
    """Transcribe a file or download and transcribe a URL. Local runs models on this Mac
    using a temporary WAV. Cloud engines upload through HailIQ. A successful job
    removes any cached download.

    Args:
        source: Local path or remote audio URL.
        model: Whisper model to use for Local.
        identify_speakers: Whether to label speakers.
        num_speakers: Optional expected number of speakers.
        progress: Optional callback receiving completion fraction and status text.
        engine: Transcription engine ID.
        client: Optional HailIQ client override.

    Returns:
        Segments for Local, or a Result with the provider model for cloud transcription.

    Raises:
        PipelineError: Input, setup, conversion, or cloud transcription failed.
        OSError: An audio or temporary file could not be accessed.
    """
    import gc

    progress = progress or (lambda fraction, desc: None)
    check_engine(engine)
    if engine in CLOUD_ENGINES:
        return transcribe_in_cloud(source, engine, identify_speakers=identify_speakers,
                                   num_speakers=num_speakers, progress=progress, client=client)
    if identify_speakers:
        require_hf_token()  # fail before the slow part, not after
    progress(0.05, "Preparing audio...")
    wav = prepare_audio(source)
    try:
        progress(0.15, f"Transcribing with {model}...")
        segments = transcribe(wav, model)
        gc.collect()
        if identify_speakers:
            progress(0.70, "Identifying speakers...")
            turns = diarize(wav, num_speakers or None)
            segments = friendly_speaker_names(assign_speakers(segments, turns))
    finally:
        wav.unlink(missing_ok=True)
    clear_cached_audio(source)
    return segments


def transcribe_in_cloud(source: str, engine: str, *, identify_speakers: bool = True,
                        num_speakers: int | None = None, progress=None, client=None) -> Result:
    """Upload an audio source through HailIQ. The provider labels the speakers when it can
    (see hailiq.labels_speakers), otherwise pyannote does on this Mac. A successful job
    removes any cached download.

    Args:
        source: Local path or remote audio URL.
        engine: Cloud engine ID.
        identify_speakers: Whether to label speakers.
        num_speakers: Optional expected number of speakers.
        progress: Optional callback receiving completion fraction and status text.
        client: Optional HailIQ client override.

    Returns:
        The transcript segments and provider model.

    Raises:
        PipelineError: Input, setup, conversion, or cloud transcription failed.
        OSError: An audio or temporary file could not be accessed.
    """
    from . import hailiq

    progress = progress or (lambda fraction, desc: None)
    client = client or hailiq.default_client()
    if client is None:
        raise PipelineError(hailiq.NOT_SET_UP)
    if identify_speakers and engine in ALWAYS_PYANNOTE:
        require_hf_token()  # fail before a download, not after
    progress(0.05, "Preparing audio...")
    raw = fetch_url(source) if is_url(source) else Path(source).expanduser()
    if not raw.exists():
        raise PipelineError(f"File not found: {raw}")
    local_speakers = identify_speakers and not hailiq.labels_speakers(engine, raw)
    if local_speakers:
        require_token_for(engine)  # Gemini: only now is the length known
    reply = hailiq.transcribe_audio(client, raw, engine,
                                    diarize=identify_speakers and not local_speakers,
                                    num_speakers=num_speakers, progress=progress,
                                    step=(0.15, 0.65 if local_speakers else 0.95))
    segments = reply.segments
    if local_speakers and segments:
        progress(0.70, "Identifying speakers...")
        wav = prepare_audio(str(raw))
        try:
            segments = assign_speakers(segments, diarize(wav, num_speakers or None))
        finally:
            wav.unlink(missing_ok=True)
    if identify_speakers:
        segments = friendly_speaker_names(segments)
    clear_cached_audio(source)
    return Result(segments, reply.model)
