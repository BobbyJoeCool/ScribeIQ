"""Local HTTP API for the ScribeIQ UI. Wraps the scribeiq package; holds one
recording session and at most one transcription job at a time.

Serve it on 127.0.0.1 only (app.py does). Requests from other web pages are
refused: see OriginGuard.
"""

import asyncio
import os
import shutil
import tempfile
import threading
import uuid
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from urllib.parse import urlparse

from fastapi import Body, FastAPI, File, Form, HTTPException, UploadFile, WebSocket
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.websockets import WebSocketDisconnect

from . import calls, config, hailiq, pipeline
from .recorder import (BUTTONS, SYSTEM_AUDIO, Recorder, RecorderError, State,
                       default_session_name, list_apps, next_state)
from .transcripts import TRASH, TranscriptNotFound, TranscriptStore

LIVE_INTERVAL = 0.2  # seconds between WebSocket updates
FRONTEND_DIST = config.PROJECT_ROOT / "frontend" / "dist"
SYSTEM_AUDIO_LABEL = "All system audio"
PREFERRED_APP = "us.zoom.xos"


class Conflict(Exception):
    """An action that isn't valid right now (HTTP 409)."""


# ---------------------------------------------------------------------------
# Jobs
# ---------------------------------------------------------------------------

@dataclass
class Job:
    """Track the progress, result, and possible Local fallback for a transcription job."""
    kind: str                       # "call" or "file"
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    status: str = "running"         # running | done | failed
    progress: float = 0.0
    step: str = "Starting..."
    error: str | None = None
    transcript_id: str | None = None
    offer_local: bool = False       # a failed cloud job that could run on this Mac instead

    def report(self, fraction: float, step: str) -> None:
        """Update the job progress for the live feed.

        Args:
            fraction: Portion complete on a scale of zero to one.
            step: Status text to show in the UI.
        """
        self.progress, self.step = round(fraction, 3), step

    def as_dict(self) -> dict:
        """Convert the job to a response payload.

        Returns:
            A dictionary of the job's fields.
        """
        return asdict(self)


# ---------------------------------------------------------------------------
# Server-side state
# ---------------------------------------------------------------------------

