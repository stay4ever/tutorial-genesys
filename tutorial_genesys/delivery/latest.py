"""Writes output/latest/tutorials.json for the current run only.

The file is deleted at the start of every run and only recreated when this run
produced tutorials, so a stale file from an earlier run can never be published.
"""

from __future__ import annotations

import json
import os
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

from tutorial_genesys.models.tutorial_content import TutorialContent

_META_EXCLUDE = {"hero_svg", "markdown_body"}


def latest_path(output_dir: Path) -> Path:
    return output_dir / "latest" / "tutorials.json"


def clear_latest(output_dir: Path) -> None:
    latest_path(output_dir).unlink(missing_ok=True)


def build_entry(tutorial: TutorialContent, html: str) -> dict:
    entry = json.loads(tutorial.model_dump_json(exclude=_META_EXCLUDE))
    entry["content_html"] = html
    if tutorial.hero_svg:
        entry["hero_svg"] = tutorial.hero_svg
    return entry


def write_latest(output_dir: Path, items: list[tuple[TutorialContent, str]]) -> Path | None:
    """Atomically write the current run's tutorials; returns None when there are none."""
    if not items:
        return None
    path = latest_path(output_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "run_id": uuid.uuid4().hex[:12],
        "tutorials": [build_entry(t, h) for t, h in items],
    }
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)
    return path
