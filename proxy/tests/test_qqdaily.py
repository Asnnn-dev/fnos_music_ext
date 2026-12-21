import asyncio
import json
from datetime import datetime
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

from proxy import app as proxy_app
from proxy import qqdaily


def rows(prefix="A", count=30):
    return [
        {"id": f"lx:tx:{prefix}{i}", "source": "lx", "lx_source": "tx",
         "title": f"{prefix} song {i}", "artist": "Artist", "duration_s": 180}
        for i in range(count)
    ]


@pytest.mark.parametrize("url", ["https://y.qq.com.evil.test/n/ryqq/playlist/123",
                                 "https://y.qq.com@evil.test/n/ryqq/playlist/123",
                                 "https://y.qq.com/n/ryqq/songDetail/123"])
def test_config_rejects_non_playlist_url(url):
    with pytest.raises(ValueError, match="分享链接"):
        qqdaily.parse_configs(json.dumps({"all": {"link": url, "attempts": 5}}))


def test_schedule_persists_limit_preserves_snapshot_and_allows_manual_retry(tmp_path):
    now = datetime(2026, 12, 17, tzinfo=qqdaily.SHANGHAI).timestamp()
    original = now
    config = {"link": "https://y.qq.com/n/ryqq/playlist/123", "attempts": 2}
    fetch = AsyncMock()

    async def run():
        nonlocal now
        service = qqdaily.DailyPlaylist(tmp_path, fetch, lambda: now)
        fetch.return_value = {"updated_at": int(now), "tracks": rows()}
        assert (await service.refresh("all", config))["reason"] == "ready"
        assert (await service.refresh("all", config))["attempts"] == 1
        now += 86400
        assert (await service.refresh("all", config))["reason"] == "source_date"
        restarted = qqdaily.DailyPlaylist(tmp_path, fetch, lambda: now)
        now += 59
        assert (await restarted.refresh("all", config))["attempts"] == 1
        assert fetch.await_count == 2
        now += 1
        fetch.return_value = {"updated_at": int(now), "tracks": rows("B", count=29)}
        exhausted = await restarted.refresh("all", config)
        assert exhausted["source_day"] == qqdaily.china_day(original)
        assert exhausted["reason"] == "incomplete"
        assert exhausted["attempts"] == 2
        assert exhausted["next_at"] is None
        now += qqdaily.INTERVAL
        await restarted.refresh("all", config)
        assert fetch.await_count == 3
        fetch.return_value = {"updated_at": int(now), "tracks": rows("B")}
        recovered = await restarted.refresh("all", config, manual=True)
        assert recovered["attempts"] == 2
        assert recovered["reason"] == "ready"
        assert restarted.snapshot("all", config)["tracks"] == rows("B")
        assert not restarted.snapshot("user:alice", config)

    asyncio.run(run())

    entries = [json.loads(line) for line in
               (tmp_path / "config" / "qq-daily" / "attempts.jsonl").read_text().splitlines()]
    assert [(entry["started_at"], entry["attempt"], entry["trigger"],
             entry["automatic_attempt"], entry["result"], entry["reason"]) for entry in entries] == [
        ("2026-12-17T00:00:00+08:00", 1, "automatic", 1, "success", "ready"),
        ("2026-12-18T00:00:00+08:00", 1, "automatic", 1, "failure", "source_date"),
        ("2026-12-18T00:01:00+08:00", 2, "automatic", 2, "failure", "incomplete"),
        ("2026-12-18T00:11:00+08:00", 3, "manual", None, "success", "ready"),
    ]
    assert entries[1]["next_retry_at"] == "2026-12-18T00:01:00+08:00"
    assert entries[2]["next_retry_at"] is None


