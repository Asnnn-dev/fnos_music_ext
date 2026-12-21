"""Configuration, refresh policy and durable snapshots for 每日30首."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import tempfile
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from weakref import WeakValueDictionary
from zoneinfo import ZoneInfo

GUID = "online:playlist:qq-daily"
FAKE_GUID = hashlib.md5(f"fnmusic-ext::{GUID}".encode()).hexdigest()
NAME = "每日30首"
CONFIG_KEY = "FNMUSIC_QQ_DAILY_BY_SCOPE"
GLOBAL_SCOPE = "all"
MAINTENANCE_PATH = "/api/maintenance/qq-daily"
DEFAULT_ATTEMPTS = 5
INTERVAL = 600
STALE_DATE_INTERVAL = 60
STALE_DATE_QUICK_RETRIES = 3
TRACK_MISMATCH_INTERVAL = 45
TRACK_MISMATCHES = {"different_tracks", "different_order"}
SHANGHAI = ZoneInfo("Asia/Shanghai")
logger = logging.getLogger(__name__)


def valid_scope(scope: str) -> bool:
    return scope == GLOBAL_SCOPE or bool(re.fullmatch(r"user:[a-zA-Z0-9_-]{1,128}", scope)
                                  and scope != "user:shared")


def _qq_https_url(link: str):
    if not isinstance(link, str):
        return None
    link = link.strip()
    if len(link) > 2048 or any(ord(char) <= 32 for char in link):
        return None
    try:
        parts = urlsplit(link)
    except ValueError:
        return None
    return parts if parts.scheme == "https" else None


def playlist_id(link: str) -> str:
    parts = _qq_https_url(link)
    if parts is None:
        return ""
    if parts.netloc == "i.y.qq.com" and parts.path == "/n2/m/share/details/taoge.html":
        query = parse_qs(parts.query, keep_blank_values=True)
        ids = query.get("id", []) + query.get("disstid", [])
        return ids[0] if len(ids) == 1 and re.fullmatch(r"[0-9]{1,20}", ids[0]) else ""
    patterns = {
        "y.qq.com": r"/n/(?:ryqq(?:_v2)?/playlist/([0-9]{1,20})/?|yqq/playlist/([0-9]{1,20})\.html)",
        "i2.y.qq.com": r"/a/playlist/([0-9]{1,20})/?",
    }
    pattern = patterns.get(parts.netloc)
    match = re.fullmatch(pattern, parts.path) if pattern else None
    return next(group for group in match.groups() if group) if match else ""


def short_playlist_link(link: str) -> str:
    parts = _qq_https_url(link)
    if (parts is None or parts.netloc not in {"c6.y.qq.com", "c.y.qq.com"}
            or parts.path != "/base/fcgi-bin/u"):
        return ""
    tokens = parse_qs(parts.query, keep_blank_values=True).get("__", [])
    if len(tokens) != 1 or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", tokens[0]):
        return ""
    return f"https://{parts.netloc}/base/fcgi-bin/u?__={tokens[0]}"


def canonical_playlist_link(identifier: str) -> str:
    return f"https://y.qq.com/n/ryqq/playlist/{identifier}"


def parse_configs(raw: str, *, patch: bool = False, allow_short: bool = False) -> dict:
    try:
        data = json.loads(raw or "{}")
    except (TypeError, ValueError):
        raise ValueError("QQ 日推配置不是有效 JSON") from None
    if not isinstance(data, dict) or len(data) > 512:
        raise ValueError("QQ 日推配置无效")
    result = {}
    for scope, record in data.items():
        if not valid_scope(scope):
            raise ValueError("QQ 日推账号配置无效")
        if patch and record is None:
            result[scope] = None
            continue
        if not isinstance(record, dict) or set(record) != {"link", "attempts"}:
            raise ValueError("QQ 日推账号配置无效")
        link, attempts = record["link"], record["attempts"]
        if allow_short and isinstance(link, str) and len(link) <= 4000:
            urls = re.findall(r"""https://[^\s<>"'，。；！？（）()【】]+""", link)
            if len(urls) == 1:
                link = urls[0]
        identifier = playlist_id(link)
        normalized = canonical_playlist_link(identifier) if identifier else ""
        if not normalized and allow_short:
            normalized = short_playlist_link(link)
        if not normalized:
            raise ValueError("请输入 QQ 音乐歌单的 HTTPS 分享链接")
        if type(attempts) is not int or not 1 <= attempts <= 144:
            raise ValueError("QQ 日推尝试次数须为 1 到 144 的整数")
        result[scope] = {"link": normalized, "attempts": attempts}
    return result


