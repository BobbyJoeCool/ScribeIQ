/**
 * Shared recorder state. A WebSocket broadcasts snapshots and action responses can update state
 * before the next broadcast.
 * @module
 */

import { createContext, useContext, useEffect, useState, type ReactNode } from "react";
import { api, type Snapshot } from "./api";

interface LiveValue {
  snapshot: Snapshot | null;
  connected: boolean;
  setSnapshot: (s: Snapshot) => void;
}

const LiveContext = createContext<LiveValue>({
  snapshot: null,
  connected: false,
  /** Ignore snapshot updates until a provider is mounted. */
  setSnapshot: () => {},
});

/**
 * Fetch the initial session and maintain a reconnecting WebSocket until unmount.
 *
 * @param props - Provider props.
 * @param props.children - Descendants that need recorder state.
 * @returns The live session context provider.
 */
export function LiveProvider({ children }: { children: ReactNode }) {
  const [snapshot, setSnapshot] = useState<Snapshot | null>(null);
  const [connected, setConnected] = useState(false);

  /** Load a snapshot and connect the feed. Cleanup closes the socket and clears its retry. */
  useEffect(() => {
    let ws: WebSocket | null = null;
    let retry: ReturnType<typeof setTimeout> | undefined;
    let closed = false;

    api.session().then(setSnapshot).catch(() => {});

    /**
     * Connect to the current origin and schedule a retry if the socket drops.
     *
     * @throws DOMException if the browser rejects the WebSocket URL or connection.
     */
    const connect = () => {
      const scheme = location.protocol === "https:" ? "wss" : "ws";
      ws = new WebSocket(`${scheme}://${location.host}/api/live`);
      /** Mark the live feed connected after the WebSocket opens. */
      ws.onopen = () => setConnected(true);
      /**
       * Replace local state with the full snapshot sent by the server.
       *
       * @param e - WebSocket message containing the session JSON.
       * @throws SyntaxError if the message is not valid JSON.
       */
      ws.onmessage = (e) => setSnapshot(JSON.parse(e.data) as Snapshot);
      /** Mark the feed disconnected and retry unless unmounting. */
      ws.onclose = () => {
        setConnected(false);
        if (!closed) retry = setTimeout(connect, 1000);
      };
    };
    connect();
    return () => {
      // Closing also fires onclose. Set the flag first to prevent a fresh retry.
      closed = true;
      clearTimeout(retry);
      ws?.close();
    };
  }, []);

  return <LiveContext.Provider value={{ snapshot, connected, setSnapshot }}>{children}</LiveContext.Provider>;
}

/**
 * Read the current recording session and its update callback.
 *
 * @returns The live session context.
 */
export const useLive = () => useContext(LiveContext);

/**
 * Check whether leaving could interrupt capture or transcription.
 *
 * @param s - Latest session snapshot, if received.
 * @returns True while recording, paused, or processing a job.
 */
export function isBusy(s: Snapshot | null): boolean {
  if (!s) return false;
  return s.state === "Recording" || s.state === "Paused" || s.state === "Processing" || s.job?.status === "running";
}
