"""Turn a recorded call (two synced tracks) into one speaker-labeled transcript.

The microphone track only contains the user, so it never needs speaker
identification. The other track ("them") gets diarized only when more than one
person is on the other end.
"""

import gc
import json
from pathlib import Path

from . import pipeline


def label_my_segments(segments: list, my_name: str) -> list:
    """Label each microphone segment with the local speaker's name.

    Args:
        segments: Timestamped microphone segments.
        my_name: Display name to use for the local speaker.

    Returns:
        Copies of the segments with their speaker field set.
    """
    return [{**seg, "speaker": my_name} for seg in segments]


def label_their_segments(segments: list, turns: list | None, single_name: str = "Them") -> list:
    """Label the remote track with one name or with numbered speakers from diarization.

    Args:
        segments: Timestamped segments from the remote track.
        turns: Optional speaker turns from diarization.
        single_name: Label for a remote track with no turns.

    Returns:
        Copies of the segments with speaker labels.
    """
    if not turns:
        return [{**seg, "speaker": single_name} for seg in segments]
    return pipeline.friendly_speaker_names(pipeline.assign_speakers(segments, turns))


def pause_markers(pauses: list) -> list:
    """Convert recorded pauses into standalone transcript notes.

    Args:
        pauses: Pauses with a recorded-time position and a wall-clock length.

    Returns:
        Marker segments that can be merged with the audio segments.
    """
    return [
        {"start": p["at"], "end": p["at"], "text": "", "speaker": "",
         "marker": f"recording paused for {format_duration(p['length'])}"}
        for p in pauses
    ]


def merge_tracks(mine: list, theirs: list, markers: list = ()) -> list:
    """Interleave both sides (and any markers) by start time. Ties keep the
    order mine, theirs, markers so output is stable.

    Args:
        mine: Labeled microphone segments.
        theirs: Labeled segments from the other side of the call.
        markers: Optional pause marker segments.

    Returns:
        All segments in playback order, retaining overlapping speech.
    """
    # Sort ties by track order, then by each item's original position within that track.
    tagged = ([(seg["start"], 0, i, seg) for i, seg in enumerate(mine)]
              + [(seg["start"], 1, i, seg) for i, seg in enumerate(theirs)]
              + [(seg["start"], 2, i, seg) for i, seg in enumerate(markers)])
    return [seg for *_, seg in sorted(tagged, key=lambda t: t[:3])]


def rename_speakers(merged: list, mapping: dict) -> list:
    """Apply user-chosen names, e.g. {"Speaker 1": "Dave"}.

    Args:
        merged: Labeled transcript segments.
        mapping: Existing speaker names mapped to replacement names.

    Returns:
        Copies of segments with the chosen speaker names.
    """
    return [{**seg, "speaker": mapping.get(seg["speaker"], seg["speaker"])} for seg in merged]


def parse_rename_text(text: str) -> dict:
    """Parse old and new speaker names from a comma- or newline-separated list of
    assignments.

    Args:
        text: Text such as "Speaker 1 = Dave, Them = Sarah".

    Returns:
        A rename mapping with blank or incomplete assignments omitted.
    """
    mapping = {}
    for part in text.replace("\n", ",").split(","):
        if "=" in part:
            old, new = (s.strip() for s in part.split("=", 1))
            if old and new:
                mapping[old] = new
    return mapping


def format_duration(seconds: float) -> str:
    """Format a pause length for a transcript note.

    Args:
        seconds: Pause length in seconds.

    Returns:
        A whole-second duration such as "8s" or "2m 08s".
    """
    seconds = int(round(seconds))
    m, s = divmod(seconds, 60)
    return f"{m}m {s:02d}s" if m else f"{s}s"


def load_session(session_path: Path) -> dict:
    """Read the recording metadata used to recover pause notes.

    Args:
        session_path: Path to the optional session JSON.

    Returns:
        Parsed session metadata, or an empty dictionary when the file is absent.

    Raises:
        OSError: The session file could not be read.
        json.JSONDecodeError: The session file contains malformed JSON.
    """
    if session_path and Path(session_path).exists():
        return json.loads(Path(session_path).read_text())
    return {}


