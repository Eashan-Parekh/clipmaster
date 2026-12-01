"""YouTube: sign-in, token storage, resumable uploads, approval and the API, against a simulated Google."""
from __future__ import annotations

import json
import logging
import shutil
import subprocess
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from app.config import PROJECT_DIR, Settings
from app.youtube import metadata
from app.youtube.auth import YouTubeAuth
from app.youtube.client import CHUNK_UNIT, UploadClient
from app.youtube.errors import NotConnected, YouTubeError
from app.youtube.store import UploadStore
from app.youtube.tokens import FallbackTokenStore, FileTokenStore, KeychainTokenStore, TokenStoreError
from app.youtube.uploads import MAX_ATTEMPTS, ClipFile, UploadEdit, UploadSettings, Uploads

SIZE = CHUNK_UNIT * 3 + 1000
SESSION = "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&upload_id=SESSIONSECRET"


class FakeGoogle:
    """Enough of Google's endpoints to follow the real protocol, with failures on request."""

    def __init__(self):
        self.received = bytearray()
        self.size = 0
        self.metadata: list[dict] = []
        self.videos: list[str] = []
        self.channel = {"id": "UC1", "snippet": {"title": "My Channel"}}
        self.failures: list = []  # applied to the next chunk uploads, in order
        self.start_error: httpx.Response | None = None
        self.refresh_error: httpx.Response | None = None
        self.revoked: list[str] = []
        self.refreshes = 0
        self.queries = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.url.host == "oauth2.googleapis.com":
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            if request.url.path == "/revoke":
                self.revoked.append(form["token"])
                return httpx.Response(200)
            if form["grant_type"] == "refresh_token":
                self.refreshes += 1
                return self.refresh_error or httpx.Response(200, json={"access_token": f"AT{self.refreshes}", "expires_in": 3600})
            assert form["code_verifier"] and form["redirect_uri"]
            return httpx.Response(200, json={"access_token": "ATSECRET", "refresh_token": "RTSECRET", "expires_in": 3600,
                                             "scope": "https://www.googleapis.com/auth/youtube.upload"})
        assert request.headers["authorization"].startswith("Bearer AT")
        if request.url.path.endswith("/channels"):
            return httpx.Response(200, json={"items": [self.channel]})
        if request.method == "POST":
            if self.start_error:
                return self.start_error
            self.metadata.append({"body": json.loads(request.content), "params": dict(request.url.params)})
            self.size = int(request.headers["x-upload-content-length"])
            self.received = bytearray()
            return httpx.Response(200, headers={"location": SESSION})
        assert url == SESSION
        content_range = request.headers["content-range"]
        if content_range.startswith("bytes */"):
            self.queries += 1
            return self._state()
        failure = self.failures.pop(0) if self.failures else None
        if isinstance(failure, httpx.Response):
            return failure
        if failure == "drop":
            raise httpx.ConnectError("dropped")
        first = int(content_range.split()[1].split("-")[0])
        assert first == len(self.received), "a resumed upload must continue from the next byte"
        if len(request.content) + first < self.size:
            assert len(request.content) % CHUNK_UNIT == 0
        self.received += request.content
        if failure == "lose-reply":
            raise httpx.ReadError("reply lost")
        return self._state()

    def _state(self) -> httpx.Response:
        if len(self.received) >= self.size:
            video_id = "VIDEO1"
            if video_id not in self.videos:
                self.videos.append(video_id)
            return httpx.Response(201, json={"id": video_id, "status": {
                "privacyStatus": self.metadata[-1]["body"]["status"]["privacyStatus"]}})
        headers = {"range": f"bytes=0-{len(self.received) - 1}"} if self.received else {}
        return httpx.Response(308, headers=headers)


class Clock:
    def __init__(self):
        self.now = 1_800_000_000.0

    def __call__(self) -> float:
        return self.now


def _settings(tmp_path: Path) -> Settings:
    return Settings(_env_file=None, YOUTUBE_CLIENT_ID="cid", YOUTUBE_CLIENT_SECRET="CLIENTSECRET",
                    private_dir=tmp_path / "private", youtube_token_store="file")


