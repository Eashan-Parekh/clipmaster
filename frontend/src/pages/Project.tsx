import { ArrowLeft, Trash2 } from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";
import { flushSync } from "react-dom";
import { Link, useLoaderData, useNavigate } from "react-router-dom";
import { api, type Job } from "../api";
import { cx, day, named, plural, report, span, transition, usePoll } from "../lib";
import { Brief } from "../project/Brief";
import { Clips } from "../project/Clips";
import { Screening } from "../project/Screening";
import { Timeline } from "../project/Timeline";
import { Working } from "../project/Working";
import { Alert, Button, Confirm, State } from "../ui";

export function Project() {
  const loaded = useLoaderData() as Job;
  return <ProjectView key={loaded.id} initial={loaded} />;
}

type Tab = "clips" | "brief";
export type Update = (action: () => Promise<Job>) => Promise<boolean>;

function ProjectView({ initial }: { initial: Job }) {
  const navigate = useNavigate();
  const [job, setJob] = useState(initial);
  const [tab, setTab] = useState<Tab>(initial.clips.length ? "clips" : "brief");
  const [open, setOpen] = useState<string | null>(null);
  const [morph, setMorph] = useState<string | null>(null);
  const [deleting, setDeleting] = useState(false);
  const current = useRef(initial);
  const version = useRef(0);

  /** Layout changes (a new status, the first clips) animate; routine progress updates just appear. */
  const apply = useCallback((next: Job) => {
    const before = current.current;
    current.current = next;
    const reshaped = before.status !== next.status || before.clips.length !== next.clips.length;
    const change = () => {
      setJob(next);
      const busy = (j: Job) => j.status === "running" || j.status === "queued";
      // Starting a run, or getting the first clips, brings the clips forward.
      if ((!busy(before) && busy(next)) || (!before.clips.length && next.clips.length)) setTab("clips");
    };
    if (reshaped) transition(change); else change();
  }, []);

  const update: Update = useCallback(async (action) => {
    version.current++;
    try { apply(await action()); version.current++; return true; }
    catch (error) { report(error); return false; }
  }, [apply]);

  const working = job.status === "running" || job.status === "queued";
  const moving = working || job.clips.some((c) => c.status === "rendering" || Object.values(c.posts).some((p) => p.status === "queued" || p.status === "posting"));
  const fast = working || job.clips.some((c) => c.status === "rendering");
  usePoll(async () => {
    const ticket = version.current;
    const next = await api.job(job.id);
    if (ticket === version.current) apply(next); // an edit made meanwhile wins over this older answer
  }, fast ? 1200 : 5000, moving);

  useEffect(() => { document.title = `${job.name} · ClipMaster`; }, [job.name]);

  // The poster that was clicked and the player share one name, so one grows into the other.
  const show = (id: string) => {
    if (!job.clips.some((c) => c.id === id && c.status === "ready")) return;
    flushSync(() => setMorph(id)); // name the poster before the browser takes its "before" picture
    transition(() => setOpen(id), "screen");
  };
  const step = (id: string, direction: "next" | "previous") => transition(() => { setOpen(id); setMorph(id); }, direction);
  const close = () => transition(() => setOpen(null), "screen");

  const clips = job.clips.filter((c) => c.status === "ready");

  return (
    <div className="page">
      <div className="project-head">
        <Link to="/" viewTransition className="back"><ArrowLeft size={16} aria-hidden />Projects</Link>
        <div className="project-title">
          <h1 style={named(`title-${job.id}`, "title")}>{job.name}</h1>
          {!working && <Button tone="quiet" small onClick={() => setDeleting(true)}><Trash2 size={14} aria-hidden />Delete</Button>}
        </div>
        <p className="meta">
          <State status={job.status} />
          <span>{day(job.created_at)}</span>
          {job.source && <span>{job.source.name}</span>}
          {job.source && <span>{span(job.source.duration)}, {job.source.width}×{job.source.height}</span>}
          {job.took_seconds && !working ? <span>made in {span(job.took_seconds)}</span> : null}
        </p>
      </div>

      {job.error && !working && <Alert>{job.error}</Alert>}
      {working && <Working job={job} onCancel={() => void update(() => api.cancel(job.id))} />}
      {job.source && (working || job.clips.length > 0) && <Timeline job={job} onOpen={show} />}

      <div className="sections" role="tablist" aria-label="Project">
        {([["clips", job.clips.length ? `Clips (${job.clips.length})` : "Clips"], ["brief", "Brief and settings"]] as [Tab, string][]).map(([key, label]) => (
          <button key={key} type="button" role="tab" aria-selected={tab === key} className={cx("section-tab", tab === key && "on")}
            onClick={() => tab !== key && transition(() => setTab(key), key === "brief" ? "next" : "previous")}>
            {label}{tab === key && <span className="section-line" />}
          </button>
        ))}
      </div>

      <div className="section-body">
        {/* Kept mounted so unsaved typing survives a look at the clips. */}
        <div hidden={tab !== "brief"}><Brief job={job} locked={working} update={update} /></div>
        {tab === "clips" && (job.clips.length
          ? <Clips job={job} morph={open ? null : morph} onOpen={show} update={update} />
          : <div className="nothing">
              <h2>{working ? "Clips appear here as they're made" : "No clips yet"}</h2>
              <p>{working ? "The first one usually shows up about halfway through." : job.source ? "Check the brief, then make the clips." : "Add a video under Brief and settings."}</p>
              {!working && <Button tone="solid" onClick={() => transition(() => setTab("brief"), "next")}>Go to the brief</Button>}
            </div>)}
      </div>

      <Screening job={job} clip={clips.find((c) => c.id === open) ?? null} clips={clips} update={update} onStep={step} onClose={close} />

      <Confirm open={deleting} title={`Delete ${job.name}?`} action="Delete project" onClose={() => setDeleting(false)}
        onConfirm={() => void api.remove(job.id).then(() => navigate("/", { viewTransition: true })).catch(report)}>
        This removes {job.clips.length ? plural(job.clips.length, "clip") : "the project"}, the transcript and these settings.
        {job.source && !job.source.copied ? " Your original video file stays where it is." : " The copy of the video ClipMaster made is removed too."}
        {" "}Anything already posted stays online.
      </Confirm>
    </div>
  );
}
