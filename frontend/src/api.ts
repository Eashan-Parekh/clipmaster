export type Platform = "instagram" | "youtube" | "tiktok";
export type JobStatus = "draft" | "queued" | "running" | "ready" | "failed" | "cancelled" | "interrupted";

export interface JobOptions {
  seconds_per_clip: number; min_seconds: number; max_seconds: number; language: string | null;
  platforms: Platform[]; auto_post: boolean; post_interval_minutes: number;
}

export interface PostState {
  status: "approval" | "queued" | "posting" | "posted" | "failed"; due_at?: number; posted_at?: number; error?: string | null;
  url?: string | null; id?: string; visibility?: string; manual?: boolean;
}

export interface Clip {
  id: string; index: number; start: number; end: number; duration: number; score: number; ai_score: number | null;
  reasons: string[]; transcript: string; status: "pending" | "rendering" | "ready" | "failed"; error: string | null;
  video: string | null; thumb: string | null; layout: "follow" | "fit" | null; skipped: boolean; rendered_at?: number;
  title?: string; hook?: string; caption?: string; hashtags?: string[]; mentions?: string[]; written_by?: "ai" | "rules";
  posts: Partial<Record<Platform, PostState>>;
}

export interface Source { path: string; name: string; copied: boolean; duration: number; width: number; height: number; has_audio: boolean }

export interface Job {
  id: string; name: string; brief: string; options: JobOptions; status: JobStatus; stage: string | null; progress: number;
  error: string | null; created_at: number; finished_at?: number; took_seconds?: number; references: string[]; clips: Clip[];
  source: Source | null;
}

export interface JobSummary {
  id: string; name: string; status: JobStatus; stage: string | null; progress: number; error: string | null; created_at: number;
  source: Source | null; clip_count: number; posted_count: number; thumbs: { id: string; rendered_at: number }[];
}

export interface Status {
  ffmpeg: boolean; font: boolean; free_bytes: number;
  whisper: { model: string; downloaded: boolean };
  writer: { running: boolean; model: string; model_ready: boolean };
  instagram: { configured: boolean; connected: boolean; username: string | null; error: string | null };
  youtube: YouTubeStatus;
}

export interface YouTubeStatus {
  configured: boolean; connected: boolean; needs_reconnect: boolean; channel: { id: string; title: string } | null;
  connected_at: number | null; token_storage: "keychain" | "file"; error: string | null;
}

export type Privacy = "private" | "unlisted" | "public";
export type UploadStatus = "approval" | "queued" | "uploading" | "uploaded" | "failed" | "cancelled";

export interface UploadSettings {
  auto_upload: boolean; privacy: Privacy; category_id: string; made_for_kids: boolean; notify_subscribers: boolean;
  description_footer: string; extra_tags: string[];
}

export interface UploadDetails {
  title: string; description: string; tags: string[]; category_id: string; privacy: Privacy;
  made_for_kids: boolean; notify_subscribers: boolean;
}

export interface Upload extends UploadDetails {
  id: string; job_id: string; clip_id: string; job_name: string; clip_index: number; status: UploadStatus;
  bytes_sent: number; bytes_total: number; attempts: number; next_attempt_at: number; error: string | null;
  video_id: string | null; video_url: string | null; actual_privacy: Privacy | null;
  channel_title: string | null; created_at: number; uploaded_at: number | null; approved_at: number | null;
}

export interface ClipEdit { title?: string; hook?: string; caption?: string; hashtags?: string[]; skipped?: boolean }

export const PLATFORMS: Platform[] = ["instagram", "youtube", "tiktok"];
export const PLATFORM_LABEL: Record<Platform, string> = { instagram: "Instagram", youtube: "YouTube", tiktok: "TikTok" };

function errorText(body: unknown, status: number): string {
  const detail = (body as { detail?: unknown } | null)?.detail;
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail) && detail[0]?.msg) return `${detail[0].loc?.slice(-1)[0] ?? "Input"}: ${detail[0].msg}`;
  return status >= 500 ? "ClipMaster hit an error, or it isn't running." : `Request failed (HTTP ${status}).`;
}

