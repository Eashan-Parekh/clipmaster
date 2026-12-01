import { ChevronLeft, ChevronRight, Copy, Download, X } from "lucide-react";
import { useEffect, useLayoutEffect, useRef, useState, type FormEvent } from "react";
import { Link } from "react-router-dom";
import { api, PLATFORM_LABEL, PLATFORMS, postText, type Clip, type Job, type Platform, type PostState } from "../api";
import { hour, named, notify, report, timecode } from "../lib";
import type { Update } from "../pages/Project";
import { Button } from "../ui";

interface Props {
  job: Job; clip: Clip | null; clips: Clip[]; update: Update;
  onStep: (id: string, direction: "next" | "previous") => void; onClose: () => void;
}

/** One clip, full screen: watch it, fix its words, send it out. Arrow keys move between clips. */
export function Screening(props: Props) {
  const ref = useRef<HTMLDialogElement>(null);
  const showing = props.clip !== null;
  useLayoutEffect(() => {
    const dialog = ref.current;
    if (showing && !dialog?.open) dialog?.showModal();
    if (!showing && dialog?.open) dialog.close();
  }, [showing]);
  return (
    <dialog ref={ref} className="screening" aria-label="Clip" onCancel={(e) => { e.preventDefault(); props.onClose(); }}>
      {props.clip && <Room {...props} clip={props.clip} />}
    </dialog>
  );
}

const words = (c: Clip) => ({ title: c.title ?? "", hook: c.hook ?? "", caption: c.caption ?? "", tags: (c.hashtags ?? []).map((t) => `#${t}`).join(" ") });

