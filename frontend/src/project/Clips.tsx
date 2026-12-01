import { Download, Play, Send } from "lucide-react";
import { useRef, useState } from "react";
import { api, PLATFORM_LABEL, type Clip, type Job, type Platform } from "../api";
import { cx, named, notify, plural, timecode, transition } from "../lib";
import type { Update } from "../pages/Project";
import { Button, Segmented } from "../ui";

type Filter = "all" | "unposted" | "posted" | "skipped";
type Order = "timeline" | "score";

const posted = (c: Clip) => Object.values(c.posts).some((p) => p.status === "posted");
const FILTERS: Record<Filter, (c: Clip) => boolean> = {
  all: () => true, unposted: (c) => !c.skipped && !posted(c), posted, skipped: (c) => c.skipped,
};
const LABELS: Record<Filter, string> = { all: "All", unposted: "To post", posted: "Posted", skipped: "Skipped" };

export function Clips({ job, morph, onOpen, update }: { job: Job; morph: string | null; onOpen: (id: string) => void; update: Update }) {
  const [filter, setFilter] = useState<Filter>("all");
  const [order, setOrder] = useState<Order>("timeline");
  const shown = job.clips.filter(FILTERS[filter]).sort((a, b) => (order === "score" ? b.score - a.score : a.start - b.start));
  const auto = job.options.platforms.filter((p) => p !== "tiktok");
  const ready = job.clips.filter((c) => c.status === "ready" && !c.skipped).length;

  const postAll = async () => {
    if (await update(() => api.post(job.id, auto))) notify(`Queued for ${auto.map((p) => PLATFORM_LABEL[p]).join(" and ")}.${auto.includes("youtube") ? " Public uploads wait for your approval." : ""}`);
  };

  return (
    <>
      <div className="toolbar">
        <Segmented label="Show" value={filter} onChange={(v) => transition(() => setFilter(v))}
          options={(Object.keys(FILTERS) as Filter[]).map((f) => ({ value: f, label: <>{LABELS[f]} <span className="mono">{job.clips.filter(FILTERS[f]).length}</span></> }))} />
        <Segmented label="Order" value={order} onChange={(v) => transition(() => setOrder(v))}
          options={[{ value: "timeline", label: "In video order" }, { value: "score", label: "Strongest first" }]} />
        <div className="toolbar-end">
          <a className="btn btn-line" href={api.captionsUrl(job.id)}><Download size={15} aria-hidden />Captions file</a>
          {auto.length > 0 && <Button tone="go" disabled={!ready} onClick={() => void postAll()}>
            <Send size={15} aria-hidden />Post all to {auto.map((p) => PLATFORM_LABEL[p]).join(" + ")}</Button>}
        </div>
      </div>
      {shown.length ? (
        <ul className="grid">
          {shown.map((clip, i) => <Card key={clip.id} job={job} clip={clip} index={i} morph={morph === clip.id} onOpen={onOpen} update={update} />)}
        </ul>
      ) : <div className="nothing"><h2>Nothing {LABELS[filter].toLowerCase()}</h2><p>{plural(job.clips.length, "clip")} in this project.</p></div>}
    </>
  );
}

function Card({ job, clip, index, morph, onOpen, update }: { job: Job; clip: Clip; index: number; morph: boolean; onOpen: (id: string) => void; update: Update }) {
  const [preview, setPreview] = useState(false);
  const wait = useRef<number>(0);
  const ready = clip.status === "ready";
  const posts = Object.entries(clip.posts) as [Platform, NonNullable<Clip["posts"][Platform]>][];
  const start = () => { if (ready) wait.current = window.setTimeout(() => setPreview(true), 350); };
  const stop = () => { clearTimeout(wait.current); setPreview(false); };
  const name = morph ? "screen" : `clip-${job.id}-${clip.id}`;

  return (
    <li className={cx("card", clip.skipped && "card-skipped")} style={{ animationDelay: `${Math.min(index * 30, 450)}ms` }}>
      <button type="button" className="poster" style={named(name, morph ? undefined : "poster")} disabled={!ready}
        aria-label={`Open clip ${clip.index}: ${clip.title ?? ""}`} onClick={() => { stop(); onOpen(clip.id); }} onMouseEnter={start} onMouseLeave={stop}>
        {clip.thumb ? <img src={api.thumbUrl(job.id, clip.id, clip.rendered_at)} alt="" loading="lazy" />
          : <span className="poster-wait">{clip.status === "failed" ? clip.error ?? "This clip didn't render." : clip.status === "rendering" ? "Rendering" : "Waiting its turn"}</span>}
        {preview && <video src={api.videoUrl(job.id, clip.id, clip.rendered_at)} muted autoPlay loop playsInline />}
        {clip.status === "rendering" && <span className="poster-busy" />}
        {ready && <span className="poster-play"><Play size={20} aria-hidden /></span>}
        {ready && <span className="poster-length mono">{timecode(clip.duration)}</span>}
        <span className="poster-score mono" title="Strength of the moment, out of 100">{Math.round(clip.score)}</span>
      </button>
      <h3>{clip.title || `Clip ${clip.index}`}</h3>
      <p className="card-meta"><span className="mono">{timecode(clip.start)}</span>
        {posts.map(([platform, p]) => <span key={platform} className={cx("chip", `chip-${p.status}`)}>{PLATFORM_LABEL[platform]} {p.status === "approval" ? "needs approval" : p.status}</span>)}
      </p>
      <button type="button" className="card-skip" onClick={() => void update(() => api.edit(job.id, clip.id, { skipped: !clip.skipped }))}>
        {clip.skipped ? "Include again" : "Skip"}
      </button>
    </li>
  );
}