def china_day(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, SHANGHAI).date().isoformat()


def _failure_detail(run: dict) -> str | None:
    reason = run.get("reason")
    failed_check = (run.get("diagnostics") or {}).get("failed_check")
    details = {
        "different_tracks": "洛雪与 QQ 返回的曲目不同",
        "different_order": "洛雪与 QQ 的曲目相同，但顺序不同",
        "lx_page_mtime_mismatch": "洛雪分页返回的更新时间不一致",
        "lx_incomplete_page": "洛雪返回的分页曲目不完整",
        "lx_track_count": "洛雪返回的曲目数未通过 30 首校验",
        "qq_track_count": "QQ 返回的曲目数未通过 30 首校验",
        "lx_incomplete": "洛雪标记返回的歌单不完整",
        "lx_missing_track_id": "洛雪返回的曲目缺少标识",
        "qq_missing_track_id": "QQ 返回的曲目缺少标识",
        "lx_request_failed": "洛雪歌单请求失败",
        "qq_request_failed": "QQ 歌单请求失败",
        "qq_api_error": "QQ 歌单接口返回错误",
        "lx_invalid_mtime": "洛雪返回的更新时间无效",
        "qq_invalid_mtime": "QQ 返回的更新时间无效",
        "qq_missing_mtime": "QQ 没有提供更新时间",
    }
    if reason == "source_date":
        observed = run.get("observed_day")
        return f"歌单更新时间属于 {observed}，未通过日期校验" if observed else "歌单日期未通过校验"
    if failed_check in details and reason in {"missing_date", "network", "incomplete"}:
        return details[failed_check]
    return {
        "missing_date": "没有可用于校验的有效更新时间",
        "incomplete": "曲目数量或曲目标识未通过 30 首校验",
        "network": "歌单请求失败",
        "interrupted": "抓取中断",
        "storage": "歌单状态写入失败",
    }.get(reason)


def _set_retry_interval(run: dict) -> None:
    diagnostics = run.get("diagnostics") or {}
    qq_time = (diagnostics.get("qq") or {}).get("updated_at")
    qq_day = run.get("observed_day")
    if type(qq_time) is int and qq_time > 0:
        try:
            qq_day = china_day(qq_time)
        except (ValueError, OverflowError, OSError):
            pass
    yesterday = china_day(run["automatic_at"] - 86400)
    if qq_day == yesterday:
        stale_checks = run.get("stale_date_checks", 0) + 1
        run["stale_date_checks"] = stale_checks
        if stale_checks <= STALE_DATE_QUICK_RETRIES:
            run["retry_interval"] = STALE_DATE_INTERVAL
    else:
        run.pop("stale_date_checks", None)
        if diagnostics.get("failed_check") in TRACK_MISMATCHES:
            run["retry_interval"] = TRACK_MISMATCH_INTERVAL


def _next_automatic_at(run: dict, snapshot: dict, limit: int, now: float) -> float | None:
    day = china_day(now)
    if snapshot.get("day") == day or run.get("attempts", 0) >= limit:
        return None
    due = max(now, run.get("automatic_at", 0) + run.get("retry_interval", INTERVAL))
    return due if china_day(due) == day else None


