"""Account-scoped flyMusic sidebar catalog and display preferences."""

import hashlib
import json
import logging
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

logger = logging.getLogger(__name__)


def valid_user(user):
    return isinstance(user, str) and user != "shared" and re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", user)


def valid_ids(ids):
    return (isinstance(ids, list) and all(isinstance(key, str) and 0 < len(key) <= 480 for key in ids)
            and len(set(ids)) == len(ids))


def _file(home, user):
    digest = hashlib.sha256(user.encode()).hexdigest()
    return Path(home) / "config" / "sidebar-order" / f"{digest}.json"


def _read(file):
    try:
        with file.open(encoding="utf-8") as stream:
            state = json.load(stream)
        if isinstance(state, dict) and state.get("version") == 1:
            return state
    except FileNotFoundError:
        pass
    return None


def _write(file, state):
    file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=file.parent, delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(state, stream, ensure_ascii=False, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(file)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _legacy(user):
    location = os.environ.get("FNMUSIC_SIDEBAR_LEGACY_ORDER_FILE")
    if not location:
        return [], []
    try:
        state = _read(Path(location)) or {}
    except (OSError, ValueError):
        logger.warning("Could not read the legacy playlist order")
        return [], []
    entries = state.get("items")
    if state.get("userGuid") != user or not isinstance(entries, list):
        return [], []
    guids = [entry.get("guid") for entry in entries if isinstance(entry, dict)]
    if len(guids) != len(entries) or not valid_ids(guids):
        return [], []
    return ([guid for guid in guids if guid != state.get("fixedGuid")],
            [entry["guid"] for entry in entries if entry.get("visible") is False])


def _arrange(keys, preferred):
    active = set(keys)
    known = set(preferred)
    ordered = iter(key for key in preferred if key in active)
    return [next(ordered) if key in known else key for key in keys]


def apply_sidebar_order(data, home, user, recommendation_kind, *, complete=True):
    if not complete or not valid_user(user):
        return
    cards = {}
    rows = {}
    for row in data["list"]:
        guid = row.get("guid") if isinstance(row, dict) else None
        if not isinstance(guid, str) or not guid or len(guid) > 480:
            return
        kind = recommendation_kind(guid)
        key = f"recommend:{kind}" if kind else guid
        if key in cards:
            return
        rows[key] = row
        cards[key] = {"id": key, "name": str(row.get("name") or "未命名歌单")[:240]}
    try:
        file = _file(home, user)
        state = _read(file)
        if state is None:
            ids, hidden = _legacy(user)
            state = {"version": 1, "items": None, "ids": ids, "hidden": hidden}
        items = list(cards.values())
        if items != state["items"]:
            state["items"] = items
            _write(file, state)
        hidden = set(state["hidden"])
        keys = _arrange(list(cards), state["ids"])
        data["list"] = [rows[key] for key in keys if key not in hidden]
        if type(data.get("total")) is int:
            data["total"] = max(0, data["total"] - len(cards.keys() & hidden))
    except (OSError, ValueError, KeyError, TypeError):
        logger.warning("Could not load or save the playlist sidebar order", exc_info=True)


def _revision(state):
    keys = [card["id"] for card in state["items"]]
    return hashlib.sha256(json.dumps([keys, state["ids"], state["hidden"]]).encode()).hexdigest()


def _view(state):
    if not state:
        return {"ok": True, "items": [], "revision": None}
    by_id = {item["id"]: item for item in state["items"]}
    hidden = set(state["hidden"])
    return {"ok": True, "revision": _revision(state), "items": [
        {**by_id[key], "visible": key not in hidden} for key in _arrange(list(by_id), state["ids"])
    ]}


def manage(home, body, *, refresh_items=None):
    user = body["user_guid"]
    file = _file(home, user)
    try:
        state = _read(file)
        if refresh_items is not None:
            items = refresh_items((state or {}).get("items") or [])
            if state is not None:
                state["items"] = items
            elif items:
                ids, hidden = _legacy(user)
                state = {"version": 1, "items": items, "ids": ids, "hidden": hidden}
        if "ids" not in body:
            return 200, _view(state)
        if not state or body["revision"] != _revision(state):
            return 409, {"ok": False, "error": "歌单或设置已变化，请重新读取后再保存。"}
        ids, hidden = body["ids"], body["hidden"]
        present = {item["id"] for item in state["items"]}
        if set(ids) != present or not set(hidden).issubset(present):
            return 400, {"ok": False, "error": "请提交当前侧栏的完整歌单顺序。"}
        # Keep an unavailable item's position relative to the next surviving saved item.
        before = {}
        pending = []
        for key in state["ids"]:
            if key in present:
                before[key], pending = pending, []
            else:
                pending.append(key)
        state["ids"] = [entry for key in ids for entry in (*before.get(key, ()), key)] + pending
        state["hidden"] = [key for key in state["hidden"] if key not in present] + hidden
        _write(file, state)
        return 200, _view(state)
    except (OSError, ValueError, KeyError, TypeError):
        logger.warning("Could not read or update playlist sidebar preferences", exc_info=True)
        return 503, {"ok": False, "error": "侧栏排序数据暂时无法读取或保存。"}
