"""Clip jobs: moment finding, writing, rendering, posting and the API, with fakes for Whisper and the networks."""
from __future__ import annotations

import json
import shutil
import subprocess
import time
from pathlib import Path

import httpx
import numpy as np
import pytest

from app.pipeline.media import LOUDNESS_STEP
from app.pipeline.moments import clip_bounds, find_moments, usable_segments
from app.pipeline.render import chunk_words
from app.pipeline.writer import Writer, campaign_tags, post_text

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")


def _segment(start: float, text: str, seconds_per_word: float = 0.3) -> dict:
    words = []
    t = start
    for token in text.split():
        words.append({"start": round(t, 3), "end": round(t + seconds_per_word * 0.9, 3), "word": token})
        t += seconds_per_word
    return {"start": start, "end": round(t, 3), "text": text, "words": words}


def _podcast() -> tuple[list[dict], np.ndarray]:
    """Two minutes of calm talk, a funny bit with a laugh after it at ~60 s, then a topic change."""
    segments, t = [], 0.0
    calm = "we talked about the weather and the schedule for next week and it was fine overall"
    while t < 55:
        segments.append(_segment(t, calm))
        t = segments[-1]["end"] + 0.4
    segments.append(_segment(t, "Wait, hold on! Are you serious? You set the kitchen on fire?"))
    t = segments[-1]["end"] + 0.3
    segments.append(_segment(t, "I swear it was an accident! The whole thing went up! No way!"))
    laugh_start = segments[-1]["end"] + 0.2
    t = laugh_start + 3.0
    segments.append(_segment(t, "Okay, let us move on to the second topic which is money"))
    t = segments[-1]["end"] + 0.4
    while t < 120:
        segments.append(_segment(t, calm))
        t = segments[-1]["end"] + 0.4
    levels = np.full(int(t / LOUDNESS_STEP) + 20, -60.0)
    for s in segments:
        levels[int(s["start"] / LOUDNESS_STEP):int(s["end"] / LOUDNESS_STEP)] = -20.0
    levels[int(laugh_start / LOUDNESS_STEP):int((laugh_start + 2.8) / LOUDNESS_STEP)] = -14.0  # laughter, no words
    return segments, levels


# ----------------------------------------------------------------- moments


def test_finds_the_funny_moment_and_explains_it():
    segments, levels = _podcast()
    moments = find_moments(segments, levels, count=2, min_seconds=8, max_seconds=30)
    best = moments[0]
    assert 50 < best.start < 70
    assert "Laughter or a big reaction" in best.reasons
    assert "Strong reactions" in best.reasons


def test_moments_never_overlap_and_respect_length():
    segments, levels = _podcast()
    moments = find_moments(segments, levels, count=4, min_seconds=8, max_seconds=30)
    assert len(moments) == 8  # count * pool_factor
    for m in moments:
        assert 8 <= m.duration <= 30
    spans = sorted((m.start, m.end) for m in moments)
    for (_, end), (start, _) in zip(spans, spans[1:]):
        assert start >= end


def test_clip_stops_before_a_change_of_subject_and_keeps_the_laugh():
    segments, levels = _podcast()
    usable = usable_segments(segments)
    best = find_moments(usable, levels, count=1, min_seconds=8, max_seconds=40)[0]
    start, end = clip_bounds(best, usable, levels, 200)
    topic_change = next(s for s in usable if "move on" in s["text"])
    funny_end = next(s for s in usable if "No way" in s["text"])["end"]
    assert end <= topic_change["start"] + 0.5
    assert end > funny_end + 1.5  # the laugh plays out


# ----------------------------------------------------------------- writing


def test_campaign_tags_and_mentions_come_from_the_brief():
    tags, mentions = campaign_tags("Use #WorstJobs and #podcastclips, tag @worst.jobs.pod. Email me@x.com")
    assert tags == ["worstjobs", "podcastclips"]
    assert mentions == ["worst.jobs.pod"]


def _ollama(content: dict) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "llama3.2:3b"}]})
        return httpx.Response(200, json={"message": {"content": json.dumps(content)}})
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_required_tags_are_always_added_to_ai_writing():
    writer = Writer("http://ollama", "llama3.2:3b", _ollama(
        {"title": '"He set it on fire"', "hook": "WAIT FOR IT", "caption": "A towel and a heat lamp.", "hashtags": ["#Funny", "fire!"]}))
    result = writer.package("text", "brief", ["worstjobs"], ["pod"], [])
    assert result["title"] == "He set it on fire"
    assert result["hashtags"][:3] == ["worstjobs", "funny", "fire"]
    assert result["written_by"] == "ai"
    text = post_text(result, "youtube")
    assert "@pod" in text and "#worstjobs" in text and "#shorts" in text
    assert "#shorts" not in post_text(result, "instagram")


