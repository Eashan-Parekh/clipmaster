import { useState } from "react";
import { api, type Clip, type Job } from "../api";
import { cx, timecode } from "../lib";

const isPosted = (c: Clip) => Object.values(c.posts).some((p) => p.status === "posted");
const kind = (c: Clip) => (c.skipped ? "skipped" : c.status !== "ready" ? c.status : isPosted(c) ? "posted" : "ready");

/** Round tick spacing that gives about eight labels whatever the length. */
function ticks(duration: number): number[] {
  const step = [5, 10, 30, 60, 120, 300, 600, 900, 1800, 3600].find((s) => duration / s <= 9) ?? 7200;
  return Array.from({ length: Math.floor(duration / step) + 1 }, (_, i) => i * step).filter((t) => t < duration * 0.91);
}

/** The whole source video, with every clip drawn where it was cut from. Taller means a stronger moment. */
export function Timeline({ job, onOpen }: { job: Job; onOpen: (id: string) => void }) {
  const [hover, setHover] = useState<Clip | null>(null);
  const duration = job.source!.duration;
  const percent = (t: number) => `${(t / duration) * 100}%`;
  // The transcript phase covers 3% to 40% of a job, and moves through the video from start to end.
  const reading = job.status === "running" && /^transcribing/i.test(job.stage ?? "") ? Math.min(1, Math.max(0, (job.progress - 0.03) / 0.37)) : null;
  const strongest = Math.max(1, ...job.clips.map((c) => c.score));

  return (
    <section className="timeline" aria-label="Where each clip comes from">
      <div className="track" onMouseLeave={() => setHover(null)}>
        {reading !== null && (
          <>
            <span className="track-read" style={{ transform: `scaleX(${reading})` }} />
            <span className="playhead" style={{ left: `${reading * 100}%` }}><b className="mono">{timecode(reading * duration)}</b></span>
          </>
        )}
        {job.clips.map((c, i) => (
          <button key={c.id} type="button" className={cx("cut", `cut-${kind(c)}`)} disabled={c.status !== "ready"}
            style={{ left: percent(c.start), width: percent(c.duration), height: `${38 + 62 * Math.min(1, c.score / strongest)}%`, animationDelay: `${Math.min(i * 18, 700)}ms` }}
            aria-label={`Clip ${c.index}, ${timecode(c.start)}, ${c.title ?? ""}`}
            onMouseEnter={() => setHover(c)} onFocus={() => setHover(c)} onBlur={() => setHover(null)} onClick={() => onOpen(c.id)} />
        ))}
        {hover && (
          <div className="peek" style={{ left: `clamp(110px, ${percent(hover.start + hover.duration / 2)}, calc(100% - 110px))` }}>
            {hover.thumb && <img src={api.thumbUrl(job.id, hover.id, hover.rendered_at)} alt="" />}
            <div>
              <b>{hover.title || `Clip ${hover.index}`}</b>
              <span className="mono">{timecode(hover.start)} to {timecode(hover.end)}</span>
            </div>
          </div>
        )}
      </div>
      <div className="ruler mono" aria-hidden>
        {ticks(duration).map((t) => <span key={t} style={{ left: percent(t) }}>{timecode(t)}</span>)}
        <span className="ruler-end">{timecode(duration)}</span>
      </div>
    </section>
  );
}
