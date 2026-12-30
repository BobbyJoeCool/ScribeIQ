"""Cloud transcription through HailIQ, my self-hosted AI gateway.

Four cloud engines, each a HailIQ transcription alias, so the user's pick decides exactly
where the audio goes:

- "groq": Groq's hosted Whisper (alias `whisper`), free tier. Speakers come from pyannote
  on this Mac, as with Local.
- "gemini": Gemini Transcribe (alias `gemini-transcribe`), free tier. Gemini labels the
  speakers on audio up to 15 minutes; on anything longer they come from pyannote.
- "elevenlabs": ElevenLabs Scribe (alias `scribe`). ElevenLabs labels the speakers, and
  HailIQ checks the month's ElevenLabs credits before every upload.
- "deepgram": Deepgram Nova (alias `nova`), paid from the Deepgram account's credit.
  Deepgram labels the speakers.

ScribeIQ holds only HAILIQ_URL and HAILIQ_KEY (see .env.example); provider keys live on
HailIQ. Audio is compressed to mono 16 kHz Opus first. HailIQ takes 25 MB per upload, about
2 h 15 min at 24 kbps, and Gemini gets at most 30 minutes at a time: a longer Groq or Gemini
file is split into parts and the timestamps stitched back together. ElevenLabs and Deepgram
are never split, because their speaker numbers restart in every part.

For a call track sent to Groq or Gemini, long silences are cut out first and the timestamps
mapped back, since those models can invent text in silence and can't be told to skip it.
"""

import math
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

import requests

from . import config
from .pipeline import PipelineError, audio_duration, ffmpeg_reason

# engine -> HailIQ transcription alias
ALIASES = {"groq": "whisper", "gemini": "gemini-transcribe", "elevenlabs": "scribe",
           "deepgram": "nova"}
NAMES = {"groq": "Groq", "gemini": "Gemini", "elevenlabs": "ElevenLabs", "deepgram": "Deepgram"}
MODES = {"gemini": "free", "deepgram": "paid"}  # the others use the key's default mode
ONE_PIECE = ("elevenlabs", "deepgram")  # never split: speaker numbers restart in every part
TRIMMED = ("groq", "gemini")  # call tracks lose their long silences before upload
# Gemini's limits, each a little under the real one (15 min with speakers, 60 min without,
# about 66 min of audio a minute on the free tier) because compressing adds a few milliseconds.
GEMINI_SPEAKER_SECONDS = 15 * 60 - 1
GEMINI_PART_SECONDS = 30 * 60  # not the full hour: Gemini can end a long transcript early
GEMINI_SECONDS_PER_MINUTE = 62 * 60  # room for two full parts, which run slightly over
MAX_UPLOAD = 24_000_000  # HailIQ takes 25 MB; leave room for the form around the file
OPUS_BITRATE = "24k"
UPLOAD_TIMEOUT = (15, 1900)  # (connect, read): HailIQ gives one transcription 30 minutes
SILENCE_DB = -35  # quieter than this counts as silence on a call track
SILENCE_MIN = 2.0  # seconds of silence before it is cut
SILENCE_PAD = 0.25  # seconds kept on each side of a cut, so words aren't clipped

NOT_SET_UP = ("The cloud engines need HailIQ. Add HAILIQ_KEY (and HAILIQ_URL if HailIQ isn't "
              "at http://voyager:8080/v1) to .env, then restart ScribeIQ.")
LEGACY_KEY = ("ELEVENLABS_API_KEY in .env is no longer used: ElevenLabs now goes through "
              "HailIQ, which holds the key. You can delete it from .env.")


class HailIQError(PipelineError):
    """A cloud transcription that didn't happen. offer_local means the same job could run on
    this Mac instead (HailIQ down, out of credits...); the app asks before doing that."""

    def __init__(self, message: str, *, status: int | None = None, offer_local: bool = False):
        """Store a cloud failure with the details needed to present it or offer Local.

        Args:
            message: User-facing failure message.
            status: HTTP status when available.
            offer_local: Whether Local can be offered for the same input.
        """
        super().__init__(message)
        self.status = status
        self.offer_local = offer_local


