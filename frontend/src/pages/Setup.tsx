import { useEffect, type ReactNode } from "react";
import { Link, useLoaderData } from "react-router-dom";
import type { Status } from "../api";
import { cx, size } from "../lib";

type Level = "ok" | "optional" | "fix";
const WORD: Record<Level, string> = { ok: "Ready", optional: "Optional", fix: "Needs fixing" };

function Item({ level, name, children, action }: { level: Level; name: string; children: ReactNode; action?: ReactNode }) {
  return (
    <li className={cx("check", `check-${level}`)}>
      <span className="check-state">{WORD[level]}</span>
      <div><h3>{name}</h3><p>{children}</p></div>
      {action}
    </li>
  );
}

/** What ClipMaster needs on this computer, and the posting accounts. Secrets never reach this page. */
export function Setup() {
  const s = useLoaderData() as Status;
  useEffect(() => { document.title = "Setup · ClipMaster"; }, []);
  const lowDisk = s.free_bytes < 3e9;

  return (
    <div className="page setup">
      <header>
        <h1>Setup</h1>
        <p>Making clips needs only this computer. Accounts are for posting, and you can add them whenever you like.</p>
      </header>

      <section>
        <h2>On this Mac</h2>
        <ul>
          <Item level={s.ffmpeg && s.font ? "ok" : "fix"} name="Video tools">
            {s.ffmpeg ? (s.font ? "ffmpeg and the caption font are installed." : "The caption font is missing, so a plain one is used.") : <>Install ffmpeg: <code>brew install ffmpeg</code></>}
          </Item>
          <Item level={s.whisper.downloaded ? "ok" : "optional"} name="Speech to text">
            {s.whisper.downloaded ? `Whisper (${s.whisper.model}) is downloaded and works offline.` : `Whisper (${s.whisper.model}, about 480 MB) downloads during your first project.`}
          </Item>
          <Item level={s.writer.running && s.writer.model_ready ? "ok" : "optional"} name="Title writer">
            {s.writer.running ? (s.writer.model_ready ? `${s.writer.model} runs locally through Ollama.` : <>Download the model: <code>ollama pull {s.writer.model}</code></>)
              : <>Ollama isn't running, so simple rules write the titles. Start it with <code>brew services start ollama</code></>}
          </Item>
          <Item level={lowDisk ? "fix" : "ok"} name="Disk space">{size(s.free_bytes)} free.{lowDisk ? " An hour of video needs about 1 GB, so clear some space first." : " An hour of video uses about 1 GB."}</Item>
        </ul>
      </section>

      <section>
        <h2>Posting accounts</h2>
        <ul>
          <Item level={s.instagram.connected ? "ok" : s.instagram.configured ? "fix" : "optional"} name="Instagram">
            {s.instagram.connected ? `Posting as @${s.instagram.username}.` : s.instagram.configured ? s.instagram.error
              : <>Add <code>INSTAGRAM_ACCESS_TOKEN</code> to the <code>.env</code> file, then restart. The README has the steps.</>}
          </Item>
          <Item level={s.youtube.connected ? "ok" : s.youtube.needs_reconnect ? "fix" : "optional"} name="YouTube"
            action={<Link to="/uploads" viewTransition className="btn btn-line">{s.youtube.connected ? "Manage uploads" : "Open Uploads"}</Link>}>
            {s.youtube.connected ? `Connected${s.youtube.channel ? ` to ${s.youtube.channel.title}` : ""}.`
              : s.youtube.needs_reconnect ? "Access expired. Connect again on the Uploads page."
              : s.youtube.configured ? "Your keys are in place. Connect on the Uploads page."
              : <>Add <code>YOUTUBE_CLIENT_ID</code> and <code>YOUTUBE_CLIENT_SECRET</code> to the <code>.env</code> file, then restart.</>}
          </Item>
          <Item level="optional" name="TikTok">TikTok only lets reviewed apps post publicly. Download each clip and copy its caption, then post from your phone.</Item>
        </ul>
      </section>
    </div>
  );
}
