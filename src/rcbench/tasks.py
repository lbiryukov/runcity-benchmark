"""Task record: one checkpoint (КП) of one game."""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path


@dataclass
class Task:
    id: str                 # "berlin2026/cp758"
    event: str              # "berlin2026"
    event_title: str        # "Бегущий Город Берлин 2026"
    event_date: str         # ISO date of the game, "2026-06-20"
    cp: str                 # checkpoint number as printed, "758"
    kind: str               # "riddle" (place is encoded) | "address" (place is given)
    place_label: str        # address as printed, or "Загадка"
    description: str        # riddle text and/or what to look for on site
    question: str           # what to report from the site
    answers: list[str]      # accepted on-site answers
    explanation: str        # organisers' "Отгадка": which place the riddle encodes
    lat: float
    lon: float
    image_urls: list[str] = field(default_factory=list)
    has_video: bool = False
    routes: list[str] = field(default_factory=list)  # categories that include this checkpoint

    def snapshot_as_of(self, margin_days: int = 1) -> datetime:
        """Cutoff for the web the agent may see: midnight UTC `margin_days` before the game."""
        day = date.fromisoformat(self.event_date) - timedelta(days=margin_days)
        return datetime(day.year, day.month, day.day, tzinfo=timezone.utc)


def save_tasks(tasks: list[Task], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        for t in tasks:
            f.write(json.dumps(asdict(t), ensure_ascii=False) + "\n")


def load_tasks(path: Path) -> list[Task]:
    with path.open(encoding="utf-8") as f:
        return [Task(**json.loads(line)) for line in f if line.strip()]


def select(tasks: list[Task], mode: str, margin_days: int = 1, limit: int | None = None,
           with_images: bool = True) -> tuple[list[Task], dict[str, int]]:
    """Tasks a run can use, and how many were left out and why.

    Only riddles (the place is encoded). Video riddles are left out because no agent here can
    watch them; in snapshot mode so are games older than the 365-day window.
    """
    skipped = {"video": 0, "photo": 0, "older_than_365_days": 0}
    picked = []
    now = datetime.now(timezone.utc)
    for t in tasks:
        if t.kind != "riddle":
            continue
        if t.has_video:
            skipped["video"] += 1
        elif t.image_urls and not with_images:
            skipped["photo"] += 1
        elif mode == "snapshot" and now - t.snapshot_as_of(margin_days) > timedelta(days=365):
            skipped["older_than_365_days"] += 1
        else:
            picked.append(t)
    return (picked[:limit] if limit else picked), {k: v for k, v in skipped.items() if v}
