/**
 * Shared transcription engine selection, browser persistence, and Local fallback UI.
 * @module
 */

import { useCallback, useEffect, useState } from "react";
import type { Engine, Settings } from "../api";
import styles from "./EnginePicker.module.css";

export const ENGINE_KEY = "scribeiq.engine";
const CHANGED = "scribeiq:engine"; // tells the other tab's picker, which stays mounted

export const ENGINE_LABELS: Record<Engine, string> = {
  local: "Local",
  groq: "Groq",
  gemini: "Gemini",
  elevenlabs: "ElevenLabs",
  deepgram: "Deepgram",
};

/** Engines whose speakers always come from pyannote on this Mac, which needs HF_TOKEN. */
export const ALWAYS_PYANNOTE: readonly Engine[] = ["local", "groq"];

const HINTS: Record<Engine, string> = {
  local: "Private: stays on this Mac.",
  groq: "Free; the audio goes to Groq through HailIQ.",
  gemini: "Free; Google may use the audio to improve its products.",
  elevenlabs: "Higher accuracy; uses this month's ElevenLabs credits.",
  deepgram: "Uses your Deepgram credit; the audio goes to Deepgram through HailIQ.",
};

/**
 * Read the engine preference from browser storage.
 *
 * @returns The stored choice, or null if unavailable.
 */
function saved(): Engine | null {
  try {
    return localStorage.getItem(ENGINE_KEY) as Engine | null;
  } catch {
    return null;
  }
}

/**
 * Keep both mounted forms on the same engine and restore a supported saved choice.
 *
 * @param settings - Engines offered by the API, if settings have loaded.
 * @returns The selected engine and a setter that updates browser storage and the other form.
 */
export function useEngine(settings: Settings | null): [Engine, (engine: Engine) => void] {
  const [engine, setEngineState] = useState<Engine>("local");

  /** Restore a supported preference and listen for changes from the other mounted form. */
  useEffect(() => {
    if (!settings) return;
    /**
     * Apply an engine only if the server still offers it.
     *
     * @param next - Candidate from storage or the other form.
     */
    const follow = (next: Engine | null) =>
      setEngineState(next && settings.engines.includes(next) ? next : "local");
    follow(saved());
    /**
     * Read the new engine from the shared preference event.
     *
     * @param e - Window event carrying the selected engine.
     */
    const onChange = (e: Event) => follow((e as CustomEvent<Engine>).detail);
    window.addEventListener(CHANGED, onChange);
    return () => window.removeEventListener(CHANGED, onChange);
  }, [settings]);

  /**
   * Apply the new engine, try to persist it, and notify the other form on this page.
   *
   * @param next - Engine selected by the user.
   */
  const setEngine = useCallback((next: Engine) => {
    setEngineState(next);
    try {
      localStorage.setItem(ENGINE_KEY, next);
    } catch {
      // private browsing: the choice just isn't remembered
    }
    // Use a window event to reach the other picker in the same document.
    window.dispatchEvent(new CustomEvent(CHANGED, { detail: next }));
  }, []);

  return [engine, setEngine];
}

/**
 * Show the available engines and the selected engine's audio and credit policy.
 *
 * @param props - Picker props.
 * @param props.settings - Settings containing the available engines.
 * @param props.engine - Currently selected engine.
 * @param props.onChange - Callback for a new engine choice.
 * @param props.disabled - Whether selection is locked.
 * @returns The picker, or null when Local is the only choice.
 */
export default function EnginePicker({
  settings,
  engine,
  onChange,
  disabled,
}: {
  settings: Settings | null;
  engine: Engine;
  onChange: (engine: Engine) => void;
  disabled?: boolean;
}) {
  const engines = settings?.engines ?? ["local"];
  if (engines.length < 2) return null;
  return (
    <div className={styles.engine}>
      <label>
        Engine
        <select value={engine} onChange={(e) => onChange(e.target.value as Engine)} disabled={disabled}>
          {engines.map((e) => (
            <option key={e} value={e}>
              {ENGINE_LABELS[e]}
            </option>
          ))}
        </select>
      </label>
      <span className="hint">{HINTS[engine]}</span>
    </div>
  );
}

/**
 * Show a recoverable cloud failure and offer to switch to Local. The user can start another job
 * after choosing it.
 *
 * @param props - Error and fallback props.
 * @param props.message - Failure text to display.
 * @param props.onUseLocal - Callback that selects Local.
 * @returns The failure alert and engine switch button.
 */
export function OfferLocal({ message, onUseLocal }: { message: string; onUseLocal: () => void }) {
  return (
    <div className={styles.offer} role="alert">
      <span>{message}</span>
      <button className="btn btn-small" onClick={onUseLocal}>
        Use Local instead
      </button>
    </div>
  );
}
