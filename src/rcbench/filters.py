"""Which checkpoints become benchmark tasks. Everything here runs at scrape time, before any model call.

A checkpoint is a task only if a text-only agent has a fair chance: the place is encoded (not printed), the
riddle is carried by its text, the organisers published the solution to grade against, and the same riddle
has not been taken already.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from difflib import SequenceMatcher

from .tasks import Task

SNAPSHOT_WINDOW = timedelta(days=365)   # how far back Perplexity's Time Machine reaches
WINDOW_WARNING_DAYS = 14

URL = re.compile(r"https?://\S+|www\.\S+", re.I)
VIDEO_HOST = re.compile(r"youtu\.?be|vimeo\.|rutube\.|vkvideo\.|vk\.com/(video|clip)|tiktok\.|dzen\.ru/video|\.(mp4|mov|webm)\b", re.I)
AUDIO_HOST = re.compile(r"soundcloud\.|music\.yandex|spotify\.|bandcamp\.|\.(mp3|ogg|wav|m4a)\b", re.I)
# A reference must start as its own word ("См. фото", not "смотровая") and stay inside one phrase.
_SEE = r"\b(?:см\.|см\s|смотри(?:те)?\s|посмотри(?:те)?\s|see\s|watch\s)\s*(?:на\s+|the\s+)?"
SEE_PICTURE = re.compile(_SEE + r"(?:[^\s.,;:!?]+\s+){0,2}?(?:рисун|фото|кадр|картин|изображен|схем|карт[уыае]|picture|photo|image)", re.I)
SEE_VIDEO = re.compile(_SEE + r"(?:видео|ролик|клип|video)", re.I)
HEAR_AUDIO = re.compile(r"\b(?:см\.|см\s|слушай(?:те)?\s|послушай(?:те)?\s|прослушай(?:те)?\s|listen\s)\s*(?:на\s+|to\s+|the\s+)*"
                        r"(?:аудио|запись|трек|мелоди|песн|музык|audio)|\bаудио(?:запись|файл|фрагмент|трек)?\b", re.I)

TEXT_SIMILARITY = 0.70       # riddle texts this close are the same riddle with a different on-site object
SOLUTION_SIMILARITY = 0.85   # the organisers explain both with the same "Отгадка"
MIN_TEXT_CHARS = 60          # shorter riddles ("См. рисунок. Найдите подарок.") look alike without being the same
MIN_SOLUTION_CHARS = 40      # and so do shorter solutions ("Загадана Wallstraße")


def detect_media(description: str, image_urls: list[str]) -> list[str]:
    """What the riddle needs besides its text: image, image_missing, video, audio, link."""
    media = []
    if image_urls:
        media.append("image")
    elif SEE_PICTURE.search(description):
        media.append("image_missing")      # the text points at a picture the page does not carry
    urls = URL.findall(description)
    if SEE_VIDEO.search(description) or any(VIDEO_HOST.search(u) for u in urls):
        media.append("video")
    if HEAR_AUDIO.search(description) or any(AUDIO_HOST.search(u) for u in urls):
        media.append("audio")
    if any(not VIDEO_HOST.search(u) and not AUDIO_HOST.search(u) for u in urls):
        media.append("link")               # the riddle continues on a page the agent may not be able to open
    return media


def _norm(text: str) -> str:
    return re.sub(r"[^a-zа-я0-9]+", " ", text.lower().replace("ё", "е")).strip()


def similar(a: str, b: str, threshold: float) -> bool:
    a, b = _norm(a), _norm(b)
    if not a or not b:
        return False
    m = SequenceMatcher(None, a, b, autojunk=False)
    # the two cheap upper bounds first: most pairs of riddles are nothing alike
    return m.real_quick_ratio() >= threshold and m.quick_ratio() >= threshold and m.ratio() >= threshold


def same_riddle(a: Task, b: Task) -> bool:
    if (min(len(a.description), len(b.description)) >= MIN_TEXT_CHARS
            and similar(a.description, b.description, TEXT_SIMILARITY)):
        return True
    return (min(len(a.explanation), len(b.explanation)) >= MIN_SOLUTION_CHARS
            and similar(a.explanation, b.explanation, SOLUTION_SIMILARITY))


def mark_duplicates(tasks: list[Task], known: list[Task] = ()) -> None:
    """Set `duplicate_of` on every riddle that repeats an earlier one, in `known` (other games) or in `tasks`.

    Only checkpoints that could be tasks take part, and a picture riddle is compared with picture riddles only,
    so a usable riddle is never dropped in favour of one that is excluded anyway.
    """
    def eligible(t: Task) -> bool:
        return exclusion_reason(t, with_images=True, ignore_duplicate=True) is None

    kept = [t for t in known if eligible(t) and not t.duplicate_of]
    for task in tasks:
        if task.duplicate_of or not eligible(task):   # a mark from an earlier pass stays: its twin may not be loaded now
            continue
        twin = next((k for k in kept if k.id != task.id and ("image" in k.media) == ("image" in task.media)
                     and same_riddle(k, task)), None)
        if twin:
            task.duplicate_of = twin.id
        else:
            kept.append(task)


def exclusion_reason(task: Task, with_images: bool = False, ignore_duplicate: bool = False) -> str | None:
    """Why a checkpoint is not a benchmark task, or None if it is one."""
    if task.kind != "riddle":
        return "address is given, no riddle"
    if not task.description.strip():
        return "no riddle text"
    if not task.explanation.strip():
        return "no published solution to grade against"
    for kind, reason in (("video", "needs a video"), ("audio", "needs audio"), ("link", "needs an external page"),
                         ("image_missing", "refers to a picture that is not on the page")):
        if kind in task.media:
            return reason
    if "image" in task.media and not with_images:
        return "needs a picture"
    if task.duplicate_of and not ignore_duplicate:
        return "duplicate of an earlier task"
    return None


def select(tasks: list[Task], mode: str, margin_days: int = 1, limit: int | None = None, with_images: bool = False,
           allow_old_games: bool = False, model_cutoff: date | str | None = None,
           only: list[str] | None = None) -> tuple[list[Task], dict[str, int], list[str]]:
    """The tasks a run covers, how many checkpoints each rule left out, and messages for the operator.

    Guardrail: only games played after the model's knowledge cutoff are run, in every mode and with no way
    around it. A game from before the cutoff may be in the model's training data, published answers and all,
    so its result says nothing about solving. The cutoff is required: without it nothing is selected.

    Guardrail: the web snapshot reaches 365 days back. An older game has no snapshot arm at all, and a closed
    or live result for it means nothing without an arm that searches the web as it was, so such games are
    refused in those modes; `allow_old_games` lets them through for closed and live only. The `dated` mode
    filters by publication date, which has no such window, so it takes games of any age.

    `only` narrows the run to the named checkpoints, after every rule above has had its say: a checkpoint a
    rule leaves out cannot be named back in.
    """
    if not model_cutoff:
        raise ValueError("GUARDRAIL: the model's knowledge cutoff is not given (--model-cutoff YYYY-MM-DD); "
                         "only games played after it may be run")
    cutoff = date.fromisoformat(model_cutoff) if isinstance(model_cutoff, str) else model_cutoff
    mark_duplicates(tasks)   # again, across everything loaded: the files may come from separate scrapes
    excluded: dict[str, int] = {}
    picked, notes = [], []
    for t in tasks:
        reason = exclusion_reason(t, with_images)
        if reason:
            excluded[reason] = excluded.get(reason, 0) + 1
        else:
            picked.append(t)

    known = [t for t in picked if date.fromisoformat(t.event_date) <= cutoff]
    if known:
        games = sorted({f"{t.event} ({t.event_date})" for t in known})
        notes.append(f"GUARDRAIL: {len(known)} tasks left out, their games were played on or before the model's "
                     f"knowledge cutoff {cutoff.isoformat()} and may be known from training: {', '.join(games)}")
        excluded["game not after the model's knowledge cutoff"] = len(known)
        picked = [t for t in picked if t not in known]

    now = datetime.now(timezone.utc)
    too_old = [t for t in picked if now - t.snapshot_as_of(margin_days) > SNAPSHOT_WINDOW]
    not_yet = [t for t in picked if t.snapshot_as_of(margin_days) > now]
    if too_old and (mode == "snapshot" or (mode != "dated" and not allow_old_games)):
        games = sorted({f"{t.event} ({t.event_date})" for t in too_old})
        notes.append(f"GUARDRAIL: {len(too_old)} tasks left out, their games are more than 365 days back and "
                     f"cannot be processed correctly: {', '.join(games)}")
        excluded["game older than the 365-day snapshot window"] = len(too_old)
        picked = [t for t in picked if t not in too_old]
    if not_yet:
        excluded["snapshot date is in the future"] = len(not_yet)
        picked = [t for t in picked if t not in not_yet]
    for event in sorted({t.event for t in picked} if mode != "dated" else ()):
        left = min((SNAPSHOT_WINDOW - (now - t.snapshot_as_of(margin_days))).days for t in picked if t.event == event)
        if 0 <= left <= WINDOW_WARNING_DAYS:
            notes.append(f"WARNING: {event} leaves the 365-day snapshot window in {left} days; finish its runs before that")
    if only:
        refused = sorted(set(only) - {t.id for t in picked})
        if refused:
            raise ValueError(f"--only names checkpoints that are not tasks of this run: {', '.join(refused)}")
        excluded["not named in --only"] = sum(t.id not in only for t in picked)
        picked = [t for t in picked if t.id in only]
    return (picked[:limit] if limit else picked), excluded, notes
