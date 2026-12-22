"""Saved transcripts: one .json (the source of truth) plus .txt and .md copies
regenerated from it, all sharing a name in the transcripts folder.

A transcript's id is that shared file name without the extension, e.g.
"2026-11-04_1930" or "Weekly sync (2)". Older transcripts saved before the
.json existed are still listed, as read-only text.
"""

import json
import shutil
from datetime import datetime
from pathlib import Path

from . import calls, pipeline

FORMATS = ("txt", "md")
TRASH = Path.home() / ".Trash"


class TranscriptNotFound(LookupError):
    """Report a missing transcript or invalid transcript ID."""
    pass


class TranscriptStore:
    """Read and write structured transcripts, their export files, and legacy text."""
    def __init__(self, folder: Path):
        """Configure the directory that holds transcript files.

        Args:
            folder: Transcript directory.
        """
        self.folder = Path(folder)

    # ---- writing ---------------------------------------------------------
    def save(self, title: str, segments: list, *, labeled: bool, kind: str,
             duration: float | None = None, source: str | None = None,
             engine: str = "local", model: str | None = None) -> dict:
        """Write a new JSON transcript and its text and Markdown exports under a free
        name.

        Args:
            title: Transcript display title.
            segments: Timestamped transcript segments and optional pause notes.
            labeled: Whether segments contain speaker labels.
            kind: Recording category, either call or file.
            duration: Recorded seconds, derived from segments when omitted.
            source: Original audio URL or capture source, if known.
            engine: Engine used for transcription.
            model: Model used for transcription, if known.

        Returns:
            The saved record, including its derived speaker list.

        Raises:
            OSError: The output directory or files could not be written.
        """
        if duration is None:
            duration = max((s.get("end", s["start"]) for s in segments), default=0.0)
        record = {
            "id": self._unique_id(title),
            "title": title.strip() or "transcript",
            "created": datetime.now().isoformat(timespec="seconds"),
            "kind": kind,                # "call" or "file"
            "labeled": labeled,          # segments carry speaker names
            "duration": round(duration, 2),
            "source": source,
            "engine": engine,            # "local", "groq" or "elevenlabs"
            "model": model,              # Whisper model, or the HailIQ model that answered
            "segments": segments,
        }
        self._write(record)
        record["speakers"] = speakers(record)
        return record

    def rename_speakers(self, transcript_id: str, mapping: dict) -> dict:
        """Apply speaker edits and rewrite the JSON, text, and Markdown files.

        Args:
            transcript_id: ID shared by the saved files.
            mapping: Existing speaker names mapped to their new names. Blank or unchanged
                replacements are ignored.

        Returns:
            The updated transcript with its refreshed speaker list.

        Raises:
            TranscriptNotFound: The transcript is missing or the ID is unsafe.
            ValueError: The transcript has no editable labels or the mapping has no usable
                names.
            json.JSONDecodeError: The transcript JSON is malformed.
            OSError: The saved transcript could not be read or rewritten.
        """
        record = self.load(transcript_id)
        if record.get("legacy") or not record["labeled"]:
            raise ValueError("This transcript has no speaker names to change.")
        mapping = {old: new.strip() for old, new in mapping.items()
                   if isinstance(new, str) and new.strip() and new.strip() != old}
        if not mapping:
            raise ValueError("Give at least one new speaker name.")
        record["segments"] = calls.rename_speakers(record["segments"], mapping)
        self._write(record)
        record["speakers"] = speakers(record)
        return record

    def delete(self, transcript_id: str, trash: Path = TRASH) -> list[Path]:
        """Move all available transcript files to Trash, choosing a free name for each.

        Args:
            transcript_id: ID shared by the saved files.
            trash: Destination folder, defaulting to macOS Trash.

        Returns:
            Destination paths for the files that were moved.

        Raises:
            TranscriptNotFound: No files match the ID, or the ID is unsafe.
            OSError: A file or the destination folder could not be accessed.
        """
        files = [p for ext in ("json", *FORMATS)
                 if (p := self._path(transcript_id, ext)).exists()]
        if not files:
            raise TranscriptNotFound(transcript_id)
        trash.mkdir(parents=True, exist_ok=True)
        moved = []
        for path in files:
            dest, n = trash / path.name, 2
            while dest.exists():  # the Trash may already hold a file with this name
                dest, n = trash / f"{path.stem} ({n}){path.suffix}", n + 1
            moved.append(Path(shutil.move(str(path), str(dest))))
        return moved

    # ---- reading ---------------------------------------------------------
    def list(self) -> list[dict]:
        """Build History summaries and fall back to legacy text files when structured
        records are unavailable.

        Returns:
            Transcript summaries ordered newest first.

        Raises:
            OSError: A legacy file's modification time could not be read.
        """
        if not self.folder.exists():
            return []
        items = {}
        for path in self.folder.glob("*.json"):
            try:
                record = json.loads(path.read_text())
                items[path.stem] = summary(record)
            except (OSError, ValueError, KeyError):
                continue  # not one of ours, or damaged; leave it alone
        # Older saves have only text. Prefer JSON when it was read successfully.
        for path in self.folder.glob("*.txt"):
            if path.stem not in items:
                items[path.stem] = {
                    "id": path.stem, "title": path.stem, "legacy": True,
                    "created": datetime.fromtimestamp(path.stat().st_mtime)
                                       .isoformat(timespec="seconds"),
                    "kind": None, "duration": None, "engine": None, "model": None,
                    "speakers": [],
                }
        return sorted(items.values(), key=lambda t: t["created"], reverse=True)

    def load(self, transcript_id: str) -> dict:
        """Read a JSON transcript or fall back to read-only legacy text when no JSON
        exists.

        Args:
            transcript_id: ID shared by the saved files.

        Returns:
            A transcript record with its speaker list, or a legacy text record.

        Raises:
            TranscriptNotFound: The transcript is missing or the ID is unsafe.
            json.JSONDecodeError: An existing JSON transcript is malformed.
            OSError: The transcript file could not be read.
        """
        json_path = self._path(transcript_id, "json")
        if json_path.exists():
            record = json.loads(json_path.read_text())
            record["id"] = transcript_id
            record.setdefault("engine", "local")  # saved before engines existed
            record["speakers"] = speakers(record)
            return record
        txt = self._path(transcript_id, "txt")
        if txt.exists():
            return {"id": transcript_id, "title": transcript_id, "legacy": True,
                    "labeled": False, "segments": [], "speakers": [],
                    "text": txt.read_text()}
        raise TranscriptNotFound(transcript_id)

    def file_path(self, transcript_id: str, fmt: str) -> Path:
        """Resolve an existing export for download.

        Args:
            transcript_id: ID shared by the saved files.
            fmt: Export format, either txt or md.

        Returns:
            Path to the requested export.

        Raises:
            ValueError: The format is unsupported.
            TranscriptNotFound: The ID is unsafe or the requested export is missing.
        """
        if fmt not in FORMATS:
            raise ValueError(f"Format must be one of: {', '.join(FORMATS)}")
        path = self._path(transcript_id, fmt)
        if not path.exists():
            raise TranscriptNotFound(transcript_id)
        return path

    # ---- internals -------------------------------------------------------
    def _path(self, transcript_id: str, ext: str) -> Path:
        """Resolve a transcript filename within the configured directory.

        Args:
            transcript_id: Plain filename stem shared by the saved files.
            ext: Extension without its leading dot.

        Returns:
            Path to the file, which may not exist yet.

        Raises:
            TranscriptNotFound: The ID is empty, hidden, or contains a directory component.
        """
        if (not transcript_id or transcript_id != Path(transcript_id).name
                or transcript_id.startswith(".")):
            raise TranscriptNotFound(transcript_id)
        return self.folder / f"{transcript_id}.{ext}"

    def _unique_id(self, title: str) -> str:
        """Create the transcript directory if needed and choose a name free across all
        three formats.

        Args:
            title: Display title to clean and use as a base name.

        Returns:
            An unused filename stem.

        Raises:
            OSError: The directory could not be created or checked.
        """
        name = title.strip().replace("/", "-").replace("\\", "-").lstrip(".") or "transcript"
        self.folder.mkdir(parents=True, exist_ok=True)
        candidate, n = name, 2
        while any((self.folder / f"{candidate}.{ext}").exists()
                  for ext in ("json", *FORMATS)):
            candidate, n = f"{name} ({n})", n + 1
        return candidate

    def _write(self, record: dict) -> None:
        """Render the exports and write them alongside the source JSON.

        Args:
            record: Structured transcript to save.

        Raises:
            TranscriptNotFound: The record contains an unsafe transcript ID.
            OSError: An output file could not be written.
        """
        tid = record["id"]
        # The speaker list is rebuilt from the segments whenever the transcript is loaded.
        stored = {k: v for k, v in record.items() if k != "speakers"}
        text, markdown = render(record)
        self._path(tid, "txt").write_text(text)
        self._path(tid, "md").write_text(markdown)
        self._path(tid, "json").write_text(json.dumps(stored, indent=2))