def test_attempt_log_continues_from_legacy_counter_and_omits_exception_details(tmp_path):
    now = datetime(2026, 12, 18, 1, tzinfo=qqdaily.SHANGHAI).timestamp()
    config = {"link": "https://y.qq.com/n/ryqq/playlist/123", "attempts": 5}
    fetch = AsyncMock(side_effect=RuntimeError("private URL"))
    service = qqdaily.DailyPlaylist(tmp_path, fetch, lambda: now)
    legacy = tmp_path / "qq-daily"
    legacy.mkdir()
    path = legacy / service._path("all", config).name
    path.write_text(json.dumps({"run": {"day": qqdaily.china_day(now), "attempts": 2}}))

    service = qqdaily.DailyPlaylist(tmp_path, fetch, lambda: now)
    assert not legacy.exists()
    assert asyncio.run(service.refresh("all", config))["attempts"] == 3
    assert json.loads((service.root / "attempts.jsonl").read_text()) == {
        "started_at": "2026-12-18T01:00:00+08:00",
        "attempt": 3,
        "trigger": "automatic",
        "automatic_attempt": 3,
        "result": "failure",
        "reason": "network",
        "failure_detail": "歌单请求失败",
        "next_retry_at": "2026-12-18T01:10:00+08:00",
    }


def test_attempt_log_preserves_source_diagnostics_when_dates_do_not_match(tmp_path):
    now = datetime(2026, 12, 19, tzinfo=qqdaily.SHANGHAI).timestamp()
    config = {"link": "https://y.qq.com/n/ryqq/playlist/123", "attempts": 5}
    diagnostics = {
        "lx": {"updated_at": None, "track_count": 30},
        "qq": {"updated_at": int(now), "track_count": 30},
        "same_tracks": True,
        "order_matches": False,
        "failed_check": "different_order",
    }
    fetch = AsyncMock(return_value={"updated_at": None, "tracks": rows(), "diagnostics": diagnostics})
    service = qqdaily.DailyPlaylist(tmp_path, fetch, lambda: now)

    result = asyncio.run(service.refresh("all", config))
    assert result["reason"] == "missing_date"
    assert result["next_at"] == now + 45
    log = json.loads((service.root / "attempts.jsonl").read_text())
    assert log["reason"] == "missing_date"
    assert log["diagnostics"] == diagnostics
    assert log["failure_detail"] == "洛雪与 QQ 的曲目相同，但顺序不同"
    assert log["next_retry_at"] == "2026-12-19T00:00:45+08:00"


def test_quick_stale_date_retries_revert_to_standard_interval(tmp_path):
    now = datetime(2026, 12, 19, tzinfo=qqdaily.SHANGHAI).timestamp()
    original = now
    config = {"link": "https://y.qq.com/n/ryqq/playlist/123", "attempts": 5}
    fetch = AsyncMock(return_value={"updated_at": int(now) - 86400, "tracks": rows()})
    service = qqdaily.DailyPlaylist(tmp_path, fetch, lambda: now)

    async def run():
        nonlocal now
        for i, interval in enumerate((60, 60, 60, 600), start=1):
            result = await service.refresh("all", config)
            assert result["reason"] == "source_date"
            assert result["attempts"] == i
            assert result["next_at"] == now + interval
            now += interval - 1
            assert (await service.refresh("all", config))["attempts"] == i
            now += 1
        fetch.return_value = {"updated_at": int(now), "tracks": rows()}
        assert (await service.refresh("all", config))["reason"] == "ready"

    asyncio.run(run())
    assert now == original + 780


def test_track_mismatch_retry_survives_restart_and_does_not_skip_validation(tmp_path):
    now = datetime(2026, 12, 19, tzinfo=qqdaily.SHANGHAI).timestamp()
    config = {"link": "https://y.qq.com/n/ryqq/playlist/123", "attempts": 5}
    fetch = AsyncMock(return_value={"updated_at": None, "tracks": rows(), "diagnostics": {
        "qq": {"updated_at": int(now)}, "failed_check": "different_tracks",
    }})
    service = qqdaily.DailyPlaylist(tmp_path, fetch, lambda: now)

    async def run():
        nonlocal now
        assert (await service.refresh("all", config))["reason"] == "missing_date"
        assert service.snapshot("all", config) == {}
        restarted = qqdaily.DailyPlaylist(tmp_path, fetch, lambda: now)
        now += 44
        assert (await restarted.refresh("all", config))["attempts"] == 1
        now += 1
        fetch.return_value = {"updated_at": int(now), "tracks": rows()}
        assert (await restarted.refresh("all", config))["reason"] == "ready"

    asyncio.run(run())
    assert fetch.await_count == 2


