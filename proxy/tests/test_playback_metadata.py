"""Metadata must describe the playback representation, including cold requests."""
import asyncio
import json
import time
from collections import OrderedDict

import httpx
import pytest

from proxy import app as pa


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(pa, "_ONLINE_META", OrderedDict())
    monkeypatch.setattr(pa, "_LX_URL_PIN", {})
    monkeypatch.setattr(pa, "_NETEASE_URL_PIN", {})
    monkeypatch.setattr(pa, "_SEARCH_CACHE", {})
    monkeypatch.setattr(pa, "_DIRECT_TARGET_BINDINGS", pa.DirectTargetBindings())
    monkeypatch.setattr(pa, "_retained_track", lambda *a: (None, None))
    monkeypatch.setattr(pa, "find_cache_file", lambda *a, **k: None)
    monkeypatch.setattr(pa, "read_lyric_cache", lambda *a: None)
    monkeypatch.setitem(pa.CONF, "lx_enabled", True)
    monkeypatch.setitem(pa.CONF, "netease_enabled", True)
    monkeypatch.setitem(pa.CONF, "play_quality", "lossless")
    monkeypatch.setitem(pa.CONF, "cache_dir", str(tmp_path))
    monkeypatch.setitem(pa.CONF, "online_track_label", "")

    async def no_local(*a):
        return None

    async def no_favorites(*a):
        return set()

    monkeypatch.setattr(pa, "resolve_local_play", no_local)
    monkeypatch.setattr(pa, "_online_favorite_set", no_favorites)


def request(guid="online:lx:kw:format"):
    return pa.Request({"type": "http", "method": "GET", "app": pa.app,
                       "path": "/music/api/v1/track/metadata", "headers": [],
                       "query_string": f"guid={guid}".encode()})


def test_registry_keeps_media_fields_and_re_registration_does_not_erase_them():
    guid = "online:lx:kw:format"
    pa.register_online_meta([{"guid": guid, "title": "Track", "artist": "Artist",
                             "duration_s": 10, "ext": "flac", "file_size": 1234,
                             "audio_spec": {"sampleRate": 96000}}])
    pa.register_online_meta_one(guid, "Track", "Artist", duration_s=10)
    meta = pa._online_meta_for_request(request(), guid)
    assert meta["ext"] == "flac"
    assert meta["file_size"] == 1234
    assert meta["audio_spec"] == {"sampleRate": 96000}


