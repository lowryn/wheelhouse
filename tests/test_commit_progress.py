"""The database write after copying reports its steps, so the UI isn't left on the last track."""
from __future__ import annotations

import io

from rich.console import Console

from wheelhouse import writer
from wheelhouse.device import load_library
from wheelhouse.progress import db_write_reporter, item_progress

# One MPEG-1 Layer III frame: 128 kbps, 44.1 kHz, no padding → 417 bytes.
_FRAME = b"\xff\xfb\x90\x64" + b"\x00" * 413
_MP3 = _FRAME * 40


class FakeNavidrome:
    def download(self, song_id: str) -> bytes:
        return _MP3

    def cover_art(self, cover_id: str, size: int = 600) -> bytes:
        raise RuntimeError("no art in tests")


def _songs(n: int) -> list[dict]:
    return [
        {"id": f"s{i}", "title": f"Song {i}", "artist": "A", "album": "B",
         "suffix": "mp3", "size": len(_MP3), "track": i}
        for i in range(n)
    ]


def test_commit_reports_steps_in_order(ipod_root_initialized) -> None:
    root, wt, profile = ipod_root_initialized
    lib = load_library(root, wt)
    steps: list[tuple[int, int, str]] = []

    writer.add_tracks(root, lib, wt, profile, FakeNavidrome(), _songs(3),
                      on_commit=lambda *a: steps.append(a))

    labels = [label for _, _, label in steps]
    assert labels[0] == "Reading existing artwork"
    assert labels[-2:] == ["Writing database to iPod", "Re-reading database"]
    assert "Building database" in labels  # iPodDB's own phases come through
    totals = {total for _, total, _ in steps}
    assert len(totals) == 1
    indices = [i for i, _, _ in steps]
    assert indices == sorted(indices) and indices[-1] == totals.pop() - 1


def test_db_write_bar_replaces_track_bar() -> None:
    prog = item_progress()
    task = prog.add_task("[cyan]Last Song[/cyan]", total=10, completed=9)

    db_write_reporter(prog, task)(6, 11, "Building database")

    rendered = Console(file=io.StringIO(), width=120)
    with rendered.capture() as cap:
        rendered.print(prog.get_renderable())
    text = cap.get()
    assert "Last Song" not in text
    assert "Writing iPod database · Building database" in text
    assert "Step 7 of 11" in text
    assert "Elapsed 0:00:00" in text
