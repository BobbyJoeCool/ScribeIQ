/**
 * Shared notifications and async action handling for the ScribeIQ frontend.
 * @module
 */

import { createContext, useCallback, useContext, useState, type ReactNode } from "react";
import styles from "./toasts.module.css";

type Kind = "info" | "error";
interface Toast {
  id: number;
  kind: Kind;
  message: string;
}

const ToastContext = createContext<(kind: Kind, message: string) => void>(() => {});

let nextId = 1;

/**
 * Render transient notifications and make the enqueue callback available to descendants.
 *
 * @param props - Provider props.
 * @param props.children - Descendants that can show notifications.
 * @returns The notification provider and accessible toast stack.
 */
export function ToastProvider({ children }: { children: ReactNode }) {
  const [toasts, setToasts] = useState<Toast[]>([]);

  /**
   * Remove a specific toast from the stack.
   *
   * @param id - ID assigned when the toast was shown.
   */
  const dismiss = useCallback((id: number) => setToasts((all) => all.filter((t) => t.id !== id)), []);

  /**
   * Show a notification, replace an identical message, and schedule dismissal.
   *
   * @param kind - Info or error, which determines how long the toast stays visible.
   * @param message - Text to show.
   */
  const push = useCallback(
    (kind: Kind, message: string) => {
      // A replacement gets a new ID so the old timer cannot dismiss it.
      const id = nextId++;
      setToasts((all) => [...all.filter((t) => t.message !== message), { id, kind, message }]);
      setTimeout(() => dismiss(id), kind === "error" ? 10000 : 6000);
    },
    [dismiss],
  );

  return (
    <ToastContext.Provider value={push}>
      {children}
      <div className={styles.stack} aria-live="polite">
        {toasts.map((t) => (
          <div key={t.id} className={`${styles.toast} ${styles[t.kind]}`} role={t.kind === "error" ? "alert" : "status"}>
            <span>{t.message}</span>
            <button className={styles.close} onClick={() => dismiss(t.id)} aria-label="Dismiss">
              ×
            </button>
          </div>
        ))}
      </div>
    </ToastContext.Provider>
  );
}

/**
 * Access the notification callback.
 *
 * @returns A function that takes a kind and message and shows a toast.
 */
export const useToast = () => useContext(ToastContext);

/**
 * Wrap async UI actions so rejected requests appear as error toasts.
 *
 * @returns A runner that awaits an action and resolves to its value, or to undefined after
 *   reporting a failure.
 */
export function useAction() {
  const toast = useToast();
  return useCallback(
    /**
     * Run a UI action and report any failure as a toast.
     *
     * @typeParam T - Successful action value.
     * @param fn - Async action to run.
     * @returns The action result, or undefined after a failure.
     */
    async <T,>(fn: () => Promise<T>): Promise<T | undefined> => {
      try {
        return await fn();
      } catch (e) {
        toast("error", e instanceof Error ? e.message : String(e));
        return undefined;
      }
    },
    [toast],
  );
}
