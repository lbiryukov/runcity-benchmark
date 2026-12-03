"""Turn a finished game's route pages on runcity.org into tasks.

Page layout (checked on berlin2026, November 2026): each route page is a
<dl class="route"> where a checkpoint is a <dt id="cpNNN"> followed by
<dd class="geo|description|quest|longanswer|answer|history">.
"""
from __future__ import annotations

import re
import time
from pathlib import Path

import requests
from bs4 import BeautifulSoup, Tag

from .filters import detect_media, mark_duplicates
from .tasks import Task

BASE = "https://www.runcity.org/ru/events"
USER_AGENT = "rcbench/0.2 (research benchmark)"
MONTHS = {m: i + 1 for i, m in enumerate(
    "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split())}


def fetch(url: str, raw_dir: Path, delay: float = 1.0, refresh: bool = False) -> str:
    """GET with an on-disk copy, so a re-run does not hit the site again (`refresh` downloads anew)."""
    raw_dir.mkdir(parents=True, exist_ok=True)
    cached = raw_dir / (re.sub(r"[^a-z0-9]+", "_", url.split("//", 1)[1].lower()).strip("_") + ".html")
    if cached.exists() and not refresh:
        return cached.read_text(encoding="utf-8")
    for attempt in range(6):  # the site drops connections now and then
        try:
            resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=90)
            resp.raise_for_status()
            break
        except (requests.ConnectionError, requests.Timeout):
            if attempt == 5:
                raise
            time.sleep(2 ** attempt * 2)
    resp.encoding = "utf-8"
    cached.write_text(resp.text, encoding="utf-8")
    time.sleep(delay)
    return resp.text


def parse_event(html: str, slug: str) -> tuple[str, str]:
    """Return (title, ISO date) from the event's main page."""
    soup = BeautifulSoup(html, "html.parser")
    parts = [p.strip() for p in (soup.title.get_text() if soup.title else "").split(" -\n")]
    title = next((p for p in parts if re.search(r"\d{4}", p)), slug)
    text = soup.get_text(" ", strip=True)
    m = re.search(r"Игра состоялась\s+(\d{1,2})\s+([а-я]+)", text)
    year = re.search(r"(20\d{2})", slug)
    if not m or m.group(2) not in MONTHS or not year:
        raise ValueError(f"{slug}: game date not found on the event page (is the game finished?)")
    return title, f"{int(year.group(1)):04d}-{MONTHS[m.group(2)]:02d}-{int(m.group(1)):02d}"


SERVICE_PAGES = {"all", "cp_stats", "history", "kml", "map"}


def parse_categories(html: str, slug: str) -> list[str]:
    """Category slugs, from the links on the game's routes index page."""
    found = re.findall(rf"/events/{re.escape(slug)}/routes/([a-z0-9_-]+)/", html)
    return [c for c in dict.fromkeys(found) if c not in SERVICE_PAGES and not re.fullmatch(r"cp\d+", c)]


def _text(node: Tag) -> str:
    for br in node.find_all("br"):
        br.replace_with("\n")
    lines = [re.sub(r"[ \t\xa0]+", " ", ln).strip() for ln in node.get_text().split("\n")]
    return "\n".join(ln for ln in lines if ln)


def parse_route(html: str, event: str, event_title: str, event_date: str, route: str) -> list[Task]:
    soup = BeautifulSoup(html, "html.parser")
    tasks: list[Task] = []
    for dt in soup.select("dl.route dt[id^=cp]"):
        dds: dict[str, Tag] = {}
        for sib in dt.find_next_siblings():
            if sib.name == "dt":
                break
            if sib.name == "dd" and sib.get("class"):
                dds.setdefault(sib["class"][0], sib)
        if "quest" not in dds or "geo" not in dds:
            continue  # start, finish and transit points carry no question
        lat = dds["geo"].select_one("abbr.latitude")
        lon = dds["geo"].select_one("abbr.longitude")
        if not lat or not lon:
            continue
        images = [a["href"] for a in dt.find_all("a", href=True) if "img.runcity.org" in a["href"]]
        cp = dt["id"].removeprefix("cp")
        label = re.sub(r"\s+", " ", dt.get_text(" ", strip=True)).removeprefix(cp).strip()
        description = _text(dds["description"]) if "description" in dds else ""
        explanation = ""
        if "longanswer" in dds:
            long = dds["longanswer"]
            for drop in long.select("h4, p"):
                drop.decompose()  # the "Отгадка" header and the repeated "Ответ: ..." line
            explanation = _text(long)
        answer = _text(dds["answer"]) if "answer" in dds else ""
        if not answer:
            continue  # registration points have a question slot but nothing to answer
        tasks.append(Task(
            id=f"{event}/cp{cp}", event=event, event_title=event_title, event_date=event_date,
            cp=cp, kind="riddle" if label.startswith("Загадка") else "address",
            place_label=label, description=description, question=_text(dds["quest"]),
            answers=[a.strip() for a in answer.split(";") if a.strip()],
            explanation=explanation,
            lat=float(lat["title"]), lon=float(lon["title"]),
            image_urls=images,
            media=detect_media(description, images),
            routes=[route],
        ))
    return tasks


def parse_stats(html: str) -> dict[str, tuple[int, int]]:
    """The game's statistics page: checkpoint number -> (teams credited, teams that had it), column "Все"."""
    stats: dict[str, tuple[int, int]] = {}
    for row in BeautifulSoup(html, "html.parser").select("table.team-list tr"):
        cells = row.find_all("td")
        link = cells[0].find("a", href=True) if cells else None
        cp = re.search(r"cp(\w+)/?$", link["href"]) if link else None
        total = re.search(r"(\d+)\s*/\s*(\d+)", cells[1].get_text(" ")) if len(cells) > 1 else None
        if cp and total:
            stats[cp.group(1)] = (int(total.group(1)), int(total.group(2)))
    return stats


def parse_results(html: str) -> list[dict]:
    """A category's results page: every team with its place, the number of checkpoints it was credited with,
    how many people it had, and the checkpoints it was not credited with (main ones and bonuses apart).
    No names are kept: a team is its start number. A team out of the standings has place None.
    """
    table = BeautifulSoup(html, "html.parser").find("table", class_="result")
    teams = []
    for item in table.find_all("tr", class_="team-list-item") if table else []:
        details = item.find_next_sibling("tr")
        if details is None or "result-details" not in (details.get("class") or []):
            details = None
        missed = {"incorrect_cps": [], "incorrect_bonuses": []}
        for block in details.find_all("div", class_="incorrect-cps") if details else []:
            current = None
            for el in block.find_all(["h4", "strong"]):
                if el.name == "h4":
                    marker = el.find("span", attrs={"data-id": True})
                    current = marker["data-id"].rsplit(".", 1)[-1] if marker else None
                elif "cp-num" in (el.get("class") or []) and current in missed:
                    missed[current].append(el.get_text(strip=True))
        place = item.find("td", class_="place").get_text(strip=True)
        taken = item.find("td", class_="quant").get_text(strip=True)
        players = details.find("div", class_="players") if details else None
        teams.append({"team": item.get("id") or "", "place": int(place) if place.isdigit() else None,
                      "taken": int(taken) if taken.isdigit() else None,
                      "members": len(players.find_all("div", class_="newline")) if players else None,
                      "missed": missed["incorrect_cps"], "missed_bonus": missed["incorrect_bonuses"]})
    return teams


def scrape_results(slug: str, routes: list[str], raw_dir: Path, refresh: bool = False) -> dict:
    """The results of the given categories of a finished game: {route: [team, ...]} (see `parse_results`)."""
    return {route: parse_results(fetch(f"{BASE}/{slug}/result/{route}/", raw_dir, refresh=refresh))
            for route in routes}


def scrape_event(slug: str, raw_dir: Path, known: list[Task] = (), refresh: bool = False) -> list[Task]:
    """All checkpoints of a game, merged across its categories, with team statistics and duplicates marked.

    `known` are tasks of games scraped earlier: a riddle repeated from one of them is marked as a duplicate.
    """
    title, event_date = parse_event(fetch(f"{BASE}/{slug}/", raw_dir, refresh=refresh), slug)
    categories = parse_categories(fetch(f"{BASE}/{slug}/routes/", raw_dir, refresh=refresh), slug)
    if not categories:
        raise ValueError(f"{slug}: no route categories found (routes are published after the game)")
    merged: dict[str, Task] = {}
    for cat in categories:
        html = fetch(f"{BASE}/{slug}/routes/{cat}/", raw_dir, refresh=refresh)
        for task in parse_route(html, slug, title, event_date, cat):
            if task.id in merged:
                merged[task.id].routes.append(cat)
            else:
                merged[task.id] = task
    stats = parse_stats(fetch(f"{BASE}/{slug}/routes/cp_stats/", raw_dir, refresh=refresh))
    for task in merged.values():
        task.human_taken, task.human_teams = stats.get(task.cp, (None, None))
    tasks = sorted(merged.values(), key=lambda t: t.cp)
    mark_duplicates(tasks, known)
    return tasks
