import { X } from "lucide-react";
import { useLayoutEffect, useRef, type ButtonHTMLAttributes, type ReactNode } from "react";
import type { Job, JobStatus } from "./api";
import { cx, dismiss, useNotices } from "./lib";

type ButtonProps = ButtonHTMLAttributes<HTMLButtonElement> & { tone?: "go" | "solid" | "line" | "quiet" | "danger"; small?: boolean };
export function Button({ tone = "line", small, className, ...props }: ButtonProps) {
  return <button type="button" {...props} className={cx("btn", `btn-${tone}`, small && "btn-small", className)} />;
}

/** One choice out of a few. The highlight slides between options. */
export function Segmented<T extends string | number>({ label, value, options, onChange }: {
  label: string; value: T; options: { value: T; label: ReactNode }[]; onChange: (value: T) => void;
}) {
  const index = Math.max(0, options.findIndex((o) => o.value === value));
  return (
    <div role="radiogroup" aria-label={label} className="segmented" style={{ "--count": options.length, "--index": index } as React.CSSProperties}>
      <span aria-hidden className="segmented-thumb" />
      {options.map((o) => (
        <button key={o.value} type="button" role="radio" aria-checked={o.value === value} onClick={() => onChange(o.value)}>{o.label}</button>
      ))}
    </div>
  );
}

export function Toggle({ checked, onChange, label, help }: { checked: boolean; onChange: (v: boolean) => void; label: string; help?: string }) {
  return (
    <label className="toggle">
      <span><span className="toggle-label">{label}</span>{help && <span className="hint">{help}</span>}</span>
      <input type="checkbox" role="switch" checked={checked} onChange={(e) => onChange(e.target.checked)} />
      <span aria-hidden className="toggle-track" />
    </label>
  );
}

const STATUS: Record<JobStatus, string> = {
  draft: "Draft", queued: "Queued", running: "Working", ready: "Ready", failed: "Failed", cancelled: "Cancelled", interrupted: "Interrupted",
};
export function State({ status }: { status: Job["status"] }) {
  return <span className={cx("state", `state-${status}`)}>{STATUS[status]}</span>;
}

export function Meter({ value, label }: { value: number; label: string }) {
  return (
    <div className="meter" role="progressbar" aria-label={label} aria-valuemin={0} aria-valuemax={100} aria-valuenow={Math.round(value * 100)}>
      <span style={{ transform: `scaleX(${Math.min(1, Math.max(0, value))})` }} />
    </div>
  );
}

export function Alert({ children, action }: { children: ReactNode; action?: ReactNode }) {
  return <div role="alert" className="alert"><span>{children}</span>{action}</div>;
}

export function Confirm({ open, title, action, onConfirm, onClose, children, keep = "Keep it", tone = "danger" }: {
  open: boolean; title: string; action: string; onConfirm: () => void; onClose: () => void; children: ReactNode;
  keep?: string; tone?: "danger" | "go";
}) {
  const ref = useRef<HTMLDialogElement>(null);
  useLayoutEffect(() => {
    const dialog = ref.current;
    if (open && !dialog?.open) dialog?.showModal();
    if (!open && dialog?.open) dialog.close();
  }, [open]);
  return (
    <dialog ref={ref} className="confirm" aria-label={title} onClose={onClose} onClick={(e) => e.target === ref.current && onClose()}>
      <div>
        <h2>{title}</h2>
        <div className="confirm-body">{children}</div>
        <div className="confirm-actions">
          <Button tone="quiet" autoFocus onClick={onClose}>{keep}</Button>
          <Button tone={tone} onClick={() => { onConfirm(); onClose(); }}>{action}</Button>
        </div>
      </div>
    </dialog>
  );
}

export function Notices() {
  const notices = useNotices();
  return (
    <div className="notices" aria-live="polite">
      {notices.map((n) => (
        <div key={n.id} className={cx("notice", n.bad && "notice-bad")}>
          <span>{n.text}</span>
          <button type="button" aria-label="Dismiss" onClick={() => dismiss(n.id)}><X size={14} /></button>
        </div>
      ))}
    </div>
  );
}
