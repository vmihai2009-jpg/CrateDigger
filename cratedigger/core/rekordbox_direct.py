"""Put playlists straight into rekordbox's own library (master.db), without the XML detour in rekordbox.py.

Rules
  * Only while rekordbox is closed: it keeps its library in memory and would overwrite, or trip over, our changes.
  * master.db and masterPlaylists6.xml are backed up first. A send is all or nothing: if anything goes wrong, the backup
    goes back. If CrateDigger dies halfway, a marker in the backup says so, and recover() puts it back. undo() does the same later, as long as nothing has changed the library since.
  * Only ever adds. No song, cue, grid or playlist that is already there is changed or removed.
  * A song rekordbox knows is recognised by its file (also the copies in ~/Tracks made before 0.4.9), so it keeps its cues.
  * New songs carry no BPM, key, grid or waveform: rekordbox works those out itself when it analyses them.

The library is reached through pyrekordbox, which is fetched the first time it is needed (see deps.py).
"""
from __future__ import annotations

import importlib.util
import hashlib
import json
import logging
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unicodedata
import uuid
import xml.etree.ElementTree as ElementTree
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
STARTED = "started.json"                # in a backup: a send or restore began and did not finish
AFTER = "after.json"                    # in a backup: the send finished, and this is what undo() needs
KEPT = "kept.json"                      # in a backup: never finished, and too late to put back by itself

LET_GO_S = 5            # how long another program may take to close the library


class RekordboxError(Exception):
    """Nothing was changed; the message says why, in plain words."""


class RekordboxOpen(RekordboxError):
    pass


class Changed(RekordboxError):
    """What would be added is no longer what the user was shown."""


class Unfinished(RekordboxError):
    """An earlier send was cut off halfway: call recover() first."""


class Busy(RekordboxError):
    """Another app is writing to the library, or reads it in a way that keeps us out."""
    def __init__(self):
        super().__init__("Another app is busy with the rekordbox library. Close it, or try again in a moment.")


class Touched(RekordboxError):
    """Somebody else changed the library since our send, so it is not put back."""


class Unsupported(RekordboxError):
    """No rekordbox library we know how to write to: use the XML file instead."""


class Damaged(Unsupported):
    """The database itself says that its files are broken."""


class BadBackup(RekordboxError):
    def __init__(self, backup: Path):
        super().__init__(f"The backup from before that send cannot be used, so your rekordbox library was left as it is. ({backup})")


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
        """The playlist with this name, if there is exactly one."""
        found = self.named(name)
        return found[0] if len(found) == 1 else None

    def named(self, name: str) -> list[Target]:
        return [t for t in self.targets if t.name.casefold() == name.casefold()]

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

    def song(self, use_similar: bool = True) -> str:
        """Which song in rekordbox this is or becomes: two of ours can be the same one."""
        own = self.song_id is None or (self.state == "similar" and not use_similar)
        return path_key(self.path) if own else self.song_id


@dataclass
class Plan:
    playlist_id: int
    name: str
    target_id: str | None               # None: a new playlist
    items: list[Item]
    not_in_library: int

    def count(self, *states: str) -> int:
        return len({i.song() for i in self.items if i.state in states})

    def adds(self, use_similar: bool = True) -> int:
        """How many songs the rekordbox playlist gets."""
        return len({i.song(use_similar) for i in self.items if i.state in ("known", "similar", "new")})

    @property
    def to_add(self) -> int:
        return self.adds()


def path_key(path: str) -> str:
    """The same file, however the path is spelled: macOS ignores letter case and how accents are stored."""
    return unicodedata.normalize("NFC", os.path.realpath(str(path).replace("\\", "/"))).casefold()


