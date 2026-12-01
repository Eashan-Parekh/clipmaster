"""Find the most clippable moments in a transcript, explainably.

Every candidate is a run of whole sentences (Whisper segments) between the
job's minimum and maximum length. It is scored from things you can point at:

- loud bursts: laughter, shouting and sound effects, relative to the video's own level
- laughter in the transcript ("haha", "(laughs)")
- energy in the words: exclamations, questions, strong reactions, swearing
- fast talking: people talking over each other or getting excited
- the campaign's own keywords from the brief
- a strong opening line (the hook) and a punchy ending

The video is cut into equal slots no longer than the wanted gap between clips,
and each slot gets its best moment, so clips cover the whole video. A slot with
no usable speech (gameplay, music, a quiet stretch) gets its most active part
instead. The AI model can re-rank candidates; this score works without it.
"""
from __future__ import annotations

import re
from bisect import bisect_left
from dataclasses import dataclass, field
from math import ceil
from typing import Any, Callable

import numpy as np

from app.pipeline.media import LOUDNESS_STEP

MAX_GAP = 180.0  # the longest allowed wait between the starts of two clips
SENTENCE_END = (".", "!", "?")
LAUGH = re.compile(r"\b(ha(ha)+|he(he)+|lol|lmao)\b|\((laugh\w*|chuckl\w*)\)|\[(laugh\w*)\]", re.I)
REACTION = re.compile(
    r"\b(no way|oh my god|what the|are you serious|wait|hold on|insane|crazy|wild|"
    r"i swear|never|worst|best|craziest|secret|truth|shut up|stop|why would|"
    r"how did|biggest|million|money|died|dead|fight|hate|love|story|embarrass\w*)\b", re.I)
SWEAR = re.compile(r"\b(f+u+c+k\w*|shit\w*|damn|hell|ass|bitch\w*|wtf|omg)\b", re.I)
TRANSITION = re.compile(
    r"\b(let'?s move on|let us move on|moving on|next topic|second topic|speaking of which|before we (start|begin|go)|"
    r"our sponsor|sponsored by|thanks for (listening|watching)|see you next|on a (different|serious) note)\b", re.I)
FILLER_START = re.compile(r"^(and|but|so|um+|uh+|like|because|or|which|that)\b", re.I)
# Words that only react to what came before ("Real, bro. Absolutely."): a clip shouldn't open on them.
REPLY_WORDS = set("""real bro bruh dude man yeah yes yep right absolutely sure for respect wow gotcha okay ok come on exactly
true facts facts. sir mm hmm mhm uh um oh i know you love that it's good word""".split())


@dataclass
class Moment:
    start: float
    end: float
    first: int  # segment index
    last: int
    score: float
    reasons: list[str]
    text: str
    signals: dict[str, float] = field(default_factory=dict)
    ai_score: float | None = None
    ai_reason: str | None = None

    @property
    def duration(self) -> float:
        return self.end - self.start


def _robust_z(values: np.ndarray) -> np.ndarray:
    if values.size == 0:
        return values
    median = float(np.median(values))
    mad = float(np.median(np.abs(values - median))) * 1.4826 or 1.0
    return (values - median) / mad


def audio_profile(levels: np.ndarray, segments: list[dict[str, Any]]) -> tuple[np.ndarray, np.ndarray]:
    """Loudness relative to the video's usual talking level, and which moments are speech.

    Silence is left out of the baseline, so a laugh stands out against normal
    talking rather than against the pauses. Loud audio with no words over it is
    usually laughter, a reaction or a sound effect: Whisper rarely writes those down.
    """
    if levels.size == 0:
        return levels, np.zeros(0, dtype=bool)
    active = levels[levels > np.percentile(levels, 20) + 6]
    reference = active if active.size > 20 else levels
    median = float(np.median(reference))
    mad = float(np.median(np.abs(reference - median))) * 1.4826 or 1.0
    z = (levels - median) / mad
    speech = np.zeros(levels.size, dtype=bool)
    for segment in segments:
        for word in segment.get("words") or [{"start": segment["start"], "end": segment["end"]}]:
            speech[int(word["start"] / LOUDNESS_STEP):int(np.ceil(word["end"] / LOUDNESS_STEP))] = True
    return z, speech