def labels_speakers(engine: str, audio: Path) -> bool:
    """Say whether an engine labels the speakers itself, or leaves that to pyannote here.

    Args:
        engine: Cloud engine ID.
        audio: Audio to transcribe. Its length is read only for Gemini, whose limit
            depends on it.

    Returns:
        True when the provider can label the speakers in this audio.

    Raises:
        PipelineError: The audio's length was needed and could not be read.
    """
    if engine == "gemini":
        return audio_duration(audio) <= GEMINI_SPEAKER_SECONDS
    return engine in ONE_PIECE


@dataclass
class Reply:
    """Hold normalized transcript segments and the provider model that answered."""
    segments: list  # [{"start", "end", "text"[, "speaker"]}], speaker as SPEAKER_00 ...
    model: str | None  # the HailIQ model entry that answered, e.g. groq/whisper-large-v3-turbo


# ---------------------------------------------------------------------------
# The HTTP client
# ---------------------------------------------------------------------------

class Client:
    """Send compressed audio to HailIQ and validate its transcription responses."""
    def __init__(self, url: str, key: str, *, language: str | None = None, http=requests,
                 clock=time.monotonic, sleep=time.sleep):
        """Configure the gateway client and its optional language, HTTP and time overrides.

        Args:
            url: Base URL that serves the transcription endpoint.
            key: HailIQ API key.
            language: Optional language code, with "auto" for model detection.
            http: HTTP client exposing post, or the requests module by default.
            clock: Function returning the current time in seconds, for spacing uploads.
            sleep: Function that waits a number of seconds.
        """
        self.url = url.rstrip("/")
        self.key = key
        self.language = language
        self.http = http
        self.clock = clock
        self.sleep = sleep
        self._gemini_sent = []  # (time finished, seconds of audio) of recent Gemini uploads

    def _wait_for_gemini(self, seconds: float) -> None:
        """Wait until the free tier's per-minute allowance has room for another upload.
        Without this, two long parts in a row would get a rate-limit error.

        Args:
            seconds: Length of the audio about to be sent.
        """
        while True:
            now = self.clock()
            self._gemini_sent = [(t, s) for t, s in self._gemini_sent if now - t < 60]
            used = sum(s for _, s in self._gemini_sent)
            if not self._gemini_sent or used + seconds <= GEMINI_SECONDS_PER_MINUTE:
                return
            # The oldest upload stops counting a minute after it finished.
            self.sleep(max(0.1, self._gemini_sent[0][0] + 60 - now))

    def transcribe(self, audio: Path, engine: str, *, diarize: bool = False,
                   num_speakers: int | None = None) -> dict:
        """Upload compressed audio through HailIQ and read its verbose JSON reply.

        Args:
            audio: Path to the compressed Opus file.
            engine: Cloud engine ID.
            diarize: Whether to request speaker labels. Ignored for Groq, which has none.
            num_speakers: Optional expected speaker count for ElevenLabs.

        Returns:
            Provider JSON containing a segment list.

        Raises:
            HailIQError: The gateway is unreachable, refused the job, or returned an
                unusable reply.
            PipelineError: The length of an upload for Gemini could not be read.
            OSError: The compressed audio could not be opened.
            KeyError: The cloud engine ID is unknown.
        """
        data = {"model": ALIASES[engine], "response_format": "verbose_json",
                "timestamp_granularities[]": ["segment"]}
        language = (self.language or config.LANGUAGE or "auto").lower()
        if language != "auto":
            data["language"] = language
        # HailIQ counts Deepgram as paid, whatever the key's default mode. Gemini is offered
        # as free, so never let a key that defaults to paid models charge for it.
        if engine in MODES:
            data["mode"] = MODES[engine]
        if diarize and engine != "groq":
            data["diarize"] = "true"
            if num_speakers and engine == "elevenlabs":  # the others refuse a speaker count
                data["num_speakers"] = str(max(1, min(32, int(num_speakers))))
        name = NAMES[engine]
        seconds = audio_duration(audio) if engine == "gemini" else 0.0
        if engine == "gemini":
            self._wait_for_gemini(seconds)
        try:
            with Path(audio).open("rb") as f:
                resp = self.http.post(
                    f"{self.url}/audio/transcriptions", data=data,
                    files={"file": (Path(audio).name, f, "audio/ogg")},
                    headers={"Authorization": f"Bearer {self.key}"}, timeout=UPLOAD_TIMEOUT)
        except (requests.ConnectionError, requests.Timeout) as e:
            raise HailIQError(f"Couldn't reach HailIQ at {self.url} ({type(e).__name__}). "
                              f"Is it running, and is this Mac on Tailscale?",
                              offer_local=True) from None
        if engine == "gemini":
            self._gemini_sent.append((self.clock(), seconds))
        if resp.status_code >= 400:
            raise http_error(resp, name)
        try:
            reply = resp.json()
        except ValueError:
            reply = None
        if not isinstance(reply, dict) or not isinstance(reply.get("segments"), list):
            raise HailIQError(f"HailIQ sent back a {name} transcript ScribeIQ couldn't read.")
        return reply


