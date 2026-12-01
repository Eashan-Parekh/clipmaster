import { ArrowRight, Upload } from "lucide-react";
import { useEffect, useRef, useState, type DragEvent, type FormEvent } from "react";
import { Link, useLoaderData, useNavigate, useRevalidator } from "react-router-dom";
import { api, uploadVideo, type JobSummary } from "../api";
import { cx, day, named, plural, report, span, usePoll } from "../lib";
import { Button, Meter, State } from "../ui";

export function Projects() {
  const jobs = useLoaderData() as JobSummary[];
  const { revalidate } = useRevalidator();
  const active = jobs.some((j) => j.status === "running" || j.status === "queued");
  usePoll(async () => revalidate(), 2000, active);
  useEffect(() => { document.title = "ClipMaster"; }, []);

  return (
    <div className="page">
      <Intake />
      <div className="list-head">
        <h2>Projects</h2>
        {jobs.length > 0 && <span className="mono">{jobs.length}</span>}
      </div>
      {jobs.length === 0 ? (
        <ol className="how">
          <li><b>Add one long video.</b> A podcast, a stream, a lecture, a match: any length.</li>
          <li><b>Paste the brief.</b> What to look for, and the tags every post must carry.</li>
          <li><b>Review the clips.</b> Vertical, captioned and titled, ready to download or post.</li>
        </ol>
      ) : (
        <ul className="projects">
          {jobs.map((job) => <Row key={job.id} job={job} />)}
        </ul>
      )}
    </div>
  );
}

function Row({ job }: { job: JobSummary }) {
  const working = job.status === "running" || job.status === "queued";
  const shown = job.thumbs.slice(0, 7);
  const more = job.clip_count - shown.length;
  return (
    <li style={named(`row-${job.id}`, "row")}>
      <Link to={`/projects/${job.id}`} viewTransition className="project">
        <div className="project-text">
          <h3 style={named(`title-${job.id}`, "title")}>{job.name}</h3>
          <p className="meta">
            <State status={job.status} />
            <span>{day(job.created_at)}</span>
            {job.source && <span>{span(job.source.duration)} of video</span>}
            {job.clip_count > 0 && <span>{plural(job.clip_count, "clip")}</span>}
            {job.posted_count > 0 && <span>{plural(job.posted_count, "post")}</span>}
          </p>
          {working && (
            <div className="project-progress">
              <Meter value={job.progress} label={job.stage ?? "Working"} />
              <span>{job.stage ?? "Starting"}</span>
            </div>
          )}
          {job.error && !working && <p className="project-error">{job.error}</p>}
        </div>
        <div className="strip" aria-hidden>
          {shown.map((t) => (
            <img key={t.id} src={api.thumbUrl(job.id, t.id, t.rendered_at)} alt="" loading="lazy" style={named(`clip-${job.id}-${t.id}`, "poster")} />
          ))}
          {shown.length === 0 && Array.from({ length: 7 }, (_, i) => <span key={i} className="strip-blank" />)}
          {more > 0 && <span className="strip-more mono">+{more}</span>}
        </div>
        <ArrowRight className="project-go" size={20} aria-hidden />
      </Link>
    </li>
  );
}

const nameFrom = (file: string) => file.replace(/\.[^.]+$/, "").replace(/[_-]+/g, " ").trim().slice(0, 120) || "New project";

/** Starting a project is giving it a video, so the home page does exactly that. */
function Intake() {
  const navigate = useNavigate();
  const input = useRef<HTMLInputElement>(null);
  const [path, setPath] = useState("");
  const [over, setOver] = useState(false);
  const [busy, setBusy] = useState<{ label: string; value: number | null } | null>(null);

  const open = async (name: string, attach: (id: string) => Promise<unknown>) => {
    let id = "";
    try {
      id = (await api.create(name)).id;
      await attach(id);
      navigate(`/projects/${id}`, { viewTransition: true });
    } catch (error) {
      if (id) await api.remove(id).catch(() => {}); // don't leave an empty project behind
      report(error);
      setBusy(null);
    }
  };
  const fromPath = (event: FormEvent) => {
    event.preventDefault();
    const clean = path.trim().replace(/^['"]|['"]$/g, "");
    if (!clean) return;
    setBusy({ label: "Reading the video", value: null });
    void open(nameFrom(clean.split("/").pop() ?? ""), (id) => api.sourcePath(id, clean));
  };
  const fromFile = (file?: File) => {
    if (!file || busy) return;
    setBusy({ label: `Copying ${file.name}`, value: 0 });
    void open(nameFrom(file.name), (id) => uploadVideo(id, file, (value) => setBusy({ label: `Copying ${file.name}`, value })));
  };
  const drop = (event: DragEvent) => { event.preventDefault(); setOver(false); fromFile(event.dataTransfer.files[0]); };

  return (
    <section className={cx("intake", over && "over")} aria-label="New project" onDrop={drop}
      onDragOver={(e) => { e.preventDefault(); setOver(true); }}
      onDragLeave={(e) => { if (!e.currentTarget.contains(e.relatedTarget as Node)) setOver(false); }}>
      <div className="intake-copy">
        <h1>Long video in.<br />Vertical clips out.</h1>
        <p>Drop a video here to start a project. Everything is cut, captioned and titled on this computer.</p>
      </div>
      <div className="intake-actions">
        {busy ? (
          <div className="intake-busy" role="status">
            <span>{busy.label}</span>
            {busy.value === null ? <span className="spinner" aria-hidden /> : <><Meter value={busy.value} label={busy.label} /><b className="mono">{Math.round(busy.value * 100)}%</b></>}
          </div>
        ) : (
          <>
            <Button tone="go" onClick={() => input.current?.click()}><Upload size={16} aria-hidden />Choose a video</Button>
            <form onSubmit={fromPath}>
              <label htmlFor="intake-path">Or paste its path, which skips making a copy</label>
              <div>
                <input id="intake-path" value={path} onChange={(e) => setPath(e.target.value)} placeholder="/Users/you/Movies/episode.mp4" autoComplete="off" spellCheck={false} />
                <Button type="submit" tone="line" disabled={!path.trim()}>Use file</Button>
              </div>
            </form>
          </>
        )}
        <input ref={input} type="file" hidden accept="video/*,.mkv,.ts,.mts,.m2ts,.flv,.wmv" onChange={(e) => { fromFile(e.target.files?.[0]); e.target.value = ""; }} />
      </div>
    </section>
  );
}
