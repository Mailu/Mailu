#!/usr/bin/env python3
"""Report the IMAP listener and the background index rebuild independently."""
import imaplib
import json
import subprocess
from pathlib import Path


PROGRESS_FILE = Path("/mail/usr/run/mail-index-progress.json")
REBUILD_MARKERS = (Path("/mail/.fts-rebuild-pending"), Path("/mail/.index-rebuild-pending"))


def imap_ready(host="127.0.0.1", port=143):
    try:
        with imaplib.IMAP4(host, port, timeout=3) as imap:
            return imap.noop()[0] == "OK"
    except (OSError, imaplib.IMAP4.error):
        return False


def rebuild_status():
    # Until supervisord answers, a migration may still queue a rebuild.
    try:
        result = subprocess.run(
            ["supervisorctl", "status", "mail-index-rebuild"],
            capture_output=True, text=True, timeout=3,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {"state": "pending"}
    fields = result.stdout.split(maxsplit=2)
    if len(fields) < 2 or fields[0] != "mail-index-rebuild":
        return {"state": "pending"}
    # Check the markers after the worker: it removes the last one before it exits.
    if not any(marker.exists() for marker in REBUILD_MARKERS):
        return {"state": "complete"}
    if fields[1] == "RUNNING":
        state = "running"
    elif fields[1] in {"EXITED", "FATAL", "STOPPED"}:
        state = "failed"
    else:
        return {"state": "pending"}
    try:
        progress = json.loads(PROGRESS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        progress = {}
    if not isinstance(progress, dict):
        progress = {}
    if state == "failed":
        # The worker has stopped, so its last queue counters are out of date.
        progress.pop("active", None)
        progress.pop("queued", None)
    return progress | {"state": state}


if __name__ == "__main__":
    ready = imap_ready()
    print(json.dumps({"imap_ready": ready, "index_rebuild": rebuild_status()}))
    raise SystemExit(0 if ready else 1)
