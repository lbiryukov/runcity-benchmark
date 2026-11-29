"""Task record: one checkpoint (КП) of one game."""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field, fields
from datetime import date, datetime, timedelta, timezone
from pathlib import Path


MIN_MARGIN_DAYS = 1      # the web a solver may see ends at least this many days before the game


def latest_cutoff(event_date: str) -> date:
    """The latest day the web may be cut off at for a game played on `event_date`: the day before it."""
    return date.fromisoformat(event_date) - timedelta(days=MIN_MARGIN_DAYS)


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
    media: list[str] = field(default_factory=list)   # what the riddle needs besides its text, see filters.detect_media
    duplicate_of: str = ""  # id of an earlier task with the same riddle or the same solution
    routes: list[str] = field(default_factory=list)  # categories that include this checkpoint
    human_taken: int | None = None   # teams credited with this checkpoint, from the site's statistics page
    human_teams: int | None = None   # teams that had it on their route

    def snapshot_as_of(self, margin_days: int = 1) -> datetime:
        """Cutoff for the web the agent may see: midnight UTC `margin_days` before the game.

        Never the game's own day or later: a margin below one day is refused here, whoever asks.
        """
        if margin_days < MIN_MARGIN_DAYS:
            raise ValueError(f"the web must be cut off at least {MIN_MARGIN_DAYS} day before the game; "
                             f"margin_days={margin_days} is not allowed")
        day = date.fromisoformat(self.event_date) - timedelta(days=margin_days)
        return datetime(day.year, day.month, day.day, tzinfo=timezone.utc)

    @property
    def city(self) -> str:
        """The city the game was played in, from the game's title: "Бегущий Город Казань 2026" -> "Казань".

        The main game in St Petersburg, where Running City began, names no city: its title is
        "Бегущий Город 2026" and its slug is the bare year ("2026").
        """
        name = re.sub(r"(?i)^\s*(?:бегущий\s+город|running\s+city)[\s.:—–-]*", "", self.event_title)
        name = re.sub(r"[\s.,:—–-]*\b(?:19|20)\d{2}\b.*$", "", name).strip(" .,:—–-")
        if not name and re.fullmatch(r"(?:19|20)\d{2}", self.event):
            return "Санкт-Петербург"
        return name or self.event

    @property
    def human_rate(self) -> float | None:
        return self.human_taken / self.human_teams if self.human_teams else None


def save_tasks(tasks: list[Task], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        for t in tasks:
            f.write(json.dumps(asdict(t), ensure_ascii=False) + "\n")


def load_tasks(path: Path) -> list[Task]:
    from .filters import detect_media   # filters needs Task, so the import waits until here
    known = {f.name for f in fields(Task)}
    tasks = []
    with path.open(encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue
            row = json.loads(line)
            if "media" not in row:          # a file written before `media` existed
                row["media"] = detect_media(row.get("description", ""), row.get("image_urls", []))
                if row.get("has_video") and "video" not in row["media"]:
                    row["media"].append("video")
            tasks.append(Task(**{k: v for k, v in row.items() if k in known}))
    return tasks