def segment_features(segments: list[dict[str, Any]], keywords: list[str]) -> list[dict[str, float]]:
    keyword_pattern = re.compile(r"\b(" + "|".join(re.escape(k) for k in keywords) + r")\b", re.I) if keywords else None
    features = []
    for segment in segments:
        text = segment["text"]
        duration = max(segment["end"] - segment["start"], 0.5)
        words = len(segment.get("words") or text.split())
        features.append({
            "laugh": float(len(LAUGH.findall(text))),
            "reaction": float(len(REACTION.findall(text))),
            "swear": float(len(SWEAR.findall(text))),
            "exclaim": float(text.count("!")),
            "question": float(text.count("?")),
            "rate": words / duration,
            "keyword": float(len(keyword_pattern.findall(text))) if keyword_pattern else 0.0,
            "filler_start": 1.0 if FILLER_START.match(text) else 0.0,
            "transition": 1.0 if TRANSITION.search(text) else 0.0,
            # Ending on a question leaves the answer out; ending without punctuation stops mid-sentence.
            "ends_question": 1.0 if text.rstrip().endswith("?") else 0.0,
            "ends_open": 0.0 if text.rstrip()[-1:] in ".!?\"'" else 1.0,
            "continues": 1.0 if text[:1].islower() else 0.0,
        })
    return features


def _sustained(mask: np.ndarray, blocks: int = 3) -> np.ndarray:
    """Only runs of at least `blocks` samples: a laugh, not a breath between words."""
    out = np.zeros_like(mask)
    run = 0
    for i, value in enumerate(mask):
        run = run + 1 if value else 0
        if run >= blocks:
            out[i - run + 1:i + 1] = True
    return out


def _audio(z: np.ndarray, sound: np.ndarray, start: float, end: float) -> tuple[float, float, float]:
    """Peak loudness, seconds of loud non-speech inside, and right after the end (the payoff).

    `sound` marks sustained talking-level sound with no words over it.
    """
    if z.size == 0:
        return 0.0, 0.0, 0.0
    a, b = int(start / LOUDNESS_STEP), int(np.ceil(end / LOUDNESS_STEP))
    tail = min(z.size, b + int(3 / LOUDNESS_STEP))
    inside, after = sound[a:b], sound[b:tail]
    peak = float(np.max(z[a:tail])) if tail > a else 0.0
    return peak, float(inside.sum()) * LOUDNESS_STEP, float(after.sum()) * LOUDNESS_STEP


def _window_score(feats: list[dict[str, float]], audio: tuple[float, float, float],
                  typical_rate: float) -> tuple[float, list[str], dict[str, float]]:
    peak, burst_inside, burst_after = audio
    laugh = sum(f["laugh"] for f in feats) + (burst_inside + 1.5 * burst_after) / 1.5
    reaction = sum(f["reaction"] + f["swear"] for f in feats)
    punct = sum(f["exclaim"] + 0.5 * f["question"] for f in feats)
    rate = float(np.mean([f["rate"] for f in feats]))
    keyword = sum(f["keyword"] for f in feats)
    first, last = feats[0], feats[-1]
    hook = first["reaction"] + first["question"] + first["exclaim"] - first["filler_start"]
    ending = last["exclaim"] + last["laugh"] + min(burst_after, 2.0) - 2 * last["transition"]
    topic_change = sum(f["transition"] for f in feats[1:])

    parts = {
        "loud": min(max(peak - 1.5, 0) / 3.0, 1.0) * 20,
        "laughter": min(laugh / 2.0, 1.0) * 25,
        "reactions": min(reaction / 4.0, 1.0) * 15,
        "punctuation": min(punct / 4.0, 1.0) * 10,
        "pace": min(max(rate / max(typical_rate, 0.1) - 1.0, 0) / 0.5, 1.0) * 5,
        "keywords": min(keyword / 2.0, 1.0) * 10,
        "hook": min(max(hook, 0) / 2.0, 1.0) * 7,
        "ending": min(max(ending, 0) / 2.0, 1.0) * 8,
    }
    score = sum(parts.values()) - 12 * min(topic_change, 1.0) - 8 * last["ends_question"] - 10 * last["ends_open"]
    reasons = []
    if parts["loud"] >= 8:
        reasons.append("Loud moment (shouting or a sound effect)")
    if laugh >= 1:
        reasons.append("Laughter or a big reaction")
    if parts["reactions"] >= 7:
        reasons.append("Strong reactions")
    if parts["pace"] >= 3:
        reasons.append("Fast, excited talking")
    if keyword:
        reasons.append("Mentions the campaign's topics")
    if parts["hook"] >= 3.5:
        reasons.append("Opens with a hook")
    if parts["ending"] >= 4:
        reasons.append("Ends on a punchline")
    signals = {"peak_loudness_z": round(peak, 2), "reaction_seconds": round(burst_inside + burst_after, 2),
               **{k: round(v, 1) for k, v in parts.items()}}
    return score, reasons or ["Steady conversation"], signals


