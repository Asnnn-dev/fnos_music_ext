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
        fetch.return_value = {"updated_at": int(now), "tracks": []}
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


def test_attempt_log_preserves_qq_reason_count_and_standard_retry(tmp_path):
    now = datetime(2026, 12, 19, tzinfo=qqdaily.SHANGHAI).timestamp()
    config = {"link": "https://y.qq.com/n/ryqq/playlist/123", "attempts": 5}
    diagnostics = {"qq": {"updated_at": int(now), "track_count": 3,
                          "valid_track_count": 0, "skipped_track_count": 3},
                   "failed_check": "qq_no_valid_tracks"}
    fetch = AsyncMock(return_value={"updated_at": int(now), "tracks": [], "diagnostics": diagnostics})
    service = qqdaily.DailyPlaylist(tmp_path, fetch, lambda: now)

    result = asyncio.run(service.refresh("all", config))
    assert result["reason"] == "incomplete"
    assert result["next_at"] == now + 600
    log = json.loads((service.root / "attempts.jsonl").read_text())
    assert log["diagnostics"] == diagnostics
    assert "缺少有效 ID" in log["failure_detail"]
    assert log["next_retry_at"] == "2026-12-19T00:10:00+08:00"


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


@pytest.mark.parametrize("sync_all", [False, True])
def test_virtual_playlist_global_scope_keeps_qq_track_order(tmp_path, monkeypatch, sync_all):
    now = datetime(2026, 12, 17, tzinfo=qqdaily.SHANGHAI).timestamp()
    config = {"link": "https://y.qq.com/n/ryqq/playlist/123", "attempts": 5}
    tracks = rows(count=27)
    tracks.insert(11, tracks[9])
    fetch = AsyncMock(return_value={"updated_at": int(now), "tracks": tracks})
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
    monkeypatch.setattr(proxy_app, "_HOME", str(tmp_path))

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
    daily_path = service._path(qqdaily.GLOBAL_SCOPE, config)
    previous_daily_state = json.loads(daily_path.read_text())
    previous_daily_state["snapshot"].pop("name")
    daily_path.write_text(json.dumps(previous_daily_state))
    monkeypatch.setitem(proxy_app.CONF, "qq_daily_by_scope",
                        json.dumps({qqdaily.GLOBAL_SCOPE: config, "user:alice": config}))

    guid = qqdaily.FAKE_GUID
    detail = f"/music/api/v1/playlist/detail?guid={guid}"
    url = f"/music/api/v1/track/playlist-detail/list?playlistGUID={guid}&page=2&size=10"
    cover_path = "/music/api/v1/static/cover"
    first_cover = client.get(detail, headers=alice).json()["data"]["coverId"]
    assert first_cover.endswith("20261217")
    now += 86400
    fetch.return_value = {"updated_at": int(now), "tracks": tracks, "cover": "https://y.qq.com/1218.jpg"}
    asyncio.run(service.refresh(qqdaily.GLOBAL_SCOPE, config))
    new_card = client.get(detail, headers=alice).json()["data"]
    new_cover = new_card["coverId"]
    assert new_card["guid"] == guid and new_cover != first_cover and new_cover.endswith("20261218")

    cover_response = AsyncMock(side_effect=lambda *args: proxy_app.Response(content=args[-1]))
    monkeypatch.setattr(proxy_app, "_playlist_cover_response", cover_response)
    for cover_url in (f"{cover_path}?coverId={new_cover}", f"{cover_path}/{new_cover}_w120.jpg",
                      f"{cover_path}?coverId={first_cover}", f"{cover_path}?coverId=track_{guid}"):
        response = client.get(cover_url, headers=alice)
        assert response.text == "https://y.qq.com/1218.jpg"
        assert response.headers["Cache-Control"] == "private, no-store"
    assert client.get(cover_path, params={"coverId": new_cover}).status_code == 404
    for headers in (alice, bob):
        list_card = client.get(path, headers=headers).json()["data"]["list"][0]
        assert list_card["name"] == qqdaily.NAME and list_card["coverId"] == new_cover
        assert client.get(detail, headers=headers).json()["data"]["guid"] == guid
        result = client.get(url, headers=headers).json()["data"]
        assert result["total"] == 28
        assert [track["title"].removeprefix("☁️ ") for track in result["list"]] == [
            row["title"] for row in tracks[10:20]]
    scope = "playlist:" + "c" * 32
    added = {"link": "https://y.qq.com/n/ryqq/playlist/456", "attempts": 7, "name": "周末听歌"}
    configs = {qqdaily.GLOBAL_SCOPE: config, scope: added}
    monkeypatch.setitem(proxy_app.CONF, "qq_daily_by_scope", json.dumps(configs))
    real_guid = qqdaily.playlist_guid(scope)
    added_guid = proxy_app.fake_official_guid(real_guid)
    added_detail = f"/music/api/v1/playlist/detail?guid={added_guid}"
    added_tracks = f"/music/api/v1/track/playlist-detail/list?playlistGUID={added_guid}"

    def sidebar():
        return asyncio.run(proxy_app._maintenance_request(
            "POST", proxy_app.SIDEBAR_ORDER_PATH, {"user_guid": "alice"}))[1]["items"]

    assert {"id": real_guid, "name": "周末听歌", "visible": True} in sidebar()
    assert {"id": qqdaily.GUID, "name": qqdaily.NAME, "visible": True} in sidebar()
    empty = client.get(added_detail, headers=alice).json()["data"]
    assert (empty["name"], empty["trackCount"]) == ("周末听歌", 0)
    assert client.get(added_tracks, headers=alice).json()["data"]["list"] == []
    fetch.return_value = {"fetch_error": True}
    assert asyncio.run(service.refresh(scope, added, manual=True))["reason"] == "network"
    assert any(card["guid"] == real_guid and card["trackCount"] == 0
               for card in client.get(path, headers=alice).json()["data"]["list"])

    fetch.return_value = {"name": "来源歌单名", "tracks": rows("B", 45), "cover": "https://y.qq.com/ordinary.jpg"}
    asyncio.run(service.refresh(scope, added, manual=True))
    assert [card["name"] for card in client.get(path, headers=alice).json()["data"]["list"]] == [
        qqdaily.NAME, "周末听歌",
    ]
    added_card = client.get(added_detail, headers=bob).json()["data"]
    assert added_card["trackCount"] == 45
    assert added_card["coverId"].endswith("20261218") and added_card["coverId"] != new_cover
    assert client.get(cover_path, headers=bob, params={"coverId": added_card["coverId"]}).text == (
        "https://y.qq.com/ordinary.jpg")
    now += 86400
    fetch.return_value = {"name": "来源歌单名", "tracks": rows("B", 45), "cover": "https://y.qq.com/ordinary-next.jpg"}
    asyncio.run(service.refresh(scope, added, manual=True))
    next_card = client.get(added_detail, headers=bob).json()["data"]
    assert next_card["guid"] == added_card["guid"] and next_card["coverId"].endswith("20261219")
    assert client.get(detail, headers=bob).json()["data"]["coverId"] == new_cover
    assert client.get(cover_path, headers=bob, params={"coverId": next_card["coverId"]}).text == (
        "https://y.qq.com/ordinary-next.jpg")
    assert client.get(added_tracks, headers=bob).json()["data"]["total"] == 45
    configs[scope]["enabled"] = False
    monkeypatch.setitem(proxy_app.CONF, "qq_daily_by_scope", json.dumps(configs))
    assert [card["name"] for card in client.get(path, headers=alice).json()["data"]["list"]] == [qqdaily.NAME]
    assert client.get(added_detail, headers=alice).json()["code"] != 0
    assert all(item["id"] != real_guid for item in sidebar())
    assert client.get(path).json()["data"]["list"] == []
    assert client.get(detail).json()["code"] != 0
    assert client.get(url).json()["code"] != 0