def http_error(resp, name: str) -> HailIQError:
    """Translate a failed HTTP response into a user-facing cloud error.

    Args:
        resp: Gateway response with an HTTP status and optional JSON details.
        name: Display name of the requested provider.

    Returns:
        An error with the HTTP status and any eligibility for a Local retry.
    """
    message = reason = ""
    try:
        error = resp.json().get("error")
        if isinstance(error, dict):
            message = str(error.get("message") or "")
            reason = error.get("code")
    except (ValueError, AttributeError):
        pass
    code = resp.status_code
    said = f" HailIQ said: {message}" if message else ""
    if reason == "model_not_found" and code == 400:  # the alias isn't in HailIQ's models.yaml
        return HailIQError(f"HailIQ isn't set up for {name} yet.{said}", status=code,
                           offer_local=True)
    if code == 401:
        return HailIQError("HailIQ refused ScribeIQ's key. Check HAILIQ_KEY in .env.",
                           status=code, offer_local=True)
    if code == 402:  # ElevenLabs credits short, or the paid cap: HailIQ's message says which
        return HailIQError(message or f"{name} has no credits left for this file.",
                           status=code, offer_local=True)
    if code == 403:
        return HailIQError(f"HailIQ won't let ScribeIQ use {name}.{said}", status=code,
                           offer_local=True)
    if code == 413:
        return HailIQError(f"The audio is too large for HailIQ.{said}", status=code,
                           offer_local=True)
    if code in (429, 503, 504) or code >= 500:
        return HailIQError(f"{name} isn't available through HailIQ right now (HTTP {code})."
                           f"{said}", status=code, offer_local=True)
    return HailIQError(f"HailIQ couldn't transcribe this with {name} (HTTP {code}).{said}",
                       status=code)


def default_client() -> Client | None:
    """Build a gateway client from the app's environment configuration.

    Returns:
        A configured client, or None when there is no HailIQ key.
    """
    if not config.HAILIQ_KEY:
        return None
    return Client(config.HAILIQ_URL, config.HAILIQ_KEY)


# ---------------------------------------------------------------------------
# Audio: compress, cut silence, split
# ---------------------------------------------------------------------------

def _ffmpeg(args: list, source: Path) -> None:
    """Run ffmpeg with overwrite enabled and turn failures into a readable audio error.

    Args:
        args: ffmpeg arguments specifying inputs, processing, and output.
        source: Source path shown in any error message.

    Raises:
        PipelineError: ffmpeg is unavailable or the process fails.
    """
    if not shutil.which("ffmpeg"):
        raise PipelineError("ffmpeg not found. Install it with: brew install ffmpeg")
    try:
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    except subprocess.CalledProcessError as e:
        raise PipelineError(f"Couldn't read {Path(source).name} as audio "
                            f"({ffmpeg_reason(e.stderr, e.returncode)}).") from None


