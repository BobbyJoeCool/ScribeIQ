import { useCallback, useEffect, useRef, useState, type DragEvent } from "react";
import { api, ApiError, formatDuration, type ElevenLabsUsage, type Engine, type Settings } from "../api";
import { useLive } from "../live";
import { useToast } from "../toasts";
import styles from "./FileTab.module.css";
import layout from "./layout.module.css";
import Progress from "./Progress";
import TranscriptView from "./TranscriptView";

/** "My%20Talk.mp3?x=1" -> "My Talk", like pipeline.source_name on the server. */
function suggestedName(fileOrUrl: string): string {
  let name = fileOrUrl;
  try {
    name = decodeURIComponent(new URL(fileOrUrl).pathname.split("/").pop() ?? "");
  } catch {
    // not a URL: a plain filename
  }
  return name.replace(/\.[^.]+$/, "");
}

/** "2026-12-28" -> "Dec 28". */
function shortDate(iso: string): string {
  const [y, m, d] = iso.split("-").map(Number);
  return new Date(y, m - 1, d).toLocaleDateString("en-US", { month: "short", day: "numeric" });
}

/** "5,060 of 10,000 credits left this month · about 1 h 11 min of ElevenLabs time
 *  (resets Dec 29)." Credits match elevenlabs.io; the time leaves out the reserve. */
function usageLine(usage: ElevenLabsUsage): string {
  const credits = `${usage.remaining.toLocaleString("en-US")} of ${usage.limit.toLocaleString("en-US")} credits left this month`;
  const resets = usage.resets ? ` (resets ${shortDate(usage.resets)})` : "";
  if (usage.available_minutes < 1) return `${credits} · no ElevenLabs time left${resets}.`;
  return `${credits} · about ${formatDuration(usage.available_minutes * 60)} of ElevenLabs time${resets}.`;
}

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
  const [engine, setEngine] = useState<Engine>("local");
  const [usage, setUsage] = useState<ElevenLabsUsage | null>(null);
  const [usageError, setUsageError] = useState<string | null>(null);
  const [overBudget, setOverBudget] = useState<string | null>(null);
  const [dragging, setDragging] = useState(false);
  const [jobId, setJobId] = useState<string | null>(null);
  const [transcriptId, setTranscriptId] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  useEffect(() => {
    if (settings) setModel(settings.default_model);
  }, [settings]);

  const cloud = engine === "elevenlabs";

  const loadUsage = useCallback(async () => {
    try {
      setUsage(await api.elevenlabsUsage());
      setUsageError(null);
    } catch (e) {
      setUsage(null);
      setUsageError(e instanceof Error ? e.message : String(e));
    }
  }, []);

  useEffect(() => {
    if (cloud) loadUsage();
  }, [cloud, loadUsage]);

  // Suggest an output name from the audio unless the user typed one.
  useEffect(() => {
    if (nameTouched) return;
    const source = url.trim() || file?.name || "";
    setName(source ? suggestedName(source) : "");
  }, [file, url, nameTouched]);

  // Follow our job through the live feed.
  const job = snapshot?.job && snapshot.job.id === jobId ? snapshot.job : null;
  useEffect(() => {
    if (!job) return;
    if (job.status === "done" && job.transcript_id) {
      setTranscriptId(job.transcript_id);
      setJobId(null);
      if (cloud) loadUsage();
    } else if (job.status === "failed") {
      toast("error", job.error ?? "Transcription failed.");
      setJobId(null);
    }
  }, [job, toast, cloud, loadUsage]);

  const pick = (f: File | null | undefined) => {
    if (!f) return;
    setFile(f);
    setUrl("");
  };

  const onDrop = (e: DragEvent) => {
    e.preventDefault();
    setDragging(false);
    pick(e.dataTransfer.files[0]);
  };

  const busy = submitting || jobId !== null;
  const otherJobRunning = snapshot?.job?.status === "running" && snapshot.job.id !== jobId;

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
    if (identify && speakers.trim()) form.append("num_speakers", speakers.trim());
    form.append("model", model);
    form.append("engine", engine);

    setSubmitting(true);
    setTranscriptId(null);
    setOverBudget(null);
    try {
      const started = await api.transcribeFile(form);
      setJobId(started.id);
    } catch (e) {
      // 409 from ElevenLabs means the file won't fit this month's credits.
      if (cloud && e instanceof ApiError && e.status === 409) setOverBudget(e.message);
      else toast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setSubmitting(false);
    }
  };

  const switchToLocal = () => {
    setEngine("local");
    setOverBudget(null);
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

        {settings?.elevenlabs && (
          <div className={styles.engine}>
            <label>
              Engine
              <select
                value={engine}
                onChange={(e) => {
                  setEngine(e.target.value as Engine);
                  setOverBudget(null);
                }}
              >
                <option value="local">Local (Whisper)</option>
                <option value="elevenlabs">ElevenLabs (high accuracy)</option>
              </select>
            </label>
            {cloud && (
              <span className={`hint ${usageError || (usage && usage.available_minutes < 1) ? "warn" : ""}`}>
                {usageError
                  ? `Couldn't check ElevenLabs credits: ${usageError}`
                  : usage
                    ? usageLine(usage)
                    : "Checking ElevenLabs credits…"}
              </span>
            )}
          </div>
        )}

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
              disabled={!identify}
            />
          </label>
          {!cloud && (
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
          {cloud ? (
            <span className="hint">ElevenLabs labels the speakers; no HF_TOKEN needed.</span>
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
        {overBudget && (
          <div className={styles.overBudget} role="alert">
            <span>{overBudget}</span>
            <button className="btn btn-small" onClick={switchToLocal}>
              Use Local instead
            </button>
          </div>
        )}
        {job && job.status === "running" && <Progress job={job} />}
      </div>

      {transcriptId && <TranscriptView id={transcriptId} />}
    </div>
  );
}