def test_added_qq_playlist_has_independent_refresh_and_accepts_unchanged_source(tmp_path):
    now = datetime(2026, 12, 21, tzinfo=qqdaily.SHANGHAI).timestamp()
    config = {"link": "https://y.qq.com/n/ryqq/playlist/456", "attempts": 3}
    daily = AsyncMock(return_value={"updated_at": int(now), "tracks": rows()})
    ordinary = AsyncMock(return_value={
        "name": "周末听歌", "tracks": rows("B", 45), "updated_at": int(now - 86400),
    })
    scope = "playlist:" + "a" * 32
    service = qqdaily.DailyPlaylist(tmp_path, daily, lambda: now, fetch_playlist=ordinary)

    async def run():
        added = await service.refresh(scope, config, manual=True)
        assert (added["reason"], added["name"], added["track_count"], added["attempts"]) == (
            "ready", "周末听歌", 45, 0,
        )
        await service.refresh(scope, config)
        ordinary.assert_awaited_once_with("456")
        daily.assert_not_awaited()
        assert not service.snapshot(qqdaily.GLOBAL_SCOPE, config)
        await service.refresh(qqdaily.GLOBAL_SCOPE, config)
        assert len(service.snapshot(qqdaily.GLOBAL_SCOPE, config)["tracks"]) == 30
        assert len(service.snapshot(scope, config)["tracks"]) == 45
        assert service.snapshot(scope, {**config, "name": "我的歌单"})["name"] == "我的歌单"
        assert service.snapshot(scope, config)["name"] == "周末听歌"
        assert qqdaily.playlist_scope(qqdaily.playlist_guid(scope)) == scope

    asyncio.run(run())



