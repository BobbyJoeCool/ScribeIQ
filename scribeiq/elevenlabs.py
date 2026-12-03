"""Optional cloud engine: ElevenLabs' Scribe speech-to-text.

One audio file goes up, a speaker-labeled transcript comes back. It's opt-in per
file; local Whisper stays the default. It needs ELEVENLABS_API_KEY (see
.env.example).

The free plan has a monthly credit allowance and a hard limit, so every upload
is checked first: the file's length times the credits-per-minute rate, against
what's left this month minus a small reserve. A file that won't fit is refused
before anything is sent.

Every ElevenLabs product draws on one monthly credit pool: the subscription's
character_limit (the "Total" on elevenlabs.io). Its character_count only counts
text-to-speech, though, so credits used come from /usage/character-stats: every
product's series (STT for speech-to-text) summed from the start of the billing
month (the reset date one month back) to now. Checked against the site on
2026-12-03: 10,000 total, 5,060 remaining.
"""

import calendar
import math
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

from . import config
from .pipeline import PipelineError, audio_duration

API = "https://api.elevenlabs.io/v1"
PAUSE = 1.0            # seconds of silence between words that start a new segment
MAX_SEGMENT = 30.0     # seconds after which a segment ends at the next sentence end
USAGE_TIMEOUT = 15
UPLOAD_TIMEOUT = (30, 1800)  # (connect, read): a long file takes minutes to process

NOT_SET_UP = ("ElevenLabs isn't set up. Add ELEVENLABS_API_KEY to .env "
              "(see README), then restart ScribeIQ.")


class BudgetExceeded(PipelineError):
    """The file would use more ElevenLabs credits than are left this month."""


class Client:
    def __init__(self, api_key: str, *, model: str = "scribe_v3",
                 credits_per_minute: float = 66.7, reserve_minutes: float = 5,
                 language: str | None = None,
                 http=requests, clock=time.time):
        self.api_key = api_key
        self.model = model
        self.credits_per_minute = credits_per_minute
        self.clock = clock
        self.reserve_minutes = reserve_minutes
        self.language = language
        self.http = http

    # ---- credits ---------------------------------------------------------
    def estimate_credits(self, seconds: float) -> int:
        return math.ceil(seconds / 60 * self.credits_per_minute)

    def usage(self) -> dict:
        """This month's credits, as elevenlabs.io shows them. "available" is
        what ScribeIQ will spend: what's left minus the reserve."""
        subscription = self._request("GET", "/user/subscription", timeout=USAGE_TIMEOUT)
        reset = subscription.get("next_character_count_reset_unix")
        now = self.clock()
        start = month_before(reset) if reset else month_start(now)
        stats = self._request("GET", "/usage/character-stats", timeout=USAGE_TIMEOUT,
                              params={"start_unix": int(start * 1000),
                                      "end_unix": int(now * 1000),
                                      "breakdown_type": "product_type"})
        try:
            limit = int(subscription["character_limit"])
            spent = sum(float(v) for series in stats["usage"].values() for v in series)
            used = max(math.ceil(spent), int(subscription.get("character_count") or 0))
        except (KeyError, TypeError, ValueError, AttributeError):
            raise PipelineError("ElevenLabs sent back usage numbers ScribeIQ couldn't read.") \
                from None
        remaining = max(0, limit - used)
        reserve = math.ceil(self.reserve_minutes * self.credits_per_minute)
        available = max(0, remaining - reserve)
        return {
            "used": used,
            "limit": limit,
            "remaining": remaining,
            "reserve": reserve,
            "available": available,
            "available_minutes": round(available / self.credits_per_minute, 1),
            "resets": datetime.fromtimestamp(reset).date().isoformat() if reset else None,
        }

    def check_budget(self, seconds: float) -> dict:
        """Raise BudgetExceeded if a file this long won't fit. Returns the usage."""
        usage = self.usage()
        need = self.estimate_credits(seconds)
        if need > usage["available"]:
            resets = f" (resets {short_date(usage['resets'])})" if usage["resets"] else ""
            reserve = (f", keeping a {self.reserve_minutes:g}-minute reserve"
                       if self.reserve_minutes else "")
            raise BudgetExceeded(
                f"This file needs about {need:,} ElevenLabs credits, but only "
                f"{usage['available']:,} are left this month{resets}{reserve}. "
                "Use Local instead, or wait for the reset.")
        return usage

    def check_file(self, path: Path) -> float:
        """Check the budget for an audio file. Returns its length in seconds."""
        seconds = audio_duration(path)
        self.check_budget(seconds)
        return seconds

    # ---- transcription ---------------------------------------------------
    def transcribe(self, audio_path: Path, *, diarize: bool = True,
                   num_speakers: int | None = None) -> list:
        """Upload one file. Returns [{"start", "end", "text"[, "speaker"]}, ...]
        with raw labels (SPEAKER_00, SPEAKER_01, ...) when diarize is set."""
        audio_path = Path(audio_path)
        form = {"model_id": self.model, "tag_audio_events": "false",
                "diarize": "true" if diarize else "false"}
        if diarize and num_speakers:
            form["num_speakers"] = str(max(1, min(32, int(num_speakers))))
        language = (self.language or config.LANGUAGE or "auto").lower()
        if language != "auto":
            form["language_code"] = language
        with audio_path.open("rb") as f:
            data = self._request("POST", "/speech-to-text", data=form,
                                 files={"file": (audio_path.name, f)}, timeout=UPLOAD_TIMEOUT)
        words = data.get("words") if isinstance(data, dict) else None
        if not isinstance(words, list):
            raise PipelineError("ElevenLabs sent back a transcript ScribeIQ couldn't read.")
        return words_to_segments(words, diarize)

    # ---- HTTP ------------------------------------------------------------
    def _request(self, method: str, path: str, **kwargs) -> dict:
        try:
            resp = self.http.request(method, API + path,
                                     headers={"xi-api-key": self.api_key}, **kwargs)
        except (requests.ConnectionError, requests.Timeout) as e:
            raise PipelineError(f"Couldn't reach ElevenLabs ({type(e).__name__}). Check the "
                                "internet connection and try again.") from None
        if resp.status_code >= 400:
            raise PipelineError(http_error(resp))
        try:
            return resp.json()
        except ValueError:
            raise PipelineError("ElevenLabs sent back a reply ScribeIQ couldn't read.") from None