def test_rules_write_titles_when_ollama_is_not_running():
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")
    writer = Writer("http://ollama", "llama3.2:3b", httpx.Client(transport=httpx.MockTransport(down)))
    result = writer.package("I swear the fire truck came! It was the worst idea of my life.", "", ["tag"], [], [])
    assert result["written_by"] == "rules"
    assert result["title"] and result["hashtags"][0] == "tag"
    assert writer.rate("anything", "") is None


# ---------------------------------------------------------------- captions


def test_caption_phrases_rejoin_split_words_and_stay_short():
    words = [{"start": i * 0.3, "end": i * 0.3 + 0.25, "word": w}
             for i, w in enumerate(["I", "set", "the", "drive", "-thru", "on", "fire.", "That", "'s", "insane"])]
    chunks = chunk_words(words)
    texts = [" ".join(w["word"] for w in c.words) for c in chunks]
    assert "drive-thru" in " ".join(texts)
    assert "That's" in " ".join(texts)
    assert all(len(c.words) <= 3 for c in chunks)
    assert any(t.endswith("fire.") for t in texts)  # a phrase ends at the full stop


@needs_ffmpeg
def test_render_makes_a_vertical_captioned_mp4(tmp_path: Path):
    from app.pipeline.framing import Framing
    from app.pipeline.media import probe
    from app.pipeline.render import render

    source = tmp_path / "wide.mp4"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30",
                    "-f", "lavfi", "-i", "sine=frequency=300", "-t", "3", "-pix_fmt", "yuv420p", str(source)], check=True)
    target = tmp_path / "short.mp4"
    words = [{"start": 0.2, "end": 0.6, "word": "hello"}, {"start": 0.7, "end": 1.2, "word": "there"}]
    render(source, 0.5, 2.5, Framing("follow", np.full(60, 320.0), 1.0), words, "HOOK", "/nonexistent.ttf",
           640, 360, target)
    info = probe(target)
    assert (info.width, info.height) == (1080, 1920)
    assert info.has_audio and 1.8 < info.duration < 2.3


# ---------------------------------------------------------------- the API


def _fake_transcribe(audio, model, duration, progress, cancelled, language=None, device="auto"):
    segments, _ = _podcast()
    progress(1.0)
    return {"language": "en", "segments": [s for s in segments if s["end"] < duration]}


@pytest.fixture()
def source_video(tmp_path: Path) -> Path:
    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg is not installed")
    path = tmp_path / "outside" / "podcast.mp4"
    path.parent.mkdir()
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30",
                    "-f", "lavfi", "-i", "sine=frequency=300", "-t", "100", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
                    str(path)], check=True)
    return path


def _wait(client, job_id: str, statuses=("ready", "failed", "cancelled"), timeout: float = 120) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = client.get(f"/api/jobs/{job_id}").json()
        if job["status"] in statuses:
            return job
        time.sleep(0.2)
    raise AssertionError("job did not finish")


def test_job_runs_end_to_end_and_posts(client, source_video, monkeypatch):
    monkeypatch.setattr("app.pipeline.jobs.transcribe", _fake_transcribe)
    monkeypatch.setattr("app.pipeline.framing.detector_model", lambda folder: None)  # no download in tests
    services = client.app.state.services
    posted = []
    monkeypatch.setattr(services.instagram, "post", lambda video, caption: posted.append((video, caption)) or
                        {"id": "1", "url": "https://instagram.com/reel/1", "visibility": "public"})

    job = client.post("/api/jobs", json={
        "name": "Episode 12", "brief": "Funniest bits please. Always use #worstjobs and tag @pod.",
        "options": {"seconds_per_clip": 40, "min_seconds": 8, "max_seconds": 30, "auto_post": True,
                    "post_interval_minutes": 0, "platforms": ["instagram", "tiktok"]}}).json()
    response = client.post(f"/api/jobs/{job['id']}/source-path", json={"path": str(source_video)})
    assert response.status_code == 200, response.text
    assert response.json()["source"]["duration"] == pytest.approx(100, abs=0.5)
    client.post(f"/api/jobs/{job['id']}/start")
    done = _wait(client, job["id"])
    assert done["status"] == "ready", done["error"]
    ready = [c for c in done["clips"] if c["status"] == "ready"]
    assert len(ready) == 3  # 100 s of video, one clip per 40 s
    clip = ready[0]
    assert "worstjobs" in clip["hashtags"] and clip["mentions"] == ["pod"]
    assert clip["written_by"] == "rules"  # tests point Ollama at a closed port
    assert client.get(f"/api/jobs/{job['id']}/clips/{clip['id']}/video").headers["content-type"] == "video/mp4"
    assert client.get(f"/api/jobs/{job['id']}/clips/{clip['id']}/thumb").status_code == 200

    # auto-post queued Instagram (not TikTok, which is posted by hand)
    assert all(c["posts"]["instagram"]["status"] == "queued" for c in ready)
    assert all("tiktok" not in c["posts"] for c in ready)
    services.jobs.post_due()
    after = client.get(f"/api/jobs/{job['id']}").json()
    assert sum(c["posts"].get("instagram", {}).get("status") == "posted" for c in after["clips"]) == 1
    assert "#worstjobs" in posted[0][1] and "@pod" in posted[0][1]

    kit = client.get(f"/api/jobs/{job['id']}/kit.txt").text
    assert clip["video"] in kit and "#worstjobs" in kit

    edited = client.patch(f"/api/jobs/{job['id']}/clips/{clip['id']}",
                          json={"title": "New title", "hashtags": ["#One", "two!"]}).json()
    changed = next(c for c in edited["clips"] if c["id"] == clip["id"])
    assert changed["title"] == "New title" and changed["hashtags"] == ["one", "two"]

    assert client.delete(f"/api/jobs/{job['id']}").json() == {"ok": True}
    assert source_video.is_file()  # a video chosen by path is never deleted
    assert client.get(f"/api/jobs/{job['id']}").status_code == 400


