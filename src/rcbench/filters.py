"""Which checkpoints become benchmark tasks. Everything here runs at scrape time, before any model call.

A checkpoint is a task only if a text-only agent has a fair chance: the place is encoded (not printed), the
riddle is carried by its text, the organisers published the solution to grade against, and the same riddle
has not been taken already.
"""
from __future__ import annotations

import re
from difflib import SequenceMatcher

from .tasks import Task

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
MIN_SOLUTION_CHARS = 40      # shorter solutions ("Загадана Wallstraße") look alike without being the same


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
    if similar(a.description, b.description, TEXT_SIMILARITY):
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