class Studio:
    """Everything the API remembers between requests."""

    def __init__(self, recorder_bin: Path, recordings_dir: Path, store: TranscriptStore):
        """Set up the shared recording session and job registry.

        Args:
            recorder_bin: Native recorder executable.
            recordings_dir: Directory for WAV tracks and session metadata.
            store: Store for completed transcripts.
        """
        self.recorder_bin = Path(recorder_bin)
        self.recordings_dir = Path(recordings_dir)
        self.store = store
        self.lock = threading.Lock()
        self.state = State.IDLE
        self.recorder: Recorder | None = None
        self.tracks: tuple | None = None
        self.duration = 0.0
        self.transcript_id: str | None = None
        self.jobs: dict[str, Job] = {}
        self.job: Job | None = None     # the latest job, for the live feed
        self.notice: dict | None = None  # {"id": n, "message": str} for errors found later
        self._notice_count = 0

    # ---- session ---------------------------------------------------------
    def _act(self, action: str) -> State:
        """Resolve a recording action without changing the session state.

        Args:
            action: Action name from the recorder state machine.

        Returns:
            State after the action.

        Raises:
            Conflict: The action is invalid in the current state.
        """
        try:
            return next_state(self.state, action)
        except ValueError as e:
            raise Conflict(str(e)) from None

    def record(self, name: str, app: str | None) -> dict:
        """Start a helper process and reset the session to the new recording.

        Args:
            name: Requested recording name, with a date-based default if blank.
            app: App bundle ID or a system-audio selection.

        Returns:
            The updated session snapshot.

        Raises:
            Conflict: A recording cannot start in the current state.
            RecorderError: The helper could not start capture.
        """
        with self.lock:
            after = self._act("record")
            rec = Recorder(self.recorder_bin, self.recordings_dir,
                           (name or "").strip() or default_session_name(),
                           app=None if app in (None, "", SYSTEM_AUDIO) else app)
            rec.start()  # RecorderError -> 400, state unchanged
            self.recorder, self.tracks, self.duration = rec, None, 0.0
            self.transcript_id = None
            self.state = after
            return self.snapshot()

    def pause(self) -> dict:
        """Pause capture and record the start of the pause.

        Returns:
            The paused session snapshot.

        Raises:
            Conflict: The session is not currently recording.
        """
        with self.lock:
            self.state = self._act("pause")
            self.recorder.pause()
            return self.snapshot()

    def resume(self) -> dict:
        """Resume capture and record the length of the pause.

        Returns:
            The resumed session snapshot.

        Raises:
            Conflict: The session is not paused.
        """
        with self.lock:
            self.state = self._act("resume")
            self.recorder.resume()
            return self.snapshot()

    def stop(self) -> dict:
        """Stop capture, save the tracks, and retain them for transcription.

        Returns:
            The stopped session snapshot.

        Raises:
            Conflict: The session cannot be stopped in its current state.
            RecorderError: The helper could not save the active capture.
        """
        with self.lock:
            after = self._act("stop")
            self.duration = self.recorder.elapsed
            try:
                self.tracks = self.recorder.stop()
            except RecorderError:
                self.state = State.IDLE
                raise
            self.state = after
            return self.snapshot()

    def finish(self, my_name: str, their_count: int, model: str, runner,
               engine: str = "local", client=None) -> Job:
        """Start a worker to transcribe the stopped recording.

        Args:
            my_name: Speaker label for the microphone track.
            their_count: Number of voices on the other track.
            model: Whisper model for Local.
            runner: Callable that transcribes both tracks and reports progress.
            engine: Transcription engine ID.
            client: HailIQ client for a cloud job.

        Returns:
            The newly registered call job.

        Raises:
            Conflict: A job is already running or the session cannot be finished.
        """
        with self.lock:
            if self.job_running:
                raise Conflict("Already transcribing. Wait for it to finish.")
            self.state = self._act("finish")
            job = self._new_job("call")
            rec, (me_wav, them_wav) = self.recorder, self.tracks
        threading.Thread(target=self._run_call, daemon=True,
                         args=(job, runner, rec, me_wav, them_wav,
                               my_name.strip() or config.MY_NAME, their_count, model,
                               engine, client)).start()
        return job

    def _run_call(self, job, runner, rec, me_wav, them_wav, my_name, their_count, model,
                  engine="local", client=None):
        """Run call transcription in a worker, save the transcript, and publish the
        outcome. A failure leaves the stopped recording available for another attempt.

        Args:
            job: Job whose progress and result are updated.
            runner: Call transcription callable.
            rec: Recorder with the session name, source, and metadata path.
            me_wav: Path to the microphone WAV.
            them_wav: Path to the other side's WAV.
            my_name: Speaker label for the microphone track.
            their_count: Number of voices on the other track.
            model: Whisper model for Local.
            engine: Transcription engine ID.
            client: HailIQ client for a cloud job.
        """
        try:
            cloud = {"engine": engine, "client": client} if engine != "local" else {}
            result = runner(me_wav, them_wav, my_name=my_name, their_count=their_count,
                            model=model, session_path=rec.session_path,
                            progress=job.report, **cloud)
            segments, used = pipeline.unpack(result, model)
            record = self.store.save(rec.name, segments, labeled=True, kind="call",
                                     duration=self.duration,
                                     source=rec.app or SYSTEM_AUDIO, engine=engine,
                                     model=used)
        except Exception as e:  # noqa: BLE001 - report every failure to the UI
            with self.lock:
                self.state = next_state(self.state, "failed")
            self._fail(job, e)
            return
        with self.lock:
            self.state = next_state(self.state, "done")
            self.transcript_id = record["id"]
        # Polling clients use the transcript ID as soon as they see "done".
        job.report(1.0, "Done")
        job.transcript_id, job.status = record["id"], "done"

    # ---- file jobs -------------------------------------------------------
    def transcribe_file(self, source: str, title: str, identify_speakers: bool,
                        num_speakers: int | None, model: str, runner,
                        cleanup: Path | None = None, engine: str = "local",
                        client=None) -> Job:
        """Register a file job and start its worker. Remove any temporary upload if a
        running job prevents the new one from starting.

        Args:
            source: Audio URL or local path.
            title: Title for the saved transcript.
            identify_speakers: Whether to label speakers.
            num_speakers: Expected speaker count, if known.
            model: Whisper model for Local.
            runner: Callable that transcribes the source and reports progress.
            cleanup: Temporary upload directory the job owns, if any.
            engine: Transcription engine ID.
            client: HailIQ client for a cloud job.

        Returns:
            The newly registered file job.

        Raises:
            Conflict: Another transcription job is running.
        """
        with self.lock:
            if self.job_running:
                # The upload was already staged. Clean it up if no worker can take it.
                if cleanup:
                    shutil.rmtree(cleanup, ignore_errors=True)
                raise Conflict("Already transcribing. Wait for it to finish.")
            job = self._new_job("file")
        threading.Thread(target=self._run_file, daemon=True,
                         args=(job, runner, source, title, identify_speakers, num_speakers,
                               model, cleanup, engine, client)).start()
        return job

    def _run_file(self, job, runner, source, title, identify_speakers, num_speakers, model,
                  cleanup, engine, client=None):
        """Run file transcription in a worker, save the transcript, and publish the
        outcome. Remove any temporary upload after the attempt.

        Args:
            job: Job whose progress and result are updated.
            runner: File transcription callable.
            source: Audio URL or local path.
            title: Title for the saved transcript.
            identify_speakers: Whether to label speakers.
            num_speakers: Expected speaker count, if known.
            model: Whisper model for Local.
            cleanup: Temporary upload directory to delete, if any.
            engine: Transcription engine ID.
            client: HailIQ client for a cloud job.
        """
        try:
            cloud = {"client": client} if engine != "local" else {}
            result = runner(source, model=model, identify_speakers=identify_speakers,
                            num_speakers=num_speakers, progress=job.report, engine=engine,
                            **cloud)
            segments, used = pipeline.unpack(result, model)
            record = self.store.save(title, segments, labeled=identify_speakers, kind="file",
                                     source=source if pipeline.is_url(source) else None,
                                     engine=engine, model=used)
        except Exception as e:  # noqa: BLE001
            self._fail(job, e)
            return
        finally:
            if cleanup:
                shutil.rmtree(cleanup, ignore_errors=True)
        job.report(1.0, "Done")
        job.transcript_id, job.status = record["id"], "done"

    # ---- helpers ---------------------------------------------------------
    @property
    def job_running(self) -> bool:
        """Report whether a new transcription would conflict with the latest job.

        Returns:
            True while the latest job is running.
        """
        return self.job is not None and self.job.status == "running"

    def _new_job(self, kind: str) -> Job:
        """Register a job for polling and make it the latest job in the live feed.

        Args:
            kind: Job category, either call or file.

        Returns:
            The new job.
        """
        job = Job(kind)
        self.jobs[job.id] = job
        self.job = job
        return job

    def _fail(self, job: Job, error: Exception) -> None:
        """Publish a readable job error and record whether the UI can offer Local.

        Args:
            job: Job to mark failed.
            error: Failure reported by the worker.
        """
        if isinstance(error, (pipeline.PipelineError, RecorderError)):
            message = str(error)
        else:
            message = f"Transcription failed: {error}"
        job.offer_local = bool(getattr(error, "offer_local", False))
        job.error, job.status = message, "failed"

    def _notify(self, message: str) -> None:
        """Publish a session notice with a new ID so the UI can show it once.

        Args:
            message: Text to present to the user.
        """
        self._notice_count += 1
        self.notice = {"id": self._notice_count, "message": message}

    def check_recorder(self) -> None:
        """Reconcile a helper exit with the current session. Keep saved tracks available
        for Finish and publish a notice explaining what happened.

        Raises:
            RecorderError: The helper exited without saving while it was being stopped.
            OSError: Saved session metadata could not be written.
        """
        rec = self.recorder
        if self.state not in (State.RECORDING, State.PAUSED) or rec is None or rec.alive:
            return
        # Snapshot is also called from actions that already hold this lock.
        if not self.lock.acquire(blocking=False):
            return
        try:
            if self.state in (State.RECORDING, State.PAUSED) and not rec.alive:
                self.duration = rec.elapsed
                saved = rec.stop()  # picks up a SAVED line if the helper saved first
                if saved:
                    self.tracks, self.state = saved, State.STOPPED
                    self._notify("The recorder stopped on its own. The audio up to that "
                                 "point was saved; click Finish to transcribe it.")
                else:
                    self.state = State.IDLE
                    self._notify(rec.error or "The recorder stopped unexpectedly.")
        finally:
            self.lock.release()

    def snapshot(self) -> dict:
        """Refresh recorder status and gather the state used by the UI.

        Returns:
            Session state, available controls, elapsed time, levels, latest job, and notice.

        Raises:
            RecorderError: The helper exited without saving while its status was being
                refreshed.
            OSError: Saved session metadata could not be written.
        """
        self.check_recorder()
        rec, state = self.recorder, self.state
        live = state in (State.RECORDING, State.PAUSED) and rec is not None
        if live:
            elapsed = rec.elapsed
        elif state in (State.STOPPED, State.PROCESSING, State.DONE):
            elapsed = self.duration
        else:
            elapsed = 0.0
        me, them = rec.levels if (live and state == State.RECORDING) else (0.0, 0.0)
        return {
            "state": state.value,
            "buttons": BUTTONS[state],
            "elapsed": round(elapsed, 2),
            "levels": {"me": me, "them": them},
            "name": rec.name if rec else None,
            "app": (rec.app or SYSTEM_AUDIO) if rec else None,
            "tracks": [str(p) for p in self.tracks] if self.tracks else None,
            "transcript_id": self.transcript_id,
            "job": self.job.as_dict() if self.job else None,
            "notice": self.notice,
        }

    @property
    def busy(self) -> bool:
        """Report whether closing the app should require confirmation.

        Returns:
            True during recording, a pause, or a running transcription.
        """
        return self.state in (State.RECORDING, State.PAUSED) or self.job_running

    def shutdown(self) -> None:
        """Save any recording still held by a running helper.

        Raises:
            OSError: Saved session metadata could not be written.
        """
        rec = self.recorder
        if rec is not None and rec.alive:
            try:
                self.tracks = rec.stop()
                self.state = State.STOPPED
            except RecorderError:
                pass


