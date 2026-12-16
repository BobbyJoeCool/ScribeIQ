import { useCallback, useEffect, useState } from "react";
import type { Engine, Settings } from "../api";
import styles from "./EnginePicker.module.css";

export const ENGINE_KEY = "scribeiq.engine";
const CHANGED = "scribeiq:engine"; // tells the other tab's picker, which stays mounted

export const ENGINE_LABELS: Record<Engine, string> = {
  local: "Local",
  groq: "Groq",
  elevenlabs: "ElevenLabs",
};

const HINTS: Record<Engine, string> = {
  local: "Private: stays on this Mac.",
  groq: "Free; the audio goes to Groq through HailIQ.",
  elevenlabs: "Higher accuracy; uses this month's ElevenLabs credits.",
};

function saved(): Engine | null {
  try {
    return localStorage.getItem(ENGINE_KEY) as Engine | null;
  } catch {
    return null;
  }
}

/** The engine both tabs use, remembered in this browser. A remembered engine that the
 *  server no longer offers (HailIQ not set up) falls back to Local. */
export function useEngine(settings: Settings | null): [Engine, (engine: Engine) => void] {
  const [engine, setEngineState] = useState<Engine>("local");

  useEffect(() => {
    if (!settings) return;
    const follow = (next: Engine | null) =>
      setEngineState(next && settings.engines.includes(next) ? next : "local");
    follow(saved());
    const onChange = (e: Event) => follow((e as CustomEvent<Engine>).detail);
    window.addEventListener(CHANGED, onChange);
    return () => window.removeEventListener(CHANGED, onChange);
  }, [settings]);

  const setEngine = useCallback((next: Engine) => {
    setEngineState(next);
    try {
      localStorage.setItem(ENGINE_KEY, next);
    } catch {
      // private browsing: the choice just isn't remembered
    }
    window.dispatchEvent(new CustomEvent(CHANGED, { detail: next }));
  }, []);

  return [engine, setEngine];
}

/** The engine select. Hidden when Local is the only engine. */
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

/** A failed cloud job that could run on this Mac instead. Nothing reruns on its own: the
 *  button only switches the engine, and the user starts the job again. */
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