def is_open() -> bool:
    try:
        return subprocess.run(["pgrep", "-x", "rekordbox"], capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        log.exception("cannot tell whether rekordbox is running")
        raise RekordboxError("CrateDigger could not check whether rekordbox is closed.")


def _check_free(folder: Path) -> None:
    """rekordbox and its helpers must have closed the library; they get a moment to let go. Other programs may keep it
    open: they share it by the rules of the database, see _put_in()."""
    until = time.monotonic() + LET_GO_S
    while True:
        if is_open():
            raise RekordboxOpen("Rekordbox is open.")
        user = next((n for n in _users(folder) if n.lower().startswith("rekordbox")), None)
        if user is None:
            return
        if time.monotonic() >= until:
            raise RekordboxOpen(f"A part of rekordbox still has the library open: {user}.")
        time.sleep(0.5)


def _users(folder: Path) -> list[str]:
    """The names of the other programs that have the library open."""
    try:
        out = subprocess.run(["lsof", "+c", "0", "-F", "pc", "--", str(folder / DB)], capture_output=True, text=True, timeout=20).stdout
    except FileNotFoundError:
        return []
    except (OSError, subprocess.TimeoutExpired):
        log.exception("cannot tell who uses the rekordbox library")
        raise RekordboxError("CrateDigger could not check whether another app is using the rekordbox library.")
    pid, names = 0, []
    for line in out.splitlines():
        if line[:1] == "p":
            pid = int(line[1:])
        elif line[:1] == "c" and pid != os.getpid():
            names.append(line[1:])
    return names


def prepare(progress=None) -> None:
    deps.ensure(deps.REKORDBOX, progress, "the rekordbox connection")


def ready() -> bool:
    """False: prepare() has something to fetch first."""
    deps.add_to_path()
    return all(importlib.util.find_spec(m.partition(".")[0]) for m in deps.REKORDBOX)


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
    if not (folder / DB).is_file():
        raise Damaged(f"The rekordbox library is missing from {folder}.")
    try:
        rb = MasterDatabase(path=folder / DB, db_dir=folder)
    except Exception as e:
        log.exception("cannot open the rekordbox library")
        raise _cannot(e, f"The rekordbox library could not be opened ({e}).")
    try:
        _check_version(rb)
        yield rb
    finally:
        rb.close()
        rb.engine.dispose()  # closes the file, which also writes the -wal file back into master.db


def _locked(e: Exception) -> bool:
    return "database is locked" in str(e) or "database table is locked" in str(e)


def _damaged(e: Exception) -> bool:
    return "is malformed" in str(e) or "is not a database" in str(e)


def _cannot(e: Exception, text: str) -> RekordboxError:
    return Busy() if _locked(e) else (Damaged if _damaged(e) else Unsupported)(text)


def _begin(rb) -> None:
    """Take the library's write lock: until the commit or rollback nobody else can change it."""
    from sqlalchemy import text
    try:
        rb.session.execute(text("BEGIN IMMEDIATE"))
    except Exception as e:
        if _locked(e):
            raise Busy()
        raise


def _check_version(rb) -> None:
    try:
        app = rb.playlist_xml.rekordbox_version if rb.playlist_xml else ""
        db = {str(p.DBVersion) for p in rb.get_property()}
    except Exception as e:
        raise _cannot(e, f"This rekordbox library could not be read ({e}).")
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
        folder = folder or library_folder()
        backups = backups or config.APP_DIR / "rekordbox-backups"
        if unfinished(backups):
            raise Unfinished("The last send was cut off halfway, so the library has to be put back first.")
        _check_free(folder)
        backup = _back_up(folder, backups)
        writing = False
        try:
            with _opened(folder) as rb:
                try:
                    _begin(rb)
                    before = _digest(rb)
                    if before != _digest_of(backup):
                        raise Changed("Another app changed the rekordbox library just now. Please check the numbers again.")
                    result, sent, targets = _add(db, rb, requests, use_similar, expected)
                    undo_info = _undo_info(db, sent)
                    if is_open():
                        raise RekordboxOpen("Rekordbox was opened in the meantime.")
                    rb.registry.autoincrement_local_update_count(set_row_usn=True)
                    rb.flush()
                    mark = {"folder": str(folder), "before": before, "ours": _digest(rb)}
                    _mark(backup, mark)
                    writing = True
                except Exception:
                    rb.rollback()
                    raise
                rb.commit(autoinc=False)
                mark["lists"] = _hash(folder / LISTS)
                _mark(backup, mark)
            _verify(folder, targets)
            _write(backup / AFTER, {**mark, "files": _fingerprint(folder), "list": db.path, **undo_info})
            (backup / STARTED).unlink()
        except Exception as e:
            if not writing:
                shutil.rmtree(backup, ignore_errors=True)
                if isinstance(e, RekordboxError):
                    raise
                log.exception("sending to rekordbox failed")
                if _locked(e):
                    raise Busy()
                raise RekordboxError(f"Sending did not work, and your rekordbox library was not changed. ({e})")
            log.exception("sending to rekordbox failed")
            _put_back_after(e, folder, backup)
        try:
            _note_sent(db, sent)
        except Exception:  # the songs did arrive, so this is no failure
            log.exception("sent, but not noted")
            result["notes"].append("The songs are in rekordbox, but CrateDigger could not note that in its own list.")
        _forget_old_backups(backup.parent)
        result["backup"] = str(backup)
        log.info("Sent to rekordbox: %s", result)
        return result


def _put_back_after(e: Exception, folder: Path, backup: Path) -> None:
    """A send went wrong after writing began. Always raises, and says what state the library is in."""
    (backup / AFTER).unlink(missing_ok=True)
    why = "another app is busy with it" if _locked(e) else e
    try:
        _check_free(folder)
        _restore(folder, backup)
    except BadBackup as bad:
        keep(backup)
        raise RekordboxError(f"Sending did not finish ({why}). {bad}")
    except Touched:
        keep(backup)
        raise RekordboxError(f"Sending did not finish ({why}). Another app changed your rekordbox library at the same time, so "
                             f"it was left as it is: some songs may be there. The library from before is kept in {backup}.")
    except Exception as now:
        log.exception("the rekordbox library was not put back")
        raise RekordboxError(f"Sending did not finish ({why}), and your rekordbox library could not be put back yet ({now}). "
                             f"Keep rekordbox closed and open this window again to put it back. The library from before "
                             f"is safe in {backup}.")
    _finished(backup)
    raise RekordboxError(f"Sending did not work, so your rekordbox library was put back as it was. ({why})")


def _undo_info(db: Database, sent) -> dict:
    """What our own lists said before this send, for undo()."""
    had = {tuple(r) for r in db.q("SELECT playlist_id, library_id FROM rekordbox_sent")}
    return {"sent": sorted({(pid, i.library_id) for pid, _, items in sent for i in items} - had),
            "targets": [[pid, db.scalar("SELECT rb_playlist_id FROM rekordbox_targets WHERE playlist_id=?", (pid,))]
                        for pid in dict.fromkeys(pid for pid, _, _ in sent)]}


def _note_sent(db: Database, sent) -> None:
    with db.tx() as c:
        for pid, rb_id, items in sent:
            c.execute("INSERT OR REPLACE INTO rekordbox_targets(playlist_id, rb_playlist_id) VALUES (?,?)", (pid, rb_id))
            c.executemany("INSERT OR REPLACE INTO rekordbox_sent(playlist_id, library_id) VALUES (?,?)",
                          [(pid, i.library_id) for i in items])
            c.executemany("UPDATE library SET exported_at=COALESCE(exported_at, datetime('now')) WHERE id=? "
                          "AND library_path=?", [(i.library_id, i.path) for i in items])  # the file keeps its name now


def note_there(db: Database, p: Plan) -> bool:
    """Remember a playlist that is in rekordbox already, for example added by hand, as sent."""
    items = [i for i in p.items if i.state == "there"]
    if not items or p.target_id is None or p.adds():
        return False
    _note_sent(db, [(p.playlist_id, p.target_id, items)])
    return True


def _add(db: Database, rb, requests, use_similar: bool, expected: list[int] | None):
    snap = _snapshot(rb)
    created: dict[str, str] = {}        # path -> id of the songs added now, which may be in several playlists
    lists, sent, targets, left_out, notes, placed = [], [], {}, [], [], 0
    for pid, target_id in requests:
        if target_id is not None and snap.target(target_id) is None:
            raise Changed("A playlist you chose is no longer in rekordbox. Please choose again.")
    plans = [plan(db, snap, pid, target_id) for pid, target_id in requests]  # all compared with rekordbox as it was
    if expected is not None and [p.adds(use_similar) for p in plans] != list(expected):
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
        in_xml = rb.playlist_xml.get(target_id) is not None  # an older one may be missing there without harm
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
        targets[target_id] = (len(members), in_xml)
        placed += added
        lists.append({"name": rb.get_playlist(ID=target_id).Name, "added": added, "already": len({i.song(use_similar) for i in items}) - added})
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
        row = find(Name=name).filter_by(rb_local_deleted=0).first()
        if row is None and find(Name=name).first() is not None:
            row = add(f"{name} {uuid.uuid4()}")  # one that was deleted in rekordbox still holds the name
            row.Name = name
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


def _verify(folder: Path, targets: dict[str, tuple]) -> None:
    from sqlalchemy import text
    with _opened(folder) as rb:
        said = rb.session.execute(text("PRAGMA quick_check")).scalar()
        if said != "ok":
            raise RuntimeError(f"the library check said: {said}")
        s = _snapshot(rb)
        for tid, (n, in_xml) in targets.items():
            if len(s.members.get(tid, ())) != n or (in_xml and rb.playlist_xml.get(tid) is None):
                raise RuntimeError("a playlist did not arrive completely")


def _digest(rb) -> str:
    """The same for two libraries with the same contents, whatever their files look like."""
    from sqlalchemy import text
    h = hashlib.sha256()
    for name, sql in rb.session.execute(text("SELECT name, sql FROM sqlite_master WHERE type='table' ORDER BY name")).all():
        h.update(f"{name}|{sql}".encode())
        for row in rb.session.execute(text(f'SELECT * FROM "{name}" ORDER BY rowid')):
            h.update(repr(tuple(row)).encode())
    return h.hexdigest()


@contextmanager
def _copy_of(backup: Path):
    """A copy to open: that would change the files of the backup itself."""
    with tempfile.TemporaryDirectory(prefix="cratedigger-rb-") as tmp:
        for name in FILES:
            if (backup / name).exists():
                shutil.copy2(backup / name, Path(tmp) / name)
        yield Path(tmp)


def _digest_of(backup: Path) -> str:
    """"" if it cannot be read: another app wrote while the files were copied."""
    with _copy_of(backup) as tmp:
        try:
            with _opened(tmp) as rb:
                return _digest(rb)
        except Unsupported:
            return ""


# ------------------------------------------------------------------ backup and undo
def _fingerprint(folder: Path) -> dict:
    out = {}
    for name in FILES:
        p = folder / name
        if p.exists() and p.stat().st_size:
            out[name] = [p.stat().st_size, p.stat().st_mtime_ns]
    return out


def _hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else ""


def _unchanged(folder: Path, after: dict) -> bool:
    """Whether the library is still as our send left it."""
    if _fingerprint(folder) == after["files"]:
        return True
    if _hash(folder / LISTS) != after["lists"]:
        return False
    with _opened(folder) as rb:     # another program that closes the library tidies its files, without changing anything
        return _digest(rb) == after["ours"]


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


def _write(path: Path, data: dict) -> None:
    """All of it on the disk, or nothing."""
    tmp = path.with_suffix(".part")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _mark(backup: Path, mark: dict) -> None:
    """Our note that the library is being changed: its contents before and after, and the playlist file after."""
    _write(backup / STARTED, mark)


def _restore(folder: Path, backup: Path) -> None:
    """Put back the library from before our send. Touched: somebody else changed it since, so it is left alone."""
    if not (backup / STARTED).exists():         # undo: a crash halfway is then noticed too
        after = json.loads((backup / AFTER).read_text("utf-8"))
        _mark(backup, {k: after[k] for k in ("folder", "before", "ours", "lists")})
    mark = json.loads((backup / STARTED).read_text("utf-8"))
    with _good_copy(backup, mark) as (old, key):    # nothing is touched before this is known to be good
        if _broken(folder / LISTS):             # we were cut off while writing it
            _replace(folder, backup, LISTS)
        try:
            with _opened(folder) as rb:
                _put_in(rb, old, key, mark)
        except Damaged:                         # only then are its files replaced; an unknown version is no damage
            if _users(folder):
                raise Busy()
            _replace(folder, backup, *FILES, aside=backup / "damaged")
            (backup / KEPT).touch()
    if mark.get("lists", _hash(folder / LISTS)) == _hash(folder / LISTS):
        _replace(folder, backup, LISTS)
    (backup / STARTED).unlink()
    log.info("Rekordbox library restored from %s", backup)


def _broken(lists: Path) -> bool:
    try:
        ElementTree.parse(lists)
        return False
    except FileNotFoundError:
        return False
    except ElementTree.ParseError:
        return True


def _replace(folder: Path, backup: Path, *names: str, aside: Path | None = None) -> None:
    """aside: where the database's files that are there now go."""
    parts = []
    try:
        for name in names:      # copy everything first: a full disk must not leave half a library
            if (backup / name).exists():
                tmp = folder / (name + ".cdpart")
                parts.append((tmp, folder / name))
                shutil.copy2(backup / name, tmp)
        if aside:
            aside.mkdir(exist_ok=True)
            for name in (DB, DB + "-wal"):
                if (folder / name).exists() and not (aside / name).exists():    # there already: we were cut off here
                    shutil.copy2(folder / name, aside / name)
    except OSError:
        for tmp, _ in parts:
            tmp.unlink(missing_ok=True)
        raise
    if aside:
        for name in (DB + "-wal", DB + "-shm"):     # what is left of it must not be applied to the old one
            (folder / name).unlink(missing_ok=True)
    for tmp, final in parts:
        os.replace(tmp, final)


@contextmanager
def _good_copy(backup: Path, mark: dict):
    """(a copy of the library from before our send, its key), once that is known to be complete."""
    with _copy_of(backup) as tmp:
        try:
            with _opened(tmp) as old:           # which also writes its -wal file into master.db
                good, key = _digest(old) == mark["before"], old.engine.url.password
        except Exception:
            log.exception("the backup cannot be read")
            good = False
        if not good:
            raise BadBackup(backup)
        yield tmp / DB, key


def _put_in(rb, old: Path, key: str, mark: dict) -> None:
    """Restore the contents, not the files, because another program may have them open. The check that nobody changed the
    library since and the restore are one transaction."""
    run = rb.session.connection().exec_driver_sql
    rb.session.connection().connection.driver_connection.execute("ATTACH DATABASE ? AS old KEY ?",
                                                                 (str(old), key))
    try:
        _begin(rb)
        now = _digest(rb)
        if now == mark["before"]:           # it never got there
            return
        if now != mark["ours"]:
            raise Touched("The rekordbox library was changed since.")
        for (t,) in run("SELECT name FROM main.sqlite_master WHERE type='table'").all():
            run(f'DELETE FROM main."{t}"')
            run(f'INSERT INTO main."{t}" SELECT * FROM old."{t}" ORDER BY rowid')
        if _digest(rb) != mark["before"]:
            raise RekordboxError("The library could not be put back completely.")
        rb.session.commit()
    except Exception as e:
        if _locked(e):
            raise Busy()
        if _damaged(e):
            raise Damaged(str(e))
        raise
    finally:
        rb.session.rollback()
        rb.session.connection().connection.driver_connection.execute("DETACH DATABASE old")


def _forget_old_backups(root: Path) -> None:
    done = [p for p in root.iterdir() if p.is_dir() and not (p / STARTED).exists() and not (p / KEPT).exists()]
    for old in sorted(done)[:-KEEP_BACKUPS]:
        shutil.rmtree(old, ignore_errors=True)


def unfinished(backups: Path | None = None) -> Path | None:
    """The backup of a send that was cut off halfway, if there is one: offer to recover() before anything else."""
    root = backups or config.APP_DIR / "rekordbox-backups"
    found = sorted(root.glob("*/" + STARTED))
    return found[0].parent if found else None


def keep(backup: Path | str) -> None:
    """Leave the library as it is after a send that was cut off. The backup stays."""
    os.replace(Path(backup) / STARTED, Path(backup) / KEPT)


def recover(backup: Path | str) -> None:
    """Put back the library from before a send that was cut off. Not if anybody changed the library since."""
    prepare()
    backup = Path(backup)
    with _lock:
        folder = Path(json.loads((backup / STARTED).read_text("utf-8"))["folder"])
        _check_free(folder)
        try:
            _restore(folder, backup)
        except BadBackup:
            keep(backup)
            raise
        except Touched:
            keep(backup)
            raise RekordboxError("The rekordbox library was changed since that send was cut off, by rekordbox or by another "
                                 f"app, so CrateDigger leaves it as it is. The library from before is kept in {backup}.")
        except OSError as e:
            raise RekordboxError(f"The library could not be put back yet ({e}). It is safe in {backup}.")
        if (backup / AFTER).exists():           # it was an undo that was cut off
            after = json.loads((backup / AFTER).read_text("utf-8"))
            _forget_sent(Database(after["list"]), after)
        _finished(backup)


def _finished(backup: Path) -> None:
    """Throw the backup away, unless it holds the damaged library that it replaced."""
    (backup / AFTER).unlink(missing_ok=True)
    if not (backup / KEPT).exists():
        shutil.rmtree(backup, ignore_errors=True)


def _forget_sent(db: Database, after: dict) -> None:
    with db.tx() as c:
        c.executemany("DELETE FROM rekordbox_sent WHERE playlist_id=? AND library_id=?", after["sent"])
        for pid, before in after["targets"]:
            if before is None:
                c.execute("DELETE FROM rekordbox_targets WHERE playlist_id=?", (pid,))
            else:
                c.execute("UPDATE rekordbox_targets SET rb_playlist_id=? WHERE playlist_id=?", (before, pid))


def undo(db: Database, backup: Path | str) -> None:
    """Take a send back by restoring the library from before it. Refused once anything else changed the library."""
    backup = Path(backup)
    with _lock:
        try:
            after = json.loads((backup / AFTER).read_text("utf-8"))
        except (OSError, ValueError):
            raise RekordboxError("The backup of this send is no longer there.")
        folder = Path(after["folder"])
        _check_free(folder)
        since = RekordboxError("The rekordbox library was changed since, by rekordbox or by another app, so going back would "
                               "lose that. Remove the songs in rekordbox instead.")
        if not _unchanged(folder, after):
            raise since
        try:
            _restore(folder, backup)
        except RekordboxError as e:             # nothing was changed
            (backup / STARTED).unlink(missing_ok=True)
            raise since if isinstance(e, Touched) else e
        except OSError as e:
            raise RekordboxError(f"The library could not be put back ({e}). The one from before is safe in {backup}.")
        _forget_sent(db, after)
        (backup / AFTER).unlink()


def last_send(backups: Path | None = None) -> Path | None:
    """The backup of the last send, if undo() can still take it back."""
    root = backups or config.APP_DIR / "rekordbox-backups"
    for done in sorted(root.glob("*/" + AFTER), reverse=True)[:1]:
        try:
            after = json.loads(done.read_text("utf-8"))
            if _unchanged(Path(after["folder"]), after):
                return done.parent
        except (OSError, ValueError, RekordboxError):
            log.exception("cannot read %s", done)
    return None
