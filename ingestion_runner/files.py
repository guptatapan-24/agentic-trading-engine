"""Local file handling: pending zips, quarantine, ledger, retained scratch. Nothing here ever deletes data except the
zips of sessions the database has verified; everything else is moved to the quarantine folder."""
from __future__ import annotations

import hashlib
import json
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path

from nfo_pipeline.acquire import daily_session

SCRATCH_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})_([0-9a-f]{12})\.parquet$")


def zip_sessions(input_dir):
    """[(date or None, path)] for every zip under input/. The date comes from the FILE NAME, never mtime."""
    input_dir = Path(input_dir)
    if not input_dir.is_dir():
        return []
    return [(daily_session(path.name), path) for path in sorted(input_dir.rglob("*.zip"))]


def _unique_target(folder, name):
    target = folder / name
    counter = 1
    while target.exists():
        target = folder / f"{Path(name).stem}.{counter}{Path(name).suffix}"
        counter += 1
    return target


def quarantine_path(path, quarantine_dir, reason):
    """MOVE a file out of the way. Quarantine sits outside input/, so the package never sees it again."""
    folder = Path(quarantine_dir) / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    folder.mkdir(parents=True, exist_ok=True)
    target = _unique_target(folder, Path(path).name)
    shutil.move(str(path), str(target))
    (folder / (target.name + ".reason.txt")).write_text(reason + "\n", encoding="utf-8")
    return target


def quarantine_stale(input_dir, quarantine_dir, latest):
    """Zips whose date is not strictly newer than the DB's latest (or cannot be read from the name) are moved."""
    moved = []
    for session, path in zip_sessions(input_dir):
        if session is None:
            reason = "file name is not GFDLNFO_CONTRACT_DDMMYYYY.zip"
        elif latest is not None and session <= latest:
            reason = f"session {session} is not newer than the database's latest {latest}"
        else:
            continue
        moved.append((path.name, str(quarantine_path(path, quarantine_dir, reason))))
    return moved


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def append_ledger(ledger_path, filename, session, sha256):
    Path(ledger_path).parent.mkdir(parents=True, exist_ok=True)
    row = {"filename": filename, "date": session.isoformat(), "sha256": sha256,
           "completed_at": datetime.now(timezone.utc).isoformat()}
    with open(ledger_path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(row) + "\n")


def retained_scratch(scratch_dir):
    scratch_dir = Path(scratch_dir)
    return sorted(scratch_dir.glob("*.parquet")) if scratch_dir.is_dir() else []


def scratch_batch_prefix(path):
    match = SCRATCH_RE.match(Path(path).name)
    return match.group(2) if match else None
