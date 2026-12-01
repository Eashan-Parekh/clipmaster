"""Titles, hooks, captions and hashtags, written by a local model through Ollama (free and offline).

If Ollama isn't running, simple rules write them instead, so a job never fails
because of the model. The campaign's required hashtags and @mentions are
always added, whatever the model writes.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any

import httpx

logger = logging.getLogger(__name__)
HASHTAG = re.compile(r"(?<![\w#])#([A-Za-z0-9_]{2,60})")
MENTION = re.compile(r"(?<![\w@])@([A-Za-z0-9_.]{2,30})")
STOPWORDS = set("""a an the and or but so if then that this those these it its i you he she we they me my your our
their is are was were be been being to of in on at for with as by from about into over just like really very can
could would should will do does did not no yes yeah okay ok um uh oh what when where who why how there here all
some any more most get got go going gonna want know think mean thing things right well say said one two have has
had im dont thats youre its cant wont ive id lot even back them him her his out up down off than too also because""".split())


def campaign_tags(text: str) -> tuple[list[str], list[str]]:
    """Hashtags and @mentions written in the campaign brief: these must appear on every post."""
    tags = list(dict.fromkeys(t.lower() for t in HASHTAG.findall(text)))
    mentions = list(dict.fromkeys(m.rstrip(".") for m in MENTION.findall(text)))
    return tags, mentions


def keywords_from(text: str, limit: int = 12) -> list[str]:
    words = re.findall(r"[A-Za-z][A-Za-z']{3,}", text.lower())
    counts: dict[str, int] = {}
    for word in words:
        word = word.replace("'", "")
        if word not in STOPWORDS:
            counts[word] = counts.get(word, 0) + 1
    return [w for w, _ in sorted(counts.items(), key=lambda kv: -kv[1])[:limit]]


class Writer:
    def __init__(self, url: str, model: str, client: httpx.Client | None = None):
        self.url = url.rstrip("/")
        self.model = model
        self.client = client or httpx.Client(timeout=120)
        self._available: bool | None = None

    def status(self) -> dict[str, Any]:
        try:
            response = self.client.get(f"{self.url}/api/tags", timeout=3)
            names = [m.get("name", "") for m in response.json().get("models", [])]
        except Exception:
            return {"running": False, "model": self.model, "model_ready": False}
        ready = any(n == self.model or n.split(":")[0] == self.model for n in names)
        return {"running": True, "model": self.model, "model_ready": ready}

    @property
    def available(self) -> bool:
        if self._available is None:
            status = self.status()
            self._available = status["running"] and status["model_ready"]
        return self._available

    def _ask(self, system: str, prompt: str, schema: dict[str, Any], temperature: float) -> dict[str, Any] | None:
        if not self.available:
            return None
        for attempt in range(2):  # a small model occasionally returns unusable output; one retry fixes most
            try:
                response = self.client.post(f"{self.url}/api/chat", json={
                    "model": self.model, "stream": False, "format": schema, "keep_alive": "10m",
                    "options": {"temperature": temperature + 0.1 * attempt, "num_ctx": 4096},
                    "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
                })
                response.raise_for_status()
                answer = json.loads(response.json()["message"]["content"])
                if isinstance(answer, dict) and all(answer.get(k) not in (None, "", []) for k in schema["required"]):
                    return answer
            except Exception as error:
                logger.warning("ollama_request_failed attempt=%s error=%s", attempt + 1, type(error).__name__)
        return None

    # ------------------------------------------------------------- ranking

    def rate(self, transcript: str, brief: str) -> tuple[float, str] | None:
        """0-10: how well this works as a standalone short."""
        schema = {"type": "object", "properties": {"score": {"type": "integer", "minimum": 0, "maximum": 10},
                                                     "reason": {"type": "string"}}, "required": ["score", "reason"]}
        system = ("You are a short-form video editor who picks moments from long videos that go viral on TikTok, "
                  "Instagram Reels and YouTube Shorts. Funny, surprising, emotional, heated, relatable or quotable "
                  "moments score high. Moments that need earlier context, trail off, or are dull small talk score low.")
        prompt = (f"Campaign brief (what the creator wants):\n{brief[:1200] or 'None given.'}\n\n"
                  f"Transcript of the moment:\n\"\"\"{transcript[:2500]}\"\"\"\n\n"
                  "Rate 0-10 how well this works as a standalone short clip. Give a reason of at most 12 words.")
        answer = self._ask(system, prompt, schema, 0.2)
        if not answer:
            return None
        try:
            return max(0.0, min(10.0, float(answer["score"]))), str(answer.get("reason", ""))[:120]
        except (KeyError, TypeError, ValueError):
            return None

    # ------------------------------------------------------------- writing

    def package(self, transcript: str, brief: str, required_tags: list[str], mentions: list[str],
                reasons: list[str]) -> dict[str, Any]:
        schema = {"type": "object", "properties": {
            "title": {"type": "string"}, "hook": {"type": "string"}, "caption": {"type": "string"},
            "hashtags": {"type": "array", "items": {"type": "string"}}}, "required": ["title", "hook", "caption", "hashtags"]}
        system = ("You write packaging for short-form vertical videos. Be specific to what is said in the clip, "
                  "curiosity-driven and punchy, never misleading, no emojis in the title, no quotation marks around "
                  "the title, and never invent facts or names that are not in the transcript or brief.")
        prompt = (f"Campaign brief:\n{brief[:1500] or 'None given.'}\n\n"
                  f"Why the moment was picked: {', '.join(reasons)}\n\n"
                  f"Clip transcript:\n\"\"\"{transcript[:2500]}\"\"\"\n\n"
                  "Write:\n- title: at most 60 characters, makes people want to watch\n"
                  "- hook: 2-6 words shown on screen during the clip, like a headline\n"
                  "- caption: one or two short sentences for the post description, at most 150 characters\n"
                  "- hashtags: 5 to 8 relevant hashtags, lowercase, without the # sign")
        answer = self._ask(system, prompt, schema, 0.7) or {}
        fallback = self.rules(transcript, brief)
        result = {
            "title": _clean(answer.get("title"), 60) or fallback["title"],
            "hook": _headline(answer.get("hook")) or fallback["hook"],
            "caption": _clean(answer.get("caption"), 220) or fallback["caption"],
            "hashtags": [t for t in (_tag(h) for h in answer.get("hashtags") or []) if t] or fallback["hashtags"],
            "written_by": "ai" if answer else "rules",
        }
        result["hashtags"] = list(dict.fromkeys(required_tags + result["hashtags"]))[:12]
        result["mentions"] = mentions
        return result

    @staticmethod
    def rules(transcript: str, brief: str) -> dict[str, Any]:
        sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", transcript) if len(s.split()) >= 4]
        strongest = max(sentences or [transcript], key=lambda s: (s.count("!") + s.count("?"), -abs(len(s) - 50)))
        title = strongest if len(strongest) <= 60 else strongest[:57].rsplit(" ", 1)[0] + "..."
        hook_words = keywords_from(transcript, 3)
        return {
            "title": title,
            "hook": " ".join(w.upper() for w in hook_words[:3]) or "WAIT FOR IT",
            "caption": title,
            "hashtags": [*keywords_from(transcript + " " + brief, 5), "clips", "viral"],
        }

    @staticmethod
    def wordless(name: str, number: int, brief: str, required_tags: list[str],
                 mentions: list[str]) -> dict[str, Any]:
        """Packaging for a clip with (almost) no speech: nothing for a model to read, so nothing is invented."""
        title = f"{name[:52]} #{number}"
        hooks = ("WATCH THIS", "WAIT FOR IT", "LOOK AT THIS", "THIS PART")
        tags = [*required_tags, *keywords_from(f"{name} {brief}", 4), "clips", "viral", "fyp"]
        return {"title": title, "hook": hooks[(number - 1) % len(hooks)], "caption": title,
                "hashtags": list(dict.fromkeys(tags))[:12], "mentions": mentions, "written_by": "rules"}


def _clean(value: Any, limit: int) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip().strip('"').strip("'").strip()
    return text[:limit].rsplit(" ", 1)[0] if len(text) > limit else text


DANGLING = {"a", "an", "the", "of", "on", "in", "to", "for", "and", "or", "with", "at", "by", "from", "is", "are", "was",
            "my", "your", "about", "into", "than", "as", "like", "i'm", "im", "but"}


def _headline(value: Any) -> str:
    """At most 6 words and 42 characters, never ending on a dangling word like "on"."""
    words = _clean(value, 200).split()[:6]
    while words and (len(" ".join(words)) > 42 or words[-1].lower().strip(".,!?") in DANGLING):
        words.pop()
    return " ".join(words)


def _tag(value: Any) -> str:
    return re.sub(r"[^a-z0-9_]", "", str(value or "").lower().lstrip("#"))[:40]


def post_text(clip: dict[str, Any], platform: str) -> str:
    """The full description for a platform: caption, mentions, hashtags."""
    tags = list(clip.get("hashtags") or [])
    if platform == "youtube" and "shorts" not in tags:
        tags.append("shorts")
    parts = [clip.get("caption") or clip.get("title") or ""]
    if clip.get("mentions"):
        parts.append(" ".join(f"@{m}" for m in clip["mentions"]))
    parts.append(" ".join(f"#{t}" for t in tags[:30]))
    return "\n\n".join(p for p in parts if p).strip()
