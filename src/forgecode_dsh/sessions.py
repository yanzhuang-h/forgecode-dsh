"""Find saved chats by ID and file timestamp without reading conversation contents."""

import json
import os
import re
import stat
from datetime import datetime, timezone
from pathlib import Path

from .state_io import check_private


def storage() -> Path:
    state = Path(os.getenv("XDG_STATE_HOME") or Path.home() / ".local/state")
    if not state.is_absolute():
        raise ValueError("Use an absolute state directory for XDG_STATE_HOME.")
    base = state / "forgecode-dsh"
    try:
        info = base.lstat()
    except FileNotFoundError:
        return base
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise ValueError("Expected a local session directory writable only by its owner.")
    return base


def session_metadata(root: Path) -> os.stat_result:
    check_private(root)
    meta = (root / "session.json").lstat()
    if not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid() or meta.st_nlink != 1:
        raise ValueError("Invalid session metadata file.")
    return meta


def saved_sessions() -> dict:
    base = storage()
    records = []
    skipped = 0
    if not base.exists():
        return {"sessions": [], "skipped": 0}
    for root in base.iterdir():
        if not re.fullmatch("[0-9a-f]{12}", root.name):
            continue
        try:
            meta = session_metadata(root)
            saved = datetime.fromtimestamp(meta.st_mtime, timezone.utc)
            records.append({"id": root.name, "saved_utc": saved.isoformat(timespec="seconds")})
        except (OSError, OverflowError, ValueError):
            skipped += 1
    records.sort(key=lambda r: (r["saved_utc"], r["id"]), reverse=True)
    return {"sessions": records, "skipped": skipped}


def list_sessions(as_json: bool) -> int:
    data = saved_sessions()
    if as_json:
        print(json.dumps(data, indent=2))
        return 0
    if data["sessions"]:
        for row in data["sessions"]:
            print(row["id"], "| saved", row["saved_utc"])
        print("Resume with: forgecode-dsh chat --resume ID --send-to-deepseek")
    else:
        print("No saved chats found. Try a local repair with forgecode-dsh demo --retry.")
    if data["skipped"]:
        print(f"Skipped {data['skipped']} incomplete or inaccessible entries.")
    return 0