def test_regular_qq_playlist_can_require_todays_source_without_limiting_tracks(tmp_path):
    now = datetime(2026, 12, 21, tzinfo=qqdaily.SHANGHAI).timestamp()
    scope = "playlist:" + "d" * 32
    config = {"link": "https://y.qq.com/n/ryqq/playlist/789", "attempts": 5, "require_current_day": True}
    saved = qqdaily.parse_configs(json.dumps({scope: config}))[scope]
    daily = AsyncMock()
    ordinary = AsyncMock()
    service = qqdaily.DailyPlaylist(tmp_path, daily, lambda: now, fetch_playlist=ordinary)

    async def run():
        nonlocal now
        ordinary.return_value = {"updated_at": int(now - 86400), "tracks": rows("QQ", 50)}
        for attempt, interval in enumerate((60, 60, 60, 600), 1):
            state = await service.refresh(scope, saved)
            assert state["reason"] == "source_date"
            assert state["attempts"] == attempt and state["next_at"] == now + interval
            now += interval
        ordinary.return_value = {"name": "新歌推荐", "updated_at": int(now), "tracks": rows("QQ", 50)}
        state = await service.refresh(scope, saved)
        assert state["reason"] == "ready"
        assert state["track_count"] == 50 and state["next_at"] is None
        daily.assert_not_awaited()

    asyncio.run(run())


def test_qq_playlist_switches_are_independent_and_keep_saved_settings(monkeypatch):
    daily = {"link": "https://y.qq.com/n/ryqq/playlist/123", "attempts": 5}
    ordinary = {"link": "https://y.qq.com/n/ryqq/playlist/456", "attempts": 7}
    scope = "playlist:" + "b" * 32
    other = "playlist:" + "c" * 32
    configs = {"all": daily, scope: {**ordinary, "enabled": False},
               other: {"link": "https://y.qq.com/n/ryqq/playlist/789", "attempts": 3}}
    monkeypatch.setitem(proxy_app.CONF, "qq_daily_by_scope", json.dumps(configs))
    monkeypatch.setitem(proxy_app.CONF, "qq_daily_enabled", True)
    assert proxy_app._qq_playlist_configs() == {"all": daily, other: configs[other]}
    assert proxy_app._qq_playlist_configs(include_disabled=True) == configs
    assert not proxy_app._qq_playlist_snapshot(qqdaily.playlist_guid(scope))

    monkeypatch.setitem(proxy_app.CONF, "qq_daily_enabled", False)
    configs[scope]["enabled"] = True
    monkeypatch.setitem(proxy_app.CONF, "qq_daily_by_scope", json.dumps(configs))
    assert proxy_app._qq_playlist_configs() == {scope: configs[scope], other: configs[other]}