def candidate_moments(segments: list[dict[str, Any]], levels: np.ndarray, *, min_seconds: float,
                      max_seconds: float, keywords: list[str] | None = None) -> list[Moment]:
    """Every run of whole sentences of an allowed length, scored. In time order, overlapping."""
    segments = usable_segments(segments)
    if not segments:
        return []
    feats = segment_features(segments, keywords or [])
    z, speech = audio_profile(levels, segments)
    sound = _sustained((z > -1.0) & ~speech)
    typical_rate = float(np.median([f["rate"] for f in feats]))
    candidates: list[Moment] = []
    for i in range(len(segments)):
        if i > 0 and segments[i]["start"] - segments[i - 1]["end"] < 0.3 and (feats[i]["filler_start"] or feats[i]["continues"]):
            continue  # starts mid-thought
        for j in range(i, len(segments)):
            start, end = segments[i]["start"], segments[j]["end"]
            if end - start > max_seconds:
                break
            if end - start < min_seconds:
                continue
            score, reasons, signals = _window_score(feats[i:j + 1], _audio(z, sound, start, end), typical_rate)
            score -= (end - start) / max_seconds * 7  # same energy, less waiting: short clips hold attention
            text = " ".join(s["text"] for s in segments[i:j + 1])
            candidates.append(Moment(start, end, i, j, round(score, 2), reasons, text, signals))
    return candidates


def _apart(moment: Moment, others: list[Moment]) -> bool:
    return all(moment.end + 1.0 <= o.start or moment.start >= o.end + 1.0 for o in others)


def find_moments(segments: list[dict[str, Any]], levels: np.ndarray, *, count: int, min_seconds: float,
                 max_seconds: float, keywords: list[str] | None = None, pool_factor: float = 2.0) -> list[Moment]:
    """The best non-overlapping moments, best first. Returns up to count * pool_factor."""
    candidates = candidate_moments(segments, levels, min_seconds=min_seconds, max_seconds=max_seconds,
                                   keywords=keywords)
    chosen: list[Moment] = []
    limit = max(1, int(round(count * pool_factor)))
    for moment in sorted(candidates, key=lambda m: m.score, reverse=True):
        if _apart(moment, chosen):
            chosen.append(moment)
            if len(chosen) >= limit:
                break
    return chosen


# ---------------------------------------------------------------- coverage


def slots(duration: float, interval: float) -> list[tuple[float, float]]:
    """Equal stretches of the video, none longer than `interval`. Each one gets a clip."""
    # A little under MAX_GAP at most, which leaves room to choose where each clip starts.
    count = max(1, ceil(duration / min(interval, MAX_GAP - 15) - 1e-6))
    length = duration / count
    return [(i * length, duration if i + 1 == count else (i + 1) * length) for i in range(count)]


def clip_lengths(duration: float, interval: float, min_seconds: float, max_seconds: float) -> tuple[float, float]:
    """The job's clip lengths, narrowed so that a clip always fits inside its slot."""
    count = len(slots(duration, interval))
    longest = min(max(max_seconds, min_seconds + 5), duration if count == 1 else duration / count - 6)
    longest = max(longest, 5.0)
    return min(min_seconds, longest * 0.75), longest


@dataclass
class Pick:
    moment: Moment
    start: float  # where the clip really begins and ends, after trimming
    end: float


def trim(candidates: list[Moment], segments: list[dict[str, Any]], levels: np.ndarray, duration: float,
         longest: float) -> list[Pick]:
    """Each candidate with its final start and end, in order of start."""
    profile = audio_profile(levels, segments)
    picks = []
    for moment in candidates:
        start, end = clip_bounds(moment, segments, levels, duration, profile)
        end = min(end, start + longest + 3)
        if end - start >= min(5.0, duration):
            picks.append(Pick(moment, start, end))
    return sorted(picks, key=lambda p: p.start)


def _by_slot(options: list[Pick], parts: list[tuple[float, float]]) -> list[list[Pick]]:
    starts = [p.start for p in options]
    return [options[bisect_left(starts, low):bisect_left(starts, high)] for low, high in parts]