def transcribe_call(me_wav: Path, them_wav: Path, *, my_name: str, their_count: int,
                    model: str, session_path: Path | None = None, progress=None,
                    engine: str = "local", client=None):
    """Transcribe both recording tracks and merge them with any pause notes. Local runs
    Whisper and optional pyannote using temporary WAVs. Cloud engines send the tracks
    separately through HailIQ so the microphone retains its own speaker label.

    Args:
        me_wav: Microphone track path.
        them_wav: Other side's track path.
        my_name: Display name for the microphone speaker.
        their_count: Expected voices on the other side. One skips diarization.
        model: Whisper model for Local.
        session_path: Optional session metadata for pause notes.
        progress: Optional callback receiving completion fraction and status text.
        engine: Transcription engine ID.
        client: Optional HailIQ client override.

    Returns:
        Merged segments for Local, or a pipeline.Result with the cloud model.

    Raises:
        pipeline.PipelineError: The input, engine, required setup, or cloud request failed.
        OSError: A local track, temporary file, or session file could not be read or
            managed.
        json.JSONDecodeError: Session metadata is malformed.
    """
    progress = progress or (lambda fraction, desc: None)
    pipeline.check_engine(engine)
    if engine in pipeline.CLOUD_ENGINES:
        return transcribe_call_in_cloud(me_wav, them_wav, engine, my_name=my_name,
                                        their_count=their_count, session_path=session_path,
                                        progress=progress, client=client)
    if their_count > 1:
        pipeline.require_hf_token()  # fail before the slow part, not after

    me_audio = them_audio = None
    try:
        progress(0.05, "Preparing audio...")
        me_audio = pipeline.prepare_audio(str(me_wav))
        them_audio = pipeline.prepare_audio(str(them_wav))

        progress(0.10, f"Transcribing {my_name}...")
        mine = pipeline.transcribe(me_audio, model, call_track=True)
        gc.collect()

        progress(0.45, "Transcribing the other side...")
        theirs = pipeline.transcribe(them_audio, model, call_track=True)
        gc.collect()

        turns = None
        if their_count > 1:
            progress(0.80, "Identifying speakers...")
            turns = pipeline.diarize(them_audio, their_count)
            gc.collect()

        progress(0.95, "Merging...")
        session = load_session(session_path)
        return merge_tracks(label_my_segments(mine, my_name),
                            label_their_segments(theirs, turns),
                            pause_markers(session.get("pauses", [])))
    finally:
        for tmp in (me_audio, them_audio):
            if tmp:
                Path(tmp).unlink(missing_ok=True)


def transcribe_call_in_cloud(me_wav: Path, them_wav: Path, engine: str, *, my_name: str,
                             their_count: int, session_path: Path | None = None,
                             progress=None, client=None) -> "pipeline.Result":
    """Send both tracks through HailIQ. Groq and Gemini tracks lose their long silences
    first. On group calls the provider labels the other side's speakers when it can (see
    hailiq.labels_speakers), otherwise pyannote does on this Mac.

    Args:
        me_wav: Microphone track path.
        them_wav: Other side's track path.
        engine: Cloud engine ID.
        my_name: Display name for the microphone speaker.
        their_count: Expected voices on the other side. One skips speaker identification.
        session_path: Optional session metadata for pause notes.
        progress: Optional callback receiving completion fraction and status text.
        client: Optional HailIQ client override.

    Returns:
        The merged transcript segments and provider model.

    Raises:
        pipeline.PipelineError: Required setup, audio preparation, or transcription failed.
        OSError: A local track, temporary file, or session file could not be read or
            managed.
        json.JSONDecodeError: Session metadata is malformed.
    """
    from . import hailiq

    progress = progress or (lambda fraction, desc: None)
    client = client or hailiq.default_client()
    if client is None:
        raise pipeline.PipelineError(hailiq.NOT_SET_UP)
    group = their_count > 1
    local_speakers = group and not hailiq.labels_speakers(engine, Path(them_wav))
    if local_speakers:
        pipeline.require_token_for(engine)  # fail before the upload, not after
    trim = engine in hailiq.TRIMMED
    if engine in hailiq.ONE_PIECE:
        # Both tracks must fit before the first one uses any credit.
        progress(0.02, "Checking the call's length...")
        hailiq.require_one_piece(Path(them_wav), engine)

    progress(0.05, f"Sending {my_name} to {hailiq.NAMES[engine]}...")
    mine = hailiq.transcribe_audio(client, Path(me_wav), engine, trim_silence=trim,
                                   progress=progress, step=(0.05, 0.40))
    progress(0.45, "Sending the other side...")
    theirs = hailiq.transcribe_audio(client, Path(them_wav), engine, trim_silence=trim,
                                     diarize=group and not local_speakers, num_speakers=their_count,
                                     progress=progress, step=(0.45, 0.80))
    if not group:
        their_segments = label_their_segments(theirs.segments, None)
    elif local_speakers:
        # Diarize the original remote track so the turns line up with restored timestamps.
        progress(0.80, "Identifying speakers...")
        wav = pipeline.prepare_audio(str(them_wav))
        try:
            turns = pipeline.diarize(wav, their_count)
        finally:
            wav.unlink(missing_ok=True)
        their_segments = label_their_segments(theirs.segments, turns)
    else:
        their_segments = pipeline.friendly_speaker_names(theirs.segments)

    progress(0.95, "Merging...")
    session = load_session(session_path)
    merged = merge_tracks(label_my_segments(mine.segments, my_name), their_segments,
                          pause_markers(session.get("pauses", [])))
    return pipeline.Result(merged, theirs.model or mine.model)