def encode(source: Path, dest: Path, *, start: float | None = None,
           length: float | None = None, keep: list | None = None) -> Path:
    """Write a mono 16 kHz Opus copy, optionally clipping it or joining selected regions.

    Args:
        source: Original audio path.
        dest: Destination path, overwritten if present.
        start: Optional starting position in seconds.
        length: Optional maximum clip length in seconds.
        keep: Optional list of (start, end) ranges to join, in seconds.

    Returns:
        Path to the encoded file.

    Raises:
        PipelineError: ffmpeg is unavailable or encoding failed.
    """
    args = []
    if start is not None:
        args += ["-ss", f"{start:.3f}"]
    if length is not None:
        args += ["-t", f"{length:.3f}"]
    args += ["-i", str(source)]
    if keep:
        # Select the ranges with speech, then rebuild timestamps to remove gaps between them.
        parts = "+".join(f"between(t,{a:.3f},{b:.3f})" for a, b in keep)
        args += ["-af", f"aselect='{parts}',asetpts=N/SR/TB"]
    args += ["-ac", "1", "-ar", "16000", "-c:a", "libopus", "-b:a", OPUS_BITRATE, str(dest)]
    _ffmpeg(args, source)
    return dest


# Match ffmpeg's silence start and end entries, including a negative start at the edge.
_SILENCE = re.compile(r"silence_(start|end): (-?[\d.]+)")


def parse_silences(ffmpeg_output: str, duration: float) -> list:
    """Extract silence intervals from ffmpeg's detector log.

    Args:
        ffmpeg_output: Text emitted by ffmpeg's silencedetect filter.
        duration: Track duration used to close a silence that extends to the end.

    Returns:
        List of (start, end) silence ranges in seconds.

    Raises:
        ValueError: A matched timestamp is not a valid number.
    """
    silences, start = [], None
    for kind, value in _SILENCE.findall(ffmpeg_output):
        t = max(0.0, float(value))
        if kind == "start":
            start = t
        elif start is not None:
            silences.append((start, t))
            start = None
    if start is not None:
        silences.append((start, duration))
    return silences


def detect_silences(source: Path, duration: float) -> list:
    """Run ffmpeg's silence detector and read its log without writing audio.

    Args:
        source: Audio path to analyze.
        duration: Duration in seconds, used for a silence that extends to the end.

    Returns:
        List of (start, end) silence ranges in seconds.

    Raises:
        PipelineError: ffmpeg is unavailable or could not analyze the input.
    """
    if not shutil.which("ffmpeg"):
        raise PipelineError("ffmpeg not found. Install it with: brew install ffmpeg")
    result = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostats", "-i", str(source), "-af",
         f"silencedetect=noise={SILENCE_DB}dB:d={SILENCE_MIN}", "-f", "null", "-"],
        capture_output=True, text=True)
    if result.returncode != 0:
        raise PipelineError(f"Couldn't read {Path(source).name} as audio "
                            f"({ffmpeg_reason(result.stderr, result.returncode)}).")
    return parse_silences(result.stderr, duration)


def keep_regions(duration: float, silences: list, pad: float = SILENCE_PAD) -> list:
    """Compute the audio ranges that remain after cutting silence. Keep padding at cuts
    next to speech to avoid clipping words.

    Args:
        duration: Full audio duration in seconds.
        silences: Detected (start, end) silence ranges in seconds.
        pad: Seconds of silence to retain beside speech.

    Returns:
        (Start, end) ranges to keep, empty for an entirely silent track.
    """
    # The cursor is the end of the last silent range removed. Keep the gaps between cuts.
    regions, cursor = [], 0.0
    for start, end in sorted(silences):
        cut_start = 0.0 if start <= 0 else start + pad
        cut_end = duration if end >= duration else end - pad
        if cut_end <= cut_start:
            continue  # too short once padded: keep it
        if cut_start > cursor:
            regions.append((cursor, cut_start))
        cursor = max(cursor, cut_end)
    if cursor < duration:
        regions.append((cursor, duration))
    # Ignore fragments of 50 ms or less when assembling the file to upload.
    return [(a, b) for a, b in regions if b - a > 0.05]