function Room({ job, clip, clips, update, onStep, onClose }: Props & { clip: Clip }) {
  const index = clips.findIndex((c) => c.id === clip.id);
  const previous = clips[index - 1];
  const next = clips[index + 1];
  const [form, setForm] = useState(() => words(clip));
  const [saving, setSaving] = useState(false);
  const saved = words(clip);
  const dirty = (Object.keys(form) as (keyof typeof form)[]).some((k) => form[k] !== saved[k]);
  useEffect(() => setForm(words(clip)), [clip.id]); // eslint-disable-line react-hooks/exhaustive-deps

  const save = async (event?: FormEvent) => {
    event?.preventDefault();
    setSaving(true);
    const { tags, ...rest } = form;
    const ok = await update(() => api.edit(job.id, clip.id, { ...rest, hashtags: tags.split(/[\s,]+/).filter(Boolean) }));
    setSaving(false);
    if (ok) notify(form.hook !== saved.hook ? "Saved. Re-rendering with the new headline." : "Saved.");
    return ok;
  };
  const leave = async (go: () => void) => { if (!dirty || (await save())) go(); };

  useEffect(() => {
    const keys = (event: KeyboardEvent) => {
      if ((event.target as HTMLElement).closest("input, textarea, video")) return;
      if (event.key === "ArrowLeft" && previous) void leave(() => onStep(previous.id, "previous"));
      if (event.key === "ArrowRight" && next) void leave(() => onStep(next.id, "next"));
    };
    window.addEventListener("keydown", keys);
    return () => window.removeEventListener("keydown", keys);
  });

  const copy = async (platform: Platform) => {
    try { await navigator.clipboard.writeText(postText(clip, platform)); notify(`${PLATFORM_LABEL[platform]} caption copied.`); }
    catch { report(new Error("Couldn't copy. Select the caption text instead.")); }
  };
  const field = (key: keyof typeof form) => ({ value: form[key], onChange: (e: { target: { value: string } }) => setForm((f) => ({ ...f, [key]: e.target.value })) });

  return (
    <div className="room">
      <div className="stage">
        <div className="stage-bar">
          <span className="mono">Clip {index + 1} of {clips.length}</span>
          <button type="button" className="round" aria-label="Close" autoFocus onClick={() => void leave(onClose)}><X size={18} /></button>
        </div>
        <button type="button" className="round" aria-label="Previous clip" disabled={!previous} onClick={() => previous && void leave(() => onStep(previous.id, "previous"))}><ChevronLeft size={20} /></button>
        <div className="player" style={named("screen")}>
          <video key={`${clip.id}-${clip.rendered_at}`} src={api.videoUrl(job.id, clip.id, clip.rendered_at)} poster={api.thumbUrl(job.id, clip.id, clip.rendered_at)} controls autoPlay playsInline />
        </div>
        <button type="button" className="round" aria-label="Next clip" disabled={!next} onClick={() => next && void leave(() => onStep(next.id, "next"))}><ChevronRight size={20} /></button>
      </div>

      <aside className="desk">
        <header>
          <div className="score"><b className="mono">{Math.round(clip.score)}</b><span>out of 100</span></div>
          <div>
            <p className="mono">{timecode(clip.start)} to {timecode(clip.end)}</p>
            <p className="hint">{clip.reasons.join(" · ") || "Picked to cover this stretch of the video."}</p>
          </div>
        </header>

        <form onSubmit={save}>
          <label>Title<input maxLength={100} {...field("title")} /></label>
          <label>Headline on the video<input maxLength={60} {...field("hook")} /><span className="hint">Changing this renders the clip again.</span></label>
          <label>Caption<textarea rows={3} maxLength={2000} {...field("caption")} /></label>
          <label>Hashtags<textarea rows={2} {...field("tags")} /></label>
          {(clip.mentions ?? []).length > 0 && <p className="hint">Also tagged: {clip.mentions!.map((m) => `@${m}`).join(" ")}</p>}
          <div className={dirty ? "save on" : "save"}>
            <Button type="submit" tone="solid" disabled={!dirty || saving}>{saving ? "Saving" : "Save changes"}</Button>
            <Button tone="quiet" disabled={!dirty} onClick={() => setForm(saved)}>Undo edits</Button>
          </div>
        </form>

        <section>
          <h3>Send it out</h3>
          <ul className="posting">
            {PLATFORMS.map((p) => <PostRow key={p} platform={p} state={clip.posts[p]} disabled={dirty || clip.skipped}
              onPost={() => void update(async () => { if (clip.posts[p]?.status === "failed") await api.unqueue(job.id, clip.id, p); return api.post(job.id, [p], [clip.id]); })}
              onUndo={() => void update(() => api.unqueue(job.id, clip.id, p))} onCopy={() => void copy(p)} />)}
          </ul>
          {clip.skipped && <p className="hint">This clip is skipped, so it won't be posted.</p>}
          <div className="desk-actions">
            <a className="btn btn-line" href={api.videoUrl(job.id, clip.id, clip.rendered_at, true)}><Download size={15} aria-hidden />Download video</a>
            <Button tone="quiet" onClick={() => void update(() => api.edit(job.id, clip.id, { skipped: !clip.skipped }))}>{clip.skipped ? "Include again" : "Skip this clip"}</Button>
          </div>
        </section>

        <details>
          <summary>What's said</summary>
          <p>{clip.transcript || "No speech in this clip."}</p>
        </details>
      </aside>
    </div>
  );
}

function describe(state?: PostState): string {
  if (!state) return "Not posted";
  if (state.status === "approval") return "Waiting for your approval to publish";
  if (state.status === "queued") return state.error ?? `Queued for ${hour(state.due_at ?? 0)}`;
  if (state.status === "posted") return state.manual ? "Marked as posted" : state.visibility === "private" ? "Posted as private" : "Posted";
  return state.status === "posting" ? "Posting now" : state.error ?? "Failed";
}

function PostRow({ platform, state, disabled, onPost, onUndo, onCopy }: {
  platform: Platform; state?: PostState; disabled: boolean; onPost: () => void; onUndo: () => void; onCopy: () => void;
}) {
  const manual = platform === "tiktok";
  return (
    <li className={state ? `post-${state.status}` : undefined}>
      <span><b>{PLATFORM_LABEL[platform]}</b><span>{describe(state)}</span></span>
      {state?.url && <a href={state.url} target="_blank" rel="noreferrer">View</a>}
      {platform === "youtube" && state && state.status !== "posted" && <Link to="/uploads" viewTransition>{state.status === "approval" ? "Review" : "Details"}</Link>}
      <button type="button" className="icon" aria-label={`Copy ${PLATFORM_LABEL[platform]} caption`} title="Copy caption" onClick={onCopy}><Copy size={14} /></button>
      {state?.status === "queued" || state?.status === "approval" || (manual && state) ? <Button small tone="quiet" onClick={onUndo}>Undo</Button>
        : !state || state.status === "failed" ? <Button small disabled={disabled} onClick={onPost}>{manual ? "Mark posted" : state ? "Try again" : "Post"}</Button> : null}
    </li>
  );
}