def test_rejects_missing_and_non_video_paths(client, tmp_path):
    job = client.post("/api/jobs", json={"name": "x"}).json()
    missing = client.post(f"/api/jobs/{job['id']}/source-path", json={"path": str(tmp_path / "nope.mp4")})
    assert missing.status_code == 400
    text = tmp_path / "notes.txt"
    text.write_text("hi")
    assert client.post(f"/api/jobs/{job['id']}/source-path", json={"path": str(text)}).status_code == 400
    assert client.post(f"/api/jobs/{job['id']}/start").status_code == 400
    assert client.get("/api/jobs/not-a-job").status_code == 400


def test_status_never_exposes_tokens(client, monkeypatch):
    services = client.app.state.services
    monkeypatch.setattr(services.settings, "instagram_access_token", __import__("pydantic").SecretStr("IGSECRET123"))
    monkeypatch.setattr(services.instagram, "user_id", lambda: "17841")
    body = client.get("/api/status").text
    assert "IGSECRET123" not in body


# ---------------------------------------------------------------- publishing


def test_instagram_upload_flow(tmp_path):
    from app.config import Settings
    from app.pipeline.publish import Instagram

    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.host, request.url.path))
        assert request.headers["authorization"] == "OAuth TOKEN"
        if request.url.path.endswith("/media"):
            return httpx.Response(200, json={"id": "C1", "uri": "https://rupload.facebook.com/ig-api-upload/v27.0/C1"})
        if request.url.host == "rupload.facebook.com":
            assert request.headers["offset"] == "0" and request.headers["file_size"] == "5"
            return httpx.Response(200, json={"success": True})
        if request.url.path.endswith("/C1"):
            return httpx.Response(200, json={"status_code": "FINISHED"})
        if request.url.path.endswith("/media_publish"):
            return httpx.Response(200, json={"id": "M1"})
        return httpx.Response(200, json={"permalink": "https://www.instagram.com/reel/abc/"})

    settings = Settings(_env_file=None, INSTAGRAM_ACCESS_TOKEN="TOKEN", INSTAGRAM_USER_ID="IG1")
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"12345")
    result = Instagram(settings, httpx.Client(transport=httpx.MockTransport(handler)), poll_seconds=0).post(video, "hi")
    assert result == {"id": "M1", "url": "https://www.instagram.com/reel/abc/", "visibility": "public"}
    assert [c[2].rsplit("/", 1)[-1] for c in calls] == ["media", "C1", "C1", "media_publish", "M1"]


def test_clips_skip_reply_openers_and_avoid_unanswered_questions():
    from app.pipeline.moments import Moment, _skip_replies

    opener = [_segment(0, "Absolutely, bro. Real."), _segment(2, "So I got hit from behind on the highway and the car flipped twice.")]
    moment = Moment(0, opener[-1]["end"], 0, 1, 0, [], "")
    assert _skip_replies(opener, moment, -0.15) == pytest.approx(opener[1]["words"][0]["start"] - 0.15)

    def best_end(last_line: str) -> float:
        segments = [_segment(0, "Wait, hold on! You flipped the car? No way! That is insane!"),
                    _segment(6, "I swear the whole thing went over twice and I walked out!"),
                    _segment(12, last_line), _segment(20, "We talked about the weather and the schedule and it was fine overall."),
                    _segment(28, "We talked about the weather and the schedule and it was fine overall.")]
        levels = np.full(200, -20.0)
        return find_moments(segments, levels, count=1, min_seconds=5, max_seconds=16)[0].end

    assert best_end("So what's more dangerous, comfort or failure?") < 12  # the open question is left out