@pytest.mark.anyio
@pytest.mark.parametrize("catalog,actual", [("mp3", "flac"), ("flac", "mp3")])
async def test_duration_fast_path_uses_shared_playback_resolution(monkeypatch, catalog, actual):
    guid = "online:lx:kw:format"
    pa.register_online_meta([{"guid": guid, "title": "Track", "duration_s": 60,
                             "ext": catalog, "audio_spec": {"sampleRate": 192000}}])
    calls = []
    entered, release = asyncio.Event(), asyncio.Event()

    async def resolve(req):
        calls.append(dict(req.url.params))
        entered.set()
        await release.wait()
        return httpx.Response(200, json={"ok": True, "data": {
            "url": "https://media.test/track", "ext": actual, "file_size": 7654}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(resolve),
                                 base_url="http://lx.test") as client:
        monkeypatch.setattr(pa, "get_lx_client", lambda app: client)
        meta_task = asyncio.create_task(pa.track_metadata(request()))
        await entered.wait()
        stream_task = asyncio.create_task(pa.resolve_lx_url_shared(client, "lx:kw:format"))
        await asyncio.sleep(0)
        release.set()
        response, stream = await asyncio.gather(meta_task, stream_task)
        payload = json.loads(response.body)["data"]
        assert stream["ext"] == actual
        assert len(calls) == 1
        for obj in (payload, payload["track"]):
            assert obj["format"] == actual
            spec = obj["audioSpec"]
            assert spec["path"].endswith("." + actual)
            assert spec["format"] == spec["codec"] == spec["container"] == actual
            assert not any(k in spec for k in ("sampleRate", "bitDepth", "bitrate"))


def test_download_representation_does_not_overwrite_playback_spec():
    song = "lx:kw:format"
    play = pa._lx_url_cache_key(song, "lossless", "playback", None, None)
    download = pa._lx_url_cache_key(song, "standard", "download", 4, None)
    pa._lx_url_pin_store(play, {"url": "https://media.test/play", "ext": "flac"})
    pa._lx_url_pin_store(download, {"url": "https://media.test/download", "ext": "mp3"})
    assert play != download
    assert pa._LX_URL_PIN[play][0]["ext"] == "flac"


@pytest.mark.anyio
async def test_cached_file_metadata_skips_online_resolution(monkeypatch, tmp_path):
    import wave
    path = tmp_path / "audio.wav"
    with wave.open(str(path), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(8000)
        audio.writeframes(b"\0" * 16000)
    monkeypatch.setattr(pa, "find_cache_file", lambda *a, **k: str(path))
    monkeypatch.setattr(pa, "get_lx_client", lambda *a: pytest.fail("cached file must skip LX"))
    response = await pa.track_metadata(request())
    spec = json.loads(response.body)["data"]["audioSpec"]
    assert spec["format"] == "wav"
    assert spec["sampleRate"] == 8000
    assert spec["size"] == path.stat().st_size


@pytest.mark.anyio
@pytest.mark.parametrize("force_mp3", [False, True])
async def test_stream_prefix_corrects_format_without_polluting_download(monkeypatch, force_mp3):
    # The same endpoint can report a stale ext; bytes at offset zero win.
    song = "lx:kw:format"
    capped = "high" if force_mp3 else None
    play = pa._lx_url_cache_key(song, pa._lx_target_quality(capped), "playback", None, capped)
    pa._LX_URL_PIN[play] = ({"url": "https://media.test/test", "ext": "mp3"}, time.monotonic()+60)
    download = pa._lx_url_cache_key(song, "standard", "download", 4, None)
    pa._LX_URL_PIN[download] = ({"url": "https://media.test/dl", "ext": "mp3"}, time.monotonic()+60)
    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda req: httpx.Response(
        200, content=b"fLaC"+b"\0"*100, headers={"Content-Type": "audio/mpeg"}))
    monkeypatch.setattr(pa.httpx, "AsyncClient", lambda **kw: real_client(transport=transport, **kw))
    async def selected(*a, **k):
        return pa._LX_URL_PIN[play][0]
    async def info(*a, **k):
        return {"title": "Track"}
    monkeypatch.setattr(pa, "resolve_lx_url_shared", selected)
    monkeypatch.setattr(pa, "_fetch_online_info", info)
    monkeypatch.setattr(pa, "get_lx_client", lambda *a: None)
    opened = await pa._open_online_stream(request(), "online:lx:kw:format", None, force_mp3=force_mp3)
    assert opened[2] == "flac"
    await opened[0].aclose()
    await opened[1].aclose()
    assert pa._LX_URL_PIN[play][0]["ext"] == "flac"
    assert pa._LX_URL_PIN[download][0]["ext"] == "mp3"


@pytest.mark.anyio
async def test_metadata_uses_existing_direct_representation_without_resolving(monkeypatch):
    guid = "online:lx:kw:format"
    pa.register_online_meta([{"guid": guid, "title": "Track", "duration_s": 60, "ext": "mp3"}])
    generation = pa._DIRECT_PLAY_GENERATIONS["lx"]
    target = pa.DirectMediaTarget(
        provider="lx", platform="kw", canonical_id="lx:kw:format",
        url="https://media.test/direct", ext="flac", file_size=1234,
        reuse_deadline=time.monotonic()+60, source_generation=generation)
    pa._DIRECT_TARGET_BINDINGS.put(pa._direct_scope(request()), guid, target, generation, 60)
    monkeypatch.setitem(pa.CONF, pa._DIRECT_PLAY_CONF_KEYS["lx"], True)
    monkeypatch.setattr(pa, "get_lx_client", lambda *a: pytest.fail("bound target must skip resolution"))
    payload = json.loads((await pa.track_metadata(request())).body)["data"]
    assert payload["format"] == "flac"
    assert payload["audioSpec"]["size"] == 1234


@pytest.mark.anyio
async def test_netease_metadata_uses_selected_media_instead_of_catalog(monkeypatch):
    guid = "online:netease:123"
    pa.register_online_meta([{"guid": guid, "title": "Track", "duration_s": 60, "ext": "flac",
                             "audio_spec": {"sampleRate": 96000}}])
    calls = []
    async def selected(client, song_id, **kwargs):
        calls.append(song_id)
        pa._NETEASE_URL_PIN[song_id] = (
            "https://media.test/audio", time.monotonic()+60, {"ext": "mp3"})
        return "https://media.test/audio"
    monkeypatch.setattr(pa, "resolve_netease_url", selected)
    monkeypatch.setattr(pa, "get_musicbox_client", lambda *a: None)
    payload = json.loads((await pa.track_metadata(request(guid))).body)["data"]
    assert calls == ["123"]
    assert payload["format"] == payload["audioSpec"]["format"] == "mp3"
    assert "sampleRate" not in payload["audioSpec"]


@pytest.mark.anyio
@pytest.mark.parametrize("account,expected_artist", [
    ("owner", "周杰伦"), ("other", "未知歌手"), ("shared", "未知歌手"), ("", "未知歌手"),
])
async def test_cold_playback_metadata_recovers_only_current_users_missing_tags(
    monkeypatch, tmp_path, account, expected_artist,
):
    guid = "online:lx:tx:format"
    monkeypatch.setenv("FNMUSIC_PLAY_HISTORY_DIR", str(tmp_path / "history"))
    pa.dailyrec.record_online_play("owner", guid, {
        "title": "历史歌名", "artist": "周杰伦", "album": "历史专辑", "ext": "mp3",
    })
    pa.dailyrec.record_online_play("shared", guid, {"title": "共享历史", "artist": "共享歌手"})

    async def auth(*_):
        return bool(account), account, None

    async def info(*_, **__):
        return {"title": "来源提供的歌名", "artist": "未知歌手", "duration_s": 60}

    async def media(*_, **__):
        return {"ext": "flac", "file_size": 7654}

    monkeypatch.setattr(pa, "_probe_upstream_auth", auth)
    monkeypatch.setattr(pa, "get_upstream_client", lambda *_: None)
    monkeypatch.setattr(pa, "_online_info", info)
    monkeypatch.setattr(pa, "get_lx_client", lambda *_: None)
    monkeypatch.setattr(pa, "resolve_lx_url_shared", media)
    payload = json.loads((await pa.track_metadata(request(guid))).body)["data"]

    for track in (payload, payload["track"]):
        assert track["title"] == "来源提供的歌名"
        assert track["artists"][0]["name"] == expected_artist
        assert track["audioSpec"]["format"] == "flac"
        assert track["audioSpec"]["size"] == 7654


@pytest.mark.anyio
async def test_playback_metadata_replaces_source_placeholders_with_registered_tags(monkeypatch):
    guid = "online:lx:tx:format"
    pa.register_online_meta_one(guid, "还在流浪", "周杰伦", "最伟大的作品")

    async def info(*_, **__):
        return {"title": "未知曲目", "artist": "未知歌手", "duration_s": 266}

    async def media(*_, **__):
        return {"ext": "flac"}

    monkeypatch.setattr(pa, "_online_info", info)
    monkeypatch.setattr(pa, "get_lx_client", lambda *_: None)
    monkeypatch.setattr(pa, "resolve_lx_url_shared", media)
    monkeypatch.setattr(pa, "get_upstream_client", lambda *_: pytest.fail("complete cache avoids history lookup"))
    payload = json.loads((await pa.track_metadata(request(guid))).body)["data"]
    for track in (payload, payload["track"]):
        assert track["title"] == "还在流浪"
        assert track["artists"][0]["name"] == "周杰伦"
        assert track["audioSpec"]["format"] == "flac"


@pytest.mark.anyio
async def test_original_file_spec_matches_daily_history_and_range(monkeypatch, tmp_path):
    import wave

    guid = "online:lx:tx:queueTrack"
    account = "queue-user"
    audio_path = tmp_path / "queue.wav"
    with wave.open(str(audio_path), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(8000)
        audio.writeframes(b"\0" * 16000)

    async def auth(*_):
        return True, account, None

    async def official_history(*_):
        return {"code": 0, "data": {"list": [], "total": 0}}

    monkeypatch.setenv("FNMUSIC_PLAY_HISTORY_DIR", str(tmp_path / "history"))
    monkeypatch.setattr(pa, "_probe_upstream_auth", auth)
    monkeypatch.setattr(pa, "get_upstream_client", lambda *_: None)
    monkeypatch.setattr(pa, "fetch_upstream_envelope", official_history)
    monkeypatch.setattr(pa, "_online_favorite_set_for_user", lambda *_: pa._online_favorite_set())
    monkeypatch.setattr(pa, "find_cache_file",
                        lambda track, **_: str(audio_path) if track == guid else None)
    monkeypatch.setattr(pa, "_qq_playlist_snapshot", lambda *_: {
        "updated_at": 1760000000, "tracks": [{
            "id": "lx:tx:queueTrack", "title": "Track", "artist": "Artist",
            "duration_s": 15, "ext": "flac", "file_size": 99999,
        }],
    })
    pa.dailyrec.record_online_play(account, guid, {"title": "Track", "artist": "Artist"})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=pa.app),
                                 base_url="http://test") as client:
        playlist = await client.get("/music/api/v1/track/playlist-detail/list",
                                    params={"playlistGUID": pa.qqdaily.GUID})
        history = await client.get("/music/api/v1/play-history/list")
        playlist_track = playlist.json()["data"]["list"][0]
        history_track = history.json()["data"]["list"][0]
        assert playlist_track["guid"] == history_track["guid"]
        params = {"guid": playlist_track["guid"]}
        detail = await client.get("/music/api/v1/track/audio-info", params=params)
        stream = await client.get("/music/api/v1/track/stream", params=params,
                                  headers={"Range": "bytes=0-63"})
    expected_spec = detail.json()["data"]["audioSpec"]
    assert expected_spec["format"] == "wav"
    assert expected_spec["sampleRate"] == 8000
    assert playlist_track["audioSpec"] == history_track["audioSpec"] == expected_spec
    assert stream.status_code == 206
    assert stream.headers["Content-Range"] == f"bytes 0-63/{expected_spec['size']}"
    assert stream.content == audio_path.read_bytes()[:64]


