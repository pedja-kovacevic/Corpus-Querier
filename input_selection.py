"""Provider-independent helpers for reproducible input subsampling."""

from __future__ import annotations

import random
from typing import Iterable, TypeVar


T = TypeVar("T")


def select_input_items(
    items: Iterable[T],
    *,
    selection: str = "all",
    sample_size: int | None = None,
    random_seed: int = 1,
) -> list[T]:
    """Return all items or a seeded random subset in original source order.

    Selection is performed before query templates/columns are expanded.  One
    sampled input row therefore keeps every requested measure attached to it.
    Preserving source order makes the resulting workbook easier to audit while
    the seed and sample remain fully reproducible.
    """

    result = list(items)
    if selection not in {"all", "random"}:
        raise ValueError("Input selection must be 'all' or 'random'.")
    if selection == "all":
        return result
    if sample_size is None or sample_size < 1:
        raise ValueError("Random sample size must be greater than zero.")
    if sample_size > len(result):
        raise ValueError(
            f"Random sample size ({sample_size:,}) exceeds the number of "
            f"eligible input rows/items ({len(result):,})."
        )

    chosen_indices = random.Random(random_seed).sample(
        range(len(result)), sample_size
    )
    return [result[index] for index in sorted(chosen_indices)]
