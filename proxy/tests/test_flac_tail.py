"""The trimmer changes only a private staged copy after exact decode validation."""
import json
from types import SimpleNamespace

import pytest

from proxy import flac_tail


@pytest.mark.parametrize("strict_ok", [True, False])
def test_trims_only_after_a_complete_strict_decode(monkeypatch, tmp_path, strict_ok):
    packed = (48000 << 44) | 96000
    header = b"fLaC\x80\x00\x00\x22" + bytes(10) + packed.to_bytes(8, "big") + bytes(16)
    frame = b"\xff\xf8" + b"frame payload"
    crc = 0
    for byte in frame:
        crc = ((crc << 8) & 0xffff) ^ flac_tail._CRC16[(crc >> 8) ^ byte]
    frame += crc.to_bytes(2, "big")
    trailer = b"extraneous tail"
    part = tmp_path / "song.part"
    part.write_bytes(header + frame + trailer)

    def run(argv, **kwargs):
        if argv[0] == "ffprobe":
            return SimpleNamespace(stdout=json.dumps({
                "packets": [{"pos": len(header), "size": len(frame + trailer)}],
            }))
        assert argv[0] == "ffmpeg" and part.read_bytes() == header + frame
        return SimpleNamespace(returncode=0 if strict_ok else 1, stdout="out_time_us=2000000\n")

    monkeypatch.setattr(flac_tail.subprocess, "run", run)
    result = flac_tail.trim_verified_trailer(str(part), "ffmpeg", "ffprobe")
    assert result == (len(trailer) if strict_ok else 0)
    assert part.read_bytes() == header + frame + (b"" if strict_ok else trailer)