def http_error(resp) -> str:
    """A plain sentence for a failed ElevenLabs request."""
    status, message = "", ""
    try:
        detail = resp.json().get("detail")
        if isinstance(detail, dict):
            status, message = str(detail.get("status", "")), str(detail.get("message", ""))
        elif isinstance(detail, str):
            message = detail
        elif isinstance(detail, list) and detail and isinstance(detail[0], dict):
            message = str(detail[0].get("msg", ""))
    except (ValueError, AttributeError):
        pass
    code = resp.status_code
    if code == 401 and status == "missing_permissions":
        return ("The ElevenLabs API key is missing a permission ScribeIQ needs. In the key's "
                "settings on elevenlabs.io, allow Speech to Text and User (read). "
                f"ElevenLabs said: {message}")
    if code == 401:
        return "ElevenLabs refused the API key. Check ELEVENLABS_API_KEY in .env."
    if code == 429:
        return ("ElevenLabs is turning requests away right now (too many requests, or the "
                "plan's limit is reached). Wait a little and try again."
                + (f" ElevenLabs said: {message}" if message else ""))
    return f"ElevenLabs couldn't do that (HTTP {code})" + (f": {message}" if message else ".")


def speaker_label(speaker_id) -> str:
    """"speaker_0" -> "SPEAKER_00", the same shape pyannote uses, so the
    existing naming (Speaker 1, Speaker 2, ...) and the WFM format apply."""
    if not speaker_id:
        return "UNKNOWN"
    number = str(speaker_id).rsplit("_", 1)[-1]
    return f"SPEAKER_{int(number):02d}" if number.isdigit() else str(speaker_id).upper()


def words_to_segments(words: list, diarize: bool) -> list:
    """Group ElevenLabs' word list into segments like Whisper's: a new segment
    when the speaker changes, after a pause of PAUSE seconds, or at the end of
    a sentence once a segment runs past MAX_SEGMENT seconds."""
    segments, current, parts = [], None, []

    def close():
        text = " ".join("".join(parts).split())
        if current is not None and text:
            segments.append({**current, "text": text})

    for word in words:
        kind = word.get("type", "word")
        text = word.get("text") or ""
        if kind == "audio_event":
            continue
        if kind == "spacing":
            parts.append(text)
            continue
        start, end = float(word.get("start", 0.0)), float(word.get("end", 0.0))
        speaker = speaker_label(word.get("speaker_id")) if diarize else None
        sentence_done = "".join(parts).rstrip().endswith((".", "?", "!"))
        if (current is None
                or (diarize and speaker != current["speaker"])
                or start - current["end"] >= PAUSE
                or (current["end"] - current["start"] >= MAX_SEGMENT and sentence_done)):
            close()
            current, parts = {"start": start, "end": end}, []
            if diarize:
                current["speaker"] = speaker
        current["end"] = max(current["end"], end)
        parts.append(text)
    close()
    return segments


def month_before(unix: float) -> float:
    """The same moment one calendar month earlier (UTC), for the start of the
    billing month: Dec 29 -> Nov 29, Mar 31 -> Feb 28."""
    when = datetime.fromtimestamp(unix, tz=timezone.utc)
    year, month = (when.year, when.month - 1) if when.month > 1 else (when.year - 1, 12)
    day = min(when.day, calendar.monthrange(year, month)[1])
    return when.replace(year=year, month=month, day=day).timestamp()


def month_start(unix: float) -> float:
    """Midnight UTC on the first of the month containing unix."""
    when = datetime.fromtimestamp(unix, tz=timezone.utc)
    return when.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp()


def short_date(iso_date: str) -> str:
    """"2026-12-28" -> "Dec 28"."""
    day = datetime.fromisoformat(iso_date)
    return f"{day:%b} {day.day}"


def default_client() -> Client | None:
    """A client from config, or None when no API key is set."""
    if not config.ELEVENLABS_API_KEY:
        return None
    return Client(config.ELEVENLABS_API_KEY, model=config.ELEVENLABS_MODEL,
                  credits_per_minute=config.ELEVENLABS_CREDITS_PER_MINUTE,
                  reserve_minutes=config.ELEVENLABS_RESERVE_MINUTES)
