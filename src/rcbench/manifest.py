"""What exactly produced a run: code revision, settings, prompts, task files. Written to runs/<run>/run.json."""
from __future__ import annotations

import hashlib
import json
import os
import platform
import subprocess
import sys
import threading
from datetime import datetime, timezone
from importlib import metadata
from pathlib import Path

PACKAGES = ("rcbench", "anthropic", "perplexityai", "beautifulsoup4", "requests")


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _git(*args: str) -> str | None:
    try:
        out = subprocess.run(["git", *args], cwd=Path(__file__).parent, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() if out.returncode == 0 else None


def code_version() -> dict:
    """Git revision of the checkout the code runs from; `dirty` means uncommitted changes were in effect."""
    status = _git("status", "--porcelain")
    return {"git_commit": _git("rev-parse", "HEAD"), "git_branch": _git("rev-parse", "--abbrev-ref", "HEAD"),
            "git_dirty": bool(status) if status is not None else None}


def environment() -> dict:
    versions = {}
    for name in PACKAGES:
        try:
            versions[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            versions[name] = None
    return {"python": sys.version.split()[0], "platform": platform.platform(), "packages": versions}


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def fingerprint(*parts) -> str:
    """Short id of everything that can change a result; stamped on every results row."""
    blob = json.dumps(parts, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(blob.encode()).hexdigest()[:12]


def read(run_dir: Path) -> dict:
    return json.loads((run_dir / "run.json").read_text(encoding="utf-8"))


def write_whole(path: Path, text: str) -> None:
    """Write a file so that a reader never sees half of it, whoever else is writing the same file."""
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def write(run_dir: Path, manifest: dict) -> None:
    manifest["updated_at"] = now()
    write_whole(run_dir / "run.json", json.dumps(manifest, ensure_ascii=False, indent=2))


def notify(url: str | None, text: str) -> None:
    """POST a plain-text message to a webhook (an ntfy.sh topic works as is). Never fails the run."""
    if not url:
        return
    import requests
    try:
        requests.post(url, data=text.encode("utf-8"), headers={"Title": "rcbench"}, timeout=15).raise_for_status()
    except requests.RequestException as e:
        print(f"notification not delivered: {e}", file=sys.stderr)
