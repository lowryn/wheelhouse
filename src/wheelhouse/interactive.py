"""Interactive guided flow: wheelhouse --int."""
from __future__ import annotations

import subprocess
import time

import questionary
from rich.console import Console
from rich.rule import Rule
from rich.table import Table

from wheelhouse import state as state_mod
from wheelhouse import writer
from wheelhouse import dropfolder as df_mod
from wheelhouse.state import nd_sig as _nd_sig
from wheelhouse.config import Config, IPodConfig, append_ipod_to_config, load as load_config
from wheelhouse.device import MountedIPod, apply_config_overrides, build_write_target, find_ipods, identify, load_library
from wheelhouse import interrupt
from wheelhouse.navidrome import NavidromeClient
from wheelhouse.progress import db_write_progress, db_write_reporter, item_progress

console = Console()


def _register_unknown_ipod(ipod: MountedIPod) -> bool:
    """Prompt for name + music mode (+ model/GUID for flash-modded devices) and write to config."""
    is_flash_mod = ipod.serial.startswith(("__guid__", "__vol__"))
    console.print(f"\n[yellow]Unknown iPod:[/yellow] {ipod.display_name}")
    if is_flash_mod:
        basis = "USB GUID" if ipod.serial.startswith("__guid__") else "volume name"
        console.print(
            f"[dim]No SysInfo found — identified by {basis} as [bold]{ipod.serial}[/bold][/dim]"
        )

    name = questionary.text("Name for this iPod:").ask()
    if not name:
        return False

    model_override: str | None = None
    guid_override: str | None = None

    if is_flash_mod or not ipod.model:
        console.print(
            "\n[yellow]This device has no firmware identity (flash-mod or wiped SysInfo).[/yellow]"
        )
        model_input = questionary.text(
            "iPod model number (e.g. MC297 for 7th gen Classic, MB565 for 6.5th gen):",
            validate=lambda v: True if v.strip() else "Required for flash-modded devices",
        ).ask()
        if model_input is None:
            return False
        model_override = model_input.strip().upper() or None

        # Show auto-detected GUID (if any) and let user confirm or override
        guid_hex = ipod.guid.hex().upper() if ipod.guid else ""
        if guid_hex:
            console.print(f"\n[dim]Auto-detected GUID: [bold]{guid_hex}[/bold][/dim]")
            use_guid = questionary.confirm("Use this GUID?", default=True).ask()
            if use_guid:
                guid_override = guid_hex
            else:
                guid_input = questionary.text("Enter GUID (16 hex chars):").ask()
                guid_override = (guid_input or "").strip().upper() or None
        else:
            console.print("\n[yellow]GUID could not be auto-detected.[/yellow]")
            console.print(
                "[dim]You can add it manually later as 'guid: \"...\"' in config.yaml[/dim]"
            )
            guid_input = questionary.text(
                "Enter GUID (16 hex chars, or leave blank to add later):"
            ).ask()
            guid_override = (guid_input or "").strip().upper() or None

    mode = questionary.select(
        "Default music mode:",
        choices=["All music", "Specific playlists (choose each sync)"],
    ).ask()
    if mode is None:
        return False

    append_ipod_to_config(
        name, ipod.serial, music_all=(mode == "All music"),
        model_override=model_override, guid_override=guid_override,
    )
    return True


def _ipod_label(ipod: MountedIPod, cfg) -> str:
    ipod_cfg = cfg.ipod_by_serial(ipod.serial)
    name = ipod_cfg.name if ipod_cfg else "Unknown"
    return f"{name}  ({ipod.display_name})"


