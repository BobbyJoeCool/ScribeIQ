"""Paths and settings for ScribeIQ.

Everything can be overridden with environment variables, either exported in the
shell or placed in a `.env` file at the project root (see `.env.example`).
"""

import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def load_dotenv(path: Path = PROJECT_ROOT / ".env") -> None:
    """Minimal .env reader: KEY=value lines, # comments. Real environment
    variables win over the file, so an exported HF_TOKEN is never overwritten.

    Args:
        path: Environment file to read, if present.

    Raises:
        OSError: The file exists but cannot be read.
    """
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip("'\""))


load_dotenv()

# Recordings and transcripts live in Outputs/ inside the project (gitignored),
# so they're right next to the code in the editor.
DATA_DIR = Path(os.environ.get("SCRIBEIQ_HOME", PROJECT_ROOT / "Outputs")).expanduser()
RECORDINGS_DIR = DATA_DIR / "recordings"
TRANSCRIPTS_DIR = DATA_DIR / "transcripts"

RECORDER_BIN = Path(os.environ.get(
    "SCRIBEIQ_RECORDER", PROJECT_ROOT / "recorder" / "bin" / "scribe-recorder"))

MY_NAME = os.environ.get("SCRIBEIQ_MY_NAME", "Me")

# Language spoken in the audio, as a Whisper code ("en", "es", ...). Whisper
# otherwise guesses from the first 30 seconds, and a call track that opens with
# silence or room noise gets misread (e.g. as Norwegian) and the whole track is
# transcribed in that language. "auto" restores guessing.
LANGUAGE = os.environ.get("SCRIBEIQ_LANGUAGE", "en").strip().lower()

# Optional cloud engines (Groq, ElevenLabs, Deepgram, Gemini) through HailIQ, my
# self-hosted AI gateway.
# With no key, ScribeIQ only offers Local. See hailiq.py.
HAILIQ_URL = os.environ.get("HAILIQ_URL", "").strip() or "http://voyager:8080/v1"
HAILIQ_KEY = os.environ.get("HAILIQ_KEY", "").strip()

# ElevenLabs used to be called directly with this key; it now lives on HailIQ. Only read
# so ScribeIQ can say it's no longer used.
LEGACY_ELEVENLABS_KEY = bool(os.environ.get("ELEVENLABS_API_KEY", "").strip())
