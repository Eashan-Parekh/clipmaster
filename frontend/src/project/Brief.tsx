import { FileText, Upload, X } from "lucide-react";
import { useRef, useState, type FormEvent } from "react";
import { api, PLATFORM_LABEL, PLATFORMS, uploadReference, uploadVideo, type Job, type JobOptions, type Platform } from "../api";
import { notify, plural, size, span } from "../lib";
import type { Update } from "../pages/Project";
import { Button, Meter, Segmented, Toggle } from "../ui";

const EVERY = [
  { value: 30, label: "30s" }, { value: 60, label: "1m" }, { value: 90, label: "1½m" },
  { value: 120, label: "2m" }, { value: 150, label: "2½m" }, { value: 180, label: "3m" },
];
const tagsIn = (text: string, pattern: RegExp) => [...new Set([...text.matchAll(pattern)].map((m) => m[1].replace(/\.$/, "")))];

export function Brief({ job, locked, update }: { job: Job; locked: boolean; update: Update }) {
  const [name, setName] = useState(job.name);
  const [brief, setBrief] = useState(job.brief);
  const [options, setOptions] = useState<JobOptions>({ ...job.options, seconds_per_clip: job.options.seconds_per_clip ?? 150 });
  const [path, setPath] = useState("");
  const [upload, setUpload] = useState<number | null>(null);
  const [busy, setBusy] = useState(false);
  const video = useRef<HTMLInputElement>(null);
  const reference = useRef<HTMLInputElement>(null);
  const set = <K extends keyof JobOptions>(key: K, value: JobOptions[K]) => setOptions((o) => ({ ...o, [key]: value }));

  // Mirrors the backend: equal slots of at most 165 seconds, one clip each.
  const expected = job.source ? Math.max(1, Math.ceil(job.source.duration / Math.min(options.seconds_per_clip, 165) - 1e-6)) : null;
  const rerun = job.clips.length > 0 || job.status === "ready";
  const hashtags = tagsIn(brief, /(?<![\w#])#([A-Za-z0-9_]{2,60})/g);
  const mentions = tagsIn(brief, /(?<![\w@])@([A-Za-z0-9_.]{2,30})/g);

  const act = async (action: () => Promise<Job>) => { setBusy(true); const ok = await update(action); setBusy(false); return ok; };
  const save = () => api.update(job.id, { name, brief, options });
  const usePath = (event: FormEvent) => {
    event.preventDefault();
    if (path.trim()) void act(async () => { await save(); return api.sourcePath(job.id, path); }).then((ok) => ok && setPath(""));
  };
  const useUpload = (file?: File) => file && void act(async () => {
    await save();
    setUpload(0);
    try { return await uploadVideo(job.id, file, setUpload); } finally { setUpload(null); }
  });
  const addReferences = (files: File[]) => files.length && void act(async () => {
    let latest = job;
    for (const file of files) latest = await uploadReference(job.id, file);
    return latest;
  });
  const togglePlatform = (p: Platform) => set("platforms", options.platforms.includes(p) ? options.platforms.filter((x) => x !== p) : [...options.platforms, p]);

  return (
    <fieldset className="brief" disabled={locked}>
      {locked && <p className="brief-locked">These are locked while the clips are being made.</p>}
      <div className="brief-main">
        <label>Project name<input value={name} maxLength={120} onChange={(e) => setName(e.target.value)} /></label>

        <div className="field">
          <span className="field-name">Video</span>
          {job.source ? (
            <p className="source"><b>{job.source.name}</b>
              <span>{span(job.source.duration)} · {job.source.width}×{job.source.height} · {job.source.copied ? "copied into ClipMaster" : "used where it is"}</span>
            </p>
          ) : <p className="hint">No video yet.</p>}
          <form onSubmit={usePath} className="inline">
            <input aria-label="Video file path" value={path} onChange={(e) => setPath(e.target.value)} placeholder={job.source ? "Paste a path to swap the video" : "/Users/you/Movies/episode.mp4"} spellCheck={false} />
            <Button type="submit" disabled={busy || !path.trim()}>Use file</Button>
            <Button disabled={busy} onClick={() => video.current?.click()}><Upload size={15} aria-hidden />Upload</Button>
          </form>
          <input ref={video} type="file" hidden accept="video/*,.mkv,.ts,.mts,.m2ts,.flv,.wmv" onChange={(e) => useUpload(e.target.files?.[0])} />
          {upload !== null && <div className="upload"><Meter value={upload} label="Uploading" /><span className="mono">{Math.round(upload * 100)}%</span></div>}
          <span className="hint">In Finder, right-click the file, hold Option, and choose Copy as Pathname.{job.source && !job.source.copied ? "" : job.source ? ` The copy takes disk space.` : ""}</span>
        </div>

        <label>Brief
          <textarea rows={9} value={brief} maxLength={20000} onChange={(e) => setBrief(e.target.value)}
            placeholder="What should the clips be about? Paste the campaign's rules, tone, and the #hashtags and @accounts every post must include." />
        </label>
        <div className="detected">
          {hashtags.length + mentions.length > 0 ? (
            <>
              <span>Added to every post</span>
              {hashtags.map((t) => <b key={`#${t}`}>#{t}</b>)}
              {mentions.map((m) => <b key={`@${m}`}>@{m}</b>)}
            </>
          ) : <span>Any #hashtag or @account you write above is added to every post.</span>}
        </div>

        <div className="field">
          <span className="field-name">Reference files</span>
          <ul className="references">
            {job.references.map((r) => (
              <li key={r}><FileText size={14} aria-hidden />{r}
                <button type="button" className="icon" aria-label={`Remove ${r}`} onClick={() => void act(() => api.removeReference(job.id, r))}><X size={13} /></button>
              </li>
            ))}
            <li><Button small tone="line" disabled={busy} onClick={() => reference.current?.click()}><Upload size={13} aria-hidden />Add files</Button></li>
          </ul>
          <input ref={reference} type="file" multiple hidden onChange={(e) => { addReferences(Array.from(e.target.files ?? [])); e.target.value = ""; }} />
          <span className="hint">Text files (.txt, .md, .json, .csv) are read along with the brief. Others are just kept with the project.</span>
        </div>
      </div>

      <div className="brief-side">
        <div className="field">
          <span className="field-name">At least one clip every</span>
          <Segmented label="At least one clip every" value={options.seconds_per_clip} options={EVERY} onChange={(v) => set("seconds_per_clip", v)} />
          {expected !== null && (
            <div className="yield">
              <b className="mono">{expected}</b>
              <span>{expected === 1 ? "clip" : "clips"} from this video, using about {size((job.source!.duration * 32_000) + expected * 35e6)} of disk</span>
            </div>
          )}
        </div>
        <div className="pair">
          <label>Shortest clip, seconds<input type="number" className="mono" min={5} max={170} value={options.min_seconds} onChange={(e) => set("min_seconds", e.target.valueAsNumber || 5)} /></label>
          <label>Longest clip, seconds<input type="number" className="mono" min={10} max={180} value={options.max_seconds} onChange={(e) => set("max_seconds", e.target.valueAsNumber || 60)} /></label>
        </div>
        <div className="field">
          <span className="field-name">Posting to</span>
          <div className="platforms">
            {PLATFORMS.map((p) => (
              <button key={p} type="button" aria-pressed={options.platforms.includes(p)} onClick={() => togglePlatform(p)}>{PLATFORM_LABEL[p]}</button>
            ))}
          </div>
          {options.platforms.includes("tiktok") && <span className="hint">TikTok is posted by you: download the clip and copy its caption.</span>}
        </div>
        <Toggle checked={options.auto_post} onChange={(v) => set("auto_post", v)} label="Post automatically" help="Instagram and YouTube, as soon as clips are ready. Public YouTube videos still wait for your approval." />
        <label>Minutes between posts
          <input type="number" className="mono" min={0} max={1440} value={options.post_interval_minutes} onChange={(e) => set("post_interval_minutes", Number.isNaN(e.target.valueAsNumber) ? 0 : e.target.valueAsNumber)} />
          <span className="hint">0 sends everything at once.</span>
        </label>
      </div>

      <div className="brief-bar" hidden={locked}>
        <span>{rerun ? `Making clips again reuses the transcript${job.clips.length ? ` and replaces the ${plural(job.clips.length, "clip")} here` : ""}.` : job.source ? "Ready when you are." : "Add a video to continue."}</span>
        <Button disabled={busy} onClick={() => void act(save).then((ok) => ok && notify("Saved."))}>Save</Button>
        <Button tone="go" disabled={busy || !job.source} onClick={() => void act(async () => { await save(); return api.start(job.id); })}>{rerun ? "Make clips again" : "Make clips"}</Button>
      </div>
    </fieldset>
  );
}