# ---------------------------------------------------------------------------
# Request guard
# ---------------------------------------------------------------------------

class OriginGuard:
    """Refuse requests that didn't come from the ScribeIQ page itself.

    The server only listens on 127.0.0.1, but any web page open in a browser
    can still send requests there. Checking Host stops DNS-rebinding tricks;
    checking Origin stops another site from, say, starting a recording.
    """

    def __init__(self, app, allowed_hosts: set, extra_origins: set):
        """Store the allowed browser origins and the application to protect.

        Args:
            app: ASGI application behind this middleware.
            allowed_hosts: Accepted hostnames without port numbers.
            extra_origins: Additional allowed origins, such as the Vite development server.
        """
        self.app = app
        self.allowed_hosts = allowed_hosts
        self.extra_origins = extra_origins

    async def __call__(self, scope, receive, send):
        """Validate browser requests before forwarding them. Rejected HTTP requests
        receive a 403 and rejected WebSockets are closed.

        Args:
            scope: ASGI connection metadata.
            receive: Callback that receives ASGI events.
            send: Callback that sends ASGI events.
        """
        if scope["type"] in ("http", "websocket"):
            headers = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
            host = headers.get("host", "")
            origin = headers.get("origin")
            if not self._host_ok(host) or not self._origin_ok(origin, host):
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 1008})
                    return
                response = JSONResponse({"detail": "Request refused."}, status_code=403)
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)

    def _host_ok(self, host: str) -> bool:
        """Check the host header against the loopback allowlist.

        Args:
            host: Host header, optionally including the port.

        Returns:
            True when the hostname is allowed.
        """
        return host.rsplit(":", 1)[0] in self.allowed_hosts

    def _origin_ok(self, origin: str | None, host: str) -> bool:
        """Check whether an origin matches the server or a development origin.

        Args:
            origin: Browser Origin header, if supplied.
            host: Host header, including its port when present.

        Returns:
            True for an accepted or absent origin.

        Raises:
            ValueError: The origin cannot be parsed as a URL.
        """
        if origin is None:
            return True  # not from a web page (curl, tests, pywebview navigation)
        if origin in self.extra_origins:
            return True
        return urlparse(origin).netloc == host


# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------

class RecordBody(BaseModel):
    """Describe the optional recording name and app bundle ID from the UI."""
    name: str = ""
    app: str | None = None


class FinishBody(BaseModel):
    """Validate the speaker count and capture transcription settings for a stopped call."""
    my_name: str = ""
    their_count: int = Field(1, ge=1, le=20)
    model: str = "large-v3"
    engine: str = "local"



def check_model(model: str) -> None:
    """Validate the Whisper model selected for Local.

    Args:
        model: Requested Whisper model ID.

    Raises:
        HTTPException: The model ID is unknown.
    """
    if model not in pipeline.MODEL_REPOS:
        raise HTTPException(400, f"Unknown model '{model}'. Choose one of: "
                                 f"{', '.join(pipeline.MODEL_REPOS)}.")


FROM_CONFIG = object()  # create_app's default HailIQ client: built from .env


def create_app(*, recorder_bin: Path | None = None, recordings_dir: Path | None = None,
               transcripts_dir: Path | None = None, call_runner=None, file_runner=None,
               allowed_hosts: set | None = None, extra_origins: set | None = None,
               serve_frontend: bool = True, trash_dir: Path | None = None,
               hailiq_client=FROM_CONFIG) -> FastAPI:
    """Build the API with one shared session, optional cloud engines, and routes for the
    built UI.

    Args:
        recorder_bin: Native recorder executable override.
        recordings_dir: Directory override for saved recordings.
        transcripts_dir: Directory override for transcripts.
        call_runner: Optional call transcription callable.
        file_runner: Optional file transcription callable.
        allowed_hosts: Accepted hostnames, defaulting to loopback names.
        extra_origins: Additional accepted browser origins.
        serve_frontend: Whether to serve the built React files when present.
        trash_dir: Destination for deleted transcript files.
        hailiq_client: HailIQ client override. The default uses configuration, and None
            disables cloud engines.

    Returns:
        The configured FastAPI application.
    """
    studio = Studio(recorder_bin or config.RECORDER_BIN,
                    recordings_dir or config.RECORDINGS_DIR,
                    TranscriptStore(transcripts_dir or config.TRANSCRIPTS_DIR))
    trash_dir = trash_dir or TRASH
    call_runner = call_runner or calls.transcribe_call
    file_runner = file_runner or pipeline.transcribe_source
    if hailiq_client is FROM_CONFIG:
        hailiq_client = hailiq.default_client()

    @asynccontextmanager
    async def lifespan(app):
        """Save the active recorder when FastAPI shuts down.

        Args:
            app: FastAPI application whose lifetime this wraps.

        Yields:
            Control to FastAPI for the lifetime of the application.

        Raises:
            OSError: Saved session metadata could not be written during shutdown.
        """
        yield
        studio.shutdown()

    app = FastAPI(title="ScribeIQ", lifespan=lifespan)
    app.state.studio = studio

    @app.exception_handler(Conflict)
    async def conflict(request, exc):
        """Turn an invalid state transition into an HTTP conflict.

        Args:
            request: Incoming request supplied by FastAPI.
            exc: State conflict to report.

        Returns:
            A JSON error response with status 409.
        """
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.exception_handler(RecorderError)
    async def recorder_error(request, exc):
        """Return the recorder's error message to the caller.

        Args:
            request: Incoming request supplied by FastAPI.
            exc: Recorder failure to report.

        Returns:
            A JSON error response with status 400.
        """
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.exception_handler(pipeline.PipelineError)
    async def pipeline_error(request, exc):
        """Return a transcription setup or input error to the caller.

        Args:
            request: Incoming request supplied by FastAPI.
            exc: Pipeline failure to report.

        Returns:
            A JSON error response with status 400.
        """
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.exception_handler(TranscriptNotFound)
    async def not_found(request, exc):
        """Report an unavailable transcript.

        Args:
            request: Incoming request supplied by FastAPI.
            exc: Store lookup failure.

        Returns:
            A JSON error response with status 404.
        """
        return JSONResponse({"detail": "That transcript no longer exists."}, status_code=404)

    # ---- settings --------------------------------------------------------
    @app.get("/api/config")
    def get_config():
        """Expose the available transcription settings and setup status to the UI.

        Returns:
            Models, engines, and recording defaults, with flags for configured credentials.
        """
        return {"models": list(pipeline.MODEL_REPOS), "default_model": "large-v3",
                "my_name": config.MY_NAME, "hf_token": bool(os.environ.get("HF_TOKEN")),
                "default_session_name": default_session_name(),
                "engines": list(pipeline.ENGINES) if hailiq_client else ["local"],
                "legacy_elevenlabs_key": config.LEGACY_ELEVENLABS_KEY}

    def engine_client(engine: str):
        """Normalize the requested engine and select its client.

        Args:
            engine: Requested engine ID, with blank meaning Local.

        Returns:
            The engine ID and its HailIQ client, or None as the client for Local.

        Raises:
            HTTPException: The engine is unknown or HailIQ is unavailable in this
                configuration.
        """
        engine = (engine or "local").strip().lower()
        if engine not in pipeline.ENGINES:
            raise HTTPException(400, f"Unknown engine '{engine}'. Choose one of: "
                                     f"{', '.join(pipeline.ENGINES)}.")
        if engine == "local":
            return engine, None
        if hailiq_client is None:
            raise HTTPException(400, hailiq.NOT_SET_UP)
        return engine, hailiq_client

    @app.get("/api/apps")
    def get_apps():
        """Ask the helper which apps are running and offer system audio alongside them.

        Returns:
            Source choices and a default source, preferring Zoom if present.

        Raises:
            RecorderError: The native helper is missing or times out.
        """
        apps = list_apps(studio.recorder_bin)
        ids = {bundle_id for _, bundle_id in apps}
        return {
            "apps": [{"id": SYSTEM_AUDIO, "name": SYSTEM_AUDIO_LABEL}]
                    + [{"id": bundle_id, "name": name} for name, bundle_id in apps],
            "default": PREFERRED_APP if PREFERRED_APP in ids else SYSTEM_AUDIO,
        }

    # ---- recording session -----------------------------------------------
    @app.get("/api/session")
    def get_session():
        """Read and, if necessary, reconcile the recording session.

        Returns:
            The current session snapshot.

        Raises:
            RecorderError: The recorder exited without saving while being stopped.
        """
        return studio.snapshot()

    @app.post("/api/session/record")
    def record(body: RecordBody | None = None):
        """Start recording from the requested audio source.

        Args:
            body: Optional session name and app selection.

        Returns:
            The updated session snapshot.

        Raises:
            Conflict: The current session cannot start a new recording.
            RecorderError: The recorder could not start capture.
        """
        body = body or RecordBody()
        return studio.record(body.name, body.app)

    @app.post("/api/session/pause")
    def pause():
        """Pause the active recording.

        Returns:
            The updated session snapshot.

        Raises:
            Conflict: There is no recording to pause.
        """
        return studio.pause()

    @app.post("/api/session/resume")
    def resume():
        """Resume the paused recording.

        Returns:
            The updated session snapshot.

        Raises:
            Conflict: The recording is not paused.
        """
        return studio.resume()

    @app.post("/api/session/stop")
    def stop():
        """Stop the recorder and save the captured audio.

        Returns:
            The updated session snapshot.

        Raises:
            Conflict: There is no active or paused recording to stop.
            RecorderError: The recorder could not save the tracks.
        """
        return studio.stop()

    @app.post("/api/session/finish", status_code=202)
    def finish(body: FinishBody | None = None):
        """Validate the settings and queue transcription of the stopped call.

        Args:
            body: Optional microphone speaker name, remote speaker count, model, and engine.

        Returns:
            A payload for the newly queued job.

        Raises:
            HTTPException: The engine or model is unavailable.
            pipeline.PipelineError: Local speaker identification requires a Hugging Face
                token.
            Conflict: A job is running or the session cannot be finished.
        """
        body = body or FinishBody()
        engine, client = engine_client(body.engine)
        if engine == "local":
            check_model(body.model)
        if body.their_count > 1 and engine in pipeline.ALWAYS_PYANNOTE:
            pipeline.require_hf_token()  # say so now, before the state changes
        job = studio.finish(body.my_name, body.their_count, body.model, call_runner,
                            engine=engine, client=client)
        return job.as_dict()

    # ---- file transcription ----------------------------------------------
    @app.post("/api/files/transcribe", status_code=202)
    def transcribe_file(file: UploadFile | None = File(None), url: str = Form(""),
                        name: str = Form(""), identify_speakers: str = Form("true"),
                        num_speakers: int | None = Form(None), model: str = Form("large-v3"),
                        engine: str = Form("local")):
        """Stage uploaded audio in a temporary directory or use its URL, then queue
        transcription.

        Args:
            file: Optional audio upload.
            url: URL of the audio. Takes precedence over an upload if supplied.
            name: Display title override.
            identify_speakers: Form value that enables speaker labeling.
            num_speakers: Expected speaker count, when provided.
            model: Whisper model for Local.
            engine: Transcription engine ID.

        Returns:
            A payload for the newly queued job.

        Raises:
            HTTPException: The audio source, engine, or model is invalid.
            pipeline.PipelineError: Local speaker identification requires a Hugging Face
                token.
            Conflict: Another transcription job is running.
            OSError: The upload could not be staged on disk.
        """
        # Use a string field because FastAPI reads a missing boolean as False.
        identify_speakers = identify_speakers.strip().lower() in ("true", "1", "on", "yes")
        engine, client = engine_client(engine)
        if engine == "local":
            check_model(model)
        url = url.strip()
        if not url and file is None:
            raise HTTPException(400, "Upload an audio file or paste an audio URL first.")
        if url and not pipeline.is_url(url):
            raise HTTPException(400, "The URL must start with http:// or https://.")
        if identify_speakers and engine in pipeline.ALWAYS_PYANNOTE:
            pipeline.require_hf_token()  # Gemini's need depends on the length: the job checks
        if num_speakers is not None and num_speakers < 1:
            num_speakers = None

        cleanup = None
        if url:
            source = url
        else:
            cleanup = Path(tempfile.mkdtemp(prefix="scribeiq_upload_"))
            # Keep only the base name so the upload stays inside this temporary folder.
            filename = Path(file.filename or "upload").name or "upload"
            dest = cleanup / filename
            with dest.open("wb") as out:
                shutil.copyfileobj(file.file, out)
            source = str(dest)
        title = name.strip() or pipeline.source_name(url or (file.filename or "upload"))
        job = studio.transcribe_file(source, title, identify_speakers, num_speakers, model,
                                     file_runner, cleanup=cleanup, engine=engine, client=client)
        return job.as_dict()

    @app.get("/api/jobs/{job_id}")
    def get_job(job_id: str):
        """Look up a job for clients polling progress.

        Args:
            job_id: ID assigned when the job was started.

        Returns:
            The latest job payload.

        Raises:
            HTTPException: The job ID is unknown.
        """
        job = studio.jobs.get(job_id)
        if job is None:
            raise HTTPException(404, "No such job.")
        return job.as_dict()

    # ---- transcripts -----------------------------------------------------
    @app.get("/api/transcripts")
    def list_transcripts():
        """Read History entries from the transcript directory.

        Returns:
            Transcript summaries in newest-first order.

        Raises:
            OSError: A legacy file's modification time could not be read.
        """
        return studio.store.list()

    @app.get("/api/transcripts/{transcript_id}")
    def get_transcript(transcript_id: str):
        """Load the transcript shown in History or after a job finishes.

        Args:
            transcript_id: Transcript ID from the corresponding job or History entry.

        Returns:
            A structured transcript or a legacy text record.

        Raises:
            TranscriptNotFound: The ID is unsafe or the transcript is missing.
            ValueError: The saved JSON is malformed.
            OSError: The transcript could not be read.
        """
        return studio.store.load(transcript_id)

    @app.patch("/api/transcripts/{transcript_id}/speakers")
    def rename(transcript_id: str, mapping: dict[str, str] = Body(...)):
        """Apply speaker edits and regenerate the saved transcript files.

        Args:
            transcript_id: ID of the transcript to update.
            mapping: Existing speaker names mapped to their replacements.

        Returns:
            The updated transcript record.

        Raises:
            HTTPException: The names or saved data could not be used.
            TranscriptNotFound: The ID is unsafe or the transcript is missing.
            OSError: The transcript could not be read or rewritten.
        """
        try:
            return studio.store.rename_speakers(transcript_id, mapping)
        except ValueError as e:
            raise HTTPException(400, str(e)) from None

    @app.delete("/api/transcripts/{transcript_id}")
    def delete_transcript(transcript_id: str):
        """Move the transcript files to Trash and clear the active session's reference if
        it matches.

        Args:
            transcript_id: ID of the transcript to delete.

        Returns:
            The deleted transcript ID.

        Raises:
            TranscriptNotFound: The ID is unsafe or the transcript is missing.
            OSError: A file could not be moved.
        """
        studio.store.delete(transcript_id, trash=trash_dir)
        with studio.lock:
            if studio.transcript_id == transcript_id:
                studio.transcript_id = None  # the Record tab stops showing it
        return {"deleted": transcript_id}

    @app.get("/api/transcripts/{transcript_id}/download")
    def download(transcript_id: str, format: str = "txt"):
        """Serve a saved text or Markdown transcript as a download.

        Args:
            transcript_id: ID of the requested transcript.
            format: File extension, either txt or md.

        Returns:
            A file response with the original download filename.

        Raises:
            HTTPException: The format is unsupported.
            TranscriptNotFound: The ID is unsafe or the requested file is missing.
        """
        try:
            path = studio.store.file_path(transcript_id, format)
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        media = "text/markdown" if format == "md" else "text/plain"
        return FileResponse(path, media_type=media, filename=path.name)

    # ---- live feed -------------------------------------------------------
    @app.websocket("/api/live")
    async def live(ws: WebSocket):
        """Push session and level updates while a WebSocket remains connected.

        Args:
            ws: Connection to the UI.

        Raises:
            RecorderError: The recorder exited without saving while its status was being
                refreshed.
        """
        await ws.accept()
        try:
            while True:
                await ws.send_json(studio.snapshot())
                await asyncio.sleep(LIVE_INTERVAL)
        except (WebSocketDisconnect, RuntimeError):
            pass

    @app.api_route("/api/{rest:path}", methods=["GET", "POST", "PATCH", "PUT", "DELETE"])
    def api_not_found(rest: str):
        """Ensure unknown API paths return a JSON error before the static UI handles them.

        Args:
            rest: Unmatched portion of the API path.

        Raises:
            HTTPException: Always reports a 404 for the unknown API route.
        """
        raise HTTPException(404, "Not found.")

    # Register the API first so its routes win over the catch-all static mount.
    if serve_frontend and FRONTEND_DIST.is_dir():
        app.mount("/", StaticFiles(directory=FRONTEND_DIST, html=True), name="frontend")

    hosts = allowed_hosts or {"127.0.0.1", "localhost"}
    origins = extra_origins or set()
    app.add_middleware(OriginGuard, allowed_hosts=hosts, extra_origins=origins)
    return app


def frontend_built() -> bool:
    """Check whether the production UI is ready to serve.

    Returns:
        True when the built index HTML exists.
    """
    return (FRONTEND_DIST / "index.html").exists()
