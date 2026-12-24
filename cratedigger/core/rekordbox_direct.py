"""Put playlists straight into rekordbox's own library (master.db), without the XML detour in rekordbox.py.

Rules
  * Only while rekordbox is closed: it keeps its library in memory and would overwrite, or trip over, our changes.
  * master.db and masterPlaylists6.xml are backed up first. A send is all or nothing: if anything goes wrong, the backup
    goes back. undo() does the same later, as long as nothing has changed the library since.
  * Only ever adds. No song, cue, grid or playlist that is already there is changed or removed.
  * A song rekordbox knows is recognised by its file (also the copies in ~/Tracks made before 0.4.9), so it keeps its cues.
  * New songs carry no BPM, key, grid or waveform: rekordbox works those out itself when it analyses them.

The library is reached through pyrekordbox, which is fetched the first time it is needed (see deps.py).
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import threading
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from . import config, deps
from .db import Database
from .rekordbox import legacy_copies
from .text import norm

log = logging.getLogger(__name__)
_lock = threading.Lock()

DB, LISTS = "master.db", "masterPlaylists6.xml"
FILES = (DB, DB + "-wal", LISTS)        # what a backup holds (-shm is only an index of -wal, and is rebuilt)
KEEP_BACKUPS = 5
MAJOR_VERSIONS = ("6", "7")
DB_VERSION = "6000"
SAME_LENGTH_S = 2


class RekordboxError(Exception):
    """Nothing was changed; the message says why, in plain words."""


class RekordboxOpen(RekordboxError):
    pass


class Changed(RekordboxError):
    """What would be added is no longer what the user was shown."""


class Unsupported(RekordboxError):
    """No rekordbox library we know how to write to: use the XML file instead."""


# ------------------------------------------------------------------ reading
@dataclass
class Target:
    id: str
    name: str
    folder: str                         # "Gigs / 2026", or "" at the top level

    @property
    def label(self) -> str:
        return f"{self.folder} / {self.name}" if self.folder else self.name


@dataclass
class Snapshot:
    """What is in rekordbox now."""
    targets: list[Target] = field(default_factory=list)          # normal playlists: no folders or smart playlists
    by_path: dict[str, str] = field(default_factory=dict)        # normalised path -> song id
    by_song: dict[str, list] = field(default_factory=dict)       # artist|title -> [(length, song id, path)]
    removed: set[str] = field(default_factory=set)               # paths of songs that were deleted in rekordbox
    members: dict[str, set] = field(default_factory=dict)        # playlist id -> song ids

    def target_named(self, name: str) -> Target | None:
        return next((t for t in self.targets if t.name.casefold() == name.casefold()), None)

    def target(self, target_id: str | None) -> Target | None:
        return next((t for t in self.targets if t.id == target_id), None)


@dataclass
class Item:
    library_id: int
    name: str
    path: str                           # the file rekordbox should use
    state: str                          # there | known | similar | new | removed | gone
    song_id: str | None = None
    similar_path: str = ""
    note: str = ""                      # another version may be there already


@dataclass
class Plan:
    playlist_id: int
    name: str
    target_id: str | None               # None: a new playlist
    items: list[Item]
    not_in_library: int

    def count(self, *states: str) -> int:
        return sum(i.state in states for i in self.items)

    @property
    def to_add(self) -> int:
        return self.count("known", "similar", "new")


def path_key(path: str) -> str:
    """The same file, however the path is spelled: macOS ignores letter case and how accents are stored."""
    return unicodedata.normalize("NFC", os.path.realpath(str(path).replace("\\", "/"))).casefold()


def is_open() -> bool:
    try:
        return subprocess.run(["pgrep", "-x", "rekordbox"], capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        log.exception("cannot tell whether rekordbox is running")
        raise RekordboxError("CrateDigger could not check whether rekordbox is closed.")


def prepare(progress=None) -> None:
    deps.ensure(deps.REKORDBOX, progress, "the rekordbox connection")


def library_folder() -> Path:
    prepare()
    from pyrekordbox.config import get_config
    for section in ("rekordbox7", "rekordbox6"):
        p = (get_config(section) or {}).get("db_path")
        if p and Path(p).is_file():
            return Path(p).parent
    p = Path.home() / "Library" / "Pioneer" / "rekordbox"
    if (p / DB).is_file():
        return p
    raise Unsupported("No rekordbox 6 or 7 library was found on this Mac.")


@contextmanager
def _opened(folder: Path):
    from pyrekordbox.masterdb import MasterDatabase
    try:
        rb = MasterDatabase(path=folder / DB, db_dir=folder)
    except Exception as e:
        log.exception("cannot open the rekordbox library")
        raise Unsupported(f"The rekordbox library could not be opened ({e}).")
    try:
        _check_version(rb)
        yield rb
    finally:
        rb.close()
        rb.engine.dispose()  # closes the file, which also writes the -wal file back into master.db


def _check_version(rb) -> None:
    try:
        app = rb.playlist_xml.rekordbox_version if rb.playlist_xml else ""
        db = {str(p.DBVersion) for p in rb.get_property()}
    except Exception as e:
        raise Unsupported(f"This rekordbox library could not be read ({e}).")
    if app.split(".")[0] not in MAJOR_VERSIONS or db != {DB_VERSION}:
        raise Unsupported(f"CrateDigger does not know this version of rekordbox ({app or 'unknown'}, library "
                          f"{', '.join(sorted(db)) or 'unknown'}).")


def _snapshot(rb) -> Snapshot:
    from pyrekordbox.masterdb import models as m
    from pyrekordbox.masterdb.database import SPECIAL_PLAYLIST_IDS
    s = Snapshot()
    lists = {str(p.ID): p for p in rb.get_playlist().filter_by(rb_local_deleted=0).order_by(m.DjmdPlaylist.Seq)}
    special = {str(x) for x in SPECIAL_PLAYLIST_IDS}

    def folder(p) -> str:
        names, seen = [], set()
        while (p := lists.get(str(p.ParentID))) is not None and p.ID not in seen:
            seen.add(p.ID)
            names.insert(0, p.Name or "")
        return " / ".join(names)
    s.targets = [Target(i, p.Name or "", folder(p)) for i, p in lists.items() if p.Attribute == 0 and i not in special]
    c = m.DjmdContent
    alive = set()
    for cid, path, title, length, artist, deleted in rb.query(
            c.ID, c.FolderPath, c.Title, c.Length, m.DjmdArtist.Name, c.rb_local_deleted).outerjoin(
            m.DjmdArtist, c.ArtistID == m.DjmdArtist.ID):
        if not path:
            continue
        if deleted:
            s.removed.add(path_key(path))
            continue
        alive.add(str(cid))
        s.by_path[path_key(path)] = str(cid)
        s.by_song.setdefault(_song_key(artist, title), []).append((length or 0, str(cid), path))
    s.removed -= set(s.by_path)
    x = m.DjmdSongPlaylist
    for pid, cid in rb.query(x.PlaylistID, x.ContentID).filter(x.rb_local_deleted == 0):
        s.members.setdefault(str(pid), set()).add(str(cid))
    return s


def read(folder: Path | None = None) -> Snapshot:
    """rekordbox may be open for this."""
    prepare()
    with _opened(folder or library_folder()) as rb:
        return _snapshot(rb)


def _song_key(artist: str | None, title: str | None) -> str:
    return norm(artist or "") + "|" + norm(title or "")


# ------------------------------------------------------------------ deciding
def plan(db: Database, snap: Snapshot, playlist_id: int, target_id: str | None) -> Plan:
    """What sending this playlist to that rekordbox playlist (None: a new one) would do."""
    pl = db.one("SELECT * FROM playlists WHERE id=?", (playlist_id,))
    if pl is None:
        raise RekordboxError("This playlist no longer exists.")
    copies = legacy_copies(db)
    there = snap.members.get(target_id, set()) if target_id else set()
    items, missing = [], 0
    for t in db.q("SELECT track_id FROM playlist_tracks WHERE playlist_id=? ORDER BY position, track_id", (playlist_id,)):
        entries = db.q("SELECT * FROM library WHERE track_id=? ORDER BY id DESC", (t[0],))
        if not entries:
            missing += 1
            continue
        found = [_item(r, copies.get(r["id"], {}), playlist_id, snap, there) for r in entries]
        items.append(min(found, key=lambda i: ("there", "known", "similar", "new", "removed", "gone").index(i.state)))
    return Plan(playlist_id, pl["name"], target_id, items, missing)


def _item(r, copies: dict, playlist_id: int, snap: Snapshot, there: set) -> Item:
    name = f"{r['artist']} - {r['title']}"
    paths = [p for p in (copies.get(playlist_id), *copies.values(), r["library_path"]) if p and Path(p).exists()]
    if not paths:
        return Item(r["id"], name, r["library_path"], "gone")
    for p in paths:
        if (sid := snap.by_path.get(path_key(p))) is not None:
            return Item(r["id"], name, p, "there" if sid in there else "known", sid)
    path, note = paths[0], ""
    for length, sid, other in snap.by_song.get(_song_key(r["artist"], r["title"]), []):
        if not Path(other).exists():
            continue
        if r["duration_s"] and abs(length - r["duration_s"]) <= SAME_LENGTH_S:
            return Item(r["id"], name, path, "there" if sid in there else "similar", sid, other)
        note = "a song with the same name but another length is in rekordbox already"
    return Item(r["id"], name, path, "removed" if path_key(path) in snap.removed else "new", note=note)


# ------------------------------------------------------------------ writing
def send(db: Database, requests: list[tuple[int, str | None]], *, use_similar: bool = True,
         expected: list[int] | None = None, folder: Path | None = None, backups: Path | None = None) -> dict:
    """Add playlists to rekordbox. requests: [(playlist id, rekordbox playlist id, or None for a new playlist)].

    use_similar: where rekordbox has the same song in another file, use that one (with its cues) instead of adding ours.
    expected: how many songs the user was told each playlist would get; if that changed meanwhile, Changed is raised.
    Returns {"playlists": [{name, added, already}], "songs": placed, "new_songs": added to the collection,
    "left_out": [text], "notes": [text], "backup": path}."""
    prepare()
    with _lock:
        if is_open():
            raise RekordboxOpen("Rekordbox is open.")
        folder = folder or library_folder()
        backup = _back_up(folder, backups or config.APP_DIR / "rekordbox-backups")
        try:
            with _opened(folder) as rb:
                try:
                    result, sent, targets = _add(db, rb, requests, use_similar, expected)
                    if is_open():
                        raise RekordboxOpen("Rekordbox was opened in the meantime.")
                except Exception:
                    rb.rollback()  # nothing has been written yet
                    raise
                rb.commit()
            _verify(folder, targets)
        except RekordboxError:
            shutil.rmtree(backup, ignore_errors=True)
            raise
        except Exception as e:
            log.exception("sending to rekordbox failed")
            if is_open():  # opened between our two last steps: putting files back under it would do harm
                raise RekordboxError(f"Sending did not finish ({e}). Your library from before is kept in {backup}.")
            _restore(folder, backup)
            raise RekordboxError(f"Sending did not work, so your rekordbox library was put back as it was. ({e})")
        with db.tx() as c:
            for pid, rb_id, items in sent:
                c.execute("INSERT OR REPLACE INTO rekordbox_targets(playlist_id, rb_playlist_id) VALUES (?,?)", (pid, rb_id))
                c.executemany("INSERT OR REPLACE INTO rekordbox_sent(playlist_id, library_id) VALUES (?,?)",
                              [(pid, i.library_id) for i in items])
                c.executemany("UPDATE library SET exported_at=COALESCE(exported_at, datetime('now')) WHERE id=? "
                              "AND library_path=?", [(i.library_id, i.path) for i in items])  # the file keeps its name now
        (backup / "after.json").write_text(json.dumps(
            {"folder": str(folder), "files": _fingerprint(folder),
             "sent": [[pid, i.library_id] for pid, _, items in sent for i in items]}), "utf-8")
        _forget_old_backups(backup.parent)
        result["backup"] = str(backup)
        log.info("Sent to rekordbox: %s", result)
        return result


def _add(db: Database, rb, requests, use_similar: bool, expected: list[int] | None):
    snap = _snapshot(rb)
    created: dict[str, str] = {}        # path -> id of the songs added now, which may be in several playlists
    lists, sent, targets, left_out, notes, placed = [], [], {}, [], [], 0
    for pid, target_id in requests:
        if target_id is not None and snap.target(target_id) is None:
            raise Changed("A playlist you chose is no longer in rekordbox. Please choose again.")
    plans = [plan(db, snap, pid, target_id) for pid, target_id in requests]  # all compared with rekordbox as it was
    if expected is not None and [p.to_add for p in plans] != list(expected):
        raise Changed("Something changed in rekordbox or in your library since. Please check the numbers again.")
    for p in plans:
        pid, target_id = p.playlist_id, p.target_id
        notes += [f"{i.name}: {i.note}" for i in p.items if i.note]
        left_out += [f"{i.name}: the file is missing" for i in p.items if i.state == "gone"]
        left_out += [f"{i.name}: you removed it from rekordbox before; drag the file in to get it back"
                     for i in p.items if i.state == "removed"]
        items = [i for i in p.items if i.state not in ("gone", "removed")]
        if not items:
            continue
        if target_id is None:
            target_id = str(rb.create_playlist(p.name).ID)
        members = snap.members.setdefault(target_id, set())
        added = 0
        for i in items:
            sid = i.song_id
            if sid is None or (i.similar_path and i.state == "similar" and not use_similar):
                key = path_key(i.path)
                if key not in created:
                    created[key] = _new_song(db, rb, i)
                sid = created[key]
            if sid not in members:
                rb.add_to_playlist(target_id, sid)
                members.add(sid)
                added += 1
        targets[target_id] = len(members)
        placed += added
        lists.append({"name": rb.get_playlist(ID=target_id).Name, "added": added, "already": len(items) - added})
        sent.append((pid, target_id, items))
    if not sent:
        raise RekordboxError("None of these songs can be sent.")
    return {"playlists": lists, "songs": placed, "new_songs": len(created), "left_out": left_out,
            "notes": notes}, sent, targets


def _new_song(db: Database, rb, item: Item) -> str:
    r = db.one("SELECT l.*, f.bit_depth FROM library l LEFT JOIN local_files f ON f.id=l.local_file_id WHERE l.id=?",
               (item.library_id,))

    def named(find, add, name):
        if not name:
            return None
        row = find(Name=name).first()
        return (row if row is not None else add(name)).ID
    year = str(r["year"] or "")[:4]
    c = rb.add_content(
        os.path.realpath(item.path), Title=r["title"], ArtistID=named(rb.get_artist, rb.add_artist, r["artist"]),
        AlbumID=named(rb.get_album, rb.add_album, r["album"]), GenreID=named(rb.get_genre, rb.add_genre, r["genre"]),
        LabelID=named(rb.get_label, rb.add_label, r["label"]), Length=int(round(r["duration_s"] or 0)),
        BitRate=r["bitrate"] or 0, SampleRate=r["sample_rate"] or 0, BitDepth=r["bit_depth"] or 16,
        ReleaseYear=int(year) if year.isdigit() else None, ISRC=r["isrc"] or "", Commnt="CrateDigger",
        BPM=0, Analysed=0, Rating=0)
    if r["codec"] == "alac":
        c.FileType = 6  # pyrekordbox goes by the extension, and .m4a can be either
    return str(c.ID)


def _verify(folder: Path, targets: dict[str, int]) -> None:
    from sqlalchemy import text
    with _opened(folder) as rb:
        said = rb.session.execute(text("PRAGMA quick_check")).scalar()
        if said != "ok":
            raise RuntimeError(f"the library check said: {said}")
        s = _snapshot(rb)
        for tid, n in targets.items():
            if len(s.members.get(tid, ())) != n or rb.playlist_xml.get(tid) is None:
                raise RuntimeError("a playlist did not arrive completely")


# ------------------------------------------------------------------ backup and undo
def _fingerprint(folder: Path) -> dict:
    out = {}
    for name in FILES:
        p = folder / name
        if p.exists() and p.stat().st_size:
            out[name] = [p.stat().st_size, p.stat().st_mtime_ns]
    return out


def _back_up(folder: Path, root: Path) -> Path:
    dest = root / datetime.now().strftime("%Y-%m-%d %H.%M.%S.%f")
    try:
        dest.mkdir(parents=True)
        for name in FILES:
            if (folder / name).exists():
                shutil.copy2(folder / name, dest / name)
    except OSError as e:
        shutil.rmtree(dest, ignore_errors=True)
        raise RekordboxError(f"The rekordbox library could not be backed up, so nothing was sent. ({e})")
    return dest


def _restore(folder: Path, backup: Path) -> None:
    for name in (DB + "-wal", DB + "-shm"):  # leftovers of the changed library must not be applied to the old one
        (folder / name).unlink(missing_ok=True)
    for name in FILES:
        if (backup / name).exists():
            tmp = folder / (name + ".cdpart")
            shutil.copy2(backup / name, tmp)
            os.replace(tmp, folder / name)
    log.info("Rekordbox library restored from %s", backup)


def _forget_old_backups(root: Path) -> None:
    for old in sorted(p for p in root.iterdir() if p.is_dir())[:-KEEP_BACKUPS]:
        shutil.rmtree(old, ignore_errors=True)


def undo(db: Database, backup: Path | str) -> None:
    """Take a send back by restoring the library from before it. Refused once anything else changed the library."""
    backup = Path(backup)
    with _lock:
        if is_open():
            raise RekordboxOpen("Rekordbox is open.")
        try:
            after = json.loads((backup / "after.json").read_text("utf-8"))
        except (OSError, ValueError):
            raise RekordboxError("The backup of this send is no longer there.")
        folder = Path(after["folder"])
        if _fingerprint(folder) != after["files"]:
            raise RekordboxError("Rekordbox has changed its library since, so going back would lose that. "
                                 "Remove the songs in rekordbox instead.")
        _restore(folder, backup)
        (backup / "after.json").unlink()
        with db.tx() as c:
            c.executemany("DELETE FROM rekordbox_sent WHERE playlist_id=? AND library_id=?", after["sent"])
