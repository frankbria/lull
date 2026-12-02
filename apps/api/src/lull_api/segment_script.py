"""Segment script contract v1 — the JSON a voiced script travels in between Lull and Hypnosis Studio.

The format is the one Hypnosis Studio's render engine already consumes; `docs/segment-script-contract.md`
records why each rule exists. This module holds the contract's constants, a validator for any script
in the format (model output, an imported file), the engine's length projection, and the builder that
turns model-written segments into a complete script (disclaimer, ids, final pause).

Pure, stdlib-only, no I/O: the same reason the engine keeps its arithmetic in `timeline.py` — it has
to be testable without the audio stack or the network.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable
from typing import Any

CONTRACT_VERSION = 1

# Canonical order. Each phase is one contiguous block; a script's phase indexes never decrease.
PHASE_ORDER: tuple[str, ...] = (
    "disclaimer",
    "pain_frame",
    "permission",
    "induction",
    "deepening",
    "suggestion",
    "resurface",
)
REQUIRED_PHASES: frozenset[str] = frozenset(
    {"disclaimer", "induction", "deepening", "suggestion", "resurface"}
)
# The model writes everything but the disclaimer, which is fixed text owned by Lull's code.
MODEL_PHASES: tuple[str, ...] = PHASE_ORDER[1:]
_PHASE_INDEX = {phase: i for i, phase in enumerate(PHASE_ORDER)}

ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,32}$")  # ids become filenames in the engine
MAX_TEXT_CHARS = 600  # catalog max is 436; well past it means a segment that should be split
MAX_PAUSE_S = 10.0  # catalog range is 0-6

# Engine timeline constants (hypnosis-studio engine/timeline.py). Keep in step with the engine.
LEAD_IN_S = 1.5
CHARS_PER_SEC = 12.0  # deliberately slow estimate for eleven_v3 at speed 0.85
SOFT_TAG = "[soft] "
WHISPER_TAG = "[whispering] "
PAD_S = 960.0
MIN_OUTRO_S = 75.0
FADE_S = 30.0
TARGET_VOICE_END_S = PAD_S - MIN_OUTRO_S  # 885: full music outro
MAX_VOICE_END_S = PAD_S - FADE_S  # 930: past this the engine refuses the render

# Fixed, reviewed disclaimers. Safety-critical text is never model-written.
_DISCLAIMERS = {
    True: (
        "This program is hypnotic in nature... and is created for relaxation, and personal growth. "
        "It is not a medical treatment. Never listen in a moving vehicle... or at any time when you "
        "need your full, awakened attention."
    ),
    False: (
        "This is a guided relaxation... created for rest, and personal growth. It is not a medical "
        "treatment. Never listen in a moving vehicle... or at any time when you need your full "
        "attention."
    ),
}

VOICE_DIRECTION = "warm, low, unhurried, near-monotone, intimate; speed ~0.85; let ellipses breathe"

_BRACKET_TAG = re.compile(r"\[[^\[\]]*\]")


class SegmentScriptError(ValueError):
    """A script that breaks the contract. `errors` lists every problem found, not just the first."""

    def __init__(self, errors: list[str]) -> None:
        super().__init__("; ".join(errors))
        self.errors = errors


def disclaimer_text(hypnosis: bool) -> str:
    return _DISCLAIMERS[bool(hypnosis)]


def _is_number(value: Any) -> bool:
    # bool is an int subclass; a `true` pause is a malformed script, not a 1-second pause.
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def estimate_voice_end(
    segments: Iterable[dict[str, Any]], chars_per_sec: float = CHARS_PER_SEC
) -> float:
    """Project where the last word lands — a port of the engine's `timeline.estimate_voice_end`.

    The program opens at LEAD_IN_S; each segment runs (len(tag) + len(text)) / rate seconds and is
    followed by its pause, doubled in the suggestion phase. The last segment's pause is not counted.
    """
    if chars_per_sec <= 0:
        raise ValueError(f"chars_per_sec must be positive, got {chars_per_sec!r}")
    t = LEAD_IN_S
    end = LEAD_IN_S
    for seg in segments:
        suggestion = seg.get("phase") == "suggestion"
        tag = WHISPER_TAG if suggestion else SOFT_TAG
        end = t + (len(tag) + len(seg["text"])) / chars_per_sec
        t = end + float(seg["pause_after_s"]) * (2 if suggestion else 1)
    return end


def validate(script: Any, *, max_voice_end_s: float | None = MAX_VOICE_END_S) -> list[str]:
    """Every way `script` breaks the contract, as readable messages; an empty list means valid.

    The length check runs only when the structure is sound (it needs every text and pause), and is
    skipped when `max_voice_end_s` is None.
    """
    if not isinstance(script, dict):
        return ["script must be a JSON object"]
    errors: list[str] = []
    for key in ("track", "voice_direction"):
        if key in script and not isinstance(script[key], str):
            errors.append(f"{key} must be a string")
    segments = script.get("segments")
    if not isinstance(segments, list) or not segments:
        return errors + ["segments must be a non-empty list"]

    seen_ids: set[str] = set()
    last_index = -1
    phases_present: set[str] = set()
    for n, seg in enumerate(segments):
        where = f"segment {n}"
        if not isinstance(seg, dict):
            errors.append(f"{where}: must be an object")
            continue
        seg_id = seg.get("id")
        if not isinstance(seg_id, str) or not ID_PATTERN.match(seg_id):
            errors.append(f"{where}: id must match {ID_PATTERN.pattern}")
        elif seg_id in seen_ids:
            errors.append(f"{where}: duplicate id {seg_id!r}")
        else:
            seen_ids.add(seg_id)
            where = f"segment {seg_id}"

        phase = seg.get("phase")
        # Imported JSON can carry any type here; an unhashable one would crash the dict lookup.
        if not isinstance(phase, str) or phase not in _PHASE_INDEX:
            errors.append(f"{where}: unknown phase {phase!r}")
        else:
            phases_present.add(phase)
            index = _PHASE_INDEX[phase]
            if index < last_index:
                errors.append(
                    f"{where}: phase {phase!r} out of order (after {PHASE_ORDER[last_index]!r})"
                )
            last_index = max(last_index, index)

        text = seg.get("text")
        if not isinstance(text, str) or not text.strip():
            errors.append(f"{where}: text must be a non-empty string")
        else:
            if len(text) > MAX_TEXT_CHARS:
                errors.append(f"{where}: text is {len(text)} chars (max {MAX_TEXT_CHARS})")
            if "[" in text or "]" in text:
                errors.append(f"{where}: text must not contain square-bracket audio tags")

        pause = seg.get("pause_after_s")
        if not _is_number(pause) or not 0 <= pause <= MAX_PAUSE_S:
            errors.append(f"{where}: pause_after_s must be a number from 0 to {MAX_PAUSE_S:g}")

    first = segments[0]
    if not isinstance(first, dict) or first.get("phase") != "disclaimer":
        errors.append("the first segment must be the disclaimer")
    disclaimers = sum(1 for s in segments if isinstance(s, dict) and s.get("phase") == "disclaimer")
    if disclaimers > 1:
        errors.append("exactly one disclaimer segment is allowed")
    for phase in PHASE_ORDER:
        if phase in REQUIRED_PHASES and phase not in phases_present:
            errors.append(f"missing required phase {phase!r}")

    if not errors and max_voice_end_s is not None:
        voice_end = estimate_voice_end(segments)
        if voice_end > max_voice_end_s:
            errors.append(
                f"projected voice end {voice_end:.0f}s exceeds {max_voice_end_s:.0f}s; shorten it"
            )
    return errors


def assert_valid(script: Any, *, max_voice_end_s: float | None = MAX_VOICE_END_S) -> None:
    errors = validate(script, max_voice_end_s=max_voice_end_s)
    if errors:
        raise SegmentScriptError(errors)


def plain_text(script: dict[str, Any]) -> str:
    """The spoken text alone, one segment per paragraph — what moderation and a flat preview read."""
    return "\n\n".join(seg["text"] for seg in script["segments"])


def ending_kind(ending_component: str) -> str:
    """Contract `meta.ending`: the HS mix brings the voice up in resurface, which fights a sleep ending."""
    return "sleep" if ending_component == "drift_to_sleep" else "emerge"


def _clean_text(text: str) -> str:
    # The engine adds [soft]/[whispering] itself; a bracketed tag or stage direction from the model
    # would be voiced on top of it. Drop those, then tidy the whitespace they leave.
    return re.sub(r"\s+", " ", _BRACKET_TAG.sub(" ", text)).strip()


def build_script(
    title: str,
    body_segments: Iterable[dict[str, Any]],
    *,
    hypnosis: bool,
    meta: dict[str, Any] | None = None,
    max_voice_end_s: float | None = MAX_VOICE_END_S,
) -> dict[str, Any]:
    """Assemble a contract script from segments the model wrote (phase, text, pause_after_s).

    Prepends Lull's fixed disclaimer, numbers the ids S01, S02, ..., strips bracket tags from text,
    sets the final pause to 0, and validates the result. Raises SegmentScriptError if it breaks the
    contract — including a model segment that claims the disclaimer phase.
    """
    segments: list[dict[str, Any]] = [
        {"phase": "disclaimer", "pause_after_s": 2.0, "text": disclaimer_text(hypnosis)}
    ]
    for seg in body_segments:
        if not isinstance(seg, dict):
            raise SegmentScriptError(["each model segment must be an object"])
        text = seg.get("text")
        pause = seg.get("pause_after_s")
        segments.append(
            {
                "phase": seg.get("phase"),
                "pause_after_s": round(float(pause), 2) if _is_number(pause) else pause,
                "text": _clean_text(text) if isinstance(text, str) else text,
            }
        )
    if len(segments) > 1 and _is_number(segments[-1]["pause_after_s"]):
        segments[-1]["pause_after_s"] = 0.0
    width = max(2, len(str(len(segments))))
    for n, seg in enumerate(segments, start=1):
        seg["id"] = f"S{n:0{width}d}"
    # Field order mirrors the catalog files: id, phase, pause_after_s, text.
    segments = [{k: s[k] for k in ("id", "phase", "pause_after_s", "text")} for s in segments]

    script: dict[str, Any] = {
        "contract_version": CONTRACT_VERSION,
        "track": _clean_text(title)[:80].strip() or "Lull session",
        "voice_direction": VOICE_DIRECTION,
        "segments": segments,
    }
    if meta:
        script["meta"] = meta
    assert_valid(script, max_voice_end_s=max_voice_end_s)
    return script
