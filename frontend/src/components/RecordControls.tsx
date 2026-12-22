/**
 * Recording action buttons driven by the server state machine.
 * @module
 */

import type { Snapshot } from "../api";

interface Props {
  snapshot: Snapshot;
  pending: boolean;
  onRecord: () => void;
  onPauseResume: () => void;
  onStop: () => void;
  onFinish: () => void;
}

/**
 * Present the available recording actions and prevent additional clicks during an in-flight
 * request.
 *
 * @param props - Control props.
 * @param props.snapshot - Authoritative state and button availability from the API.
 * @param props.pending - Whether a recording request is already in flight.
 * @param props.onRecord - Handler that starts capture.
 * @param props.onPauseResume - Handler that pauses or resumes according to state.
 * @param props.onStop - Handler that saves the recording.
 * @param props.onFinish - Handler that queues transcription.
 * @returns The four recording controls.
 */
export default function RecordControls({ snapshot, pending, onRecord, onPauseResume, onStop, onFinish }: Props) {
  const b = snapshot.buttons;
  const paused = snapshot.state === "Paused";
  return (
    <div className="actions">
      <button className="btn btn-record" disabled={pending || !b.record} onClick={onRecord}>
        ● Record
      </button>
      <button className="btn" disabled={pending || !b.pause} onClick={onPauseResume}>
        {paused ? "▶ Resume" : "❚❚ Pause"}
      </button>
      <button className="btn" disabled={pending || !b.stop} onClick={onStop}>
        ■ Stop
      </button>
      <button className="btn btn-primary" disabled={pending || !b.finish} onClick={onFinish}>
        Finish → transcript
      </button>
    </div>
  );
}
