import { ExternalLink, Pencil } from "lucide-react";
import { useEffect, useLayoutEffect, useRef, useState, type FormEvent } from "react";
import { Link, useLoaderData, useRevalidator, useSearchParams } from "react-router-dom";
import { api, type Privacy, type Upload, type UploadDetails, type UploadSettings, type YouTubeStatus } from "../api";
import { cx, day, hour, named, notify, plural, report, size, transition, usePoll } from "../lib";
import { Button, Confirm, Meter, Segmented, Toggle } from "../ui";

export async function loadUploads() {
  const [status, uploads, settings] = await Promise.all([api.youtube.status(), api.youtube.uploads(), api.youtube.settings()]);
  return { status, uploads, settings };
}

const PRIVACY: { value: Privacy; label: string }[] = [
  { value: "private", label: "Private" }, { value: "unlisted", label: "Unlisted" }, { value: "public", label: "Public" },
];
const CATEGORIES: [string, string][] = [
  ["1", "Film and animation"], ["2", "Autos and vehicles"], ["10", "Music"], ["15", "Pets and animals"], ["17", "Sports"],
  ["19", "Travel and events"], ["20", "Gaming"], ["22", "People and blogs"], ["23", "Comedy"], ["24", "Entertainment"],
  ["25", "News and politics"], ["26", "How-to and style"], ["27", "Education"], ["28", "Science and technology"],
];
const later = (u: Upload) => u.next_attempt_at * 1000 > Date.now() + 5000;
const tagList = (text: string) => text.split(",").map((t) => t.trim().replace(/^#/, "")).filter(Boolean);

export function Uploads() {
  const { status, uploads, settings } = useLoaderData() as Awaited<ReturnType<typeof loadUploads>>;
  const { revalidate } = useRevalidator();
  const [params, setParams] = useSearchParams();
  const [editing, setEditing] = useState<Upload | null>(null);

  const waiting = uploads.filter((u) => u.status === "approval");
  const moving = uploads.filter((u) => u.status === "uploading" || u.status === "queued")
    .sort((a, b) => Number(b.status === "uploading") - Number(a.status === "uploading") || a.next_attempt_at - b.next_attempt_at);
  const stopped = uploads.filter((u) => u.status === "failed" || u.status === "cancelled");
  const done = uploads.filter((u) => u.status === "uploaded").sort((a, b) => (b.uploaded_at ?? 0) - (a.uploaded_at ?? 0));

  usePoll(async () => revalidate(), moving.some((u) => u.status === "uploading") ? 1000 : 4000, moving.length > 0);
  useEffect(() => { document.title = "Uploads · ClipMaster"; }, []);
  useEffect(() => {
    if (params.get("youtube") === "connected") { notify("YouTube connected."); setParams({}, { replace: true }); }
  }, [params, setParams]);

  const act = async (action: () => Promise<unknown>, message?: string) => {
    try { await action(); if (message) notify(message); } catch (error) { report(error); }
    revalidate();
  };

  return (
    <div className="page">
      <header className="uploads-head">
        <h1>Uploads</h1>
        <p>Everything headed to YouTube. Nothing is published publicly until you approve it here.</p>
      </header>

      <div className="uploads">
        <div className="uploads-main">
          <Account status={status} act={act} />

          {uploads.length === 0 && (
            <div className="nothing">
              <h2>No uploads yet</h2>
              <p>Open a project and choose a clip, or turn on automatic uploads in the defaults.</p>
              <Link to="/" viewTransition className="btn btn-solid">Go to projects</Link>
            </div>
          )}

          {waiting.length > 0 && <Approvals uploads={waiting} status={status} act={act} onEdit={setEditing} />}

          {moving.length > 0 && (
            <Group title="In progress" count={moving.length}>
              {moving.map((u) => (
                <Row key={u.id} upload={u} actions={<>
                  {u.status === "queued" && later(u) && <Button small onClick={() => void act(() => api.youtube.retry(u.id))}>Upload now</Button>}
                  {u.status === "queued" && <Button small tone="quiet" onClick={() => setEditing(u)}><Pencil size={13} aria-hidden />Edit</Button>}
                  <Button small tone="quiet" onClick={() => void act(() => api.youtube.cancel(u.id), "Upload cancelled.")}>Cancel</Button>
                </>}>
                  {u.status === "uploading" ? (
                    <div className="upload-progress">
                      <Meter value={u.bytes_total ? u.bytes_sent / u.bytes_total : 0} label={`Uploading ${u.title}`} />
                      <span className="mono">{size(u.bytes_sent)} of {size(u.bytes_total)}</span>
                    </div>
                  ) : (
                    <p className={cx("upload-note", u.error && "warn")}>
                      {u.error ? `${u.error} ` : ""}
                      {later(u) ? `${u.error ? "Next try" : "Scheduled for"} ${day(u.next_attempt_at)} at ${hour(u.next_attempt_at)}.` : "Starting shortly."}
                    </p>
                  )}
                </Row>
              ))}
            </Group>
          )}

          {stopped.length > 0 && (
            <Group title="Stopped" count={stopped.length}>
              {stopped.map((u) => (
                <Row key={u.id} upload={u} actions={<>
                  <Button small onClick={() => void act(() => api.youtube.retry(u.id))}>Try again</Button>
                  <Button small tone="quiet" onClick={() => setEditing(u)}><Pencil size={13} aria-hidden />Edit</Button>
                  <Button small tone="quiet" onClick={() => void act(() => api.youtube.remove(u.id))}>Remove</Button>
                </>}>
                  <p className={cx("upload-note", u.status === "failed" && "bad")}>{u.status === "failed" ? u.error : u.error ?? "Cancelled."}</p>
                </Row>
              ))}
            </Group>
          )}

          {done.length > 0 && (
            <Group title="On YouTube" count={done.length}>
              {done.map((u) => (
                <Row key={u.id} upload={u} actions={<>
                  <a className="btn btn-line btn-small" href={u.video_url!} target="_blank" rel="noreferrer"><ExternalLink size={13} aria-hidden />Watch</a>
                  <a className="btn btn-quiet btn-small" href={`https://studio.youtube.com/video/${u.video_id}/edit`} target="_blank" rel="noreferrer">Studio</a>
                </>}>
                  <p className="upload-note">
                    <span className="mono">{u.video_id}</span> · {u.actual_privacy ?? u.privacy}
                    {u.uploaded_at ? ` · ${day(u.uploaded_at)} at ${hour(u.uploaded_at)}` : ""}{u.channel_title ? ` · ${u.channel_title}` : ""}
                    {u.actual_privacy && u.actual_privacy !== u.privacy ? `. You asked for ${u.privacy}; check YouTube Studio.` : ""}
                  </p>
                </Row>
              ))}
            </Group>
          )}
        </div>

        <Defaults initial={settings} />
      </div>

      <EditUpload upload={editing} onClose={() => setEditing(null)}
        onSave={async (id, body) => { try { await api.youtube.edit(id, body); notify("Saved."); setEditing(null); } catch (e) { report(e); } revalidate(); }} />
    </div>
  );
}

type Act = (action: () => Promise<unknown>, message?: string) => Promise<void>;

function Account({ status, act }: { status: YouTubeStatus; act: Act }) {
  const [leaving, setLeaving] = useState(false);
  return (
    <section className={cx("account", status.connected && "on")} aria-label="YouTube account">
      <div>
        <h2>{status.connected ? status.channel?.title ?? "YouTube connected" : status.needs_reconnect ? "Connect YouTube again" : "Connect your YouTube channel"}</h2>
        <p>
          {status.connected ? <>Uploads go to this channel. The sign-in is kept in {status.token_storage === "keychain" ? "your Mac's Keychain" : "a private file on this computer"}.</>
            : status.needs_reconnect ? "Google ended the previous access. Queued uploads are waiting."
            : status.configured ? "You'll sign in on Google's own page. ClipMaster asks to upload videos and to read your channel name."
            : <>First add <code>YOUTUBE_CLIENT_ID</code> and <code>YOUTUBE_CLIENT_SECRET</code> to the <code>.env</code> file and restart. The README shows where to get them.</>}
        </p>
      </div>
      {status.connected ? <Button onClick={() => setLeaving(true)}>Disconnect</Button>
        : status.configured ? <a className="btn btn-go" href="/api/youtube/connect">Connect YouTube</a> : null}
      <Confirm open={leaving} title="Disconnect YouTube?" action="Disconnect" keep="Stay connected" onClose={() => setLeaving(false)}
        onConfirm={() => void act(async () => {
          const { revoked } = await api.youtube.disconnect();
          notify(revoked ? "Disconnected, and Google revoked the access." : "Disconnected here. Also remove ClipMaster in your Google account's permissions.");
        })}>
        ClipMaster forgets the sign-in and asks Google to revoke it. Queued uploads wait, and videos already on YouTube stay there.
      </Confirm>
    </section>
  );
}

function Group({ title, count, children }: { title: string; count: number; children: React.ReactNode }) {
  return (
    <section className="group">
      <h2>{title} <span className="mono">{count}</span></h2>
      <ul>{children}</ul>
    </section>
  );
}

function Row({ upload: u, actions, children, lead }: { upload: Upload; actions: React.ReactNode; children?: React.ReactNode; lead?: React.ReactNode }) {
  return (
    <li className="upload-row" style={named(`upload-${u.id}`, "row")}>
      {lead}
      <img src={api.thumbUrl(u.job_id, u.clip_id)} alt="" loading="lazy" onError={(e) => (e.currentTarget.style.visibility = "hidden")} />
      <div className="upload-text">
        <h3>{u.title}</h3>
        <p className="meta">
          <span className={cx("chip", `privacy-${u.privacy}`)}>{u.privacy}</span>
          <Link to={`/projects/${u.job_id}`} viewTransition>{u.job_name}</Link>
          <span>clip {u.clip_index}</span>
        </p>
        {children}
      </div>
      <div className="upload-actions">{actions}</div>
    </li>
  );
}

/** Public uploads stop here. The person sees what will be published, and where, before saying yes. */
function Approvals({ uploads, status, act, onEdit }: { uploads: Upload[]; status: YouTubeStatus; act: Act; onEdit: (u: Upload) => void }) {
  const [picked, setPicked] = useState<Set<string>>(new Set()); // nothing is ticked for you
  const [asking, setAsking] = useState(false);
  const chosen = uploads.filter((u) => picked.has(u.id));
  const toggle = (id: string) => setPicked((old) => { const next = new Set(old); if (!next.delete(id)) next.add(id); return next; });
  const channel = status.channel?.title ?? "your channel";

  return (
    <section className="group approvals">
      <h2>Waiting for your approval <span className="mono">{uploads.length}</span></h2>
      <div className="approvals-bar">
        <label><input type="checkbox" checked={chosen.length === uploads.length}
          onChange={(e) => setPicked(new Set(e.target.checked ? uploads.map((u) => u.id) : []))} />Select all</label>
        <Button tone="quiet" small disabled={!chosen.length}
          onClick={() => void act(async () => { for (const u of chosen) await api.youtube.edit(u.id, { privacy: "private" }); setPicked(new Set()); }, "Set to private. They'll upload without being published.")}>
          Upload as private instead
        </Button>
        <Button tone="go" disabled={!chosen.length || !status.connected} onClick={() => setAsking(true)}>
          Review and publish {chosen.length || ""}
        </Button>
      </div>
      {!status.connected && <p className="upload-note warn">Connect YouTube before approving, so you know which channel they'll go to.</p>}
      <ul>
        {uploads.map((u) => (
          <Row key={u.id} upload={u} lead={<input type="checkbox" aria-label={`Select ${u.title}`} checked={picked.has(u.id)} onChange={() => toggle(u.id)} />}
            actions={<>
              <Button small tone="quiet" onClick={() => onEdit(u)}><Pencil size={13} aria-hidden />Edit</Button>
              <Button small tone="quiet" onClick={() => void act(() => api.youtube.cancel(u.id), "Upload cancelled.")}>Cancel</Button>
            </>}>
            <details><summary>Description and tags</summary><p>{u.description}</p><p>{u.tags.join(", ")}</p></details>
          </Row>
        ))}
      </ul>
      <Confirm open={asking} tone="go" keep="Not yet" title={`Publish ${plural(chosen.length, "video")} publicly?`}
        action={`Publish to ${channel}`} onClose={() => setAsking(false)}
        onConfirm={() => void act(async () => { await api.youtube.approve(chosen.map((u) => u.id)); setPicked(new Set()); }, "Approved. Uploading in turn.")}>
        <p>Anyone will be able to watch {chosen.length === 1 ? "this video" : "these videos"} on <b>{channel}</b>:</p>
        <ol className="publish-list">{chosen.map((u) => <li key={u.id}>{u.title}</li>)}</ol>
        {chosen.some((u) => u.notify_subscribers) && <p>Subscribers will be notified.</p>}
      </Confirm>
    </section>
  );
}

function Choices({ value, set }: { value: Pick<UploadDetails, "privacy" | "category_id" | "made_for_kids" | "notify_subscribers">; set: (change: Partial<UploadDetails>) => void }) {
  return (
    <>
      <div className="field">
        <span className="field-name">Privacy</span>
        <Segmented label="Privacy" value={value.privacy} options={PRIVACY} onChange={(privacy) => set({ privacy })} />
        {value.privacy === "public" && <span className="hint">Public uploads always wait for your approval first.</span>}
      </div>
      <label>Category
        <select value={value.category_id} onChange={(e) => set({ category_id: e.target.value })}>
          {CATEGORIES.map(([id, name]) => <option key={id} value={id}>{name}</option>)}
        </select>
      </label>
      <Toggle checked={value.made_for_kids} onChange={(made_for_kids) => set({ made_for_kids })} label="Made for kids" help="YouTube requires an honest answer, by law in some places." />
      <Toggle checked={value.notify_subscribers} onChange={(notify_subscribers) => set({ notify_subscribers })} label="Notify subscribers" />
    </>
  );
}

function Defaults({ initial }: { initial: UploadSettings }) {
  const [form, setForm] = useState(initial);
  const [tags, setTags] = useState(initial.extra_tags.join(", "));
  const [saved, setSaved] = useState(initial);
  const [busy, setBusy] = useState(false);
  const dirty = JSON.stringify({ ...form, extra_tags: tagList(tags) }) !== JSON.stringify(saved);
  const set = (change: Partial<UploadSettings>) => setForm((f) => ({ ...f, ...change }));
  const save = async (event: FormEvent) => {
    event.preventDefault();
    setBusy(true);
    try {
      const result = await api.youtube.saveSettings({ ...form, extra_tags: tagList(tags) });
      transition(() => { setForm(result); setSaved(result); setTags(result.extra_tags.join(", ")); });
      notify("Defaults saved. They apply to uploads added from now on.");
    } catch (e) { report(e); }
    setBusy(false);
  };
  return (
    <form className="defaults" onSubmit={save} aria-label="Upload defaults">
      <h2>Defaults for new uploads</h2>
      <Toggle checked={form.auto_upload} onChange={(auto_upload) => set({ auto_upload })} label="Upload automatically"
        help="Queue every project's clips as soon as they're processed." />
      <Choices value={form} set={set} />
      <label>Added under every description
        <textarea rows={3} maxLength={1000} value={form.description_footer} onChange={(e) => set({ description_footer: e.target.value })} />
      </label>
      <label>Extra tags, separated by commas<input value={tags} onChange={(e) => setTags(e.target.value)} /></label>
      <Button type="submit" tone="solid" disabled={!dirty || busy}>Save defaults</Button>
      <p className="hint">Titles, descriptions and tags come from each clip. YouTube allows about 100 uploads a day.</p>
    </form>
  );
}

function EditUpload({ upload, onClose, onSave }: { upload: Upload | null; onClose: () => void; onSave: (id: string, body: UploadDetails) => void }) {
  const ref = useRef<HTMLDialogElement>(null);
  useLayoutEffect(() => {
    const dialog = ref.current;
    if (upload && !dialog?.open) dialog?.showModal();
    if (!upload && dialog?.open) dialog.close();
  }, [upload]);
  return (
    <dialog ref={ref} className="confirm editor" aria-label="Edit upload" onClose={onClose}>
      {upload && <EditForm key={upload.id} upload={upload} onClose={onClose} onSave={onSave} />}
    </dialog>
  );
}

function EditForm({ upload, onClose, onSave }: { upload: Upload; onClose: () => void; onSave: (id: string, body: UploadDetails) => void }) {
  const [form, setForm] = useState<UploadDetails>(() => ({
    title: upload.title, description: upload.description, tags: upload.tags, category_id: upload.category_id,
    privacy: upload.privacy, made_for_kids: upload.made_for_kids, notify_subscribers: upload.notify_subscribers,
  }));
  const [tags, setTags] = useState(upload.tags.join(", "));
  const set = (change: Partial<UploadDetails>) => setForm((f) => ({ ...f, ...change }));
  return (
    <form onSubmit={(e) => { e.preventDefault(); onSave(upload.id, { ...form, tags: tagList(tags) }); }}>
      <h2>Edit upload</h2>
      <label>Title<input required maxLength={100} value={form.title} onChange={(e) => set({ title: e.target.value })} /></label>
      <label>Description<textarea rows={6} maxLength={5000} value={form.description} onChange={(e) => set({ description: e.target.value })} /></label>
      <label>Tags, separated by commas<textarea rows={2} value={tags} onChange={(e) => setTags(e.target.value)} /></label>
      <Choices value={form} set={set} />
      <div className="confirm-actions">
        <Button tone="quiet" onClick={onClose}>Cancel</Button>
        <Button type="submit" tone="solid">Save</Button>
      </div>
    </form>
  );
}