def _select_playlists(nd: NavidromeClient, last_playlists: list[str] | None) -> list[str] | None | bool:
    """
    Ask whether to sync all music or specific playlists.
    Returns:
      None        — "All music" chosen
      list[str]   — specific playlist names chosen
      False       — user went back / cancelled
    """
    all_was_last = last_playlists is None or last_playlists == []

    top = questionary.select(
        "Music to sync:",
        choices=[
            questionary.Choice("All music", value="all"),
            questionary.Choice("Select playlists…", value="playlists"),
            questionary.Choice("Back", value="back"),
        ],
        default="all" if all_was_last else "playlists",
    ).ask()

    if top is None or top == "back":
        return False
    if top == "all":
        return None

    # Specific playlists
    console.print("Fetching playlists…", end=" ")
    all_pls = sorted(nd.playlists(), key=lambda p: p["name"])
    console.print(f"{len(all_pls)} playlists")

    hint = f" (last: {', '.join(last_playlists)})" if last_playlists else ""
    choices = [
        questionary.Choice(pl["name"], checked=(pl["name"] in (last_playlists or [])))
        for pl in all_pls
    ]

    selected = questionary.checkbox(
        f"Select playlists{hint}:",
        choices=choices,
    ).ask()

    if not selected:
        return False
    return selected


def _announce_stop() -> None:
    console.print(
        "\n[yellow]Stopping after the current item — saving progress. "
        "Press Ctrl+C again to abort.[/yellow]"
    )


