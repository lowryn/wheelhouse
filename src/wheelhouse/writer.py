"""Download Navidrome songs and commit them to an iPod iTunesDB."""
from __future__ import annotations

import hashlib
import io
import time
from dataclasses import replace
from pathlib import Path
from typing import Callable

import mutagen
from mutagen.mp3 import BitrateMode
from PIL import Image

from iPodDB.library import (
    AudioEncoding,
    ArtworkAsset,
    ArtworkPixels,
    FileDependency,
    IPodLibrary,
    MediaType,
    PreparedMedia,
    SourceFile,
    Track,
    TrackMetadata,
    WritePhase,
    WriteResources,
    WriteTarget,
    prepared_audio,
    prepared_video,
)
from iOpenPod.app.media.music_paths import MusicPathAllocator

from wheelhouse import interrupt
from wheelhouse.navidrome import NavidromeClient
from wheelhouse.publish import atomic_write


# Formats Navidrome may serve that an iPod Classic supports natively.
_SUFFIX_ENCODING: dict[str, AudioEncoding] = {
    "mp3":  AudioEncoding.MP3,
    "m4a":  AudioEncoding.AAC,   # refined to ALAC below when detected
    "m4b":  AudioEncoding.AAC,   # audiobook container, same codec as m4a
    "aac":  AudioEncoding.AAC,
    "wav":  AudioEncoding.WAV,
    "aiff": AudioEncoding.AIFF,
    "aif":  AudioEncoding.AIFF,
}

# Video formats handled via prepared_video (not prepared_audio).
_VIDEO_SUFFIXES = frozenset({"m4v", "mp4", "mov"})

# Formats that need transcoding — not handled in this release.
SKIP_FORMATS = frozenset({"flac", "ogg", "opus", "wma", "ape", "dsf", "dff"})

# Album-artist values that mark a track as a true Various-Artists compilation.
# Non-VA albums with featured guest artists are not compilations even when the
# track artist differs from the album artist.
_VA_NAMES = frozenset({"various artists", "various", "va", "v.a.", "v/a"})

_KIND_MEDIA_TYPES: dict[str, tuple[MediaType, ...]] = {
    "audiobook":   (MediaType.AUDIOBOOK,),
    "movie":       (MediaType.VIDEO,),
    "tv_show":     (MediaType.TV_SHOW,),
    "music_video": (MediaType.MUSIC_VIDEO,),
}

# Reports database-commit progress as (step, total_steps, label); *step* is
# 0-based and names the step now starting. Steps may be skipped (no artwork,
# no signing) and restart once if the ArtworkDB has to be rebuilt.
CommitProgress = Callable[[int, int, str], None]

# Every step a commit can pass through, in order. The WritePhase entries are
# iPodDB's own checkpoints inside prepare(); the rest are wheelhouse's I/O.
_COMMIT_STEPS: tuple[tuple[str, str], ...] = (
    ("read", "Reading existing artwork"),
    ("plan", "Planning changes"),
    (WritePhase.VALIDATION, "Validating"),
    (WritePhase.RESOURCES, "Checking media files"),
    (WritePhase.RECONCILIATION, "Reconciling tracks"),
    (WritePhase.ARTWORK, "Encoding artwork"),
    (WritePhase.SERIALIZATION, "Building database"),
    (WritePhase.SIGNING, "Signing database"),
    (WritePhase.VERIFICATION, "Verifying database"),
    ("write", "Writing database to iPod"),
    ("reload", "Re-reading database"),
)
_COMMIT_STEP_INDEX = {key: i for i, (key, _) in enumerate(_COMMIT_STEPS)}


def ipod_title(song: dict) -> str:
    """Return the iPod display title, prefixing track artist for VA tracks.

    Classic firmware only shows the title field when browsing by album.
    Prefixing the track artist preserves performer context on compilations,
    matching the foo_dap `[%track artist% - ]%title%` display convention.
    """
    title = song.get("title", "")
    track_artist = song.get("artist", "")
    album_artist = (
        song.get("albumArtist")
        or song.get("displayAlbumArtist")
        or song.get("artist", "")
    )
    if album_artist and track_artist and track_artist != album_artist:
        return f"{track_artist} - {title}"
    return title


