"""NAS download results retained independently of the running task queue."""
from __future__ import annotations

from datetime import datetime, tzinfo
import json
import logging
import os
from pathlib import Path
import re
import tempfile
import threading
import time
from typing import Iterable
from uuid import NAMESPACE_URL, uuid5


RECENT_LIMIT = 50
STATE_FILE = Path("config") / "download-history.json"
_TERMINAL_STATES = {"saved", "existing", "failed"}
_PROXY_LOG = re.compile(r"proxy\.log(?:\.\d{4}-\d{2}-\d{2}\.\d{8})?")
_SAVED_LOG = re.compile(
    r"(?P<time>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3}) "
    r"\[INFO\] fnmusic_proxy: \[diag\] tee_saved "
    r"guid=(?P<guid>online:\S+) title=(?P<title>.+) artist=(?P<artist>.+) "
    r"ext=[a-zA-Z0-9]+ (?:tee=True(?: promoted=1)?|tee=False promoted=1)"
)
_logger = logging.getLogger("fnmusic_proxy")


def _result(record: object) -> dict | None:
    if not isinstance(record, dict):
        return None
    key = record.get("id")
    finished = record.get("finished_at")
    state = record.get("state")
    title = record.get("title")
    if (not isinstance(key, str) or not re.fullmatch(r"[a-f0-9]{32}", key)
            or type(finished) not in (int, float) or not 0 < finished <= 253402300799
            or not isinstance(state, str) or state not in _TERMINAL_STATES
            or not isinstance(title, str) or not title.strip()):
        return None

    def text(field: str) -> str:
        value = record.get(field)
        return value[:512] if isinstance(value, str) else ""

    started = record.get("started_at")
    if type(started) not in (int, float) or not 0 < started <= finished:
        started = finished
    done = record.get("bytes_done")
    total = record.get("bytes_total")
    playlists = record.get("playlists")
    return {
        "id": key, "title": title[:512], "artist": text("artist"),
        "playlists": [name[:512] for name in playlists if isinstance(name, str) and name]
        if isinstance(playlists, list) else [],
        "favorite": record.get("favorite") is True,
        "recovered": record.get("recovered") is True,
        "state": state, "message": text("message"),
        "started_at": started, "finished_at": finished,
        "bytes_done": done if type(done) is int and done >= 0 else 0,
        "bytes_total": total if type(total) is int and total > 0 else None,
    }


def _newest(records: Iterable[object]) -> list[dict]:
    def ordered(items):
        return sorted(items, key=lambda row: row["finished_at"], reverse=True)

    unique = {}
    for raw in records:
        row = _result(raw)
        if row is not None:
            unique[row["id"]] = row
        if len(unique) > RECENT_LIMIT * 2:
            unique = {item["id"]: item for item in ordered(unique.values())[:RECENT_LIMIT]}
    return ordered(unique.values())[:RECENT_LIMIT]


def saved_log_results(
    lines: Iterable[str], *, zone: tzinfo | None = None, before: float | None = None,
) -> list[dict]:
    """Recover completed library saves with known title and artist from proxy logs."""
    def results():
        for line in lines:
            if "[diag] tee_saved " not in line:
                continue
            match = _SAVED_LOG.fullmatch(line.rstrip("\r\n"))
            if match is None:
                continue
            title, artist = match["title"].strip(), match["artist"].strip()
            if title in ("", "?") or artist in ("", "?") or " artist=" in title:
                continue
            try:
                timestamp = datetime.fromisoformat(match["time"].replace(",", "."))
                finished = timestamp.replace(tzinfo=zone).timestamp()
            except (ValueError, OverflowError, OSError):
                continue
            if before is not None and finished >= before:
                continue
            identity = f"fnmusic:download:{match['time']}:{match['guid']}"
            yield {
                "id": uuid5(NAMESPACE_URL, identity).hex, "title": title, "artist": artist,
                "state": "saved", "finished_at": finished, "recovered": True,
            }

    return _newest(results())


def _log_lines(directory: Path):
    try:
        paths = sorted(directory.glob("proxy.log*"))
    except OSError:
        _logger.warning("Could not enumerate proxy logs for download history")
        return
    for path in paths:
        if not _PROXY_LOG.fullmatch(path.name) or path.is_symlink() or not path.is_file():
            continue
        try:
            with path.open(encoding="utf-8", errors="replace") as stream:
                yield from stream
        except OSError:
            _logger.warning("Could not read a proxy log for download history")


class DownloadHistory:
    def __init__(self, path: Path, log_directory: Path | None = None):
        self.path = path
        self.log_directory = log_directory
        self._started_at = time.time()
        self._lock = threading.Lock()
        self._results: list[dict] | None = None

    def _load(self) -> None:
        if self._results is not None:
            return
        try:
            records = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(records, list):
                raise ValueError("download history must be a list")
            self._results = _newest(records)
            return
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            _logger.warning("Could not read saved download history")
        # A first task can finish before anyone visits the page. Only import
        # logs preceding this process so its own completion is not counted twice.
        self._results = (saved_log_results(_log_lines(self.log_directory), before=self._started_at)
                         if self.log_directory else [])
        self._save()

    def _save(self) -> None:
        temp = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.path.parent,
                prefix=self.path.name + ".", suffix=".part", delete=False,
            ) as file:
                temp = Path(file.name)
                json.dump(self._results, file, ensure_ascii=False, allow_nan=False)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temp, self.path)
        except (OSError, ValueError):
            _logger.warning("Could not persist download history")
            if temp is not None:
                try:
                    temp.unlink(missing_ok=True)
                except OSError:
                    pass

    def recent(self) -> list[dict]:
        with self._lock:
            self._load()
            return list(self._results)

    def record(self, *records: dict) -> None:
        with self._lock:
            self._load()
            self._results = _newest((*self._results, *records))
            self._save()