def shortlist(options: list[Pick], parts: list[tuple[float, float]], per_slot: int = 2) -> list[Moment]:
    """The top few separate moments starting in each slot: the ones worth asking the AI model about."""
    result: list[Moment] = []
    for here in _by_slot(options, parts):
        picked: list[Moment] = []
        for pick in sorted(here, key=lambda p: p.moment.score, reverse=True):
            if _apart(pick.moment, picked):
                picked.append(pick.moment)
                if len(picked) >= per_slot:
                    break
        result += picked
    return result


def cover(options: list[Pick], rank: Callable[[Moment], float], parts: list[tuple[float, float]],
          segments: list[dict[str, Any]], duration: float, longest: float,
          quiet: Callable[[float, float, float], Moment]) -> list[Pick]:
    """One clip per slot, with never more than MAX_GAP between the starts of two clips.

    Among all the ways to do that, the speech moments with the highest total
    `rank` are chosen. `quiet(earliest, latest, length)` makes a clip for a slot
    where no speech moment can go.
    """
    if len(parts) == 1 and duration <= longest + 0.5:  # a short video is one clip: all of it
        found = max((p.moment for p in options), key=rank, default=None)
        whole = Moment(0.0, duration, 0, len(segments) - 1, found.score if found else 0.0,
                       found.reasons if found else ["The whole video"], " ".join(s["text"] for s in segments))
        return [Pick(whole, 0.0, duration)]

    picks: list[Pick] = []
    # The open chain: for every option of the latest slot, (best total so far, the option, the link before it).
    chain: list[tuple[float, Pick, Any]] = []

    def follows(before: Pick, after: Pick) -> bool:
        return after.start >= before.end + 0.1 and after.start - before.start <= MAX_GAP - 0.5

    def close() -> None:
        if not chain:
            return
        link = max(chain, key=lambda c: c[0])
        run = []
        while link:
            run.append(link[1])
            link = link[2]
        picks.extend(reversed(run))
        chain.clear()

    for (low, high), here in zip(parts, _by_slot(options, parts)):
        extended: list[tuple[float, Pick, Any]] = []
        strongest = sorted(chain, key=lambda c: c[0], reverse=True)  # the first that fits is the best one
        for option in here:
            if chain:
                before = next((c for c in strongest if follows(c[1], option)), None)
                if before:
                    extended.append((before[0] + rank(option.moment), option, before))
            elif not picks or follows(picks[-1], option):
                extended.append((rank(option.moment), option, None))
        if not extended and chain:  # nothing here follows on: settle the chain, then try again from its end
            close()
            extended = [(rank(o.moment), o, None) for o in here if follows(picks[-1], o)]
        if extended:
            chain[:] = extended
            continue
        earliest = max(low, picks[-1].end + 0.1) if picks else low
        if duration - earliest < min(5.0, duration):
            continue
        latest = min(high, (picks[-1].start if picks else 0.0) + MAX_GAP - 0.5)
        moment = quiet(earliest, max(earliest, latest - 0.5), min(30.0, longest))
        picks.append(Pick(moment, moment.start, moment.end))
    close()
    return picks


def quiet_moment(levels: np.ndarray, motion: np.ndarray, motion_step: float, offset: float, earliest: float,
                 latest: float, length: float, duration: float) -> Moment:
    """The most active stretch starting between `earliest` and `latest`: movement on screen and loudness.

    `motion` holds how much the picture changes, one value per `motion_step`
    seconds from `offset`. Used where there are no words to go by.
    """
    z = np.zeros(0)
    if levels.size:
        median = float(np.median(levels))
        z = (levels - median) / (float(np.median(np.abs(levels - median))) * 1.4826 or 1.0)
    top_motion = float(np.percentile(motion, 95)) if motion.size else 0.0
    best = (-1.0, earliest, 0.0, 0.0)
    for start in np.arange(earliest, max(earliest, min(latest, duration - length)) + 0.01, 1.0):
        end = min(duration, start + length)
        moving = loud = 0.0
        window = motion[int((start - offset) / motion_step):int((end - offset) / motion_step)]
        if window.size and top_motion > 0:
            moving = min(float(window.mean()) / top_motion, 1.0)
        sound = z[int(start / LOUDNESS_STEP):int(end / LOUDNESS_STEP)]
        if sound.size:
            loud = float(np.clip((sound.mean() + np.percentile(sound, 90)) / 4.0, 0.0, 1.0))
        if moving + loud > best[0]:
            best = (moving + loud, float(start), moving, loud)
    total, start, moving, loud = best
    reasons = []
    if moving >= 0.35:
        reasons.append("Lots happening on screen")
    if loud >= 0.35:
        reasons.append("Loud sound or music")
    return Moment(start, min(duration, start + length), -1, -1, round(max(total, 0.0) * 15, 1),
                  reasons or ["Most active part of a quiet stretch"], "",
                  {"movement": round(moving, 2), "loudness": round(loud, 2)})