def _do_sync(
    target: MountedIPod,
    ipod_cfg: IPodConfig,
    cfg: Config,
    nd: NavidromeClient,
    selected_playlists: list[str] | None,
    skip_drop: bool = False,
    *,
    stop: interrupt.Stop,
) -> str:
    """
    Core sync: scrobble → plan → confirm → execute.
    Returns 'done' | 'back' | 'quit'.
    """
    target = apply_config_overrides(target, ipod_cfg)

    db = state_mod.open_state()
    if not state_mod.is_adopted(db, target.serial):
        console.print("[yellow]iPod not adopted — run `wheelhouse adopt` first.[/yellow]")
        db.close()
        return "back"
    managed = state_mod.get_managed(db, target.serial)

    wt, profile = build_write_target(target.model, target.guid)
    lib = load_library(target.root, wt)
    ipod_by_tid = {t.track_id: t for t in lib.snapshot.tracks}

    # ── Scrobble plays ────────────────────────────────────────────────────────
    from wheelhouse.scrobble import push_plays
    report = push_plays(db, nd, target.serial, managed, ipod_by_tid)
    if report.scrobbled:
        console.print(f"Plays scrobbled: {report.scrobbled}")
    if report.failed:
        console.print(
            f"[yellow]{report.failed} play(s) failed to scrobble — will retry next sync.[/yellow]"
        )

    # ── Desired set ───────────────────────────────────────────────────────────
    console.print("Fetching Navidrome library…", end=" ")
    all_songs = nd.all_songs()
    console.print(f"{len(all_songs)} songs")

    if selected_playlists is None:
        desired_songs = all_songs
    else:
        desired_ids: set[str] = set()
        pl_by_name = {pl["name"]: pl for pl in nd.playlists()}
        for pl_name in selected_playlists:
            pl = pl_by_name.get(pl_name)
            if pl:
                for entry in nd.playlist_songs(pl["id"]):
                    desired_ids.add(entry["id"])
        by_id_map = {s["id"]: s for s in all_songs}
        desired_songs = [by_id_map[i] for i in desired_ids if i in by_id_map]

    desired_by_id = {s["id"]: s for s in desired_songs}
    desired_nd_ids = set(desired_by_id.keys())
    managed_nd_ids = set(managed.keys())
    # Managed tracks missing from the iPod DB (restore, external wipe) need re-adding.
    missing_nd_ids = {
        nd_id for nd_id in managed_nd_ids
        if managed[nd_id].ipod_track_id not in ipod_by_tid
    }
    present_nd_ids = managed_nd_ids - missing_nd_ids

    to_add_ids = desired_nd_ids - present_nd_ids
    unsupported = {
        nd_id for nd_id in to_add_ids
        if (desired_by_id[nd_id].get("suffix") or "").lower() in writer.SKIP_FORMATS
    }
    to_add_ids -= unsupported

    keep_nd_ids = present_nd_ids & desired_nd_ids
    all_current_tids = {t.track_id for t in lib.snapshot.tracks}
    managed_to_drop = managed_nd_ids - desired_nd_ids

    to_update_ids = {
        nd_id for nd_id in keep_nd_ids
        if managed[nd_id].source_sig
        and managed[nd_id].source_sig != _nd_sig(desired_by_id[nd_id])
    }
    keep_tids: set[int] = {
        managed[nd_id].ipod_track_id
        for nd_id in keep_nd_ids - to_update_ids
    }

    # ── Drop folder ───────────────────────────────────────────────────────────
    drop_managed = state_mod.get_drop_managed(db, target.serial)
    drop_scan = [] if skip_drop else (df_mod.scan(cfg.drop_folder) if cfg.drop_folder.exists() else [])
    drop_by_path = {item.rel_path: item for item in drop_scan}
    current_locations = {t.metadata.location for t in lib.snapshot.tracks}
    drop_stale = {
        p for p, row in drop_managed.items()
        if p in drop_by_path and row.ipod_path and row.ipod_path not in current_locations
    }
    drop_to_add = [item for item in drop_scan if item.rel_path not in drop_managed or item.rel_path in drop_stale]
    drop_to_remove = {p for p in drop_managed if p not in drop_by_path}
    keep_tids.update(
        drop_managed[p].ipod_track_id for p in drop_managed
        if p in drop_by_path and drop_managed[p].ipod_track_id > 0 and p not in drop_stale
    )

    tracks_to_remove = len(all_current_tids - keep_tids)
    plan_has_work = bool(
        to_add_ids or to_update_ids or tracks_to_remove or drop_to_add or drop_to_remove
    )

    # ── Plan table (only when there's work) ───────────────────────────────────
    if plan_has_work:
        tbl = Table.grid(padding=(0, 2))
        tbl.add_column(style="dim")
        tbl.add_column()
        tbl.add_row("Desired", str(len(desired_songs)))
        tbl.add_row(
            "To add",
            f"{len(to_add_ids)}"
            + (f"  [dim]({len(unsupported)} unsupported skipped)[/dim]" if unsupported else ""),
        )
        if to_update_ids:
            tbl.add_row("To update", str(len(to_update_ids)))
        tbl.add_row(
            "To remove",
            f"{tracks_to_remove}"
            + (f"  [dim]({len(managed_to_drop)} managed + orphans)[/dim]" if managed_to_drop else ""),
        )
        if drop_scan or drop_managed:
            tbl.add_row("Drop", f"{len(drop_to_add)} to add, {len(drop_to_remove)} to remove")
        console.print()
        console.print(tbl)

        if unsupported:
            console.print("\n[dim]Skipped (transcoding not yet supported):[/dim]")
            for nd_id in sorted(unsupported):
                s = desired_by_id[nd_id]
                fmt = (s.get("suffix") or "?").upper()
                console.print(f"  [dim][{fmt}] {s.get('artist', '')} — {s.get('title', '')}[/dim]")

        console.print()

    # ── Confirm ───────────────────────────────────────────────────────────────
    if plan_has_work:
        plan_action = questionary.select(
            "Action:",
            choices=["Sync", "Back", "Quit"],
        ).ask()

        if plan_action is None or plan_action == "Quit":
            db.close()
            return "quit"
        if plan_action == "Back":
            db.close()
            return "back"

    stop.arm()  # from here, Ctrl+C means: finish the current item, save, stop

    # ── 1. Add Navidrome tracks ───────────────────────────────────────────────
    newly_added: list[tuple[str, str]] = []
    if to_add_ids:
        songs_to_add = [desired_by_id[nd_id] for nd_id in sorted(to_add_ids)]
        console.print(f"\nDownloading {len(songs_to_add)} tracks…")

        with item_progress() as prog:
            task = prog.add_task("Downloading", total=len(songs_to_add))

            def _progress(i: int, title: str) -> None:
                prog.update(task, completed=i, description=f"[cyan]{title[:60]}[/cyan]")

            lib, newly_added = writer.add_tracks(
                target.root, lib, wt, profile, nd, songs_to_add,
                on_progress=_progress, cache_dir=cfg.cache_dir, should_stop=stop,
                on_commit=db_write_reporter(prog, task),
            )
            prog.update(task, completed=len(songs_to_add), description="[green]Done[/green]")

        console.print(f"  Added {len(newly_added)} tracks.")

        added_ts = int(time.time())
        ipod_by_loc = {t.metadata.location: t for t in lib.snapshot.tracks}
        for nd_id, ipod_path in newly_added:
            ipod_track = ipod_by_loc.get(ipod_path)
            if ipod_track:
                keep_tids.add(ipod_track.track_id)
                state_mod.upsert_item(
                    db, target.serial, nd_id,
                    ipod_track_id=ipod_track.track_id,
                    ipod_path=ipod_path,
                    play_count=0,
                    match_method="sync",
                    adopted_at=added_ts,
                    source_sig=_nd_sig(desired_by_id[nd_id]),
                )

    db.commit()

    # ── 1b. Update tracks whose metadata/file changed ────────────────────────
    if to_update_ids and not stop():
        songs_to_update = [desired_by_id[nd_id] for nd_id in sorted(to_update_ids)]
        console.print(f"\nUpdating {len(songs_to_update)} tracks…")

        with item_progress() as prog:
            task = prog.add_task("Updating", total=len(songs_to_update))

            def _upd_progress(i: int, title: str) -> None:
                prog.update(task, completed=i, description=f"[cyan]{title[:60]}[/cyan]")

            lib, update_added = writer.add_tracks(
                target.root, lib, wt, profile, nd, songs_to_update,
                on_progress=_upd_progress, cache_dir=cfg.cache_dir, should_stop=stop,
                on_commit=db_write_reporter(prog, task),
            )
            prog.update(task, completed=len(songs_to_update), description="[green]Done[/green]")

        console.print(f"  Updated {len(update_added)} tracks.")

        update_ts = int(time.time())
        ipod_by_loc = {t.metadata.location: t for t in lib.snapshot.tracks}
        for nd_id, ipod_path in update_added:
            ipod_track = ipod_by_loc.get(ipod_path)
            if ipod_track:
                keep_tids.add(ipod_track.track_id)
                state_mod.upsert_item(
                    db, target.serial, nd_id,
                    ipod_track_id=ipod_track.track_id,
                    ipod_path=ipod_path,
                    play_count=ipod_track.play_count,  # fresh copy: baseline is its own count
                    match_method="sync",
                    adopted_at=update_ts,
                    source_sig=_nd_sig(desired_by_id[nd_id]),
                )

    db.commit()

    # ── 2. Add drop folder tracks ─────────────────────────────────────────────
    for rel_path in drop_stale:
        stale_ipod_path = drop_managed[rel_path].ipod_path
        if stale_ipod_path:
            stale_file = target.root / stale_ipod_path
            stale_file.unlink(missing_ok=True)

    if drop_to_add and not stop():
        console.print(f"\nAdding {len(drop_to_add)} tracks from drop folder…")

        with item_progress("item") as prog:
            task = prog.add_task("Copying", total=len(drop_to_add))

            def _drop_prog(i: int, name: str) -> None:
                prog.update(task, completed=i, description=f"[cyan]{name[:60]}[/cyan]")

            lib, drop_added = writer.add_drop_tracks(
                target.root, lib, wt, profile, drop_to_add, cfg.drop_folder,
                on_progress=_drop_prog, should_stop=stop,
                on_commit=db_write_reporter(prog, task),
            )
            prog.update(task, completed=len(drop_to_add), description="[green]Done[/green]")

        console.print(f"  Added {len(drop_added)} tracks.")
        drop_ts = int(time.time())
        ipod_by_loc = {t.metadata.location: t for t in lib.snapshot.tracks}
        for rel_path, ipod_path in drop_added:
            ipod_track = ipod_by_loc.get(ipod_path)
            if ipod_track:
                keep_tids.add(ipod_track.track_id)
                state_mod.upsert_drop_item(
                    db, target.serial, rel_path,
                    source_sig=drop_by_path[rel_path].source_sig,
                    ipod_track_id=ipod_track.track_id,
                    ipod_path=ipod_path,
                    adopted_at=drop_ts,
                )

    db.commit()

    # ── 3. Remove tracks ──────────────────────────────────────────────────────
    remove_tids = {t.track_id for t in lib.snapshot.tracks} - keep_tids
    if remove_tids and not stop():
        remove_paths = [
            t.metadata.location
            for t in lib.snapshot.tracks
            if t.track_id in remove_tids
        ]
        console.print(f"\nRemoving {len(remove_tids)} tracks…")
        with db_write_progress() as on_commit:
            lib = writer.remove_tracks(target.root, lib, wt, remove_tids, remove_paths,
                                       on_commit=on_commit)
        for nd_id in managed_to_drop:
            state_mod.remove_item(db, target.serial, nd_id)
        for rel_path in drop_to_remove:
            state_mod.remove_drop_item(db, target.serial, rel_path)
        console.print("  Done.")

    db.commit()

    # ── 4. Fix metadata on tracks written before current conventions ────────
    comp_fixes = artist_fixes = 0
    if not stop():
        with db_write_progress() as on_commit:
            lib, comp_fixes, artist_fixes = writer.fix_track_metadata(
                target.root, lib, wt, desired_songs, managed, on_commit=on_commit,
            )
        if comp_fixes or artist_fixes:
            console.print(f"\nFixed metadata: {comp_fixes} compilation flags, {artist_fixes} track artists.")

    # ── 5. Update artwork for tracks missing it ───────────────────────────────
    managed = state_mod.get_managed(db, target.serial)
    tracks_no_art = sum(1 for t in lib.snapshot.tracks if t.artwork_id == 0)
    if tracks_no_art and managed and not stop():
        console.print(f"\nUpdating artwork ({tracks_no_art} tracks without)…")
        with item_progress() as prog:
            task = prog.add_task("Artwork", total=tracks_no_art)

            def _art_prog(i: int, title: str) -> None:
                prog.update(task, completed=i, description=f"[cyan]{title[:60]}[/cyan]")

            lib, art_count = writer.update_artwork(
                target.root, lib, wt, nd, managed, all_songs,
                on_progress=_art_prog, should_stop=stop,
                on_commit=db_write_reporter(prog, task),
            )
            prog.update(task, completed=tracks_no_art, description="[green]Done[/green]")

        if art_count:
            console.print(f"  Updated {art_count} tracks.")

    # ── 6. Sync notes ─────────────────────────────────────────────────────────
    notes_added = notes_removed = 0
    if not skip_drop and not stop():
        notes_added, notes_removed = writer.sync_notes(target.root, cfg.drop_folder)
        if notes_added or notes_removed:
            console.print(f"\nNotes: {notes_added} updated, {notes_removed} removed.")

    # ── 7. Finalise ───────────────────────────────────────────────────────────
    backfill = {
        nd_id: _nd_sig(desired_by_id[nd_id])
        for nd_id in keep_nd_ids - to_update_ids
        if not managed[nd_id].source_sig and nd_id in desired_by_id
    }
    if backfill:
        state_mod.bulk_set_source_sig(db, target.serial, backfill)

    state_mod.upsert_ipod(
        db, target.serial, ipod_cfg.name, target.model, target.guid, int(time.time())
    )
    state_mod.set_last_sync(db, target.serial, int(time.time()))
    state_mod.set_last_playlists(
        db, target.serial,
        selected_playlists if selected_playlists is not None else [],
    )
    db.commit()
    db.close()

    any_work = (
        plan_has_work or report.scrobbled or report.failed
        or comp_fixes or artist_fixes or notes_added or notes_removed
        or (tracks_no_art and managed)
    )
    if stop():
        console.print("\n[yellow]Stopped early — progress saved. Sync again to carry on.[/yellow]")
    else:
        console.print(
            "\n[green]Sync complete.[/green]" if any_work else "[dim]Up to date.[/dim]"
        )
    return "done"