def _detect_encoding(suffix: str, audio_bytes: bytes) -> AudioEncoding | None:
    base = _SUFFIX_ENCODING.get(suffix.lower())
    if base is None:
        return None
    if base is AudioEncoding.AAC and suffix.lower() in ("m4a", "m4b"):
        try:
            mf = mutagen.File(io.BytesIO(audio_bytes), filename="x.m4a")
            codec = getattr(getattr(mf, "info", None), "codec", "") or ""
            if "alac" in codec.lower():
                return AudioEncoding.ALAC
        except Exception:
            pass
    return base


def _audio_facts(audio_bytes: bytes, suffix: str, nd_song: dict) -> tuple[int, int, int, bool]:
    """Return (length_ms, bitrate_kbps, sample_rate_hz, vbr)."""
    nd_bitrate = nd_song.get("bitRate", 0) or 0
    nd_ms = (nd_song.get("duration", 0) or 0) * 1000
    try:
        mf = mutagen.File(io.BytesIO(audio_bytes), filename=f"x.{suffix}")
        if mf is not None and hasattr(mf, "info"):
            info = mf.info
            ms = max(1, round((getattr(info, "length", 0) or 0) * 1000))
            bitrate = round((getattr(info, "bitrate", 0) or 0) / 1000) or nd_bitrate
            sr = getattr(info, "sample_rate", 44100) or 44100
            vbr = (
                getattr(info, "bitrate_mode", None) in (BitrateMode.VBR, BitrateMode.ABR)
                if suffix.lower() == "mp3"
                else False
            )
            return ms or nd_ms, bitrate, sr, vbr
    except Exception:
        pass
    return nd_ms or 1, nd_bitrate, 44100, False


_FORMAT_NAME = {
    AudioEncoding.MP3:  "MPEG audio file",
    AudioEncoding.AAC:  "AAC audio file",
    AudioEncoding.ALAC: "Apple Lossless audio file",
    AudioEncoding.WAV:  "WAV audio file",
    AudioEncoding.AIFF: "AIFF audio file",
}


def _audio_cache_path(cache_dir: Path | None, song: dict) -> Path | None:
    """Local cache path for a Navidrome download, or None if caching disabled.

    Keyed by (nd_id, size) so a change in the file content (same id, new size)
    will bypass a stale cached copy.
    """
    if cache_dir is None:
        return None
    return cache_dir / "audio" / f"{song['id']}_{song.get('size') or 0}.bin"


def _fetch_audio(nd: NavidromeClient, cache_dir: Path | None, song: dict) -> bytes:
    """Fetch audio bytes for *song*, using the local cache if available.

    A successful cache hit skips the network call entirely — this is what makes
    retrying a crashed sync cheap. The cache is cleared per-track after the
    successful commit in add_tracks(), so disk usage is bounded by whatever
    is in-flight.
    """
    cp = _audio_cache_path(cache_dir, song)
    if cp is not None and cp.exists():
        return cp.read_bytes()
    audio_bytes = nd.download(song["id"])
    if cp is not None:
        cp.parent.mkdir(parents=True, exist_ok=True)
        tmp = cp.with_suffix(cp.suffix + ".tmp")
        tmp.write_bytes(audio_bytes)
        tmp.replace(cp)
    return audio_bytes


def _max_artworkdb_image_id(root: Path) -> int:
    """Return the max mhii image_id in the ArtworkDB to avoid ID conflicts."""
    art_path = root / "iPod_Control/Artwork/ArtworkDB"
    if not art_path.exists():
        return 0
    data = art_path.read_bytes()
    max_id = 0
    pos = 0
    while True:
        pos = data.find(b"mhii", pos)
        if pos < 0 or pos + 20 > len(data):
            break
        image_id = int.from_bytes(data[pos + 16 : pos + 20], "little")
        if image_id > max_id:
            max_id = image_id
        pos += 4
    return max_id


