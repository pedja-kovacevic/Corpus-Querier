"""Pure concordance-sampling helpers shared by corpus providers.

This module deliberately has no GUI, HTTP, threading, or provider imports.
The existing frequency/form engine only dispatches here when the user selects
the concordance task, which keeps all established workflows isolated.
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Any, Iterable, TypeVar


T = TypeVar("T")
ACCEPTED_STATUSES = {"ACCEPTED", "RETAINED SPARSE"}


@dataclass(frozen=True)
class SamplingSettings:
    input_selection: str = "all"
    target_items: int | None = None
    random_seed: int = 1
    lines_per_item: int = 1
    minimum_hits: int = 1
    sparse_policy: str = "keep"
    context_size: int = 40

    def validate(self, candidate_count: int) -> None:
        if self.input_selection not in {"all", "random"}:
            raise ValueError("Input selection must be 'all' or 'random'.")
        if self.sparse_policy not in {"keep", "replace", "exclude"}:
            raise ValueError("Choose a valid sparse-item policy.")
        for label, value in (
            ("Lines per item", self.lines_per_item),
            ("Minimum hits", self.minimum_hits),
            ("Context size", self.context_size),
        ):
            if value < 1:
                raise ValueError(f"{label} must be greater than zero.")
        if self.input_selection == "random":
            if not self.target_items or self.target_items > candidate_count:
                raise ValueError(
                    "Target eligible items must be between 1 and the number "
                    "of available input rows."
                )


def ordered_candidates(items: Iterable[T], settings: SamplingSettings) -> list[T]:
    result = list(items)
    if settings.input_selection == "random":
        random.Random(settings.random_seed).shuffle(result)
    return result


def segment_text(segments: object) -> str:
    if not isinstance(segments, list):
        return str(segments or "")
    parts: list[str] = []
    for segment in segments:
        value: Any = segment
        if isinstance(segment, dict):
            value = segment.get("str", segment.get("n", ""))
        if isinstance(value, list):
            value = "".join(str(item) for item in value)
        parts.append(str(value or ""))
    return "".join(parts).strip()


def normalize_lines(data: dict, requested: int) -> list[dict]:
    raw_lines = data.get("Lines")
    if not isinstance(raw_lines, list):
        raise ValueError("Concordance response does not contain 'Lines'.")
    unique: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for raw in raw_lines:
        toknum = raw.get("toknum")
        refs = raw.get("Refs", "")
        reference = (
            " | ".join(segment_text(value) for value in refs)
            if isinstance(refs, list)
            else segment_text(refs)
        )
        key = (str(toknum), reference)
        if key in seen:
            continue
        seen.add(key)
        unique.append({
            "LEFT CONTEXT": segment_text(raw.get("Left", [])),
            "MATCH": segment_text(raw.get("Kwic", [])),
            "RIGHT CONTEXT": segment_text(raw.get("Right", [])),
            "CORPUS REFERENCE": reference,
            "TOKEN NUMBER": toknum,
        })
    return unique[:requested]

