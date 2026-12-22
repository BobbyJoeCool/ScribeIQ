/**
 * Audio level meter used for the microphone and system tracks.
 * @module
 */

import styles from "./LevelMeter.module.css";

/**
 * Display the peak audio level, boosted so typical speech fills more of the bar.
 *
 * @param props - Meter props.
 * @param props.label - Name of the track shown beside the bar.
 * @param props.level - Peak amplitude reported by the recorder, from zero to one.
 * @returns The labeled audio level meter.
 */
export default function LevelMeter({ label, level }: { label: string; level: number }) {
  const pct = Math.min(100, Math.round(level * 150));
  return (
    <div className={styles.meter}>
      <span className={styles.label}>{label}</span>
      <div className={styles.track} role="meter" aria-label={`${label} level`} aria-valuenow={pct} aria-valuemin={0} aria-valuemax={100}>
        <div className={styles.fill} style={{ width: `${pct}%` }} />
      </div>
    </div>
  );
}