@pytest.mark.anyio
async def test_uncached_original_selection_replaces_queue_catalog_and_is_saved(monkeypatch, tmp_path):
    guid = "online:lx:tx:queueUncached"
    account = "queue-user"
    playlist_id = "local-user-playlist"
    snapshot = {"guid": guid, "title": "Track", "artist": "Artist", "ext": "flac",
                "file_size": 987654, "audio_spec": {"sampleRate": 96000}}
    row = {"guid": guid, "track": snapshot, "createdAt": 1, "addedAt": 1}
    monkeypatch.setenv("FNMUSIC_PLAY_HISTORY_DIR", str(tmp_path / "history"))
    monkeypatch.setitem(pa.CONF, "fav_dir", str(tmp_path / "favorites"))
    monkeypatch.setattr(pa, "plt_dir", lambda: str(tmp_path / "playlists"))
    monkeypatch.setitem(pa.CONF, "search_timeout", 2.0)
    monkeypatch.setitem(pa.CONF, "search_deep_page", False)
    pa.dailyrec.record_online_play(account, guid, snapshot)
    assert pa.save_online_favorites(account, [row])
    assert pa.save_playlist_tracks(account, {playlist_id: [row]})

    async def actual(*_, **__):
        return {"ext": "mp3", "file_size": 123456}

    async def tags(*_, **__):
        return {"title": "Track", "artist": "Artist", "duration_s": 175}

    async def no_retry(*_, **__):
        pass

    async def search(_, keyword, entry):
        entry["items"] = [{**snapshot, "id": "lx:tx:queueUncached", "duration_s": 175}]
        entry["ts"] = time.time()

    def upstream(request):
        if request.url.path.endswith("/user/me"):
            return httpx.Response(200, json={"code": 0, "data": {"guid": account}})
        return httpx.Response(200, json={"code": 0, "data": {"list": [], "total": 0}})

    monkeypatch.setattr(pa, "_PLAYED_AUDIO", OrderedDict())
    monkeypatch.setattr(pa, "_maybe_retry_official_binds", no_retry)
    monkeypatch.setattr(pa, "_aggregate_search", search)
    monkeypatch.setattr(pa, "_online_info", tags)
    monkeypatch.setattr(pa, "_fetch_online_info", tags)
    monkeypatch.setattr(pa, "resolve_lx_url_shared", actual)
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream), base_url="http://official") as official:
        monkeypatch.setattr(pa, "get_upstream_client", lambda *_: official)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=pa.app), base_url="http://test") as client:
            for path, params in (
                ("/music/api/v1/play-history/list", {}),
                ("/music/api/v1/favorite-track/list", {}),
                ("/music/api/v1/track/playlist-detail/list", {"playlistGUID": playlist_id}),
                ("/music/api/v1/search/track", {"keyword": "Track"}),
            ):
                response = await client.get(path, params=params)
                track = response.json()["data"]["list"][0]
                assert track["audioSpec"]["format"] == "mp3", path
                assert track["audioSpec"]["size"] == 123456, path
                assert track["audioSpec"]["duration"] == 175000, path
                assert "sampleRate" not in track["audioSpec"], path

            await client.get("/music/api/v1/track/audio-info", params={"guid": guid})
            result = await client.post("/music/api/v1/event/report", json={"events": [
                {"eventType": "track_play", "payload": {"trackGUID": guid}},
            ]})
            assert result.json()["code"] == 0
    stored = pa.dailyrec.load_online_play_history(account)[-1]["track"]
    assert (stored["ext"], stored["file_size"], stored["duration_s"]) == ("mp3", 123456, 175)
    assert "sampleRate" not in stored.get("audio_spec", {})