def _do_verify(
    target: MountedIPod,
    ipod_cfg: IPodConfig,
    nd: NavidromeClient,
) -> None:
    from wheelhouse import verify as verify_mod

    db = state_mod.open_state()
    adopted = state_mod.is_adopted(db, target.serial)
    db.close()
    if not adopted:
        console.print("[yellow]iPod not adopted — nothing to verify.[/yellow]")
        return

    console.print("Fetching Navidrome library…", end=" ")
    report = verify_mod.run(target, ipod_cfg, nd)
    console.print("done\n")

    console.print(
        f"Managed: {report.managed_count} Navidrome tracks, "
        f"{report.drop_managed_count} drop items\n"
    )
    console.print(f"  Missing audio files:   {len(report.missing_file)}")
    console.print(f"  Not in iTunesDB:       {len(report.orphaned_db)}")
    console.print(f"  Drop files missing:    {len(report.drop_missing)}")
    console.print(f"  Stale metadata sigs:   {len(report.stale_sig)}")
    console.print(f"  Gone from Navidrome:   {len(report.unknown_in_nd)}")

    def _samples(items, fmt):
        for sample in items[:5]:
            console.print(f"    [dim]{fmt(sample)}[/dim]")
        if len(items) > 5:
            console.print(f"    [dim]… and {len(items) - 5} more[/dim]")

    if report.missing_file:
        console.print("\n  Missing audio files:")
        _samples(report.missing_file, lambda s: f"{s[0]}  {s[1]}")
    if report.orphaned_db:
        console.print("\n  Not in iTunesDB:")
        _samples(report.orphaned_db, lambda s: f"{s[0]}  tid={s[1]}")
    if report.drop_missing:
        console.print("\n  Drop files missing:")
        _samples(report.drop_missing, lambda s: f"{s[0]}  {s[1]}")

    if report.total_issues == 0:
        console.print("\n[green]All checks passed.[/green]")
    else:
        console.print(
            f"\n[yellow]{report.total_issues} issue(s) — run Sync to repair.[/yellow]"
        )