def add_tracks(
    root: Path,
    lib: IPodLibrary,
    wt: WriteTarget,
    profile: object,
    nd: NavidromeClient,
    songs: list[dict],
    *,
    on_progress: Callable[[int, str], None] | None = None,
    cache_dir: Path | None = None,
    should_stop: Callable[[], bool] | None = None,
    on_commit: CommitProgress | None = None,
) -> tuple[IPodLibrary, list[tuple[str, str]]]:
    """Download *songs* from Navidrome, copy to iPod, update iTunes database.

    Returns (updated_library, [(nd_id, ipod_path), ...]).
    Tracks with unsupported formats (FLAC, OGG, …) are skipped silently.
    On any failure, already-written iPod audio files are deleted before
    re-raising, but the *local download cache* (if ``cache_dir`` is given) is
    preserved so a retry only has to re-run the commit, not re-download audio.
    When *should_stop* returns True the loop ends after the current song and
    the songs copied so far are committed, so a clean stop orphans nothing.
    """
    occupied = [t.metadata.location for t in lib.snapshot.tracks if t.metadata.location]
    allocator = MusicPathAllocator(
        profile.capabilities.database.music_directory_count, occupied
    )
    next_id = max((t.track_id for t in lib.snapshot.tracks), default=0) + 1
    next_artwork_id = max(
        max((t.artwork_id for t in lib.snapshot.tracks), default=0),
        _max_artworkdb_image_id(root),
    ) + 1

    new_tracks = list(lib.snapshot.tracks)
    media_list: list[PreparedMedia] = []
    artwork_assets: list[ArtworkAsset] = []
    added: list[tuple[str, str]] = []
    files_written: list[Path] = []
    cover_id_to_artwork_id: dict[str, int] = {}
    cached_songs: list[dict] = []
    committed = False

    try:
        for i, song in enumerate(songs):
            if should_stop and should_stop():
                break
            if on_progress:
                on_progress(i, song.get("title", ""))

            suffix = (song.get("suffix") or "mp3").lower()
            if suffix in SKIP_FORMATS:
                continue

            audio_bytes = _fetch_audio(nd, cache_dir, song)
            cached_songs.append(song)
            encoding = _detect_encoding(suffix, audio_bytes)
            if encoding is None:
                continue

            length_ms, bitrate, sample_rate, vbr = _audio_facts(audio_bytes, suffix, song)
            sha256 = hashlib.sha256(audio_bytes).hexdigest()
            size = len(audio_bytes)

            ext = "aif" if suffix == "aiff" else suffix
            location = allocator.allocate(ext)
            track_id = next_id
            next_id += 1

            album_artist = (
                song.get("albumArtist")
                or song.get("displayAlbumArtist")
                or song.get("artist", "")
            )
            compilation = album_artist.lower() in _VA_NAMES if album_artist else False

            artwork_id = 0
            cover_id = song.get("coverArt")
            if cover_id:
                if cover_id not in cover_id_to_artwork_id:
                    try:
                        art_bytes = nd.cover_art(cover_id, size=600)
                        img = Image.open(io.BytesIO(art_bytes)).convert("RGB")
                        w, h = img.size
                        pixels = ArtworkPixels(w, h, img.tobytes())
                        cover_id_to_artwork_id[cover_id] = next_artwork_id
                        artwork_assets.append(ArtworkAsset(next_artwork_id, pixels))
                        next_artwork_id += 1
                    except Exception:
                        cover_id_to_artwork_id[cover_id] = 0
                artwork_id = cover_id_to_artwork_id[cover_id]

            # On non-VA albums use album_artist as the iPod track artist so Cover Flow
            # groups all tracks together. The original track artist is embedded in
            # the title by ipod_title() when it differs from the album artist.
            track_artist = song.get("artist", "")
            ipod_artist = (
                album_artist
                if album_artist and not compilation and track_artist != album_artist
                else track_artist
            )

            track = Track(
                track_id=track_id,
                title=ipod_title(song),
                artist=ipod_artist,
                album=song.get("album", ""),
                album_artist=album_artist,
                length_ms=length_ms,
                genre=song.get("genre", ""),
                year=int(song.get("year", 0) or 0),
                track_number=int(song.get("track", 0) or 0),
                size_bytes=size,
                bitrate_kbps=bitrate,
                artwork_id=artwork_id,
                metadata=TrackMetadata(
                    file_format=_FORMAT_NAME.get(encoding, "audio file"),
                    variable_bitrate=vbr,
                    sample_rate_hz=sample_rate,
                    disc_number=int(song.get("discNumber", 0) or 0),
                    date_added=int(time.time()),
                    location=location,
                    compilation=compilation,
                ),
            )
            file_dep = FileDependency(location, size, sha256)
            media_list.append(prepared_audio(track_id, file_dep, encoding))

            dest = root / location
            dest.parent.mkdir(parents=True, exist_ok=True)
            files_written.append(dest)  # before writing: a partial file is cleaned up too
            dest.write_bytes(audio_bytes)

            new_tracks.append(track)
            added.append((song["id"], location))

        if not added:
            return lib, []

        new_snapshot = replace(lib.snapshot, tracks=tuple(new_tracks))
        updated = _commit(root, lib, wt, new_snapshot, tuple(media_list), False,
                          artwork=tuple(artwork_assets), on_commit=on_commit)
        committed = True

        # Commit succeeded — the audio is now on the iPod, so the local cache
        # copies are no longer needed. Keep them on failure so a retry only
        # has to re-run the commit, not re-download.
        for s in cached_songs:
            cp = _audio_cache_path(cache_dir, s)
            if cp is not None:
                cp.unlink(missing_ok=True)

        return updated, added

    except BaseException:
        # Failure or hard abort (Ctrl+C) before the iTunesDB names these files:
        # remove them rather than leave orphans.
        if not committed:
            for f in files_written:
                f.unlink(missing_ok=True)
        raise


