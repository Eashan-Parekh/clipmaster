import { Check } from "lucide-react";
import type { Job } from "../api";
import { cx, plural } from "../lib";
import { Button, Meter } from "../ui";

const STEPS = [
  { name: "Audio", match: /^extracting/i },
  { name: "Transcript", match: /^transcribing/i },
  { name: "Moments", match: /^(finding|asking)/i },
  { name: "Clips", match: /^making/i },
];

export function Working({ job, onCancel }: { job: Job; onCancel: () => void }) {
  const current = STEPS.findIndex((s) => s.match.test(job.stage ?? ""));
  const ready = job.clips.filter((c) => c.status === "ready").length;
  return (
    <section className="working" aria-label="Progress">
      <div className="working-figure mono">{Math.round(job.progress * 100)}<span>%</span></div>
      <div className="working-body">
        <div className="working-top">
          <p role="status">{job.stage ?? "Waiting to start"}</p>
          <Button tone="quiet" small onClick={onCancel}>Cancel</Button>
        </div>
        <Meter value={job.progress} label="Overall progress" />
        <ol className="steps">
          {STEPS.map((s, i) => (
            <li key={s.name} className={cx(i < current && "done", i === current && "now")} aria-current={i === current ? "step" : undefined}>
              <span className="step-dot">{i < current && <Check size={11} strokeWidth={3} aria-hidden />}</span>{s.name}
            </li>
          ))}
        </ol>
        <p className="hint">You can leave this page. An hour of video takes roughly 8 to 10 minutes on an M-series Mac.
          {job.clips.length > 0 && ` ${ready} of ${plural(job.clips.length, "clip")} ready.`}</p>
      </div>
    </section>
  );
}
