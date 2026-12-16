"""Cloud transcription through HailIQ, my self-hosted AI gateway.

Two cloud engines, each a HailIQ transcription alias, so the user's pick decides exactly
where the audio goes:

- "groq": Groq's hosted Whisper (alias `whisper`), free tier. Speakers come from pyannote
  on this Mac, as with Local.
- "elevenlabs": ElevenLabs Scribe (alias `scribe`). ElevenLabs labels the speakers, and
  HailIQ checks the month's ElevenLabs credits before every upload.

ScribeIQ holds only HAILIQ_URL and HAILIQ_KEY (see .env.example); provider keys live on
HailIQ. Audio is compressed to mono 16 kHz Opus first. HailIQ takes 25 MB per upload, about
2 h 15 min at 24 kbps: a longer Groq file is split into parts and the timestamps stitched
back together; ElevenLabs is never split, because its speaker numbers restart in every part.

For a call track sent to Groq, long silences are cut out first and the timestamps mapped
back, since Whisper invents text in silence and Groq can't be told to skip it.
"""

import math
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

import requests

from . import config
from .pipeline import PipelineError, audio_duration, ffmpeg_reason

ALIASES = {"groq": "whisper", "elevenlabs": "scribe"}  # engine -> HailIQ transcription alias
NAMES = {"groq": "Groq", "elevenlabs": "ElevenLabs"}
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
        super().__init__(message)
        self.status = status
        self.offer_local = offer_local


@dataclass
class Reply:
    segments: list  # [{"start", "end", "text"[, "speaker"]}], speaker as SPEAKER_00 ...
    model: str | None  # the HailIQ model entry that answered, e.g. groq/whisper-large-v3-turbo


# ---------------------------------------------------------------------------
# The HTTP client
# ---------------------------------------------------------------------------

class Client:
    def __init__(self, url: str, key: str, *, language: str | None = None, http=requests):
        self.url = url.rstrip("/")
        self.key = key
        self.language = language
        self.http = http

    def transcribe(self, audio: Path, engine: str, *, diarize: bool = False,
                   num_speakers: int | None = None) -> dict:
        """Upload one compressed file. Returns HailIQ's verbose_json reply."""
        data = {"model": ALIASES[engine], "response_format": "verbose_json",
                "timestamp_granularities[]": ["segment"]}
        language = (self.language or config.LANGUAGE or "auto").lower()
        if language != "auto":
            data["language"] = language
        if engine == "elevenlabs" and diarize:
            data["diarize"] = "true"
            if num_speakers:
                data["num_speakers"] = str(max(1, min(32, int(num_speakers))))
        name = NAMES[engine]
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
    """A plain sentence for a failed HailIQ request (its errors are OpenAI-shaped)."""
    message = ""
    try:
        error = resp.json().get("error")
        if isinstance(error, dict):
            message = str(error.get("message") or "")
    except (ValueError, AttributeError):
        pass
    code = resp.status_code
    said = f" HailIQ said: {message}" if message else ""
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
    """A client from config, or None when HAILIQ_KEY isn't set."""
    if not config.HAILIQ_KEY:
        return None
    return Client(config.HAILIQ_URL, config.HAILIQ_KEY)


# ---------------------------------------------------------------------------
# Audio: compress, cut silence, split
# ---------------------------------------------------------------------------

def _ffmpeg(args: list, source: Path) -> None:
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
    """Mono 16 kHz Opus. start/length cut out one part; keep (a list of (start, end) in
    seconds) keeps only those stretches, joined end to end."""
    args = []
    if start is not None:
        args += ["-ss", f"{start:.3f}"]
    if length is not None:
        args += ["-t", f"{length:.3f}"]
    args += ["-i", str(source)]
    if keep:
        parts = "+".join(f"between(t,{a:.3f},{b:.3f})" for a, b in keep)
        args += ["-af", f"aselect='{parts}',asetpts=N/SR/TB"]
    args += ["-ac", "1", "-ar", "16000", "-c:a", "libopus", "-b:a", OPUS_BITRATE, str(dest)]
    _ffmpeg(args, source)
    return dest


_SILENCE = re.compile(r"silence_(start|end): (-?[\d.]+)")


def parse_silences(ffmpeg_output: str, duration: float) -> list:
    """silencedetect's log -> [(start, end)]. A silence still open at the end runs to
    `duration`."""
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
    """The stretches to keep: everything but the silences, each cut shrunk by `pad` on the
    sides that touch speech (not at the very start or end of the track). Empty when the whole
    track is silent."""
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
    return [(a, b) for a, b in regions if b - a > 0.05]


def to_original(t: float, regions: list) -> float:
    """A time in the trimmed audio -> the same moment in the original."""
    trimmed = 0.0
    for start, end in regions:
        length = end - start
        if t <= trimmed + length:
            return start + (t - trimmed)
        trimmed += length
    return regions[-1][1] if regions else t


def speaker_label(speaker) -> str:
    """HailIQ's "speaker_0" -> "SPEAKER_00", pyannote's shape, so naming works the same."""
    number = str(speaker or "").rsplit("_", 1)[-1]
    return f"SPEAKER_{int(number):02d}" if number.isdigit() else "UNKNOWN"


def reply_segments(reply: dict, *, offset: float = 0.0, speakers: bool = False) -> list:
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
    """One audio file through HailIQ, in segments on the original file's timeline.

    diarize asks ElevenLabs for speaker labels (Groq has none). trim_silence cuts long
    silences first (call tracks on Groq). A Groq file too big for one upload goes in parts;
    an ElevenLabs one is refused instead, since its speakers would restart in each part."""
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
        if size <= MAX_UPLOAD:
            parts = [(audio, 0.0)]
        elif engine == "elevenlabs":
            raise HailIQError(
                f"This audio is too long to send to {name} in one piece (over about 2 h 15 "
                "min). Use Local or Groq instead.", status=413, offer_local=True)
        else:
            parts = split(audio, work, size)
        segments, model = [], None
        lo, hi = step
        for i, (part, offset) in enumerate(parts):
            label = f" (part {i + 1} of {len(parts)})" if len(parts) > 1 else ""
            progress(lo + (hi - lo) * i / len(parts),
                     f"Transcribing with {name}{label} (this can take a few minutes)...")
            reply = client.transcribe(part, engine, diarize=diarize, num_speakers=num_speakers)
            model = reply.get("model") or model
            segments += reply_segments(reply, offset=offset,
                                       speakers=engine == "elevenlabs" and diarize)
        if regions:
            segments = [{**s, "start": to_original(s["start"], regions),
                         "end": to_original(s["end"], regions)} for s in segments]
        return Reply(segments, model)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def split(audio: Path, work: Path, size: int) -> list:
    """Cut a compressed file into parts that each fit one upload. Returns [(path, offset)].
    Parts are sized from the file's average bitrate, then each is checked: one still too
    big (the bitrate varies along the file) is cut in half again."""
    duration = audio_duration(audio)
    count = math.ceil(size * 1.1 / MAX_UPLOAD)  # 10% margin: bitrate varies along the file
    length = duration / count
    parts = []
    for i in range(count):
        parts += _fitting_parts(audio, work, i * length, length, f"part{i}")
    return parts


def _fitting_parts(audio: Path, work: Path, start: float, length: float, name: str) -> list:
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