def usable_segments(segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [s for s in segments if s.get("text") and s["end"] > s["start"]]


def _skip_replies(segments: list[dict[str, Any]], moment: Moment, start: float) -> float:
    """Skip opening sentences that only react to earlier talk ("Absolutely, bro. Real."), keeping at least 2/3 of the clip."""
    words = [w for s in segments[moment.first:moment.last + 1] for w in (s.get("words") or [])]
    latest = start + moment.duration / 3
    sentence: list[dict[str, Any]] = []
    for k, word in enumerate(words):
        sentence.append(word)
        if word["word"][-1:] in ".!?," or k + 1 == len(words):
            tokens = [re.sub(r"[^a-z']", "", w["word"].lower()) for w in sentence]
            if not all(t in REPLY_WORDS or not t for t in tokens) or k + 1 >= len(words):
                return start
            nxt = words[k + 1]["start"] - 0.15
            if nxt > latest:
                return start
            start = nxt
            sentence = []
    return start


def clip_bounds(moment: Moment, segments: list[dict[str, Any]], levels: np.ndarray, duration: float,
                profile: tuple[np.ndarray, np.ndarray] | None = None) -> tuple[float, float]:
    """Trim to the words, stop before a change of subject, and let a laugh right after the last word play out.

    `segments` must be the same usable_segments() list the moment was found in.
    """
    first = segments[moment.first]
    start = (first["words"][0]["start"] if first.get("words") else first["start"]) - 0.15
    start = _skip_replies(segments, moment, start)
    # Stop at the last sentence before a change of subject ("...that's insane! Okay, let's move on").
    words = [w for s in segments[moment.first:moment.last + 1] for w in (s.get("words") or [])]
    end = (words[-1]["end"] if words else segments[moment.last]["end"]) + 0.4
    final = words[-1] if words else None  # the last word the clip keeps
    # Don't trail off mid-sentence: go back to the last one that finished.
    if words and words[-1]["word"][-1:] not in SENTENCE_END:
        for k in range(len(words) - 2, -1, -1):
            if words[k]["word"][-1:] in SENTENCE_END:
                if words[k]["end"] - start >= moment.duration * 0.6:
                    words = words[:k + 1]
                    final = words[-1]
                    end = final["end"] + 0.4
                break
    # Don't end on a new question whose answer isn't in the clip.
    if words and words[-1]["word"].endswith("?"):
        for k in range(len(words) - 2, -1, -1):
            if words[k]["word"][-1:] in ".!":
                if words[k]["end"] - start >= moment.duration * 0.6:
                    final = words[k]
                    end = final["end"] + 0.4
                break
            if words[k]["word"].endswith("?"):
                break  # a run of questions: leave it
    for k in range(len(words) - 1):
        if words[k]["word"][-1:] in ".!?" and words[k]["end"] - start > 8 \
                and TRANSITION.search(" ".join(w["word"] for w in words[k + 1:k + 9])):
            final = words[k]
            end = final["end"] + 0.4
            break
    if levels.size:
        z, speech = profile or audio_profile(levels, segments)
        a = int(end / LOUDNESS_STEP)
        reach = int(2.5 / LOUDNESS_STEP)
        low = max(0, a - 4)  # only the stretch around the end: this runs once for every candidate
        near = (z[low:a + reach + 4] > -1.0) & ~speech[low:a + reach + 4]
        loud = np.nonzero(_sustained(near)[a - low:a - low + reach])[0]
        if loud.size:
            end += (loud[-1] + 1) * LOUDNESS_STEP
    if final:  # stop short of whatever is said next
        following = next((w["start"] for s in segments[moment.first:moment.last + 4] for w in (s.get("words") or [])
                          if w["start"] >= final["end"] - 0.01 and w["end"] > final["end"]), None)
        if following is not None:
            end = min(end, max(final["end"] + 0.02, following - 0.06))
    return max(0.0, start), min(duration, end)