def remove_tracks(
    root: Path,
    lib: IPodLibrary,
    wt: WriteTarget,
    ipod_track_ids: set[int],
    paths: list[str],
    *,
    on_commit: CommitProgress | None = None,
) -> IPodLibrary:
    """Remove *ipod_track_ids* from the library and delete their files.

    Only managed tracks should be passed here; unmanaged tracks are preserved.
    Files are deleted after a successful database commit.
    """
    new_playlists = tuple(
        replace(pl, entries=tuple(e for e in pl.entries if e.track_id not in ipod_track_ids))
        for pl in lib.snapshot.playlists
    )
    new_snapshot = replace(
        lib.snapshot,
        tracks=tuple(t for t in lib.snapshot.tracks if t.track_id not in ipod_track_ids),
        playlists=new_playlists,
    )
    updated = _commit(root, lib, wt, new_snapshot, (), True, on_commit=on_commit)
    for p in paths:
        if p:
            (root / p).unlink(missing_ok=True)
    return updated


def sync_notes(root: Path, drop_folder: Path) -> tuple[int, int]:
    """Sync text notes from drop_folder/Notes/ to the iPod's /Notes/ folder.

    Returns (added_or_updated, removed) counts.
    """
    from wheelhouse.dropfolder import scan_notes

    src_notes = scan_notes(drop_folder)
    notes_dir = root / "Notes"

    # Find existing notes on iPod
    dst_notes: dict[str, Path] = {}
    if notes_dir.exists():
        dst_notes = {
            str(f.relative_to(notes_dir)): f
            for f in sorted(notes_dir.rglob("*"))
            if f.is_file()
        }

    added = 0
    for rel, src in src_notes.items():
        dst = notes_dir / rel
        data = src.read_bytes()
        if not dst.exists() or dst.read_bytes() != data:
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(data)
            added += 1

    removed = 0
    for rel, dst in dst_notes.items():
        if rel not in src_notes:
            dst.unlink(missing_ok=True)
            removed += 1

    return added, removed