@pytest.mark.anyio
async def test_slow_queue_source_never_returns_old_encoding(monkeypatch):
    guid = "online:lx:tx:slowSource"
    old_track = pa.build_online_track({
        "id": guid, "title": "Track", "artist": "Artist", "duration_s": 31,
        "ext": "flac", "file_size": 1234, "audio_spec": {"sampleRate": 96000},
    })

    async def slow(*_):
        await asyncio.sleep(60)

    monkeypatch.setattr(pa, "_select_online_playback_media", slow)
    await pa._prepare_queue_audio(request(guid), [old_track], budget=0.02)
    spec = old_track["audioSpec"]
    assert old_track["guid"] == guid and old_track["duration"] == 31000
    assert (spec["format"], spec["codec"], spec["size"]) == ("", "", 0)
    assert "." not in spec["path"] and "sampleRate" not in spec


@pytest.mark.anyio
async def test_online_detailed_audio_info_never_labels_unverified_catalog_as_playable(monkeypatch):
    guid = "online:lx:tx:unavailable"
    pa.register_online_meta([{
        "id": guid, "title": "Track", "artist": "Artist", "duration_s": 31,
        "ext": "flac", "file_size": 1234,
    }])

    async def unavailable(*_):
        return None

    monkeypatch.setattr(pa, "_select_online_playback_media", unavailable)
    result = json.loads((await pa.track_metadata(request(guid))).body)["data"]
    for track in (result, result["track"]):
        assert track["title"] == "Track"
        assert track["audioSpec"]["format"] == ""
        assert track["audioSpec"]["size"] == 0