def _do_adopt(
    target: MountedIPod,
    ipod_cfg: IPodConfig,
    cfg: Config,
    nd: NavidromeClient,
) -> None:
    from wheelhouse import adopt as adopt_mod

    console.print("Fetching Navidrome library…", end=" ")
    plan = adopt_mod.plan(target, ipod_cfg, nd)
    console.print(f"{len(plan.all_songs)} songs")

    console.print(f"Tracks on iPod: {len(plan.ipod_tracks)}")
    console.print(f"Desired from Navidrome: {len(plan.desired_songs)} songs")
    console.print(f"\nMatched:           {len(plan.result.matched)}")
    console.print(f"Ambiguous:         {len(plan.result.ambiguous)}")
    console.print(f"Unmatched on iPod: {len(plan.result.unmatched_ipod)}")
    console.print(f"Missing from iPod: {len(plan.result.missing_from_ipod)}")

    ok = questionary.confirm(
        f"Save {len(plan.result.matched)} matched tracks to state?", default=True
    ).ask()
    if not ok:
        return

    saved = adopt_mod.save(plan, ipod_cfg)
    console.print(f"[green]Adopted: {saved} tracks managed.[/green]")
    if plan.result.missing_from_ipod:
        console.print(
            f"[dim]{len(plan.result.missing_from_ipod)} Navidrome tracks not on iPod — sync to download.[/dim]"
        )