def fix_track_metadata(
    root: Path,
    lib: IPodLibrary,
    wt: WriteTarget,
    desired_songs: list[dict],
    managed: dict,
    *,
    on_commit: CommitProgress | None = None,
) -> tuple[IPodLibrary, int, int]:
    """Correct compilation flag and track artist on wheelhouse-managed tracks.

    Two corrections are applied in a single iTunesDB commit:

    1. Clear ``compilation=True`` on tracks that don't belong to a VA album.
    2. Set ``artist = album_artist`` on non-VA featured-artist tracks whose
       current ``artist`` still matches the Navidrome track artist (i.e. the
       value wheelhouse originally wrote). Tracks whose artist was manually
       curated to something else (e.g. after adoption from iTunes) are left
       untouched. The original track artist is already in the title via
       ``ipod_title()``.

    Returns ``(updated_library, compilation_fix_count, artist_fix_count)``.
    """
    nd_by_id = {s["id"]: s for s in desired_songs}
    # ipod_track_id → (correct_album_artist, navidrome_track_artist, is_va)
    tid_to_meta: dict[int, tuple[str, str, bool]] = {}
    for nd_id, item in managed.items():
        song = nd_by_id.get(nd_id)
        if not song or not item.ipod_track_id:
            continue
        aa = (
            song.get("albumArtist")
            or song.get("displayAlbumArtist")
            or song.get("artist", "")
        )
        ta = song.get("artist", "")
        is_va = bool(aa) and aa.lower() in _VA_NAMES
        tid_to_meta[item.ipod_track_id] = (aa, ta, is_va)

    comp_fix_ids: set[int] = set()
    artist_fix_ids: set[int] = set()
    for t in lib.snapshot.tracks:
        meta = tid_to_meta.get(t.track_id)
        if meta is None:
            continue
        aa, ta, is_va = meta

        if t.metadata.compilation and aa and not is_va:
            comp_fix_ids.add(t.track_id)

        # Only correct artist when it matches the Navidrome track-level artist —
        # that's the value the old writer code set. Anything else means a user
        # curated the field (or iTunes wrote it pre-adoption); leave it alone.
        if aa and not is_va and ta != aa and t.artist == ta and t.artist != aa:
            artist_fix_ids.add(t.track_id)

    if not comp_fix_ids and not artist_fix_ids:
        return lib, 0, 0

    def _fix(t):
        changed = False
        new_artist = t.artist
        new_meta = t.metadata
        if t.track_id in artist_fix_ids:
            new_artist = tid_to_meta[t.track_id][0]
            changed = True
        if t.track_id in comp_fix_ids:
            new_meta = replace(t.metadata, compilation=False)
            changed = True
        return replace(t, artist=new_artist, metadata=new_meta) if changed else t

    new_tracks = tuple(_fix(t) for t in lib.snapshot.tracks)
    new_snapshot = replace(lib.snapshot, tracks=new_tracks)
    updated = _commit(root, lib, wt, new_snapshot, (), False, on_commit=on_commit)
    return updated, len(comp_fix_ids), len(artist_fix_ids)


