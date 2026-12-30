/**
 * Typed requests, response shapes, and time formatting for the ScribeIQ frontend.
 * @module
 */

/** Recording workflow states reported by the API. */
export type StateName = "Idle" | "Recording" | "Paused" | "Stopped" | "Processing" | "Done";

/** Availability of the four recording actions in a session snapshot. */
export interface Buttons {
  record: boolean;
  pause: boolean;
  stop: boolean;
  finish: boolean;
}

/** Progress and outcome of a background transcription. */
export interface Job {
  id: string;
  kind: "call" | "file";
  status: "running" | "done" | "failed";
  progress: number;
  step: string;
  error: string | null;
  transcript_id: string | null;
  offer_local?: boolean; // a failed cloud job that could run on this Mac instead
}

/** Current recorder state, audio levels, and latest job for the live UI. */
export interface Snapshot {
  state: StateName;
  buttons: Buttons;
  elapsed: number;
  levels: { me: number; them: number };
  name: string | null;
  app: string | null;
  tracks: string[] | null;
  transcript_id: string | null;
  job: Job | null;
  notice: { id: number; message: string } | null;
}

/** One timestamped unit of speech or a standalone recording note. */
export interface Segment {
  start: number;
  end: number;
  text: string;
  speaker?: string;
  marker?: string;
}

/** Engine IDs accepted by the transcription API. */
export type Engine = "local" | "groq" | "elevenlabs" | "deepgram" | "gemini";

/** Structured transcript or read-only legacy text returned by the store. */
export interface Transcript {
  id: string;
  title: string;
  created?: string;
  kind?: "call" | "file" | null;
  engine?: Engine | null;
  model?: string | null; // the Whisper model, or the one HailIQ used
  labeled: boolean;
  duration?: number | null;
  segments: Segment[];
  speakers: string[];
  legacy?: boolean;
  text?: string; // legacy transcripts only
}

/** Saved transcript metadata used to build the History list. */
export interface TranscriptSummary {
  id: string;
  title: string;
  created: string;
  kind: "call" | "file" | null;
  engine?: Engine | null;
  model?: string | null;
  duration: number | null;
  speakers: string[];
  legacy: boolean;
}

/** Name and capture ID for an audio source. */
export interface AppChoice {
  id: string;
  name: string;
}

/** Available engines, models, and defaults supplied by the local API. */
export interface Settings {
  models: string[];
  default_model: string;
  my_name: string;
  hf_token: boolean;
  default_session_name: string;
  engines: Engine[]; // "local", plus the cloud engines when HailIQ is set up
  legacy_elevenlabs_key: boolean; // .env still has ELEVENLABS_API_KEY, which is unused now
}

/** An API failure with a readable message and an optional HTTP status. */
export class ApiError extends Error {
  status: number;
  /**
   * Create an API error from a failed response or unavailable connection.
   *
   * @param message - Message to display to the user.
   * @param status - HTTP status, or zero when unavailable.
   */
  constructor(message: string, status = 0) {
    super(message);
    this.status = status;
  }
}

/**
 * Send a request to the local API and decode its JSON response.
 *
 * @typeParam T - Expected response type.
 * @param path - API route relative to the current origin.
 * @param init - Optional fetch settings.
 * @returns A promise for the decoded payload.
 * @throws ApiError if the server is unreachable or rejects the request.
 * @throws SyntaxError if a successful response contains invalid JSON.
 */
async function request<T>(path: string, init?: RequestInit): Promise<T> {
  let res: Response;
  try {
    res = await fetch(path, init);
  } catch {
    throw new ApiError("Can't reach the ScribeIQ server. Is it still running?");
  }
  if (!res.ok) {
    throw new ApiError(await errorMessage(res), res.status);
  }
  return (await res.json()) as T;
}

/**
 * Extract a FastAPI error message from a failed response.
 *
 * @param res - Failed HTTP response whose body will be read.
 * @returns A promise for the error message or a status-based fallback.
 */
async function errorMessage(res: Response): Promise<string> {
  try {
    const body = await res.json();
    if (typeof body.detail === "string") return body.detail;
    // FastAPI sends a list for form and body validation errors.
    if (Array.isArray(body.detail) && body.detail[0]?.msg) return body.detail[0].msg;
  } catch {
    // fall through
  }
  return `Request failed (${res.status})`;
}

/**
 * Build a JSON request for the API.
 *
 * @param method - HTTP method.
 * @param body - Optional serializable request payload.
 * @returns Fetch options with a JSON content type.
 * @throws TypeError if the payload contains circular references or a BigInt.
 */
const json = (method: string, body?: unknown): RequestInit => ({
  method,
  headers: { "Content-Type": "application/json" },
  body: body === undefined ? undefined : JSON.stringify(body),
});

const enc = encodeURIComponent;