def _atomic_write(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".qq-daily-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(state, file, ensure_ascii=False, separators=(",", ":"))
            file.flush()
            os.fsync(file.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


class DailyPlaylist:
    def __init__(self, root, fetch, clock=time.time):
        base = Path(root)
        legacy = base / "qq-daily"
        self.root = base / "config" / "qq-daily"
        if legacy.is_dir() and not self.root.exists():
            try:
                self.root.parent.mkdir(parents=True, exist_ok=True)
                legacy.rename(self.root)
            except OSError:
                self.root = legacy
        self.fetch = fetch
        self.clock = clock
        self.locks = WeakValueDictionary()

    def _path(self, scope: str, config: dict) -> Path:
        key = hashlib.sha256(f"{scope}:{playlist_id(config['link'])}".encode()).hexdigest()
        return self.root / f"{key}.json"

    def _read(self, path: Path) -> dict:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def snapshot(self, scope: str, config: dict) -> dict:
        return self._read(self._path(scope, config)).get("snapshot", {})

    def _log_attempt(self, run: dict, manual: bool, next_at: float | None) -> None:
        reason = run["reason"]
        entry = {
            "started_at": datetime.fromtimestamp(run["checked_at"], SHANGHAI).isoformat(timespec="seconds"),
            "attempt": run["fetches"],
            "trigger": "manual" if manual else "automatic",
            "automatic_attempt": None if manual else run["attempts"],
            "result": "success" if reason == "ready" else "failure",
            "reason": reason,
        }
        diagnostics = run.get("diagnostics")
        if diagnostics is not None:
            entry["diagnostics"] = diagnostics
            entry["observed_day"] = run.get("observed_day")
        if reason != "ready":
            entry["failure_detail"] = _failure_detail(run)
            entry["next_retry_at"] = (datetime.fromtimestamp(next_at, SHANGHAI).isoformat(timespec="seconds")
                                      if next_at is not None else None)
        try:
            with (self.root / "attempts.jsonl").open("a", encoding="utf-8") as log:
                log.write(json.dumps(entry, separators=(",", ":")) + "\n")
        except OSError as error:
            logger.warning("QQ daily attempt log write failed: %s", type(error).__name__)

    def status(self, scope: str, config: dict) -> dict:
        state = self._read(self._path(scope, config))
        snapshot = state.get("snapshot", {})
        now = self.clock()
        day = china_day(now)
        run = state.get("run", {}) if state.get("run", {}).get("day") == day else {}
        today = snapshot.get("day") == day
        count = run.get("attempts", 0)
        limit = config["attempts"]
        return {"day": day, "source_day": snapshot.get("day"), "observed_day": run.get("observed_day"),
                "track_count": len(snapshot.get("tracks", [])), "attempts": count, "limit": limit,
                "reason": run.get("reason", "ready" if today else "waiting"),
                "checked_at": run.get("checked_at"),
                "failure_detail": _failure_detail(run),
                "next_at": _next_automatic_at(run, snapshot, limit, now)}

    async def refresh(self, scope: str, config: dict, *, manual: bool = False) -> dict:
        path = self._path(scope, config)
        lock = self.locks.get(path)
        if lock is None:
            lock = self.locks[path] = asyncio.Lock()
        if lock.locked():
            return {**self.status(scope, config), "busy": True}
        async with lock:
            state = self._read(path)
            now = self.clock()
            day = china_day(now)
            run = state.get("run", {})
            if run.get("day") != day:
                run = {"day": day, "attempts": 0}
                state["run"] = run
            due = _next_automatic_at(run, state.get("snapshot", {}), config["attempts"], now)
            if not manual and (due is None or now < due):
                return self.status(scope, config)
            run["fetches"] = run.get("fetches", run["attempts"]) + 1
            if not manual:
                run.update(attempts=run["attempts"] + 1, automatic_at=now, retry_interval=INTERVAL)
            run.update(checked_at=now, reason="interrupted", observed_day=None)
            run.pop("diagnostics", None)
            _atomic_write(path, state)

            try:
                await self._fetch_snapshot(config, state, run)
                if not manual and run["reason"] != "ready":
                    _set_retry_interval(run)
                try:
                    _atomic_write(path, state)
                except OSError:
                    run["reason"] = "storage"
                    raise
            finally:
                self._log_attempt(run, manual, self.status(scope, config)["next_at"])
            return self.status(scope, config)

    async def _fetch_snapshot(self, config: dict, state: dict, run: dict) -> None:
        day = run["day"]
        try:
            payload = await self.fetch(playlist_id(config["link"]))
            diagnostics = payload.get("diagnostics")
            if isinstance(diagnostics, dict):
                run["diagnostics"] = diagnostics
            if payload.get("fetch_error"):
                run["reason"] = "network"
                return
            timestamp = payload.get("updated_at")
            observed = china_day(timestamp) if type(timestamp) is int and timestamp > 0 else None
            rows = payload.get("tracks")
            run["observed_day"] = observed
            if observed != day or china_day(self.clock()) != day:
                run["reason"] = "source_date" if observed else "missing_date"
            elif not isinstance(rows, list) or len(rows) != 30 or not all(
                isinstance(row, dict) and isinstance(row.get("id"), str)
                and re.fullmatch(r"lx:tx:[A-Za-z0-9]+", row["id"]) for row in rows
            ) or len({row["id"] for row in rows}) != 30:
                run["reason"] = "incomplete"
            else:
                state["snapshot"] = {"day": day, "updated_at": timestamp,
                                     "cover": payload.get("cover") or "", "tracks": rows}
                run["reason"] = "ready"
        except Exception as error:
            # HTTP exceptions can contain remote URLs. Log the class only.
            logger.warning("QQ daily fetch failed: %s", type(error).__name__)
            run["reason"] = "network"