def test_headlines_never_dangle():
    from app.pipeline.writer import _headline

    assert _headline("Artist Reflects On His Long Journey Through Faith") == "Artist Reflects On His Long Journey"
    assert _headline("The secret of") == "The secret"
    assert len(_headline("x" * 60 + " word")) <= 42


def test_clip_does_not_end_on_a_new_unanswered_question():
    from app.pipeline.moments import Moment

    segments = [_segment(0, "I walked out of that car without a scratch on me and I knew it was a sign!"),
                _segment(6, "That's when I started writing again every single night."),
                _segment(10, "So what are you working on next?")]
    moment = Moment(0, segments[-1]["end"], 0, 2, 0, [], "")
    _, end = clip_bounds(moment, segments, np.zeros(0), 100)
    assert end == pytest.approx(segments[1]["end"] - 0.03 + 0.4, abs=0.05)


# ---------------------------------------------------------------- coverage


def _cover(duration: float, interval: float, segments: list[dict], levels: np.ndarray):
    from app.pipeline.moments import candidate_moments, clip_lengths, cover, quiet_moment, slots, trim

    parts = slots(duration, interval)
    shortest, longest = clip_lengths(duration, interval, 20, 55)
    candidates = candidate_moments(segments, levels, min_seconds=shortest, max_seconds=longest)

    def quiet(earliest, latest, length):
        return quiet_moment(levels, np.zeros(0), 0.5, earliest, earliest, latest, length, duration)

    options = trim(candidates, segments, levels, duration, longest)
    return cover(options, lambda m: max(m.score, 0), parts, segments, duration, longest, quiet)


@pytest.mark.parametrize("duration", [4, 20, 54, 100, 166, 400, 1000, 3780, 14400])
@pytest.mark.parametrize("interval", [30, 150, 180])
@pytest.mark.parametrize("speech", ["none", "start", "everywhere"])
def test_every_length_gets_clips_with_no_long_gaps(duration, interval, speech):
    segments, t = [], 0.0
    limit = {"none": 0, "start": min(duration, 60), "everywhere": duration}[speech]
    while t + 6 < limit:
        segments.append(_segment(t, "we talked about the weather and the schedule for next week and it was fine."))
        t = segments[-1]["end"] + 0.5
    picks = _cover(duration, interval, segments, np.full(int(duration / LOUDNESS_STEP), -30.0))
    assert len(picks) >= max(1, int(duration // interval))
    starts = [p.start for p in picks]
    assert starts[0] <= 180
    assert all(b - a <= 180 for a, b in zip(starts, starts[1:]))
    assert duration - starts[-1] <= 180
    for pick in picks:
        assert 0 <= pick.start < pick.end <= duration + 0.01
        assert pick.end - pick.start >= min(5, duration) - 0.01
    for first, second in zip(picks, picks[1:]):
        assert second.start >= first.end


def test_quiet_stretches_pick_the_action():
    from app.pipeline.moments import quiet_moment

    motion = np.zeros(400)
    motion[200:260] = 30.0  # things happen from 100 s to 130 s
    moment = quiet_moment(np.zeros(0), motion, 0.5, 0.0, 0.0, 160.0, 30.0, 200.0)
    assert moment.start == pytest.approx(100, abs=1)
    assert "Lots happening on screen" in moment.reasons


def test_words_are_grouped_into_sentences_and_long_audio_is_cut_in_pieces(tmp_path):
    import wave

    from app.pipeline import transcribe as module

    words = _segment(0, "No way! You did that? I walked in and")["words"] + _segment(20, "left.")["words"]
    assert [s["text"] for s in module.sentences(words)] == ["No way!", "You did that?", "I walked in and", "left."]

    path = tmp_path / "long.wav"
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16000)
        handle.writeframes(np.zeros(16000 * 1300, np.int16).tobytes())
    pieces = list(module._pieces(path))
    assert len(pieces) == 3
    assert sum(len(samples) for _, samples in pieces) == 16000 * 1300
    for (start, samples), (following, _) in zip(pieces, pieces[1:]):
        assert following == pytest.approx(start + len(samples) / 16000)


@pytest.mark.parametrize("has_audio", [True, False])
def test_video_without_speech_still_gets_clips(client, tmp_path, monkeypatch, has_audio):
    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg is not installed")
    monkeypatch.setattr("app.pipeline.framing.detector_model", lambda folder: None)
    monkeypatch.setattr("app.pipeline.jobs.transcribe", lambda *a, **k: {"language": None, "segments": []})
    path = tmp_path / "outside" / "gameplay.mp4"
    path.parent.mkdir()
    sound = ["-f", "lavfi", "-i", "sine=frequency=300"] if has_audio else []
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=360x640:rate=30", *sound,
                    "-t", "70", "-pix_fmt", "yuv420p", "-preset", "ultrafast", str(path)], check=True)
    job = client.post("/api/jobs", json={"name": "Gameplay", "options": {
        "seconds_per_clip": 35, "min_seconds": 8, "max_seconds": 12, "auto_post": False}}).json()
    client.post(f"/api/jobs/{job['id']}/source-path", json={"path": str(path)})
    client.post(f"/api/jobs/{job['id']}/start")
    done = _wait(client, job["id"])
    assert done["status"] == "ready", done["error"]
    assert [c["status"] for c in done["clips"]] == ["ready", "ready"]
    assert done["clips"][0]["title"] == "Gameplay #1" and done["clips"][0]["transcript"] == ""