def _print_ipod_summary(target: MountedIPod) -> None:
    """Print a compact one-line status for the selected iPod."""
    import datetime
    from wheelhouse.cli import _fmt_bytes
    db = state_mod.open_state()
    last_sync = state_mod.get_last_sync(db, target.serial)
    last_pls = state_mod.get_last_playlists(db, target.serial)
    db.close()

    parts = [f"[dim]{target.track_count} tracks[/dim]",
             f"[dim]{_fmt_bytes(target.free_bytes)} free[/dim]"]
    if last_sync:
        ts = datetime.datetime.fromtimestamp(last_sync).strftime("%-d %b %Y %H:%M")
        parts.append(f"[dim]last sync {ts}[/dim]")
    if last_pls is not None:
        pl_str = ", ".join(last_pls) if last_pls else "All music"
        parts.append(f"[dim]{pl_str}[/dim]")
    console.print("  " + "  ·  ".join(parts))


def run() -> None:
    """Entry point for `wheelhouse --int`."""
    console.print(Rule("[bold]Wheelhouse[/bold]", style="dim"))

    cfg = load_config()
    mounts = find_ipods()
    if not mounts:
        console.print("[red]No iPods found under /Volumes.[/red]")
        return

    # Identify all iPods; prompt for unknown ones
    ipods: list[MountedIPod] = []
    for root in sorted(mounts):
        try:
            ipod = identify(root)
            if cfg.ipod_by_serial(ipod.serial) is None:
                if not _register_unknown_ipod(ipod):
                    continue
                cfg = load_config()
            ipods.append(ipod)
        except Exception as exc:
            console.print(f"[red]{root}: {exc}[/red]")

    if not ipods:
        return

    nd = NavidromeClient(cfg.navidrome.url, cfg.navidrome.user, cfg.navidrome.password())

    while ipods:
        # ── iPod selection ────────────────────────────────────────────────────
        if len(ipods) == 1:
            target = ipods[0]
            console.print(f"\nConnected: [bold]{_ipod_label(target, cfg)}[/bold]")
            _print_ipod_summary(target)
        else:
            choice = questionary.select(
                "Select iPod:",
                choices=[
                    questionary.Choice(_ipod_label(i, cfg), value=i) for i in ipods
                ] + ["Quit"],
            ).ask()
            if choice is None or choice == "Quit":
                break
            target = choice
            _print_ipod_summary(target)

        ipod_cfg = cfg.ipod_by_serial(target.serial)

        # ── Action menu ───────────────────────────────────────────────────────
        while True:
            console.print(Rule(style="dim"))
            db = state_mod.open_state()
            adopted = state_mod.is_adopted(db, target.serial)
            db.close()
            action = questionary.select(
                f"{ipod_cfg.name} — what would you like to do?",
                choices=["Sync", "Adopt", "Verify", "Status", "Eject", "Back", "Quit"],
                default="Sync" if adopted else "Adopt",
            ).ask()

            if action is None or action == "Quit":
                return
            if action == "Back":
                break

            if action == "Status":
                from wheelhouse.cli import _print_ipod
                console.print()
                _print_ipod(target)
                continue

            if action == "Eject":
                subprocess.run(["diskutil", "eject", str(target.root)], check=True)
                console.print(f"Ejected [bold]{ipod_cfg.name}[/bold]")
                ipods.remove(target)
                break

            if action == "Adopt":
                _do_adopt(target, ipod_cfg, cfg, nd)
                continue

            if action == "Verify":
                _do_verify(target, ipod_cfg, nd)
                continue

            if action == "Sync":
                db = state_mod.open_state()
                last_pls = state_mod.get_last_playlists(db, target.serial)
                db.close()

                # Playlist selection loop
                while True:
                    selected = _select_playlists(nd, last_pls)
                    if selected is False:
                        break  # back to action menu

                    include_drop = questionary.confirm(
                        "Include drop folder (audiobooks, videos, notes)?",
                        default=True,
                    ).ask()
                    if include_drop is None:
                        break
                    with interrupt.graceful(_announce_stop) as stop:
                        result = _do_sync(
                            target, ipod_cfg, cfg, nd, selected,
                            skip_drop=not include_drop, stop=stop,
                        )
                    if result == "quit":
                        return
                    if result == "back":
                        continue  # back to playlist selection

                    # Sync done — ask eject
                    do_eject = questionary.confirm("Eject iPod?", default=False).ask()
                    if do_eject:
                        subprocess.run(["diskutil", "eject", str(target.root)], check=True)
                        console.print(f"Ejected [bold]{ipod_cfg.name}[/bold]")
                        ipods.remove(target)
                    break
                break  # back to iPod selection after sync