export const api = {
  /**
   * Fetch the available models, engines, and recording defaults.
   *
   * @returns A promise for the API settings.
   * @throws ApiError when the request fails.
   */
  settings: () => request<Settings>("/api/config"),
  /**
   * Query the recorder for available audio sources.
   *
   * @returns A promise for the list and its suggested default.
   * @throws ApiError when the request fails.
   */
  apps: () => request<{ apps: AppChoice[]; default: string }>("/api/apps"),
  /**
   * Fetch the latest recording session state.
   *
   * @returns A promise for the session snapshot.
   * @throws ApiError when the request fails.
   */
  session: () => request<Snapshot>("/api/session"),
  /**
   * Start a recording through the API.
   *
   * @param name - Requested base name for the recording.
   * @param app - App bundle ID or system audio selection.
   * @returns A promise for the updated snapshot.
   * @throws ApiError when recording cannot start or the API is unavailable.
   */
  record: (name: string, app: string) => request<Snapshot>("/api/session/record", json("POST", { name, app })),
  /**
   * Pause the current recording through the API.
   *
   * @returns A promise for the updated snapshot.
   * @throws ApiError when the request fails.
   */
  pause: () => request<Snapshot>("/api/session/pause", { method: "POST" }),
  /**
   * Resume a paused recording through the API.
   *
   * @returns A promise for the updated snapshot.
   * @throws ApiError when the request fails.
   */
  resume: () => request<Snapshot>("/api/session/resume", { method: "POST" }),
  /**
   * Stop the recording and have the recorder save its audio tracks.
   *
   * @returns A promise for the updated snapshot.
   * @throws ApiError when the request fails.
   */
  stop: () => request<Snapshot>("/api/session/stop", { method: "POST" }),
  /**
   * Queue transcription of the stopped recording.
   *
   * @param my_name - Name to use for the microphone speaker.
   * @param their_count - Expected number of remote speakers.
   * @param model - Whisper model for Local transcription.
   * @param engine - Transcription engine ID.
   * @returns A promise for the accepted call job.
   * @throws ApiError when the job cannot be started.
   */
  finish: (my_name: string, their_count: number, model: string, engine: Engine = "local") =>
    request<Job>("/api/session/finish", json("POST", { my_name, their_count, model, engine })),
  /**
   * Submit a file or URL and its transcription settings.
   *
   * @param form - Multipart form containing one audio source and the job options.
   * @returns A promise for the accepted file job.
   * @throws ApiError when the job cannot be started.
   */
  transcribeFile: (form: FormData) => request<Job>("/api/files/transcribe", { method: "POST", body: form }),
  /**
   * Poll a transcription job by ID.
   *
   * @param id - ID returned when the job was queued.
   * @returns A promise for the current job details.
   * @throws ApiError when the request fails.
   */
  job: (id: string) => request<Job>(`/api/jobs/${enc(id)}`),
  /**
   * Read the saved transcript list.
   *
   * @returns A promise for the History summaries.
   * @throws ApiError when the request fails.
   */
  transcripts: () => request<TranscriptSummary[]>("/api/transcripts"),
  /**
   * Load a single saved transcript.
   *
   * @param id - Transcript ID used by History or the finished job.
   * @returns A promise for the transcript.
   * @throws ApiError when the request fails.
   */
  transcript: (id: string) => request<Transcript>(`/api/transcripts/${enc(id)}`),
  /**
   * Persist speaker names and regenerate the transcript's exports.
   *
   * @param id - Transcript ID to update.
   * @param mapping - Existing speaker names mapped to replacements.
   * @returns A promise for the updated transcript.
   * @throws ApiError when the request fails.
   */
  renameSpeakers: (id: string, mapping: Record<string, string>) =>
    request<Transcript>(`/api/transcripts/${enc(id)}/speakers`, json("PATCH", mapping)),
  /**
   * Ask the API to move the saved transcript files to Trash.
   *
   * @param id - Transcript ID to delete.
   * @returns A promise for the deleted transcript ID.
   * @throws ApiError when the request fails.
   */
  deleteTranscript: (id: string) =>
    request<{ deleted: string }>(`/api/transcripts/${enc(id)}`, { method: "DELETE" }),
  /**
   * Build the URL for a saved transcript export.
   *
   * @param id - Transcript ID to encode as a path segment.
   * @param format - Text or Markdown extension.
   * @returns The relative URL of the download route.
   * @throws URIError if the ID contains an unpaired surrogate.
   */
  downloadUrl: (id: string, format: "txt" | "md") => `/api/transcripts/${enc(id)}/download?format=${format}`,
  /**
   * Read a saved text export for the Copy action.
   *
   * @param id - Transcript ID to download.
   * @returns A promise for the text export.
   * @throws ApiError when the server rejects the request.
   * @throws TypeError if the fetch or body read fails.
   */
  async text(id: string): Promise<string> {
    const res = await fetch(api.downloadUrl(id, "txt"));
    if (!res.ok) throw new ApiError(await errorMessage(res));
    return res.text();
  },
};

/**
 * Format elapsed recording time for the clock.
 *
 * @param seconds - Elapsed seconds, clamped to zero and rounded down.
 * @returns MM:SS, or H:MM:SS after an hour.
 */
export function formatClock(seconds: number): string {
  const s = Math.max(0, Math.floor(seconds));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  /**
   * Pad one timer field to two digits.
   *
   * @param n - Whole minutes or seconds.
   * @returns The field as display text.
   */
  const pad = (n: number) => String(n).padStart(2, "0");
  return h ? `${h}:${pad(m)}:${pad(s % 60)}` : `${pad(m)}:${pad(s % 60)}`;
}

/**
 * Format a timestamp for a transcript line.
 *
 * @param seconds - Elapsed seconds, clamped to zero and rounded down.
 * @returns HH:MM:SS with leading zeros.
 */
export function formatTimestamp(seconds: number): string {
  const s = Math.max(0, Math.floor(seconds));
  /**
   * Pad a timestamp field to at least two digits.
   *
   * @param n - Whole hours, minutes, or seconds.
   * @returns The field as display text.
   */
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${pad(Math.floor(s / 3600))}:${pad(Math.floor((s % 3600) / 60))}:${pad(s % 60)}`;
}

/**
 * Format an approximate duration for transcript metadata.
 *
 * @param seconds - Audio duration, if available.
 * @returns Seconds, minutes, or hours and minutes, with blank text for a missing or zero duration.
 */
export function formatDuration(seconds: number | null | undefined): string {
  if (!seconds) return "";
  const m = Math.round(seconds / 60);
  if (m < 1) return `${Math.round(seconds)}s`;
  return m < 60 ? `${m} min` : `${Math.floor(m / 60)} h ${m % 60} min`;
}