@pytest.mark.parametrize("sync_all", [False, True])
def test_virtual_playlist_global_scope_keeps_qq_track_order(tmp_path, monkeypatch, sync_all):
    now = datetime(2026, 12, 17, tzinfo=qqdaily.SHANGHAI).timestamp()
    config = {"link": "https://y.qq.com/n/ryqq/playlist/123", "attempts": 5}
    fetch = AsyncMock(return_value={"updated_at": int(now), "tracks": rows()})
    service = qqdaily.DailyPlaylist(tmp_path, fetch, lambda: now)
    asyncio.run(service.refresh("user:alice", config))
    monkeypatch.setattr(proxy_app.app.state, "qq_daily_service", service, raising=False)
    monkeypatch.setitem(proxy_app.CONF, "qq_daily_enabled", True)
    monkeypatch.setitem(proxy_app.CONF, "qq_daily_by_scope", json.dumps({"user:alice": config}))
    monkeypatch.setitem(proxy_app.CONF, "public_playlists_sync_all", sync_all)
    monkeypatch.setitem(proxy_app.CONF, "public_playlists_enabled", False)
    monkeypatch.setattr(proxy_app, "_recommend_injectable_kinds", lambda user: [])
    monkeypatch.setattr(proxy_app, "_netease_account_playlist_allowed", lambda user: False)
    monkeypatch.setattr(proxy_app, "_observe_official_playlists", AsyncMock())
    monkeypatch.setattr(proxy_app, "_online_favorite_set_for_user", AsyncMock(return_value=set()))
    monkeypatch.setattr(proxy_app.sidebar_order, "apply_sidebar_order", lambda *args, **kwargs: None)

    async def auth(request, _upstream):
        user = request.headers.get("x-test-user")
        return bool(user), user or "shared", None

    monkeypatch.setattr(proxy_app, "_probe_upstream_auth", auth)
    transport = httpx.MockTransport(lambda request: httpx.Response(
        200, json={"code": 0, "data": {"list": [], "total": 0}}))
    monkeypatch.setattr(proxy_app.app.state, "upstream_client",
                        httpx.AsyncClient(transport=transport, base_url="http://unix"), raising=False)
    client = TestClient(proxy_app.app)
    alice, bob = {"x-test-user": "alice"}, {"x-test-user": "bob"}
    path = "/music/api/v1/playlist/list"
    assert client.get(path, headers=alice).json()["data"]["list"] == []
    asyncio.run(service.refresh(qqdaily.GLOBAL_SCOPE, config))
    monkeypatch.setitem(proxy_app.CONF, "qq_daily_by_scope",
                        json.dumps({qqdaily.GLOBAL_SCOPE: config, "user:alice": config}))

    guid = qqdaily.FAKE_GUID
    detail = f"/music/api/v1/playlist/detail?guid={guid}"
    url = f"/music/api/v1/track/playlist-detail/list?playlistGUID={guid}&page=2&size=10"
    for headers in (alice, bob):
        assert client.get(path, headers=headers).json()["data"]["list"][0]["name"] == qqdaily.NAME
        assert client.get(detail, headers=headers).json()["data"]["guid"] == guid
        result = client.get(url, headers=headers).json()["data"]
        assert result["total"] == 30
        assert [track["title"].removeprefix("☁️ ") for track in result["list"]] == [
            row["title"] for row in rows()[10:20]]
    assert client.get(path).json()["data"]["list"] == []
    assert client.get(detail).json()["code"] != 0
    assert client.get(url).json()["code"] != 0
