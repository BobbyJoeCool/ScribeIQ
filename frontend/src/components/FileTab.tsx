/**
 * File and URL transcription form, background job monitoring, and result display.
 * @module
 */

import { useEffect, useRef, useState, type DragEvent } from "react";
import { api, type Settings } from "../api";
import { useLive } from "../live";
import { useToast } from "../toasts";
import EnginePicker, { ALWAYS_PYANNOTE, ENGINE_LABELS, OfferLocal, useEngine } from "./EnginePicker";
import styles from "./FileTab.module.css";
import layout from "./layout.module.css";
import Progress from "./Progress";
import TranscriptView from "./TranscriptView";

/**
 * Suggest a title from a filename or a URL basename, matching the API's usual naming.
 *
 * @param fileOrUrl - Filename or direct audio link.
 * @returns A title without its final extension.
 */
function suggestedName(fileOrUrl: string): string {
  let name = fileOrUrl;
  try {
    name = decodeURIComponent(new URL(fileOrUrl).pathname.split("/").pop() ?? "");
  } catch {
    // not a URL: a plain filename
  }
  // Only the last dot starts the extension, so earlier dots stay in the title.
  return name.replace(/\.[^.]+$/, "");
}

/**
 * Render the file transcription form and follow its job until a transcript or error arrives.
 *
 * @param props - File tab props.
 * @param props.settings - Server defaults and available engines, if loaded.
 * @returns The file form and any completed transcript.
 */