@pytest.mark.anyio
async def test_public_netease_and_recommended_queues_use_selected_audio(monkeypatch):
    guid = "online:lx:tx:threeListKinds"
    catalog = pa.build_online_track({
        "id": guid, "title": "Track", "artist": "Artist", "duration_s": 21,
        "ext": "flac", "file_size": 4321,
    })

    async def auth(*_):
        return True, "queue-user", None

    async def tracks(*_, **__):
        return [dict(catalog)]

    async def recommendations(*_, **__):
        return {"tracks": [dict(catalog)]}

    async def selected(*_, **__):
        return {"ext": "mp3", "file_size": 1234}

    monkeypatch.setattr(pa, "_probe_upstream_auth", auth)
    monkeypatch.setattr(pa, "get_upstream_client", lambda *_: None)
    monkeypatch.setattr(pa, "get_netease_client", lambda *_: None)
    monkeypatch.setattr(pa.pubpl, "entry_from_guid", lambda g: {"id": "fixture"} if g == "public-fixture" else None)
    monkeypatch.setattr(pa, "_public_playlist_allowed", lambda *_: True)
    monkeypatch.setattr(pa.pubpl, "load_tracks", tracks)
    monkeypatch.setattr(pa.nmpl, "nm_playlist_id_from_guid", lambda g: "123" if g == "netease-fixture" else None)
    monkeypatch.setattr(pa, "_netease_account_playlist_allowed", lambda *_: True)
    monkeypatch.setattr(pa.nmpl, "load_tracks", tracks)
    monkeypatch.setattr(pa.dailyrec, "online_playlist_kind", lambda g: "daily" if g == "recommended-fixture" else None)
    monkeypatch.setattr(pa, "_load_requested_playlist_bundle", recommendations)
    monkeypatch.setattr(pa, "_online_favorite_set_for_user", lambda *_: pa._online_favorite_set())
    monkeypatch.setattr(pa, "_select_online_playback_media", selected)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=pa.app),
                                 base_url="http://test") as client:
        for playlist in ("public-fixture", "netease-fixture", "recommended-fixture"):
            result = await client.get("/music/api/v1/track/playlist-detail/list",
                                      params={"playlistGUID": playlist})
            assert result.status_code == 200
            spec = result.json()["data"]["list"][0]["audioSpec"]
            assert (spec["format"], spec["size"]) == ("mp3", 1234), playlist


