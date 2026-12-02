"""Pre-publish checks. Every check can only block a clip, never approve one by itself, and a
check that cannot decide counts as a failure (fail closed).

Known limits, stated plainly: there is no audio classifier, so the "no music" check only looks
at the title, description, tags and transcript for music markers. The disputed-fatwa list is a
keyword screen, not a judgement; borderline clips are dropped, and a person should still review
the built-in list (BUILTIN_DISPUTED) before relying on it."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

# Starter list, Arabic and English. Needs the user's approval and edits (Settings.banned_keywords
# adds to it). Matching is substring on normalised text.
BUILTIN_DISPUTED: tuple[str, ...] = (
    "فتوى",
    "حكم الموسيقى",
    "حكم الغناء",
    "حكم التصوير",
    "حكم النقاب",
    "حكم الاحتفال بالمولد",
    "حكم الاحتفال برأس السنة",
    "تكفير",
    "fatwa",
)
MUSIC_MARKERS: tuple[str, ...] = (
    "♪",
    "♫",
    "[music]",
    "(music)",
    "[موسيقى]",
    "(موسيقى)",
    "موسيقى",
    "background music",
    "instrumental",
    "أنشودة",
    "نشيد",
)
_DIACRITICS = re.compile(r"[\u064b-\u065f\u0670\u0640]")
_ALEF = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ى": "ي", "ة": "ه"})


def normalise(text: str) -> str:
    return _DIACRITICS.sub("", (text or "").lower()).translate(_ALEF)


@dataclass
class CheckResult:
    passed: bool
    reasons: list[str] = field(default_factory=list)


def _hits(haystack: str, words: tuple[str, ...] | list[str]) -> list[str]:
    return [w for w in words if w and normalise(w) in haystack]


def check_clip(
    clip: dict[str, Any],
    *,
    allowed_sources: set[str],
    allowed_sources_only: bool,
    banned_keywords: tuple[str, ...],
    max_clip_seconds: int,
) -> CheckResult:
    """`clip` keys: source_channel, title, description, tags (list), transcript, duration."""
    reasons: list[str] = []
    source = (clip.get("source_channel") or "").strip().lower()
    if allowed_sources_only:
        if not source:
            reasons.append("source channel unknown")
        elif source not in allowed_sources:
            reasons.append(f"source not on allow-list: {source}")
    description = clip.get("description") or ""
    if source and normalise(source) not in normalise(description):
        reasons.append("source credit missing from description")
    duration = clip.get("duration")
    if not isinstance(duration, int | float) or duration <= 0:
        reasons.append("clip duration unknown")
    elif duration > max_clip_seconds:
        reasons.append(f"clip longer than {max_clip_seconds}s")
    text = normalise(
        " ".join(
            [
                clip.get("title") or "",
                description,
                " ".join(clip.get("tags") or []),
                clip.get("transcript") or "",
            ]
        )
    )
    if hit := _hits(text, BUILTIN_DISPUTED):
        reasons.append("disputed-topic keyword: " + ", ".join(hit))
    if hit := _hits(text, list(banned_keywords)):
        reasons.append("banned keyword: " + ", ".join(hit))
    if hit := _hits(text, MUSIC_MARKERS):
        reasons.append("music marker: " + ", ".join(hit))
    return CheckResult(not reasons, reasons)