async function request<T>(path: string, method = "GET", body?: unknown): Promise<T> {
  let response: Response;
  try {
    response = await fetch(`/api${path}`, {
      method, headers: body === undefined ? undefined : { "Content-Type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch {
    throw new Error("Can't reach ClipMaster. Is it still running?");
  }
  const data: unknown = await response.json().catch(() => null);
  if (!response.ok) throw new Error(errorText(data, response.status));
  return data as T;
}

const at = (id: string) => `/jobs/${id}`;

export const api = {
  status: () => request<Status>("/status"),
  jobs: () => request<{ jobs: JobSummary[] }>("/jobs").then((r) => r.jobs),
  job: (id: string) => request<Job>(at(id)),
  create: (name: string) => request<Job>("/jobs", "POST", { name }),
  update: (id: string, body: { name: string; brief: string; options: JobOptions }) => request<Job>(at(id), "PUT", body),
  remove: (id: string) => request(at(id), "DELETE"),
  sourcePath: (id: string, path: string) => request<Job>(`${at(id)}/source-path`, "POST", { path }),
  removeReference: (id: string, name: string) => request<Job>(`${at(id)}/references/${encodeURIComponent(name)}`, "DELETE"),
  start: (id: string) => request<Job>(`${at(id)}/start`, "POST"),
  cancel: (id: string) => request<Job>(`${at(id)}/cancel`, "POST"),
  edit: (id: string, clip: string, body: ClipEdit) => request<Job>(`${at(id)}/clips/${clip}`, "PATCH", body),
  post: (id: string, platforms: Platform[], clipIds?: string[]) => request<Job>(`${at(id)}/post`, "POST", { platforms, clip_ids: clipIds ?? null }),
  unqueue: (id: string, clip: string, platform: Platform) => request<Job>(`${at(id)}/clips/${clip}/posts/${platform}`, "DELETE"),
  youtube: {
    status: () => request<YouTubeStatus>("/youtube/status"),
    disconnect: () => request<{ revoked: boolean }>("/youtube/token", "DELETE"),
    settings: () => request<UploadSettings>("/youtube/settings"),
    saveSettings: (body: UploadSettings) => request<UploadSettings>("/youtube/settings", "PUT", body),
    uploads: () => request<{ uploads: Upload[] }>("/youtube/uploads").then((r) => r.uploads),
    approve: (ids: string[]) => request("/youtube/uploads/approve", "POST", { ids, confirm: "publish-publicly" }),
    edit: (id: string, body: Partial<UploadDetails>) => request<Upload>(`/youtube/uploads/${id}`, "PATCH", body),
    retry: (id: string) => request<Upload>(`/youtube/uploads/${id}/retry`, "POST"),
    cancel: (id: string) => request<Upload>(`/youtube/uploads/${id}/cancel`, "POST"),
    remove: (id: string) => request(`/youtube/uploads/${id}`, "DELETE"),
  },
  videoUrl: (id: string, clip: string, version = 0, download = false) => `/api${at(id)}/clips/${clip}/video?v=${version}${download ? "&download=true" : ""}`,
  thumbUrl: (id: string, clip: string, version = 0) => `/api${at(id)}/clips/${clip}/thumb?v=${version}`,
  captionsUrl: (id: string) => `/api${at(id)}/kit.txt`,
};

function send<T>(method: string, url: string, body: XMLHttpRequestBodyInit, onProgress?: (f: number) => void): Promise<T> {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open(method, url);
    xhr.upload.onprogress = (e) => e.lengthComputable && onProgress?.(e.loaded / e.total);
    xhr.onload = () => {
      let data: unknown = null;
      try { data = JSON.parse(xhr.responseText); } catch { /* not JSON */ }
      if (xhr.status >= 200 && xhr.status < 300) resolve(data as T);
      else reject(new Error(errorText(data, xhr.status)));
    };
    xhr.onerror = () => reject(new Error("Upload failed. Is ClipMaster still running?"));
    xhr.send(body);
  });
}

/** The raw file as the request body, so the backend writes it straight to disk. */
export const uploadVideo = (id: string, file: File, onProgress: (f: number) => void) =>
  send<Job>("PUT", `/api${at(id)}/source?filename=${encodeURIComponent(file.name)}`, file, onProgress);

export function uploadReference(id: string, file: File) {
  const form = new FormData();
  form.append("file", file);
  return send<Job>("POST", `/api${at(id)}/references`, form);
}

export function postText(clip: Clip, platform: Platform): string {
  const tags = [...(clip.hashtags ?? [])];
  if (platform === "youtube" && !tags.includes("shorts")) tags.push("shorts");
  return [clip.caption || clip.title || "", (clip.mentions ?? []).map((m) => `@${m}`).join(" "), tags.slice(0, 30).map((t) => `#${t}`).join(" ")]
    .filter(Boolean).join("\n\n");
}
