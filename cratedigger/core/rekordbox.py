"""Rekordbox export via the documented rekordbox XML format + M3U8 playlists.

There is one export: <library_root>/_Rekordbox/CrateDigger.xml holds every playlist and a "By genre" folder, all
under settings.rekordbox_folder_path. Once it has been written, it is kept up to date (see `signature`).

Rekordbox's own database (master.db) is never touched. Import the XML in
rekordbox: Preferences → Advanced → Database → "rekordbox xml" → choose
CrateDigger.xml, then the playlists appear under "rekordbox xml" in the tree.

Before 0.4.9 a playlist could also be copied to ~/Tracks/<playlist>, with an XML of its own there. Songs that were
exported that way keep that location, so rekordbox (which knows files by their path) keeps their cues and grids, and
that XML, if it exists, is written too.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import threading
from pathlib import Path
from urllib.parse import quote
from xml.etree import ElementTree as ET

from .db import Database

log = logging.getLogger(__name__)
_lock = threading.Lock()

KINDS = {".mp3": "MP3 File", ".flac": "FLAC File", ".wav": "WAV File", ".aiff": "AIFF File", ".aif": "AIFF File",
         ".m4a": "M4A File", ".aac": "M4A File"}
BY_GENRE = "By genre"


def location_uri(path: str) -> str:
    return "file://localhost" + quote(str(Path(path).resolve()), safe="/")


def xml_path(settings) -> Path:
    return Path(settings.library_root).expanduser() / "_Rekordbox" / "CrateDigger.xml"


def legacy_xml_path(settings) -> Path:
    return Path(settings.playlist_export_root).expanduser() / "CrateDigger_rekordbox.xml"


def exported_before(settings) -> bool:
    return xml_path(settings).exists() or legacy_xml_path(settings).exists()


def signature(db: Database, settings) -> str:
    """Changes whenever the export would come out differently."""
    h = hashlib.sha1(json.dumps([settings.library_root, settings.rekordbox_folder_path]).encode())
    for sql in ("SELECT id, track_id, library_path, genre_folder, artist, title, album, label, year, genre, isrc, downloaded_at FROM "
                "library ORDER BY id",
                "SELECT id, name FROM playlists ORDER BY id",
                "SELECT pt.playlist_id, pt.track_id, pt.position FROM playlist_tracks pt JOIN library l ON "
                "l.track_id=pt.track_id ORDER BY pt.playlist_id, pt.position, pt.track_id"):
        for r in db.q(sql):
            h.update(repr(tuple(r)).encode())
    return h.hexdigest()


def legacy_copies(db: Database) -> dict[int, dict[int, str]]:
    """library id -> {playlist id: path} of the copies made in ~/Tracks before 0.4.9 that still exist."""
    out: dict[int, dict[int, str]] = {}
    for r in db.q("SELECT * FROM exported_files ORDER BY playlist_id"):
        if Path(r["path"]).exists():
            out.setdefault(r["library_id"], {})[r["playlist_id"]] = r["path"]
    return out


def files_rekordbox_knows(db: Database, library_ids: list[int]) -> list[int]:
    """The entries whose library file itself was handed to rekordbox: moving that file breaks the link there."""
    old = legacy_copies(db)
    return [i for i in library_ids if i not in old
            and db.scalar("SELECT exported_at FROM library WHERE id=?", (i,))]


def export(db: Database, settings) -> dict:
    with _lock:
        return _export(db, settings)


def _export(db: Database, settings) -> dict:
    rows = [dict(r) for r in db.q("SELECT * FROM library ORDER BY genre_folder, artist, title")]
    total = len(rows)
    rows = [r for r in rows if Path(r["library_path"]).exists()]
    old = legacy_copies(db)

    dj = ET.Element("DJ_PLAYLISTS", Version="1.0.0")
    ET.SubElement(dj, "PRODUCT", Name="CrateDigger", Version="0.1.0", Company="")
    coll = ET.SubElement(dj, "COLLECTION")
    ids: dict[str, int] = {}

    def location(r, playlist_id=None) -> str:
        copies = old.get(r["id"])
        return copies.get(playlist_id) or next(iter(copies.values())) if copies else r["library_path"]

    def track_id(r, path: str) -> int:
        if path not in ids:
            ids[path] = len(ids) + 1
            p = Path(path)
            ET.SubElement(coll, "TRACK", {
                "TrackID": str(ids[path]), "Name": r["title"] or "", "Artist": r["artist"] or "",
                "Album": r["album"] or "", "Genre": r["genre"] or "", "Kind": KINDS.get(p.suffix.lower(), "Audio File"),
                "Size": str(p.stat().st_size), "TotalTime": str(int(round(r["duration_s"] or 0))),
                "Year": r["year"] or "", "Label": r["label"] or "", "Location": location_uri(path),
                "DateAdded": (r["downloaded_at"] or r["approved_at"] or dt.date.today().isoformat())[:10],
                "BitRate": str(r["bitrate"] or 0), "SampleRate": str(r["sample_rate"] or 0),
                "Comments": f"CrateDigger ISRC {r['isrc']}" if r["isrc"] else "CrateDigger"})
        return ids[path]

    lists: list[tuple[str, str, list]] = []  # (m3u8 folder, name, [(row, path)])

    def add(parent, folder: str, name: str, members: list) -> None:
        node = ET.SubElement(parent, "NODE", Name=name, Type="1", KeyType="0", Entries=str(len(members)))
        for r, path in members:
            ET.SubElement(node, "TRACK", Key=str(track_id(r, path)))
        lists.append((folder, name, members))

    pls = ET.SubElement(dj, "PLAYLISTS")
    node = ET.SubElement(pls, "NODE", Type="0", Name="ROOT", Count="1")
    for name in settings.rekordbox_folder_path or ["CrateDigger"]:
        node = ET.SubElement(node, "NODE", Type="0", Name=name, Count="1")
    by_track: dict[int, list] = {}
    by_genre: dict[str, list] = {}
    for r in rows:
        by_track.setdefault(r["track_id"], []).append(r)
        by_genre.setdefault(r["genre_folder"] or "Unsorted", []).append(r)
    names = {BY_GENRE.lower()}
    n_playlists = 0
    for pl in db.q("SELECT * FROM playlists ORDER BY id"):
        members = [(r, location(r, pl["id"])) for x in
                   db.q("SELECT track_id FROM playlist_tracks WHERE playlist_id=? ORDER BY position", (pl["id"],))
                   for r in by_track.get(x[0], [])]
        if not members:
            continue
        name, n = pl["name"], 2
        while name.lower() in names:  # two playlists with one name
            name, n = f"{pl['name']} ({n})", n + 1
        names.add(name.lower())
        add(node, "Playlists", name, members)
        n_playlists += 1
    genres = ET.SubElement(node, "NODE", Type="0", Name=BY_GENRE, Count=str(len(by_genre)))
    for g in sorted(by_genre):
        add(genres, BY_GENRE, g, [(r, location(r)) for r in by_genre[g]])
    node.set("Count", str(n_playlists + 1))
    coll.set("Entries", str(len(ids)))

    out = xml_path(settings)
    ET.indent(dj, space="  ")
    data = ET.tostring(dj, encoding="UTF-8", xml_declaration=True)
    for target in (out, legacy_xml_path(settings)):
        if target != out and not target.exists():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".xml.tmp")
        tmp.write_bytes(data)
        tmp.replace(target)
    _write_m3u8(out.parent / "M3U8", lists)
    with db.tx() as c:
        c.executemany("UPDATE library SET exported_at=datetime('now') WHERE id=? AND exported_at IS NULL",
                      [(r["id"],) for r in rows])
    log.info("Rekordbox export: %d tracks, %d playlists -> %s", len(rows), n_playlists, out)
    return {"xml": str(out), "tracks": len(rows), "playlists": n_playlists, "missing_files": total - len(rows)}


def m3u8_text(members: list) -> str:
    lines = ["#EXTM3U"]
    for r, path in members:
        lines += [f"#EXTINF:{int(round(r['duration_s'] or 0))},{r['artist']} - {r['title']}", str(path)]
    return "\n".join(lines) + "\n"


def _write_m3u8(folder: Path, lists: list) -> None:
    """The same playlists as .m3u8 files. Files from an earlier export that are no longer needed are removed."""
    from .text import clean_filename
    folder.mkdir(parents=True, exist_ok=True)
    index = folder / ".written.json"
    try:
        before = set(json.loads(index.read_text("utf-8")))
    except (OSError, ValueError):
        before = set()
    written = set()
    for sub, name, members in lists:
        rel = f"{sub}/{clean_filename(name)}.m3u8"
        p = folder / rel
        p.parent.mkdir(exist_ok=True)
        p.write_text(m3u8_text([(r, Path(path).resolve()) for r, path in members]), "utf-8")
        written.add(rel)
    for rel in before - written:
        (folder / rel).unlink(missing_ok=True)
    index.write_text(json.dumps(sorted(written)), "utf-8")


# =========================================================================== copy to a USB stick
def copy_playlist(db: Database, playlist_id: int, dest: Path | str, progress=None, cancelled=None) -> dict:
    """Copy a playlist's approved songs, with an .m3u8, to <dest>/<playlist name>/. Nothing there is overwritten;
    songs that are there already are left as they are. The library and rekordbox keep using the original files."""
    from .library import safe_copy
    from .text import clean_filename
    pl = db.one("SELECT * FROM playlists WHERE id=?", (playlist_id,))
    if pl is None:
        raise ValueError("playlist not found")
    folder = Path(dest) / clean_filename(pl["name"])
    folder.mkdir(parents=True, exist_ok=True)
    total = db.scalar("SELECT COUNT(*) FROM playlist_tracks WHERE playlist_id=?", (playlist_id,))
    rows = db.q("""SELECT l.* FROM playlist_tracks pt JOIN library l ON l.track_id = pt.track_id
                   WHERE pt.playlist_id=? ORDER BY pt.position""", (playlist_id,))
    copied, already, missing, members = 0, 0, 0, []
    for i, r in enumerate(rows):
        if cancelled and cancelled():
            break
        src = Path(r["library_path"])
        if progress:
            progress(i, len(rows), src.name)
        dst = folder / src.name
        if dst.exists():
            already += 1
        elif src.exists():
            dst = safe_copy(src, dst)
            copied += 1
        else:
            missing += 1
            continue
        members.append((r, dst.name))  # next to the playlist file, so it works on any drive letter
    (folder / f"{clean_filename(pl['name'])}.m3u8").write_text(m3u8_text(members), "utf-8")
    log.info("Copied playlist %s to %s: %d copied, %d already there", pl["name"], folder, copied, already)
    return {"folder": str(folder), "copied": copied, "already": already, "missing": missing, "approved": len(rows),
            "total": total}
