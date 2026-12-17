"""Shared progress bar for per-track sync phases and the database write."""
from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager

from rich.progress import BarColumn, Progress, ProgressColumn, Task, TaskID, TextColumn
from rich.table import Column
from rich.text import Text

# Window for the rate/ETA estimate. Cache hits and Navidrome downloads run at
# very different speeds, so average over a couple of minutes for a steady
# reading rather than rich's 30 s default.
SPEED_WINDOW_SECONDS = 120


DB_WRITE_LABEL = "[yellow]Writing iPod database[/yellow]"


def _hms(seconds: float) -> str:
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}"


def _is_db_write(task: Task) -> bool:
    return bool(task.fields.get("db_write"))


class ItemCountColumn(ProgressColumn):
    """'Track 1,204 of 24,479' — the item currently being worked on."""

    def __init__(self, unit: str) -> None:
        self.unit = unit
        super().__init__()

    def render(self, task: Task) -> Text:
        total = int(task.total or 0)
        current = min(int(task.completed) + 1, total)
        unit = "Step" if _is_db_write(task) else self.unit.title()
        return Text(f"{unit} {current:,} of {total:,}", style="progress.download")


class RateColumn(ProgressColumn):
    """'38.5 tracks/min'."""

    def __init__(self, unit: str) -> None:
        self.unit = unit
        super().__init__()

    def render(self, task: Task) -> Text:
        if _is_db_write(task):
            return Text("")
        speed = task.finished_speed or task.speed
        rate = f"{speed * 60:,.1f}" if speed else "–"
        return Text(f"{rate} {self.unit}s/min", style="progress.data.speed")


class EtaColumn(ProgressColumn):
    """'ETA 2:41:10' — or, while writing the database, the time spent so far."""

    max_refresh = 0.5

    def render(self, task: Task) -> Text:
        if _is_db_write(task):
            elapsed = task.elapsed or 0
            return Text(f"Elapsed {_hms(elapsed)}", style="progress.elapsed")
        remaining = task.time_remaining
        eta = _hms(remaining) if remaining is not None else "-:--:--"
        return Text(f"ETA {eta}", style="progress.remaining")


def item_progress(unit: str = "track") -> Progress:
    """Progress bar: title · bar · 'Track x of N' · rate per minute · ETA."""
    return Progress(
        TextColumn(
            "[progress.description]{task.description}",
            table_column=Column(ratio=1, min_width=20, no_wrap=True, overflow="ellipsis"),
        ),
        BarColumn(bar_width=30),
        ItemCountColumn(unit),
        RateColumn(unit),
        EtaColumn(),
        transient=True,
        expand=True,
        speed_estimate_period=SPEED_WINDOW_SECONDS,
    )


def db_write_reporter(
    prog: Progress, item_task: TaskID | None = None,
) -> Callable[[int, int, str], None]:
    """An ``on_commit`` callback for the writer.

    On the first database step it hides *item_task* (the per-track bar, which
    would otherwise sit on the last track) and shows a 'Writing iPod database'
    bar with the current step and a ticking elapsed timer in its place.
    """
    db_task: TaskID | None = None

    def report(step: int, total: int, label: str) -> None:
        nonlocal db_task
        if db_task is None:
            if item_task is not None:
                prog.update(item_task, visible=False)
            db_task = prog.add_task(DB_WRITE_LABEL, total=total, db_write=True)
        prog.update(db_task, total=total, completed=step,
                    description=f"{DB_WRITE_LABEL} · {label}")

    return report


@contextmanager
def db_write_progress() -> Iterator[Callable[[int, int, str], None]]:
    """Standalone database-write bar for commits with no per-track phase."""
    with item_progress() as prog:
        yield db_write_reporter(prog)