def to_original(t: float, regions: list) -> float:
    """Map the position in the trimmed track back to its original timeline.

    Args:
        t: Time in the trimmed audio in seconds.
        regions: Original (start, end) ranges that were joined.

    Returns:
        Original time in seconds, clamped at the last kept region's end if needed.
    """
    # Walk the joined ranges using their new cumulative positions in the shortened file.
    trimmed = 0.0
    for start, end in regions:
        length = end - start
        if t <= trimmed + length:
            return start + (t - trimmed)
        trimmed += length
    return regions[-1][1] if regions else t


def speaker_label(speaker) -> str:
    """Normalize a gateway speaker label into the form used by pyannote.

    Args:
        speaker: Provider label such as "speaker_0".

    Returns:
        A label such as "SPEAKER_00", or "UNKNOWN" when no numeric suffix is recognized.
    """
    number = str(speaker or "").rsplit("_", 1)[-1]
    return f"SPEAKER_{int(number):02d}" if number.isdigit() else "UNKNOWN"


def reply_segments(reply: dict, *, offset: float = 0.0, speakers: bool = False) -> list:
    """Normalize response segments and skip incomplete or empty entries.

    Args:
        reply: Gateway response with a segment list.
        offset: Starting time of this upload part in seconds.
        speakers: Whether to include a normalized speaker label.

    Returns:
        Segments with normalized text and timestamps shifted by the part offset.
    """
    out = []
    for seg in reply.get("segments") or []:
        try:
            start, end = float(seg["start"]) + offset, float(seg["end"]) + offset
        except (KeyError, TypeError, ValueError):
            continue
        text = str(seg.get("text") or "").strip()
        if not text:
            continue
        item = {"start": start, "end": end, "text": text}
        if speakers:
            item["speaker"] = speaker_label(seg.get("speaker"))
        out.append(item)
    return out


def transcribe_audio(client: Client, source: Path, engine: str, *, diarize: bool = False,
                     num_speakers: int | None = None, trim_silence: bool = False,
                     progress=None, step: tuple = (0.2, 0.9)) -> Reply:
    """Compress audio, optionally trim silence, and upload it through HailIQ. Groq or
    Gemini audio too long for one upload is sent in parts. ElevenLabs and Deepgram audio must
    fit one upload to keep speaker labels consistent. Temporary files are removed on exit.

    Args:
        client: Configured gateway client.
        source: Audio file to process.
        engine: Cloud engine ID.
        diarize: Whether to request the provider's speaker labels (see labels_speakers).
        num_speakers: Optional speaker count for ElevenLabs.
        trim_silence: Whether to cut long silences before upload.
        progress: Optional callback receiving completion fraction and status text.
        step: Progress range to use while sending the uploads.

    Returns:
        Segments mapped to the original timeline and the model that answered.

    Raises:
        PipelineError: Audio preparation or engine validation failed.
        HailIQError: The upload was too large or cloud transcription failed.
        OSError: The input or temporary files could not be accessed.
    """
    if engine not in ALIASES:
        raise PipelineError(f"Unknown cloud engine '{engine}'.")
    progress = progress or (lambda fraction, desc: None)
    name = NAMES[engine]
    source = Path(source)
    duration = audio_duration(source)
    work = Path(tempfile.mkdtemp(prefix="scribeiq_hailiq_"))
    try:
        regions = None
        if trim_silence:
            regions = keep_regions(duration, detect_silences(source, duration))
            if not regions:
                return Reply([], None)  # nothing but silence: nothing to send
        audio = encode(source, work / "audio.ogg", keep=regions)
        size = audio.stat().st_size
        longest = GEMINI_PART_SECONDS if engine == "gemini" else None
        if size <= MAX_UPLOAD and (longest is None or audio_duration(audio) <= longest):
            parts = [(audio, 0.0)]
        elif engine in ONE_PIECE:
            raise too_long(name)
        else:
            parts = split(audio, work, size, longest)
        segments, model = [], None
        lo, hi = step
        for i, (part, offset) in enumerate(parts):
            label = f" (part {i + 1} of {len(parts)})" if len(parts) > 1 else ""
            progress(lo + (hi - lo) * i / len(parts),
                     f"Transcribing with {name}{label} (this can take a few minutes)...")
            reply = client.transcribe(part, engine, diarize=diarize, num_speakers=num_speakers)
            model = reply.get("model") or model
            segments += reply_segments(reply, offset=offset,
                                       speakers=diarize and engine != "groq")
        if regions:
            # Part offsets already refer to the trimmed file. Restore original time last.
            segments = [{**s, "start": to_original(s["start"], regions),
                         "end": to_original(s["end"], regions)} for s in segments]
        return Reply(segments, model)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def too_long(name: str) -> HailIQError:
    """Build the error for audio that a provider would need in more than one upload.

    Args:
        name: Display name of the provider.

    Returns:
        The error, which offers Local.
    """
    return HailIQError(
        f"This audio is too long to send to {name} in one piece (over about 2 h 15 "
        "min). Use Local, Groq or Gemini instead.", status=413, offer_local=True)


