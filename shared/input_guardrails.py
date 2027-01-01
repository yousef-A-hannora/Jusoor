"""Reusable bounds and Unicode cleanup for untrusted API text."""

from __future__ import annotations

import unicodedata
from typing import Any


def clean_text(value: Any, *, max_length: int | None = None, lines: bool = False) -> Any:
    """Remove control/format characters, preserving Arabic letters and marks. lines: keep line breaks (long texts:
    the profiler reads "Company name: ..." line by line)."""
    if not isinstance(value, str):
        return value
    if max_length is not None and len(value) > max_length:
        raise ValueError(f"Text must be at most {max_length} characters.")
    if lines:
        kept = (clean_text(line) for line in value.replace("\r\n", "\n").replace("\r", "\n").split("\n"))
        return "\n".join(kept).strip()
    cleaned = "".join(
        " " if ch.isspace() else ch for ch in value
        if ch.isspace() or unicodedata.category(ch) not in {"Cc", "Cf", "Cs"}
    )
    return " ".join(cleaned.split())


def clean_text_tree(value: Any, *, max_string: int = 4000, max_items: int = 100,
                    max_nodes: int = 2000, _budget: list[int] | None = None) -> Any:
    """Bound nested JSON collections and sanitize every string without language filtering."""
    budget = _budget if _budget is not None else [max_nodes]
    budget[0] -= 1
    if budget[0] < 0:
        raise ValueError("Request contains too many values.")
    if isinstance(value, str):
        if len(value) > max_string:
            raise ValueError(f"Text values must be at most {max_string} characters.")
        text = clean_text(value, lines=True)
        if len(text) > max_string:
            raise ValueError(f"Text values must be at most {max_string} characters.")
        return text
    if isinstance(value, dict):
        if len(value) > max_items:
            raise ValueError(f"Objects may contain at most {max_items} fields.")
        return {clean_text(k, max_length=max_string): clean_text_tree(v, max_string=max_string, max_items=max_items,
                                                max_nodes=max_nodes, _budget=budget)
                for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        if len(value) > max_items:
            raise ValueError(f"Lists may contain at most {max_items} items.")
        return [clean_text_tree(v, max_string=max_string, max_items=max_items,
                                max_nodes=max_nodes, _budget=budget) for v in value]
    return value