def test_cancelling_during_rendering_stops_the_job(client, source_video, monkeypatch):
    monkeypatch.setattr("app.pipeline.jobs.transcribe", _fake_transcribe)
    monkeypatch.setattr("app.pipeline.framing.detector_model", lambda folder: None)

    def slow(*args, cancelled=None, **kwargs):
        while not cancelled():
            time.sleep(0.05)
        raise InterruptedError

    monkeypatch.setattr("app.pipeline.jobs.render", slow)
    job = client.post("/api/jobs", json={"name": "x", "options": {"seconds_per_clip": 40}}).json()
    client.post(f"/api/jobs/{job['id']}/source-path", json={"path": str(source_video)})
    client.post(f"/api/jobs/{job['id']}/start")
    _wait(client, job["id"], statuses=("running",))
    deadline = time.time() + 30
    while "Making clips" not in (client.get(f"/api/jobs/{job['id']}").json()["stage"] or ""):
        assert time.time() < deadline
        time.sleep(0.1)
    client.post(f"/api/jobs/{job['id']}/cancel")
    done = _wait(client, job["id"], timeout=30)
    assert done["status"] == "cancelled"
    assert not any(c["status"] == "rendering" for c in done["clips"])


def test_clips_do_not_trail_off_mid_sentence():
    from app.pipeline.moments import Moment

    segments = [_segment(0, "I walked out of that car without a scratch on me and I knew it was a sign!"),
                _segment(6, "That's when I started writing again every single night."),
                _segment(10, "And then I'll let")]
    moment = Moment(0, segments[-1]["end"], 0, 2, 0, [], "")
    _, end = clip_bounds(moment, segments, np.zeros(0), 100)
    assert end == pytest.approx(segments[1]["end"] - 0.03 + 0.4, abs=0.05)


def test_coverage_chooses_the_strongest_moments_that_fit():
    from app.pipeline.moments import Moment, Pick, cover

    def option(start: float, score: float) -> Pick:
        return Pick(Moment(start, start + 30, 0, 0, score, [], ""), start, start + 30)

    # Taking the best of the first slot greedily (90 at 0 s) would put the 100 at 270 s out of reach.
    options = [option(0, 90), option(100, 80), option(270, 100)]
    picks = cover(options, lambda m: m.score, [(0, 150), (150, 300)], [], 300, 55, lambda *a: None)
    assert [p.start for p in picks] == [100, 270]


@needs_ffmpeg
def test_render_falls_back_when_an_encoder_fails_and_shrinks_4k(tmp_path: Path, monkeypatch):
    from app.pipeline import render as module
    from app.pipeline.framing import Framing
    from app.pipeline.media import probe

    source = tmp_path / "4k.mp4"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=3840x2160:rate=30", "-t", "1",
                    "-pix_fmt", "yuv420p", "-preset", "ultrafast", str(source)], check=True)
    monkeypatch.setattr(module, "ENCODERS", (["-c:v", "no_such_encoder"], module.SOFTWARE))
    target = tmp_path / "short.mp4"
    module.render(source, 0, 1, Framing("follow", np.full(30, 1920.0), 1.0), [], "HOOK", "/nonexistent.ttf",
                  3840, 2160, target, has_audio=False)
    assert (probe(target).width, probe(target).height) == (1080, 1920)