def update_artwork(
    root: Path,
    lib: IPodLibrary,
    wt: WriteTarget,
    nd: NavidromeClient,
    managed: dict,
    all_songs: list[dict],
    *,
    on_progress: Callable[[int, str], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
    on_commit: CommitProgress | None = None,
) -> tuple[IPodLibrary, int]:
    """Fetch and attach cover art for managed tracks that currently have none.

    Returns (updated_library, count_updated). Stops early and commits the art
    fetched so far when *should_stop* returns True.
    """
    songs_by_id = {s["id"]: s for s in all_songs}
    tid_to_nd: dict[int, str] = {
        item.ipod_track_id: nd_id for nd_id, item in managed.items()
    }

    tracks_needing = [t for t in lib.snapshot.tracks
                      if t.artwork_id == 0 and t.track_id in tid_to_nd]
    if not tracks_needing:
        return lib, 0

    next_art_id = max(
        max((t.artwork_id for t in lib.snapshot.tracks), default=0),
        _max_artworkdb_image_id(root),
    ) + 1
    cover_id_to_art: dict[str, int] = {}
    artwork_assets: list[ArtworkAsset] = []
    updated = list(lib.snapshot.tracks)
    idx_by_tid = {t.track_id: i for i, t in enumerate(updated)}
    count = 0

    for i, track in enumerate(tracks_needing):
        if should_stop and should_stop():
            break
        if on_progress:
            on_progress(i, track.title)

        nd_id = tid_to_nd[track.track_id]
        song = songs_by_id.get(nd_id)
        if not song:
            continue
        cover_id = song.get("coverArt")
        if not cover_id:
            continue

        if cover_id not in cover_id_to_art:
            try:
                art_bytes = nd.cover_art(cover_id, size=600)
                img = Image.open(io.BytesIO(art_bytes)).convert("RGB")
                w, h = img.size
                pixels = ArtworkPixels(w, h, img.tobytes())
                cover_id_to_art[cover_id] = next_art_id
                artwork_assets.append(ArtworkAsset(next_art_id, pixels))
                next_art_id += 1
            except Exception:
                cover_id_to_art[cover_id] = 0

        art_id = cover_id_to_art[cover_id]
        if art_id == 0:
            continue

        idx = idx_by_tid[track.track_id]
        updated[idx] = replace(updated[idx], artwork_id=art_id)
        count += 1

    if not artwork_assets:
        return lib, 0

    new_snapshot = replace(lib.snapshot, tracks=tuple(updated))
    updated_lib = _commit(root, lib, wt, new_snapshot, (), False,
                          artwork=tuple(artwork_assets), on_commit=on_commit)
    return updated_lib, count


def _drop_tags(path: Path, kind: str = "music") -> dict:
    """Extract metadata from embedded tags, falling back to filename + media kind."""
    tags: dict = {}
    try:
        mf = mutagen.File(str(path), easy=True)
        if mf and mf.tags:
            def _first(key: str) -> str:
                v = mf.tags.get(key, [])
                return str(v[0]).strip() if v else ""
            tags = {
                "title":       _first("title"),
                "artist":      _first("artist"),
                "album":       _first("album"),
                "albumartist": _first("albumartist") or _first("album_artist"),
                "genre":       _first("genre"),
                "date":        _first("date"),
                "tracknumber": _first("tracknumber"),
                "discnumber":  _first("discnumber"),
            }
    except Exception:
        pass

    if tags.get("title"):
        return tags

    # Untagged — derive from filename and media kind
    stem = path.stem
    if " - " in stem:
        artist, title = (p.strip() for p in stem.split(" - ", 1))
    else:
        artist, title = "", stem

    # Kind-specific album/artist defaults
    if kind == "audiobook":
        album = title          # book title doubles as album
        albumartist = artist   # author
    elif kind == "tv_show":
        # Parent folder is the show name unless it IS the TV subfolder
        show = path.parent.name
        album = show if show.lower() != "tv" else ""
        albumartist = ""
    elif kind == "movie":
        album = ""
        albumartist = ""
    else:
        album = tags.get("album", "")
        albumartist = artist

    return {
        "title":       title,
        "artist":      artist,
        "album":       album,
        "albumartist": albumartist,
        "genre":       "",
        "date":        "",
        "tracknumber": "",
        "discnumber":  "",
    }


def _drop_cover(path: Path) -> bytes | None:
    """Extract embedded cover art or find a folder image alongside the file."""
    try:
        mf = mutagen.File(str(path))
        if mf and mf.tags:
            for key in list(mf.tags.keys()):
                if isinstance(key, str) and key.startswith("APIC"):
                    return mf.tags[key].data
            covr = mf.tags.get("covr")
            if covr:
                return bytes(covr[0])
    except Exception:
        pass
    for name in ("cover.jpg", "cover.jpeg", "cover.png", "folder.jpg", "Folder.jpg"):
        for d in (path.parent, path.parent.parent):
            f = d / name
            if f.exists():
                try:
                    return f.read_bytes()
                except Exception:
                    pass
    return None


def add_drop_tracks(
    root: Path,
    lib: IPodLibrary,
    wt: WriteTarget,
    profile: object,
    items: list,
    drop_folder: Path,
    *,
    on_progress: Callable[[int, str], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
    on_commit: CommitProgress | None = None,
) -> tuple[IPodLibrary, list[tuple[str, str]]]:
    """Copy drop-folder items onto the iPod and update the iTunes database.

    Returns (updated_library, [(rel_path, ipod_path), ...]). Stops early and
    commits what was copied when *should_stop* returns True.
    """
    occupied = [t.metadata.location for t in lib.snapshot.tracks if t.metadata.location]
    allocator = MusicPathAllocator(
        profile.capabilities.database.music_directory_count, occupied
    )
    next_id = max((t.track_id for t in lib.snapshot.tracks), default=0) + 1
    next_artwork_id = max(
        max((t.artwork_id for t in lib.snapshot.tracks), default=0),
        _max_artworkdb_image_id(root),
    ) + 1

    new_tracks = list(lib.snapshot.tracks)
    media_list: list[PreparedMedia] = []
    artwork_assets: list[ArtworkAsset] = []
    added: list[tuple[str, str]] = []
    files_written: list[Path] = []
    cover_key_to_art: dict[str, int] = {}
    committed = False

    try:
        for i, item in enumerate(items):
            if should_stop and should_stop():
                break
            name = item.rel_path.rsplit("/", 1)[-1]
            if on_progress:
                on_progress(i, name)

            src = drop_folder / item.rel_path
            suffix = src.suffix.lstrip(".").lower()
            is_video = suffix in _VIDEO_SUFFIXES
            if not is_video and suffix not in _SUFFIX_ENCODING:
                continue

            audio_bytes = src.read_bytes()

            encoding = None
            if not is_video:
                encoding = _detect_encoding(suffix, audio_bytes)
                if encoding is None:
                    continue

            length_ms, bitrate, sample_rate, vbr = _audio_facts(
                audio_bytes, "mp4" if is_video else suffix, {}
            )
            sha256 = hashlib.sha256(audio_bytes).hexdigest()
            size = len(audio_bytes)

            ext = "aif" if suffix == "aiff" else suffix
            location = allocator.allocate(ext)
            track_id = next_id
            next_id += 1

            tags = _drop_tags(src, item.kind)
            title = tags.get("title") or src.stem
            artist = tags.get("artist", "")
            album = tags.get("album", "")
            album_artist = tags.get("albumartist", "") or artist
            genre = tags.get("genre", "")
            year = int((tags.get("date") or "")[:4] or 0)
            track_number = int((tags.get("tracknumber") or "").split("/")[0] or 0)
            disc_number = int((tags.get("discnumber") or "").split("/")[0] or 0)
            compilation = album_artist.lower() in _VA_NAMES if album_artist else False

            media_types = _KIND_MEDIA_TYPES.get(item.kind, (MediaType.AUDIO,))
            remember_position = item.kind in ("audiobook", "podcast")
            podcast_flag = item.kind == "podcast"

            cover_key = str(src.parent)
            if cover_key not in cover_key_to_art:
                art_bytes = _drop_cover(src)
                if art_bytes:
                    try:
                        img = Image.open(io.BytesIO(art_bytes)).convert("RGB")
                        w, h = img.size
                        pixels = ArtworkPixels(w, h, img.tobytes())
                        cover_key_to_art[cover_key] = next_artwork_id
                        artwork_assets.append(ArtworkAsset(next_artwork_id, pixels))
                        next_artwork_id += 1
                    except Exception:
                        cover_key_to_art[cover_key] = 0
                else:
                    cover_key_to_art[cover_key] = 0
            artwork_id = cover_key_to_art[cover_key]

            track = Track(
                track_id=track_id,
                title=title,
                artist=artist,
                album=album,
                album_artist=album_artist,
                length_ms=length_ms,
                genre=genre,
                year=year,
                track_number=track_number,
                size_bytes=size,
                bitrate_kbps=bitrate,
                artwork_id=artwork_id,
                media_types=media_types,
                metadata=TrackMetadata(
                    file_format="MPEG-4 video file" if is_video
                                else _FORMAT_NAME.get(encoding, "audio file"),
                    variable_bitrate=vbr,
                    sample_rate_hz=sample_rate,
                    disc_number=disc_number,
                    date_added=int(time.time()),
                    location=location,
                    compilation=compilation,
                    remember_position=remember_position,
                    podcast=podcast_flag,
                ),
            )
            file_dep = FileDependency(location, size, sha256)
            if is_video:
                media_list.append(prepared_video(track_id, file_dep, has_audio=True))
            else:
                media_list.append(prepared_audio(track_id, file_dep, encoding))

            dest = root / location
            dest.parent.mkdir(parents=True, exist_ok=True)
            files_written.append(dest)  # before writing: a partial file is cleaned up too
            dest.write_bytes(audio_bytes)

            new_tracks.append(track)
            added.append((item.rel_path, location))

        if not added:
            return lib, []

        new_snapshot = replace(lib.snapshot, tracks=tuple(new_tracks))
        updated = _commit(root, lib, wt, new_snapshot, tuple(media_list), False,
                          artwork=tuple(artwork_assets), on_commit=on_commit)
        committed = True
        return updated, added

    except BaseException:
        # Failure or hard abort (Ctrl+C) before the iTunesDB names these files:
        # remove them rather than leave orphans.
        if not committed:
            for f in files_written:
                f.unlink(missing_ok=True)
        raise


def _commit(
    root: Path,
    lib: IPodLibrary,
    wt: WriteTarget,
    new_snapshot: object,
    media: tuple[PreparedMedia, ...],
    delete_omissions: bool,
    *,
    artwork: tuple[ArtworkAsset, ...] = (),
    on_commit: CommitProgress | None = None,
) -> IPodLibrary:
    from iPodDB.sidecars import PlaybackSidecar, is_playback_sidecar

    def step(key: str) -> None:
        if on_commit:
            on_commit(_COMMIT_STEP_INDEX[key], len(_COMMIT_STEPS),
                      _COMMIT_STEPS[_COMMIT_STEP_INDEX[key]][1])

    step("read")

    itunes_dir = root / "iPod_Control" / "iTunes"
    artwork_dir = root / "iPod_Control" / "Artwork"

    sidecar_files = [f for f in itunes_dir.iterdir() if is_playback_sidecar(f.name)]
    sidecars: tuple[PlaybackSidecar, ...] = ()
    if sidecar_files:
        sidecars = tuple(PlaybackSidecar(f.name, f.read_bytes()) for f in sidecar_files)
        lib = lib.with_sidecars(sidecars)

    # Pre-load existing .ithmb files so iOpenPod can append new thumbnails to them.
    # file_inventory must be () (not None) when writing artwork — None means
    # "not captured", which the library rejects. An empty tuple means "fresh start".
    source_files: tuple[SourceFile, ...] = ()
    file_inventory: tuple[FileDependency, ...] | None = () if artwork else None
    if artwork and artwork_dir.exists():
        ithmb: list[tuple[FileDependency, bytes]] = []
        for f in sorted(artwork_dir.iterdir()):
            if f.suffix == ".ithmb":
                data = f.read_bytes()
                ithmb.append((
                    FileDependency(f"iPod_Control/Artwork/{f.name}", len(data),
                                   hashlib.sha256(data).hexdigest()),
                    data,
                ))
        if ithmb:
            source_files = tuple(SourceFile(dep, data) for dep, data in ithmb)
            file_inventory = tuple(dep for dep, _ in ithmb)

    def _attempt(l: IPodLibrary) -> object:
        step("plan")
        d = l.begin_draft(new_snapshot, delete_omissions=delete_omissions)
        p = l.analyze(d, wt)
        if p.blocked:
            raise RuntimeError(f"Library preparation blocked: {[i for i in p.issues if i.severity.value == 'error']}")
        return l.prepare(p, WriteResources(
            media=media, artwork=artwork,
            files=source_files, file_inventory=file_inventory,
            pending_playback_sidecars=False,
        ), progress=step)

    result = _attempt(lib)

    if result.prepared is None and artwork:
        # Stale ArtworkDB (e.g. after replacing all tracks) — retry without it.
        # On a fresh iPod iTunesDB may not yet exist on disk; reuse the in-memory lib
        # (which already has sidecars attached above — don't re-attach).
        if any(e.code == "preparation.cannot_encode" for e in result.issues):
            db_on_disk = root / "iPod_Control" / "iTunes" / "iTunesDB"
            if db_on_disk.exists():
                lib2 = IPodLibrary.parse(db_on_disk.read_bytes())
                if sidecars:
                    lib2 = lib2.with_sidecars(sidecars)
            else:
                lib2 = lib
            result = _attempt(lib2)

    if result.prepared is None:
        errors = [i for i in result.issues if i.severity.value == "error"]
        raise RuntimeError(f"Library preparation failed: {errors}")

    # iTunesDB, ArtworkDB and sidecars must land together: hold off a hard abort.
    step("write")
    with interrupt.critical():
        atomic_write(root / "iPod_Control" / "iTunes" / "iTunesDB", result.prepared.itunes)

        # Write updated artwork files back to the iPod
        if result.prepared.artwork is not None:
            artwork_dir.mkdir(parents=True, exist_ok=True)
            atomic_write(artwork_dir / "ArtworkDB", result.prepared.artwork)
        for pf in result.prepared.artwork_files:
            dest = root / pf.relative_path
            dest.parent.mkdir(parents=True, exist_ok=True)
            data = pf.data if isinstance(pf.data, bytes) else pf.data.read_at(0, len(pf.data))
            atomic_write(dest, data)

        for f in sidecar_files:
            f.unlink(missing_ok=True)
    step("reload")
    from wheelhouse.device import load_library
    return load_library(root, wt)