def _sign_in(auth: YouTubeAuth) -> str:
    url = auth.authorization_url("http://127.0.0.1:8100/api/youtube/callback")
    auth.finish(parse_qs(urlsplit(url).query)["state"][0], "CODE")
    return url


class Rig:
    def __init__(self, tmp_path: Path, connect: bool = True):
        self.google, self.clock, self.tmp = FakeGoogle(), Clock(), tmp_path
        self.client = httpx.Client(transport=httpx.MockTransport(self.google))
        self.video = tmp_path / "clip.mp4"
        self.video.write_bytes(bytes(range(256)) * (SIZE // 256) + b"x" * (SIZE % 256))
        self.clip = {"id": "c1", "index": 1, "title": "He <set> it on fire", "caption": "A towel and a heat lamp.",
                     "mentions": ["pod"], "hashtags": ["funny", "fire"], "status": "ready", "skipped": False}
        self.ready = True
        self.changes: list = []
        self.uploads = self.build()
        if connect:
            _sign_in(self.uploads.auth)

    def build(self) -> Uploads:
        settings = _settings(self.tmp)
        uploads = Uploads(UploadStore(settings.database_path), YouTubeAuth(settings, self.client), UploadClient(self.client),
                          chunk_bytes=CHUNK_UNIT, clock=self.clock)
        uploads.find_clip = lambda job, clip: ClipFile(job_name="Episode", clip=self.clip,
                                                       path=self.video if self.ready else None)
        uploads.on_change = lambda job, clip, state: self.changes.append(state)
        return uploads

    def queue(self, privacy: str = "private") -> dict:
        return self.uploads.enqueue("job", "c1", privacy)

    def row(self) -> dict:
        return self.uploads.store.for_clip("job", "c1")

    def run(self, rounds: int = 20) -> dict:
        """Run the worker, jumping the clock forward over each back-off."""
        for _ in range(rounds):
            row = self.row()
            if row["status"] != "queued":
                break
            self.clock.now = max(self.clock.now, row["next_attempt_at"])
            self.uploads.run_once()
        return self.row()


@pytest.fixture()
def rig(tmp_path):
    return Rig(tmp_path)


# ------------------------------------------------------------------ sign-in and tokens


def test_sign_in_uses_pkce_checks_state_and_stores_only_the_refresh_token(tmp_path):
    rig = Rig(tmp_path, connect=False)
    auth = rig.uploads.auth
    url = auth.authorization_url("http://127.0.0.1:8100/api/youtube/callback")
    query = parse_qs(urlsplit(url).query)
    assert query["code_challenge_method"] == ["S256"] and query["access_type"] == ["offline"]
    assert "youtube.upload" in query["scope"][0] and "CLIENTSECRET" not in url
    with pytest.raises(YouTubeError):
        auth.finish("forged-state", "code")
    auth.finish(query["state"][0], "code")
    with pytest.raises(YouTubeError):
        auth.finish(query["state"][0], "code")  # a state works once
    path = _settings(tmp_path).youtube_token_path
    assert oct(path.stat().st_mode)[-3:] == "600"
    saved = path.read_text()
    assert "RTSECRET" in saved and "ATSECRET" not in saved and "CLIENTSECRET" not in saved
    status = json.dumps(auth.status())
    assert auth.status()["channel"]["title"] == "My Channel"
    assert not any(secret in status for secret in ("RTSECRET", "ATSECRET", "CLIENTSECRET"))


def test_disconnect_revokes_and_forgets(rig):
    assert rig.uploads.auth.disconnect() is True
    assert rig.google.revoked == ["RTSECRET"]
    assert not _settings(rig.tmp).youtube_token_path.exists()
    assert rig.uploads.auth.status()["connected"] is False


def test_revoked_access_asks_to_reconnect(rig):
    rig.google.refresh_error = httpx.Response(400, json={"error": "invalid_grant"})
    with pytest.raises(NotConnected):
        rig.uploads.auth.access_token(refresh=True)
    assert rig.uploads.auth.status()["needs_reconnect"] is True


def test_keychain_store_keeps_the_token_out_of_the_command_line():
    saved, commands = {}, []

    def run(command, input=None, **_):
        commands.append(command)
        if command[1] == "-i":
            saved["value"] = input.split(" -w ")[1].strip()
            return subprocess.CompletedProcess(command, 0, "", "")
        if command[1] == "find-generic-password":
            return subprocess.CompletedProcess(command, 0 if saved else 44, saved.get("value", "") + "\n", "")
        saved.clear()
        return subprocess.CompletedProcess(command, 0, "", "")

    store = KeychainTokenStore("acct", run=run)
    store.save({"refresh_token": "RTSECRET"})
    assert store.load() == {"refresh_token": "RTSECRET"}
    assert "RTSECRET" not in json.dumps(commands) and saved["value"] not in json.dumps(commands)
    store.delete()
    assert store.load() == {}


def test_falls_back_to_a_private_file_when_the_keychain_refuses(tmp_path):
    class Refusing:
        kind = "keychain"
        load = staticmethod(lambda: {})
        delete = staticmethod(lambda: None)

        def save(self, payload):
            raise TokenStoreError("locked")

    store = FallbackTokenStore(Refusing(), FileTokenStore(tmp_path / "t.json"))
    store.save({"refresh_token": "x"})
    assert store.load() == {"refresh_token": "x"} and store.kind == "file"


# ------------------------------------------------------------------ metadata


def test_metadata_fits_youtube_limits():
    built = metadata.from_clip({"title": "a<b> " * 60, "caption": "é" * 4000, "hashtags": ["one", "One", "two words"]},
                               footer="Follow for more", extra_tags=["x" * 600, "#three"])
    assert len(built["title"]) <= 100 and "<" not in built["title"]
    assert len(built["description"].encode()) <= 5000
    assert built["tags"] == ["one", "two words", "three"]
    assert metadata.title("  <> ", "Clip 3") == "Clip 3"
    assert sum(len(t) for t in metadata.tags(["abcdefghij"] + [f"tag{i:04d}xx" for i in range(100)])) < 500


# ------------------------------------------------------------------ uploading


def test_uploads_in_pieces_and_records_the_video(rig):
    seen = []
    original = rig.uploads.store.update

    def spy(*args, **kwargs):
        if "bytes_sent" in kwargs:
            seen.append(kwargs["bytes_sent"])
        return original(*args, **kwargs)

    rig.uploads.store.update = spy
    rig.queue("unlisted")
    done = rig.run()
    assert done["status"] == "uploaded" and done["video_id"] == "VIDEO1"
    assert done["video_url"] == "https://www.youtube.com/watch?v=VIDEO1"
    assert done["actual_privacy"] == "unlisted" and done["session_url"] is None and done["channel_title"] == "My Channel"
    assert bytes(rig.google.received) == rig.video.read_bytes()
    assert [b for b in seen if b][:3] == [CHUNK_UNIT, CHUNK_UNIT * 2, CHUNK_UNIT * 3]  # progress
    sent = rig.google.metadata[0]
    assert sent["body"]["snippet"]["title"] == "He set it on fire"
    assert "@pod" in sent["body"]["snippet"]["description"] and "fire" in sent["body"]["snippet"]["tags"]
    assert sent["body"]["status"] == {"privacyStatus": "unlisted", "selfDeclaredMadeForKids": False}
    assert sent["params"]["notifySubscribers"] == "false"
    assert rig.changes[-1]["status"] == "posted" and rig.changes[-1]["url"] == done["video_url"]
    assert rig.queue()["status"] == "uploaded" and len(rig.google.metadata) == 1  # never uploaded twice


def test_resumes_after_server_errors_and_dropped_connections(rig):
    rig.google.failures = [None, httpx.Response(503), "drop"]
    rig.queue()
    rig.uploads.run_once()
    waiting = rig.row()
    assert waiting["status"] == "queued" and waiting["bytes_sent"] == CHUNK_UNIT and waiting["next_attempt_at"] > rig.clock.now
    assert rig.uploads.run_once() is False  # backing off
    done = rig.run()
    assert done["status"] == "uploaded"
    assert len(rig.google.metadata) == 1 and rig.google.queries == 2  # same session, asked where to carry on
    assert bytes(rig.google.received) == rig.video.read_bytes()


def test_a_lost_final_reply_does_not_upload_twice(rig):
    rig.google.failures = [None, None, None, "lose-reply"]
    rig.queue()
    done = rig.run()
    assert done["status"] == "uploaded" and rig.google.videos == ["VIDEO1"] and len(rig.google.metadata) == 1


def test_lost_reply_and_expired_session_is_left_for_the_user_to_check(rig):
    rig.google.failures = [None, None, None, "lose-reply"]
    rig.queue()
    rig.uploads.run_once()
    rig.google._state = lambda: httpx.Response(404)
    done = rig.run()
    assert done["status"] == "failed" and "Check YouTube Studio" in done["error"] and len(rig.google.metadata) == 1
    with pytest.raises(YouTubeError):
        rig.queue()


def test_expired_session_part_way_starts_again(rig):
    rig.google.failures = [None, httpx.Response(404)]
    rig.queue()
    done = rig.run()
    assert done["status"] == "uploaded" and len(rig.google.metadata) == 2


def test_continues_after_the_app_restarts(rig):
    rig.google.failures = [None, "drop"]
    rig.queue()
    rig.uploads.run_once()
    rig.uploads.store.update(rig.row()["id"], status="uploading")  # as if the app was killed mid-upload
    rig.uploads = rig.build()
    done = rig.run()
    assert done["status"] == "uploaded" and len(rig.google.metadata) == 1


def test_gives_up_after_repeated_failures_and_can_be_retried(rig):
    rig.google.failures = [httpx.Response(500)] * MAX_ATTEMPTS
    rig.queue()
    failed = rig.run()
    assert failed["status"] == "failed" and failed["attempts"] == MAX_ATTEMPTS
    rig.uploads.retry(failed["id"])
    assert rig.run()["status"] == "uploaded"


def test_waits_as_long_as_youtube_asks(rig):
    rig.google.failures = [httpx.Response(429, headers={"retry-after": "500"})]
    rig.queue()
    rig.uploads.run_once()
    assert rig.row()["next_attempt_at"] >= rig.clock.now + 500


def test_used_up_quota_holds_the_queue_until_it_resets(rig):
    rig.google.start_error = httpx.Response(403, json={"error": {"errors": [{"reason": "quotaExceeded"}]}})
    rig.queue()
    rig.uploads.run_once()
    held = rig.row()
    assert held["status"] == "queued" and "limit" in held["error"]
    assert 0 < held["next_attempt_at"] - rig.clock.now <= 25 * 3600


def test_permanent_errors_fail_without_retrying(rig):
    rig.google.start_error = httpx.Response(400, json={"error": {"message": "Bad title", "errors": [{"reason": "invalidTitle"}]}})
    rig.queue()
    failed = rig.run()
    assert failed["status"] == "failed" and "Bad title" in failed["error"] and failed["attempts"] == 0


def test_refreshes_a_refused_access_token_once(rig):
    rig.google.failures = [httpx.Response(401)]
    rig.queue()
    assert rig.run()["status"] == "uploaded" and rig.google.refreshes == 1


def test_never_sends_the_token_to_another_host(rig):
    def elsewhere(request):
        if request.method == "POST" and request.url.host == "www.googleapis.com":
            return httpx.Response(200, headers={"location": "https://evil.example.com/upload"})
        assert request.url.host != "evil.example.com"
        return rig.google(request)

    rig.uploads.client = UploadClient(httpx.Client(transport=httpx.MockTransport(elsewhere)))
    rig.queue()
    assert rig.run()["status"] == "failed"


def test_cancelling_mid_upload_stops_sending(rig):
    rig.queue()
    original = rig.uploads.client.send_chunk

    def cancel_during_first(*args):
        result = original(*args)
        rig.uploads.cancel(rig.row()["id"])
        return result

    rig.uploads.client.send_chunk = cancel_during_first
    rig.uploads.run_once()
    assert rig.row()["status"] == "cancelled" and len(rig.google.received) == CHUNK_UNIT
    assert rig.changes[-1] is None


def test_waits_while_disconnected_and_while_rendering(rig):
    rig.queue()
    rig.ready, rig.clip["status"] = False, "rendering"
    rig.uploads.run_once()
    assert rig.row()["status"] == "queued" and not rig.google.metadata
    rig.ready, rig.clip["status"] = True, "ready"
    rig.uploads.auth.disconnect()
    rig.clock.now += 100
    rig.uploads.run_once()
    assert "connect YouTube" in rig.row()["error"] and rig.row()["attempts"] == 0 and not rig.google.metadata


def test_spaces_queued_uploads_apart(rig):
    rig.queue()
    second = rig.uploads.enqueue("job", "c2", "private", spacing=600)
    assert second["next_attempt_at"] == int(rig.clock.now) + 600


# ------------------------------------------------------------------ permission to publish


def test_nothing_goes_public_without_approval(rig):
    row = rig.queue("public")
    assert row["status"] == "approval"
    assert rig.uploads.run_once() is False and not rig.google.metadata
    rig.uploads.approve([row["id"]])
    assert rig.run()["status"] == "uploaded"
    assert rig.google.metadata[0]["body"]["status"]["privacyStatus"] == "public"


def test_a_queued_public_row_without_a_valid_approval_is_stopped_by_the_worker(rig):
    row = rig.queue("public")
    rig.uploads.store.update(row["id"], status="queued")  # however it got there
    rig.uploads.run_once()
    assert rig.row()["status"] == "approval" and not rig.google.metadata


@pytest.mark.parametrize("change", ["title", "privacy", "video", "words", "channel", "defaults"])
def test_changing_anything_withdraws_the_approval(rig, change):
    row = rig.queue("public")
    rig.uploads.approve([row["id"]])
    if change == "title":
        rig.uploads.edit(row["id"], UploadEdit(title="Something else"))
    elif change == "privacy":
        rig.uploads.edit(row["id"], UploadEdit(privacy="private"))
        rig.uploads.edit(row["id"], UploadEdit(privacy="public"))
    elif change == "video":
        rig.video.write_bytes(b"re-rendered" * 100)
        rig.uploads.clip_changed("job", "c1")
    elif change == "words":
        rig.clip["title"] = "A new title"
        rig.uploads.clip_changed("job", "c1")
    elif change == "channel":
        rig.google.channel = {"id": "UC2", "snippet": {"title": "Other"}}
        _sign_in(rig.uploads.auth)
        rig.uploads.run_once()
    else:
        rig.uploads.store.update(row["id"], made_for_kids=True)
        rig.uploads.run_once()
    assert rig.row()["status"] == "approval" and not rig.google.metadata


def test_a_retried_public_upload_keeps_its_approval(rig):
    row = rig.queue("public")
    rig.uploads.approve([row["id"]])
    rig.google.failures = [httpx.Response(503)]
    assert rig.run()["status"] == "uploaded"


def test_public_default_still_needs_approval(rig):
    rig.uploads.save_settings(UploadSettings(privacy="public"))
    assert rig.uploads.enqueue("job", "c1")["status"] == "approval"


def test_default_privacy_is_private(rig):
    assert UploadSettings().privacy == "private" and UploadSettings().auto_upload is False
    assert rig.uploads.enqueue("job", "c1")["privacy"] == "private"


# ------------------------------------------------------------------ the application


def test_api_connect_queue_approve_without_leaking_secrets(client, monkeypatch, tmp_path):
    services = client.app.state.services
    google = FakeGoogle()
    mock = httpx.Client(transport=httpx.MockTransport(google))
    services.uploads.stop()  # drive the worker by hand
    services.uploads._stop.clear()
    services.youtube.client = mock
    services.uploads.client = UploadClient(mock)
    monkeypatch.setattr(services.settings, "youtube_client_id", "cid")
    monkeypatch.setattr(services.settings, "youtube_client_secret", __import__("pydantic").SecretStr("CLIENTSECRET"))

    # a finished project with one clip
    job = client.post("/api/jobs", json={"name": "Episode", "options": {"platforms": ["youtube"]}}).json()
    folder = services.settings.jobs_dir / job["id"] / "clips"
    folder.mkdir(parents=True)
    (folder / "clip.mp4").write_bytes(b"v" * 5000)
    clip = {"id": "000000001", "index": 1, "title": "Title", "caption": "Caption", "hashtags": ["a"], "mentions": [],
            "status": "ready", "video": "clip.mp4", "thumb": None, "skipped": False, "posts": {}}
    services.jobs._jobs[job["id"]]["clips"] = [clip]

    redirect = client.get("/api/youtube/connect", follow_redirects=False)
    state = parse_qs(urlsplit(redirect.headers["location"]).query)["state"][0]
    back = client.get(f"/api/youtube/callback?state={state}&code=CODE", follow_redirects=False)
    assert back.headers["location"] == "/uploads?youtube=connected"

    assert client.post("/api/youtube/uploads", json={"job_id": job["id"], "privacy": "public"}).json() == {"queued": 1}
    listed = client.get("/api/youtube/uploads").json()["uploads"]
    assert listed[0]["status"] == "approval"
    assert client.get(f"/api/jobs/{job['id']}").json()["clips"][0]["posts"]["youtube"]["status"] == "approval"
    ids = [listed[0]["id"]]
    assert client.post("/api/youtube/uploads/approve", json={"ids": ids}).status_code == 422  # must be explicit
    assert client.post("/api/youtube/uploads/approve", json={"ids": ids, "confirm": "publish-publicly"},
                       headers={"origin": "https://example.com"}).status_code == 403
    assert client.post("/api/youtube/uploads/approve", json={"ids": ids, "confirm": "publish-publicly"}).status_code == 200
    services.uploads.run_once()
    clip_after = client.get(f"/api/jobs/{job['id']}").json()["clips"][0]["posts"]["youtube"]
    assert clip_after["status"] == "posted" and clip_after["url"].endswith("VIDEO1")

    bodies = " ".join(client.get(path).text for path in (
        "/api/youtube/status", "/api/youtube/uploads", "/api/youtube/settings", "/api/status", f"/api/jobs/{job['id']}"))
    for secret in ("RTSECRET", "ATSECRET", "CLIENTSECRET", "SESSIONSECRET", "session_url"):
        assert secret not in bodies

    client.delete(f"/api/jobs/{job['id']}")
    kept = client.get("/api/youtube/uploads").json()["uploads"]
    assert kept[0]["video_id"] == "VIDEO1"  # the record outlives the project


def test_finished_processing_queues_uploads_only_when_asked(client, monkeypatch):
    services = client.app.state.services
    services.uploads.stop()
    queued = []
    monkeypatch.setattr(services.jobs, "queue_youtube", lambda job, clips, privacy=None: queued.append(job))
    for options, auto in (({"auto_post": False}, False), ({"auto_post": True, "platforms": ["youtube"]}, False),
                          ({"auto_post": True, "platforms": ["tiktok"]}, False), ({"auto_post": False}, True)):
        services.uploads.save_settings(UploadSettings(auto_upload=auto))
        job = client.post("/api/jobs", json={"name": "x", "options": options}).json()
        before = len(queued)
        services.jobs._after_processing(job["id"], [])
        assert (len(queued) > before) == (auto or (options["auto_post"] and "youtube" in options.get("platforms", [])))


def test_logging_hides_request_addresses():
    from app.logging_config import configure_logging

    configure_logging("INFO")
    assert logging.getLogger("httpx").getEffectiveLevel() >= logging.WARNING
    assert "--no-access-log" in (PROJECT_DIR / "start.sh").read_text()


@pytest.mark.skipif(shutil.which("git") is None or not (PROJECT_DIR / ".git").exists(), reason="not a git checkout")
def test_git_ignores_credentials_tokens_and_the_database():
    for name in (".env", "data/clipmaster.sqlite3", "data/.youtube_token.json", "client_secret_123.json",
                 "backend/youtube_token.json", "uploads.sqlite3"):
        assert subprocess.run(["git", "check-ignore", "-q", name], cwd=PROJECT_DIR).returncode == 0, name
