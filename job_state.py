"""Local status cache for jobs that already have a submission receipt."""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
import re
import tempfile

JOB_ID = re.compile(r"[a-f0-9]{16}")
REMOTE_FAILURE = {"ERROR", "FAILED", "CANCELLED", "CANCELED", "TIMEOUT", "TIMED_OUT", "STOPPED"}


def remote_phase(response):
    if response.returncode:
        return "UNKNOWN"
    match = re.search(r"KernelWorkerStatus\.([A-Z_]+)", response.stdout)
    return match.group(1) if match else "UNKNOWN"


def record(folder, state):
    date = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    draft = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=folder, delete=False) as handle:
            draft = Path(handle.name)
            json.dump({"state": state, "checked_at": date}, handle)
        draft.replace(folder / "status.json")
    except OSError:
        # Status is a convenience cache. It must not hide the real job result.
        pass
    finally:
        if draft is not None:
            try:
                draft.unlink(missing_ok=True)
            except OSError:
                pass


def recent(base, limit=15):
    rows = []
    for provider in ("qwen", "wan"):
        for receipt in (base / provider).glob("*/receipt.json"):
            folder = receipt.parent
            if not JOB_ID.fullmatch(folder.name):
                continue
            try:
                # List only local metadata. Never open notebook sources or prompts here.
                modified = receipt.stat().st_mtime
            except OSError:
                continue
            timestamp = dt.datetime.fromtimestamp(modified, tz=dt.timezone.utc).isoformat(timespec="seconds")
            try:
                status = json.loads((folder / "status.json").read_text(encoding="utf-8"))
                if not isinstance(status, dict):
                    status = {}
            except (OSError, ValueError):
                status = {}
            rows.append({"provider": provider, "id": folder.name, "state": status.get("state", "não consultado"),
                         "checked_at": status.get("checked_at"), "registered_at": timestamp})
    return sorted(rows, key=lambda row: row["registered_at"], reverse=True)[:limit]
