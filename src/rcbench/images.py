"""The pictures attached to riddles, kept in the repository.

A picture is part of the riddle: the teams got it together with the text. `rcbench images` downloads the
attachments of every riddle of a game from img.runcity.org once and keeps them under `data/images/<event>/`,
with an `index.json` that says which file belongs to which checkpoint. A run then shows the stored file, so
every solver of every run sees the same bytes, whatever the site does later.

What is stored is a re-encoded copy, not the download: decoded, turned upright, scaled down to `MAX_SIDE`
and written anew, so nothing travels with it but the pixels (no EXIF, no comments, no file name). A solver
is handed the bytes and never the address: the address is on runcity.org, where the answers are.

An attachment that is not a picture (one checkpoint carries an mp3) is recorded as skipped and never shown.
"""
from __future__ import annotations

import hashlib
import io
import json
import time
from pathlib import Path
from typing import Callable

import requests

from . import manifest as M
from .tasks import Task

ROOT = Path("data") / "images"
MAX_SIDE = 1568            # a longer side is scaled down by the API anyway; past it a picture only costs more
PNG_LIMIT = 1_500_000      # a drawing stays a PNG; a photograph saved as PNG is written as JPEG instead
JPEG_QUALITY = 90
USER_AGENT = "rcbench/0.2 (research benchmark)"
ATTEMPTS = 15


class NotAPicture(ValueError):
    """The attachment is something else: a sound file, a document, a broken download."""


def index_path(home: Path, event: str) -> Path:
    return home / ROOT / event / "index.json"


def read_index(home: Path, event: str) -> dict:
    path = index_path(home, event)
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def normalise(raw: bytes) -> tuple[bytes, str, tuple[int, int]]:
    """The picture as it is stored and shown: (bytes, "png" or "jpeg", (width, height))."""
    from PIL import Image, ImageOps, UnidentifiedImageError

    try:
        with Image.open(io.BytesIO(raw)) as opened:
            was_png = opened.format == "PNG"
            img = ImageOps.exif_transpose(opened)          # upright, since the orientation tag is not kept
            img.load()
    except (UnidentifiedImageError, OSError, ValueError) as e:
        raise NotAPicture(str(e)) from e
    if img.mode in ("RGBA", "LA", "PA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        img = Image.new("RGB", rgba.size, "white")         # the site shows it on a white page
        img.paste(rgba, mask=rgba.getchannel("A"))
    elif img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    if max(img.size) > MAX_SIDE:
        scale = MAX_SIDE / max(img.size)
        img = img.resize((max(1, round(img.width * scale)), max(1, round(img.height * scale))), Image.LANCZOS)
    clean = Image.frombytes(img.mode, img.size, img.tobytes())   # the pixels alone: no profile, no text chunks

    def encode(fmt: str, **options) -> bytes:
        out = io.BytesIO()
        clean.save(out, fmt, **options)
        return out.getvalue()

    if was_png:
        data = encode("PNG", optimize=True)
        if len(data) <= PNG_LIMIT:
            return data, "png", clean.size
    return encode("JPEG", quality=JPEG_QUALITY, optimize=True), "jpeg", clean.size


def _download(url: str) -> bytes:
    """GET, patiently: the site resets about every second new connection while it is being set up, and now
    and then leaves one hanging. A short wait for the connection and many attempts get every file through."""
    for attempt in range(ATTEMPTS):
        try:
            resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=(20, 60))
            resp.raise_for_status()
            return resp.content
        except (requests.ConnectionError, requests.Timeout):
            if attempt == ATTEMPTS - 1:
                raise
            time.sleep(min(2 ** attempt, 10))
    raise AssertionError("unreachable")


def fetch_event(tasks: list[Task], home: Path, refresh: bool = False,
                download: Callable[[str], bytes] = _download, delay: float = 0.5) -> dict[str, int]:
    """Download and store the attachments of the riddles in `tasks` (one game). Returns counts.

    A checkpoint whose attachments are already stored, for the same addresses, is left alone unless `refresh`.
    """
    counts = {"riddles": 0, "stored": 0, "kept": 0, "skipped": 0}
    by_event: dict[str, list[Task]] = {}
    for task in tasks:
        if task.kind == "riddle" and task.image_urls:
            by_event.setdefault(task.event, []).append(task)
    for event, riddles in by_event.items():
        folder = home / ROOT / event
        folder.mkdir(parents=True, exist_ok=True)
        index = read_index(home, event)
        for task in riddles:
            counts["riddles"] += 1
            if not refresh and of_task(home, task, index) is not None:
                counts["kept"] += sum("file" in e for e in index[task.id])
                counts["skipped"] += sum("skipped" in e for e in index[task.id])
                continue
            entries = []
            for n, url in enumerate(task.image_urls, 1):
                raw = download(url)
                source = {"source": url, "source_sha256": hashlib.sha256(raw).hexdigest(), "source_bytes": len(raw)}
                try:
                    data, fmt, (width, height) = normalise(raw)
                except NotAPicture:
                    entries.append({**source, "skipped": "not a picture"})
                    counts["skipped"] += 1
                    continue
                name = f"cp{task.cp}_{n}.{'jpg' if fmt == 'jpeg' else fmt}"
                (folder / name).write_bytes(data)
                entries.append({**source, "file": name, "format": fmt, "sha256": hashlib.sha256(data).hexdigest(),
                                "bytes": len(data), "width": width, "height": height})
                counts["stored"] += 1
                time.sleep(delay)
            index[task.id] = entries
            M.write_whole(index_path(home, event), json.dumps(index, ensure_ascii=False, indent=1, sort_keys=True))
    return counts


def of_task(home: Path, task: Task, index: dict | None = None) -> list[dict] | None:
    """The stored pictures of a checkpoint, in the order of the page: [{"file": path from the repository
    root, "format", "sha256", ...}]. None if they were not downloaded, or not for the addresses the task has now.
    """
    entries = (read_index(home, task.event) if index is None else index).get(task.id)
    if entries is None or [e.get("source") for e in entries] != list(task.image_urls):
        return None
    out = []
    for entry in entries:
        if "file" not in entry:
            continue
        path = ROOT / task.event / entry["file"]
        if not (home / path).exists():
            return None
        out.append({**entry, "file": path.as_posix()})
    return out


def read(home: Path, picture: dict) -> bytes:
    """The bytes of a stored picture, checked against the hash the run recorded for it."""
    data = (home / picture["file"]).read_bytes()
    if hashlib.sha256(data).hexdigest() != picture["sha256"]:
        raise ValueError(f"{picture['file']} is not the picture this run recorded (the file has changed)")
    return data
