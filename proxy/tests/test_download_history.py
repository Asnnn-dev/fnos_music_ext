from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json

from proxy.download_history import DownloadHistory, saved_log_results


def _job(number, state="saved"):
    return {
        "id": f"{number:032x}", "title": f"曲目 {number}", "artist": "示例歌手",
        "state": state, "started_at": 1, "finished_at": number + 2,
        "favorite": True, "playlists": ["测试歌单"], "bytes_done": 1024,
    }


def _saved_log(second, title, mode, guid="123"):
    return (
        f"2026-12-30 10:00:{second:02d},125 [INFO] fnmusic_proxy: [diag] tee_saved "
        f"guid=online:lx:kg:{guid} title={title} artist=示例歌手 ext=flac {mode}\n"
    )


def test_history_keeps_latest_completed_results_across_instances(tmp_path):
    """Completions can be committed in a different order than they finished."""
    path = tmp_path / "config" / "download-history.json"
    history = DownloadHistory(path)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(history.record, (_job(n) for n in reversed(range(55)))))
    history.record(_job(54, "failed"), _job(53, "existing"), _job(99, "downloading"))

    results = DownloadHistory(path).recent()
    assert [row["title"] for row in results] == [f"曲目 {n}" for n in reversed(range(5, 55))]
    assert [row["state"] for row in results[:3]] == ["failed", "existing", "saved"]
    assert results[0]["playlists"] == ["测试歌单"]
    assert results[0]["favorite"] is True
    assert results[0]["bytes_done"] == 1024
    assert len(json.loads(path.read_text(encoding="utf-8"))) == 50


def test_log_recovery_only_uses_confirmed_library_saves():
    saved = _saved_log(2, "旧 曲目", "tee=True")
    cutoff = datetime(2026, 12, 30, 10, 0, 9, tzinfo=timezone.utc).timestamp()
    results = saved_log_results([
        _saved_log(1, "试听", "tee=False"),
        saved, saved,
        _saved_log(3, "等待转正", "tee=True deferred=1"),
        _saved_log(4, "已有文件", "tee=True reused=1"),
        _saved_log(5, "转存入库", "tee=False promoted=1", guid="456"),
        _saved_log(6, "?", "tee=True"),
        _saved_log(9, "本次运行", "tee=True"),
    ], zone=timezone.utc, before=cutoff)

    assert [row["title"] for row in results] == ["转存入库", "旧 曲目"]
    assert all(row["state"] == "saved" and row["recovered"] for row in results)
    assert results[1]["finished_at"] == datetime(
        2026, 12, 30, 10, 0, 2, 125000, tzinfo=timezone.utc).timestamp()


def test_existing_history_is_not_rebuilt_from_logs_on_restart(tmp_path):
    path = tmp_path / "download-history.json"
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "proxy.log.2026-12-30.00000001").write_text(
        _saved_log(1, "旧曲目", "tee=True"), encoding="utf-8")
    first = DownloadHistory(path, logs)
    first._started_at = datetime(2026, 12, 30, 10, 0, 2).timestamp()
    [original] = first.recent()

    (logs / "proxy.log").write_text(_saved_log(3, "后来播放的歌曲", "tee=True"), encoding="utf-8")
    second = DownloadHistory(path, logs)
    second._started_at = datetime(2026, 12, 30, 10, 0, 4).timestamp()
    assert second.recent() == [original]