def render(record: dict) -> tuple[str, str]:
    """Prepare the text and Markdown exports from a structured transcript.

    Args:
        record: Transcript title, labeling flag, and segments.

    Returns:
        A pair of strings in plain text and Markdown order.
    """
    segments, title = record["segments"], record["title"]
    if record["labeled"]:
        return pipeline.format_transcript(segments), pipeline.format_markdown(segments, title)
    text = pipeline.format_plain_transcript(segments)
    return text, f"# {title}\n\n" + text


def speakers(record: dict) -> list[str]:
    """Build the speaker list in order of first appearance so UI colors stay stable.

    Args:
        record: Transcript record with optional segments.

    Returns:
        Distinct nonempty speaker names, excluding pause markers.
    """
    seen = []
    for seg in record.get("segments", []):
        name = seg.get("speaker")
        if name and not seg.get("marker") and name not in seen:
            seen.append(name)
    return seen


def summary(record: dict) -> dict:
    """Extract the details needed to show a transcript in History.

    Args:
        record: Saved structured transcript.

    Returns:
        An item with identifying information, speaker names, and transcription metadata.

    Raises:
        KeyError: Required identifying information is missing.
    """
    return {"id": record["id"], "title": record["title"], "created": record["created"],
            "kind": record.get("kind"), "duration": record.get("duration"),
            "engine": record.get("engine", "local"),
            "model": record.get("model"),
            "speakers": speakers(record), "legacy": False}
