"""Remove bytes after a complete FLAC stream without changing its frames or metadata."""
from __future__ import annotations

import json
import os
import re
import stat
import subprocess

_MAX_TRAILER = 64 * 1024
_MAX_PACKET = 16 * 1024 * 1024


def _crc_table() -> tuple[int, ...]:
    table = []
    for octet in range(256):
        crc = octet << 8
        for _ in range(8):
            crc = ((crc << 1) ^ (0x8005 if crc & 0x8000 else 0)) & 0xffff
        table.append(crc)
    return tuple(table)


_CRC16 = _crc_table()


def _trailer_boundary(packet: bytes) -> int | None:
    crc = 0
    end = None
    for i, octet in enumerate(packet, 1):
        crc = ((crc << 8) & 0xffff) ^ _CRC16[(crc >> 8) ^ octet]
        if crc == 0 and i >= 8:
            end = i
    return end if end is not None and 0 < len(packet) - end <= _MAX_TRAILER else None


def _strict_sample_count(path: str, ffmpeg: str, samples: int, sample_rate: int) -> bool:
    result = subprocess.run(
        [ffmpeg, "-nostdin", "-v", "error", "-xerror", "-err_detect", "explode",
         "-progress", "pipe:1", "-i", path, "-map", "0:a:0", "-f", "null", "-"],
        capture_output=True, text=True, timeout=300,
    )
    marks = re.findall(r"^out_time_us=([0-9]+)$", result.stdout, re.M)
    # FFmpeg's progress clock rounds to microseconds. Do not allow a missing sample.
    return (result.returncode == 0 and bool(marks)
            and abs(int(marks[-1]) * sample_rate - samples * 1_000_000) <= sample_rate)


def trim_verified_trailer(path: str, ffmpeg: str, ffprobe: str | None) -> int:
    """Trim a private, complete staging file; restore original bytes on failed validation.

    A verified frame CRC identifies a candidate boundary. Strict decoding after
    trimming must consume the exact STREAMINFO sample count before keeping it.
    Callers must never pass a live playback file or a library reference here.
    """
    if not ffprobe:
        return 0
    fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "r+b", buffering=0) as audio:
        original = os.fstat(audio.fileno())
        if not stat.S_ISREG(original.st_mode) or original.st_nlink != 1:
            return 0
        header = audio.read(42)
        if len(header) != 42 or header[:4] != b"fLaC" or header[4] & 0x7f or header[5:8] != b"\x00\x00\x22":
            return 0
        packed = int.from_bytes(header[18:26], "big")
        sample_rate = packed >> 44
        samples = packed & ((1 << 36) - 1)
        if not sample_rate or not samples:
            return 0

        probe = subprocess.run(
            [ffprobe, "-v", "error", "-select_streams", "a:0", "-show_entries", "packet=pos,size",
             "-of", "json", path],
            capture_output=True, text=True, timeout=90, check=True,
        )
        packets = json.loads(probe.stdout).get("packets", [])
        if not packets:
            return 0
        pos, size = int(packets[-1]["pos"]), int(packets[-1]["size"])
        if pos < len(header) or not 8 <= size <= _MAX_PACKET or original.st_size != pos + size:
            return 0
        audio.seek(pos)
        packet = audio.read(size)
        if len(packet) != size or packet[0] != 0xff or packet[1] & 0xfe != 0xf8:
            return 0
        boundary = _trailer_boundary(packet)
        if boundary is None:
            return 0
        end = pos + boundary
        valid = False
        try:
            audio.truncate(end)
            valid = _strict_sample_count(path, ffmpeg, samples, sample_rate)
            if valid:
                os.fsync(audio.fileno())
                return original.st_size - end
            return 0
        finally:
            if not valid:
                audio.seek(end)
                audio.write(packet[boundary:])
                os.fsync(audio.fileno())
