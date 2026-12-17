"""Clean-stop and hard-abort behaviour: the iPod DB and files must stay in step."""
from __future__ import annotations

import os
import signal
from pathlib import Path

import pytest

from wheelhouse import interrupt, writer
from wheelhouse.device import load_library

# One MPEG-1 Layer III frame: 128 kbps, 44.1 kHz, no padding → 417 bytes.
_FRAME = b"\xff\xfb\x90\x64" + b"\x00" * 413
_MP3 = _FRAME * 40


class FakeNavidrome:
    def __init__(self, abort_on: int | None = None) -> None:
        self.calls = 0
        self.abort_on = abort_on

    def download(self, song_id: str) -> bytes:
        self.calls += 1
        if self.calls == self.abort_on:
            raise KeyboardInterrupt  # a hard abort mid-copy
        return _MP3

    def cover_art(self, cover_id: str, size: int = 600) -> bytes:
        raise RuntimeError("no art in tests")


def _songs(n: int) -> list[dict]:
    return [
        {"id": f"s{i}", "title": f"Song {i}", "artist": "A", "album": "B",
         "suffix": "mp3", "size": len(_MP3), "track": i}
        for i in range(n)
    ]


def _audio_files(root: Path) -> list[Path]:
    return [p for p in (root / "iPod_Control/Music").rglob("*") if p.is_file()]


def test_clean_stop_commits_what_was_copied(ipod_root_initialized) -> None:
    root, wt, profile = ipod_root_initialized
    lib = load_library(root, wt)
    calls = {"n": 0}

    def should_stop() -> bool:
        calls["n"] += 1
        return calls["n"] > 2  # stop after two songs

    lib, added = writer.add_tracks(root, lib, wt, profile, FakeNavidrome(), _songs(5),
                                   should_stop=should_stop)

    assert len(added) == 2
    on_disk = load_library(root, wt)
    assert {t.metadata.location for t in on_disk.snapshot.tracks} == {loc for _, loc in added}
    assert len(_audio_files(root)) == 2  # nothing orphaned


def test_hard_abort_removes_uncommitted_files(ipod_root_initialized) -> None:
    root, wt, profile = ipod_root_initialized
    lib = load_library(root, wt)

    with pytest.raises(KeyboardInterrupt):
        writer.add_tracks(root, lib, wt, profile, FakeNavidrome(abort_on=3), _songs(5))

    assert load_library(root, wt).snapshot.tracks == ()
    assert _audio_files(root) == []


def test_ctrl_c_stages() -> None:
    requests: list[bool] = []
    with interrupt.graceful(lambda: requests.append(True)) as stop:
        # Not armed yet: Ctrl+C behaves as usual.
        with pytest.raises(KeyboardInterrupt):
            os.kill(os.getpid(), signal.SIGINT)

        stop.arm()
        os.kill(os.getpid(), signal.SIGINT)  # first press: clean stop
        assert stop() and requests == [True]

        with interrupt.critical():
            os.kill(os.getpid(), signal.SIGINT)  # held off during a DB write

        with pytest.raises(KeyboardInterrupt):
            os.kill(os.getpid(), signal.SIGINT)  # second press: hard abort

    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