export default function FileTab({ settings }: { settings: Settings | null }) {
  const { snapshot } = useLive();
  const toast = useToast();
  const input = useRef<HTMLInputElement>(null);

  const [file, setFile] = useState<File | null>(null);
  const [url, setUrl] = useState("");
  const [name, setName] = useState("");
  const [nameTouched, setNameTouched] = useState(false);
  const [identify, setIdentify] = useState(true);
  const [speakers, setSpeakers] = useState("2");
  const [model, setModel] = useState("large-v3");
  const [engine, setEngine] = useEngine(settings);
  const [cloudFailure, setCloudFailure] = useState<string | null>(null);
  const [dragging, setDragging] = useState(false);
  const [jobId, setJobId] = useState<string | null>(null);
  const [transcriptId, setTranscriptId] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  /** Load the API default after settings arrive. */
  useEffect(() => {
    if (settings) setModel(settings.default_model);
  }, [settings]);

  const local = engine === "local";
  const needsToken = ALWAYS_PYANNOTE.includes(engine);

  /** Suggest a title from the current audio source until the user supplies one. */
  useEffect(() => {
    if (nameTouched) return;
    const source = url.trim() || file?.name || "";
    setName(source ? suggestedName(source) : "");
  }, [file, url, nameTouched]);

  // The live feed carries the latest job from either tab. Match its ID to this submission.
  const job = snapshot?.job && snapshot.job.id === jobId ? snapshot.job : null;
  /** Open the completed transcript or report a failed job via an alert or toast. */
  useEffect(() => {
    if (!job) return;
    if (job.status === "done" && job.transcript_id) {
      setTranscriptId(job.transcript_id);
      setJobId(null);
    } else if (job.status === "failed") {
      const message = job.error ?? "Transcription failed.";
      if (job.offer_local) setCloudFailure(message);
      else toast("error", message);
      setJobId(null);
    }
  }, [job, toast]);

  /**
   * Use the selected file as the source and clear any previous URL.
   *
   * @param f - Browser file from the chooser or drop, if available.
   */
  const pick = (f: File | null | undefined) => {
    if (!f) return;
    setFile(f);
    setUrl("");
  };

  /**
   * Cancel the browser's default file drop and use the first file as input.
   *
   * @param e - Drag-and-drop event from the drop zone.
   */
  const onDrop = (e: DragEvent) => {
    e.preventDefault();
    setDragging(false);
    pick(e.dataTransfer.files[0]);
  };

  const busy = submitting || jobId !== null;
  const otherJobRunning = snapshot?.job?.status === "running" && snapshot.job.id !== jobId;

  /**
   * Validate the selected source, send the multipart form, and remember the accepted job ID.
   *
   * @returns A promise that settles after submission and any error notification.
   */
  const submit = async () => {
    if (!file && !url.trim()) {
      toast("error", "Choose an audio file or paste an audio URL first.");
      return;
    }
    const form = new FormData();
    if (url.trim()) form.append("url", url.trim());
    else if (file) form.append("file", file);
    form.append("name", name);
    form.append("identify_speakers", String(identify));
    if (identify && engine !== "deepgram" && speakers.trim()) form.append("num_speakers", speakers.trim());
    form.append("model", model);
    form.append("engine", engine);

    setSubmitting(true);
    setTranscriptId(null);
    setCloudFailure(null);
    try {
      const started = await api.transcribeFile(form);
      setJobId(started.id);
    } catch (e) {
      toast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setSubmitting(false);
    }
  };

  /** Clear the cloud failure and select Local for the next submission. */
  const switchToLocal = () => {
    setEngine("local");
    setCloudFailure(null);
  };

  return (
    <div className={layout.page}>
      <header className={layout.header}>
        <h1>Transcribe a file</h1>
        <p className={layout.subtitle}>An audio file from this Mac, or a direct link to one.</p>
      </header>

      <div className={`card ${styles.form}`}>
        <div
          className={`${styles.drop} ${dragging ? styles.dragging : ""}`}
          onDragOver={(e) => {
            e.preventDefault();
            setDragging(true);
          }}
          onDragLeave={() => setDragging(false)}
          onDrop={onDrop}
          onClick={() => input.current?.click()}
          role="button"
          tabIndex={0}
          onKeyDown={(e) => (e.key === "Enter" || e.key === " ") && input.current?.click()}
        >
          <input
            ref={input}
            type="file"
            accept="audio/*,video/*,.m4a,.mp3,.wav,.aac,.flac,.ogg"
            hidden
            onChange={(e) => pick(e.target.files?.[0])}
          />
          {file && !url ? (
            <>
              <strong>{file.name}</strong>
              <span className="hint">{(file.size / 1e6).toFixed(1)} MB · click or drop to replace</span>
            </>
          ) : (
            <>
              <strong>Drop an audio file here</strong>
              <span className="hint">or click to choose one</span>
            </>
          )}
        </div>

        <label>
          …or paste a direct audio URL
          <input
            type="url"
            placeholder="https://example.com/path/to/audio.mp3"
            value={url}
            onChange={(e) => setUrl(e.target.value)}
          />
        </label>

        <EnginePicker
          settings={settings}
          engine={engine}
          onChange={(e) => {
            setEngine(e);
            setCloudFailure(null);
          }}
          disabled={busy}
        />

        <div className={layout.fields}>
          <label>
            Output name
            <input
              type="text"
              placeholder="Defaults to the audio's filename"
              value={name}
              onChange={(e) => {
                setName(e.target.value);
                setNameTouched(e.target.value !== "");
              }}
            />
          </label>
          <label>
            Expected number of speakers
            <input
              type="number"
              min={1}
              placeholder="Let it guess"
              value={speakers}
              onChange={(e) => setSpeakers(e.target.value)}
              disabled={!identify || engine === "deepgram"}
            />
            {engine === "deepgram" && <span className="hint">Deepgram works this out itself.</span>}
            {engine === "gemini" && <span className="hint">Used only for audio over 15 minutes.</span>}
          </label>
          {local && (
            <label>
              Whisper model
              <select value={model} onChange={(e) => setModel(e.target.value)}>
                {(settings?.models ?? ["large-v3"]).map((m) => (
                  <option key={m} value={m}>
                    {m}
                  </option>
                ))}
              </select>
            </label>
          )}
        </div>

        <label className={layout.check}>
          <input type="checkbox" checked={identify} onChange={(e) => setIdentify(e.target.checked)} />
          Identify speakers
          {engine === "gemini" ? (
            <span className="hint">Gemini labels speakers up to 15 minutes; longer audio needs HF_TOKEN.</span>
          ) : !needsToken ? (
            <span className="hint">{ENGINE_LABELS[engine]} labels the speakers; no HF_TOKEN needed.</span>
          ) : (
            <span className={`hint ${identify && settings && !settings.hf_token ? "warn" : ""}`}>
              {identify && settings && !settings.hf_token ? "Needs HF_TOKEN in .env (see README)." : "Slower; needs HF_TOKEN."}
            </span>
          )}
        </label>

        <div className="actions">
          <button className="btn btn-primary" onClick={submit} disabled={busy || otherJobRunning}>
            Transcribe
          </button>
          {otherJobRunning && <span className="hint">Another transcription is running.</span>}
        </div>
        {cloudFailure && <OfferLocal message={cloudFailure} onUseLocal={switchToLocal} />}
        {job && job.status === "running" && <Progress job={job} />}
      </div>

      {transcriptId && <TranscriptView id={transcriptId} />}
    </div>
  );
}