def require_one_piece(source: Path, engine: str) -> None:
    """Check that audio fits one upload, without sending it. A call uses this on its second
    track, so a refusal comes before the first track has used any credit.

    Args:
        source: Audio file to check. It is compressed to a temporary file to learn its size.
        engine: Cloud engine ID.

    Raises:
        PipelineError: The audio could not be compressed.
        HailIQError: The audio is too long for this engine.
    """
    with tempfile.TemporaryDirectory(prefix="scribeiq_hailiq_") as work:
        audio = encode(Path(source), Path(work) / "audio.ogg")
        if audio.stat().st_size > MAX_UPLOAD:
            raise too_long(NAMES[engine])


def split(audio: Path, work: Path, size: int, longest: float | None = None) -> list:
    """Cut a compressed file into parts that each fit one upload. Returns [(path, offset)].
    Parts are sized from the file's average bitrate, then each is checked: one still too
    big (the bitrate varies along the file) is cut in half again.

    Args:
        audio: Compressed source audio to split.
        work: Working directory for the newly encoded parts.
        size: Size of the compressed file in bytes.
        longest: Optional limit on each part's length in seconds.

    Returns:
        A list of (path, offset) pairs ordered by playback time.

    Raises:
        PipelineError: The audio duration could not be read or encoding failed.
        HailIQError: A part could not be made small enough.
        OSError: A part file could not be accessed.
    """
    duration = audio_duration(audio)
    count = math.ceil(size * 1.1 / MAX_UPLOAD)  # 10% margin: bitrate varies along the file
    if longest:
        count = max(count, math.ceil(duration / longest))
    length = duration / count
    parts = []
    for i in range(count):
        parts += _fitting_parts(audio, work, i * length, length, f"part{i}")
    return parts


def _fitting_parts(audio: Path, work: Path, start: float, length: float, name: str) -> list:
    """Encode one upload part. If it still exceeds the size limit, delete it and encode
    its two halves separately.

    Args:
        audio: Compressed source audio.
        work: Directory for part files.
        start: Part start time in seconds.
        length: Part duration in seconds.
        name: Filename stem for the part.

    Returns:
        A list of (path, offset) pairs for parts that fit.

    Raises:
        PipelineError: A part could not be encoded.
        HailIQError: A very short part still exceeds the upload limit.
        OSError: An encoded part could not be read or removed.
    """
    part = encode(audio, work / f"{name}.ogg", start=start, length=length)
    if part.stat().st_size <= MAX_UPLOAD:
        return [(part, start)]
    if length < 2.0:  # can't happen at 24 kbps; stops a runaway split if it somehow does
        raise HailIQError("Couldn't cut this audio into parts small enough for HailIQ.",
                          status=413)
    part.unlink()
    half = length / 2
    return (_fitting_parts(audio, work, start, half, f"{name}a")
            + _fitting_parts(audio, work, start + half, half, f"{name}b"))