@pytest.mark.anyio
async def test_album_and_artist_queues_use_original_file_spec_without_overwriting_catalog(monkeypatch):
    guid = "online:lx:tx:albumArtistSpec"
    source = {"id": guid, "title": "Track", "artist": "Artist", "duration_s": 12,
              "ext": "flac", "file_size": 12345}
    card = pa.build_online_track(source)
    official = {"guid": "official", "title": "Local",
                "audioSpec": {"format": "wav", "size": 444}}
    saved_album = {"code": 0, "data": {"tracks": [card]}}
    requested = []

    async def album(*_):
        return saved_album

    async def artist(*_):
        return {"rows": [source], "total": 1}

    async def merged(_, entry):
        if entry == "official-artist":
            return {"track": ([official], [source]), "provider": "lx"}
        return None

    async def auth(*_):
        return True, "queue-user", None

    async def actual(_, track_guid, __):
        requested.append(track_guid)
        return {"ext": "mp3", "file_size": 999}

    monkeypatch.setattr(pa, "resolve_fake_album", lambda *_: {"id": "album"})
    monkeypatch.setattr(pa, "_synthesize_album_payload", album)
    monkeypatch.setattr(pa, "resolve_fake_artist", lambda raw: {"source": "lx"} if raw == "artist" else None)
    monkeypatch.setattr(pa, "_artist_provider", lambda *_: "lx")
    monkeypatch.setattr(pa, "_artist_online_page", artist)
    monkeypatch.setattr(pa, "_artist_track_infos", lambda _, rows: rows)
    monkeypatch.setattr(pa, "_get_merged_artist_catalog", merged)
    monkeypatch.setattr(pa, "_probe_upstream_auth", auth)
    monkeypatch.setattr(pa, "get_upstream_client", lambda *_: None)
    monkeypatch.setattr(pa, "_select_online_playback_media", actual)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=pa.app),
                                 base_url="http://test") as client:
        detail = (await client.get("/music/api/v1/album/detail", params={"guid": "album"})).json()
        for path, raw_guid in (("/music/api/v1/track/album-detail/list", "album"),
                               ("/music/api/v1/track/artist-detail/list", "artist")):
            result = (await client.get(path, params={"guid": raw_guid})).json()
            spec = result["data"]["list"][0]["audioSpec"]
            assert (spec["format"], spec["size"]) == ("mp3", 999)
        result = (await client.get("/music/api/v1/track/artist-detail/list",
                                   params={"guid": "official-artist"})).json()
        local, online = result["data"]["list"]
    assert detail["data"]["tracks"][0]["audioSpec"]["size"] == 999
    assert local["audioSpec"] == official["audioSpec"]
    assert online["audioSpec"]["size"] == 999
    assert card["audioSpec"]["size"] == 12345
    assert requested == [guid] * 4
