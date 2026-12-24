"""Sending playlists into a real (small, encrypted) rekordbox library.

The library is the test library from pyrekordbox's source package. Set REKORDBOX_TEST_DB to its master_locked.db:
    pip download pyrekordbox==0.5.0 --no-deps --no-binary :all:   (then unpack it)
"""
import os
import shutil
import sqlite3
import subprocess
import sys
import unicodedata
from pathlib import Path

import pytest

pytest.importorskip("pyrekordbox")
SOURCE = Path(os.environ.get("REKORDBOX_TEST_DB", "/nowhere"))
pytestmark = pytest.mark.skipif(not SOURCE.is_file(), reason="REKORDBOX_TEST_DB is not set")

from cratedigger.core import rekordbox_direct as rd  # noqa: E402
from cratedigger.core.db import Database  # noqa: E402

XML = """<?xml version="1.0" encoding="utf-8"?>
<MASTER_PLAYLIST Version="3.0.0" AutomaticSync="0">
    <PRODUCT Name="rekordbox" Version="%s" Company="Pioneer DJ"/>
    <PLAYLISTS>
        <NODE Id="186A0" ParentId="0" Attribute="-128" Timestamp="1649540314311" Lib_Type="0" CheckType="0"/>
        <NODE Id="9B1B3268" ParentId="0" Attribute="0" Timestamp="1694962105917" Lib_Type="0" CheckType="0"/>
    </PLAYLISTS>
</MASTER_PLAYLIST>
"""


class World:
    def __init__(self, tmp: Path):
        self.rb, self.music, self.backups = tmp / "rb", tmp / "music", tmp / "backups"
        self.rb.mkdir()
        self.music.mkdir()
        shutil.copy(SOURCE, self.rb / "master.db")
        (self.rb / "masterPlaylists6.xml").write_text(XML % "7.0.9")
        self.db = Database(tmp / "c.sqlite3")
        self.pid = self.playlist("Friday")

    def playlist(self, name):
        return self.db.exec("INSERT INTO playlists(name) VALUES (?)", (name,))

    def song(self, title, pid=None, artist="Mala", approved=True, name=None, length=200):
        n = (self.db.scalar("SELECT COUNT(*) FROM tracks") or 0) + 1
        tid = self.db.exec("INSERT INTO tracks(title, artists) VALUES (?,?)", (title, artist))
        self.db.exec("INSERT INTO playlist_tracks VALUES (?,?,?)", (pid or self.pid, tid, n))
        if not approved:
            return None
        f = self.music / (name or f"{title}.mp3")
        f.write_bytes(b"x" * 10)
        return self.db.exec("INSERT INTO library(track_id, library_path, artist, title, album, genre, label, year, codec, "
                            "bitrate, sample_rate, duration_s) VALUES (?,?,?,?,'Album','Dubstep','DMZ','2006','mp3',320,"
                            "44100,?)", (tid, str(f), artist, title, length))

    def send(self, *requests, **kw):
        return rd.send(self.db, list(requests) or [(self.pid, None)], folder=self.rb, backups=self.backups, **kw)

    def contents(self, name):
        with rd._opened(self.rb) as rb:
            from pyrekordbox.masterdb import models as m
            p = rb.get_playlist(Name=name).filter_by(Attribute=0).one()
            return [s.Content.Title for s in sorted(p.Songs, key=lambda s: s.TrackNo)], str(p.ID), \
                rb.query(m.DjmdContent).count()


@pytest.fixture
def w(tmp_path, monkeypatch):
    from pyrekordbox.masterdb import database
    monkeypatch.setattr(rd, "is_open", lambda: False)
    monkeypatch.setattr(database, "get_rekordbox_pid", lambda *a: 0)     # these are copies: a real one may be running
    return World(tmp_path)


def test_new_playlist_then_only_what_is_new(w):
    w.song("Changes")
    w.song("Lean Forward")
    w.song("Waiting", approved=False)
    before = len(rd.read(w.rb).by_path)
    p = rd.plan(w.db, rd.read(w.rb), w.pid, None)
    assert (p.to_add, p.count("new"), p.not_in_library) == (2, 2, 1)
    res = w.send()
    assert res["playlists"] == [{"name": "Friday", "added": 2, "already": 0}] and res["new_songs"] == 2
    songs, tid, total = w.contents("Friday")
    assert songs == ["Changes", "Lean Forward"] and total == before + 2
    assert w.db.scalar("SELECT rb_playlist_id FROM rekordbox_targets") == tid
    assert w.db.scalar("SELECT COUNT(*) FROM library WHERE exported_at IS NOT NULL") == 2  # their files keep their names
    w.song("Alicia")
    res = w.send((w.pid, tid))
    assert res["playlists"] == [{"name": "Friday", "added": 1, "already": 2}]
    assert w.contents("Friday")[0] == ["Changes", "Lean Forward", "Alicia"]
    with rd._opened(w.rb) as rb:
        c = rb.get_content(Title="Alicia").one()
        assert (c.ArtistName, c.AlbumName, c.GenreName, c.LabelName) == ("Mala", "Album", "Dubstep", "DMZ")
        assert (c.Length, c.BitRate, c.ReleaseYear, c.BPM, c.Analysed) == (200, 320, 2006, 0, 0)
        assert rb.playlist_xml.get(tid)["Attribute"] == 0


def test_a_song_rekordbox_knows_is_not_added_again(w):
    """Known by the copy in ~/Tracks, by another spelling of the path, or as the same song in another file."""
    old = w.song("Old Export")
    copy = w.music / "copy.mp3"
    copy.write_bytes(b"y")
    accent = w.song("Café", name=unicodedata.normalize("NFC", "Café.mp3"))
    w.song("Same Song", name="ours.mp3")
    w.song("Same Song (Skream Remix)", name="remix.mp3")
    w.song("Edit", name="edit.mp3", length=300)
    theirs = {}
    for t, f in (("Same Song", "theirs.mp3"), ("Edit", "short.mp3")):
        theirs[t] = w.music / f
        theirs[t].write_bytes(b"z")
    with rd._opened(w.rb) as rb:
        artist = rb.add_artist("Mala").ID
        rb.add_content(copy, Title="Old Export")
        rb.add_content(w.db.scalar("SELECT library_path FROM library WHERE id=?", (accent,)), Title="Café")
        for t, f in theirs.items():
            rb.add_content(f, Title=t, ArtistID=artist, Length=200)
        rb.commit()
    w.db.exec("INSERT INTO exported_files VALUES (?,?,?)", (w.pid, old, str(copy)))
    p = rd.plan(w.db, rd.read(w.rb), w.pid, None)
    assert [i.state for i in p.items] == ["known", "known", "similar", "new", "new"] and p.items[4].note
    n = len(rd.read(w.rb).by_path)
    res = w.send()
    assert res["new_songs"] == 2 and len(rd.read(w.rb).by_path) == n + 2 and len(res["notes"]) == 1
    theirs["Same Song"].unlink()  # a dead link is no use
    other = w.playlist("Other")
    w.db.exec("INSERT INTO playlist_tracks SELECT ?, track_id, 1 FROM playlist_tracks WHERE position=3", (other,))
    assert [i.state for i in rd.plan(w.db, rd.read(w.rb), other, None).items] == ["new"]


def test_path_spelling():
    a = unicodedata.normalize("NFC", "/x/Café.mp3")
    assert rd.path_key(a) == rd.path_key(unicodedata.normalize("NFD", "/x/CAFÉ.mp3"))


def test_our_file_can_be_added_next_to_a_similar_one(w):
    w.song("Same Song", name="ours.mp3")
    f = w.music / "theirs.mp3"
    f.write_bytes(b"z")
    with rd._opened(w.rb) as rb:
        rb.add_content(f, Title="Same Song", ArtistID=rb.add_artist("Mala").ID, Length=200)
        rb.commit()
    assert w.send(use_similar=False)["new_songs"] == 1


def test_one_song_in_two_playlists_is_added_once(w):
    w.song("Changes")
    two = w.playlist("Saturday")
    w.db.exec("INSERT INTO playlist_tracks SELECT ?, track_id, 1 FROM playlist_tracks", (two,))
    n = len(rd.read(w.rb).by_path)
    res = w.send((w.pid, None), (two, None))
    assert res["songs"] == 2 and res["new_songs"] == 1 and len(rd.read(w.rb).by_path) == n + 1


def test_two_playlists_into_one(w):
    w.song("Changes")
    two = w.playlist("Saturday")
    w.db.exec("INSERT INTO playlist_tracks SELECT ?, track_id, 1 FROM playlist_tracks", (two,))
    w.song("Alicia", two)
    target = rd.read(w.rb).targets[0]
    w.send((w.pid, target.id), (two, target.id), expected=[1, 2])
    assert w.contents(target.name)[0] == ["Changes", "Alicia"]


def digest(folder):
    with rd._opened(folder) as rb:
        return {"master.db": rd._digest(rb), "masterPlaylists6.xml": (folder / "masterPlaylists6.xml").read_text()}


@pytest.mark.parametrize("where", ["song", "xml", "check"])
def test_a_failure_leaves_everything_as_it_was(w, monkeypatch, where):
    from pyrekordbox.masterdb import aux_files
    for t in ("One", "Two", "Three"):
        w.song(t)
    count = len(rd.read(w.rb).by_path)
    before = digest(w.rb)
    real = rd._new_song
    if where == "song":
        monkeypatch.setattr(rd, "_new_song", lambda db, rb, i: 1 / 0 if "Three" in i.name else real(db, rb, i))
    elif where == "xml":
        def broken(self, *a, **k):
            open(self.path, "w").close()
            raise OSError("disk full")
        monkeypatch.setattr(aux_files.MasterPlaylistXml, "save", broken)
    else:
        monkeypatch.setattr(rd, "_verify", lambda *a: 1 / 0)
    with pytest.raises(rd.RekordboxError, match="put back|not changed"):
        w.send()
    monkeypatch.undo()
    assert digest(w.rb) == before and len(rd.read(w.rb).by_path) == count
    assert not w.db.scalar("SELECT COUNT(*) FROM rekordbox_sent") and not (w.rb / "master.db-wal").exists()


def test_undo(w, monkeypatch):
    w.song("Changes")
    rd.read(w.rb)
    before = digest(w.rb)
    res = w.send()
    assert w.db.scalar("SELECT COUNT(*) FROM rekordbox_sent") == 1
    monkeypatch.setattr(rd, "is_open", lambda: True)
    with pytest.raises(rd.RekordboxOpen):
        rd.undo(w.db, res["backup"])
    monkeypatch.setattr(rd, "is_open", lambda: False)
    rd.undo(w.db, res["backup"])
    assert digest(w.rb) == before and w.db.scalar("SELECT COUNT(*) FROM rekordbox_sent") == 0
    with pytest.raises(rd.RekordboxError, match="no longer there"):
        rd.undo(w.db, res["backup"])
    res = w.send()
    with rd._opened(w.rb) as rb:
        rb.add_genre("Something else")
        rb.commit()
    with pytest.raises(rd.RekordboxError, match="since"):
        rd.undo(w.db, res["backup"])


def test_refuses(w, monkeypatch):
    w.song("Changes")
    before = digest(w.rb)["master.db"]
    with pytest.raises(rd.Changed):
        w.send(expected=[2])
    with pytest.raises(rd.Changed):
        w.send((w.pid, "12345"))
    opened = iter([False, True])
    monkeypatch.setattr(rd, "is_open", lambda: next(opened))
    with pytest.raises(rd.RekordboxOpen):  # opened while we were busy
        w.send()
    monkeypatch.setattr(rd, "is_open", lambda: False)
    (w.rb / "masterPlaylists6.xml").write_text(XML % "8.0.0")
    with pytest.raises(rd.Unsupported):
        w.send()
    (w.rb / "masterPlaylists6.xml").write_text(XML % "7.0.9")
    assert digest(w.rb)["master.db"] == before and not list(w.backups.iterdir())


def test_only_normal_playlists_are_offered(w):
    with rd._opened(w.rb) as rb:
        f = rb.create_playlist_folder("Gigs")
        rb.create_playlist("Friday", parent=f)
        rb.commit()
    labels = [t.label for t in rd.read(w.rb).targets]
    assert "Gigs / Friday" in labels and "Gigs" not in labels and "Trial playlist - Cloud Library Sync" in labels
    assert len(labels) == 2


def test_missing_file_is_reported(w):
    w.song("Here")
    lid = w.song("Gone")
    Path(w.db.scalar("SELECT library_path FROM library WHERE id=?", (lid,))).unlink()
    res = w.send()
    assert res["songs"] == 1 and res["left_out"] == ["Mala - Gone: the file is missing"]


def test_few_backups_are_kept(w):
    for i in range(rd.KEEP_BACKUPS + 2):
        w.song(f"S{i}")
        w.send()
    assert len(list(w.backups.iterdir())) == rd.KEEP_BACKUPS


# ------------------------------------------------------------------ when things go wrong at a bad moment
CRASH = """
import os, sys
from pathlib import Path
from cratedigger.core import rekordbox_direct as rd
from cratedigger.core.db import Database
from pyrekordbox.masterdb import aux_files
rd.is_open = lambda: False
from pyrekordbox.masterdb import database
database.get_rekordbox_pid = lambda *a: 0
aux_files.MasterPlaylistXml.save = lambda self, *a, **k: os._exit(9)
t = Path(sys.argv[1])
rd.send(Database(t / "c.sqlite3"), [(1, None)], folder=t / "rb", backups=t / "backups")
"""


def crash(tmp_path):
    r = subprocess.run([sys.executable, "-c", CRASH, str(tmp_path)], capture_output=True, text=True,
                       cwd=Path(__file__).parent.parent)
    assert r.returncode == 9, r.stderr


def test_cut_off_halfway_is_put_back(w, tmp_path):
    w.song("A")
    crash(tmp_path)
    assert rd.read(w.rb).target_named("Friday")     # half a send
    with pytest.raises(rd.Unfinished):
        w.send()
    rd.recover(rd.unfinished(w.backups))
    assert rd.unfinished(w.backups) is None and rd.read(w.rb).target_named("Friday") is None
    w.send()
    assert w.contents("Friday")[0] == ["A"]


def test_cut_off_but_rekordbox_used_since(w, tmp_path, monkeypatch):
    w.song("A")
    crash(tmp_path)
    backup = rd.unfinished(w.backups)
    with rd._opened(w.rb) as rb:
        rb.add_genre("Made since")
        rb.commit()
    with pytest.raises(rd.RekordboxError, match="as it is"):
        rd.recover(backup)
    assert rd.unfinished(w.backups) is None
    tid = rd.read(w.rb).target_named("Friday").id
    for n in range(rd.KEEP_BACKUPS + 1):
        w.song(f"B{n}")
        w.send((w.pid, tid))                         # and that playlist can still be sent to
    assert (backup / "master.db").exists()           # never thrown away


@pytest.mark.parametrize("what", ["disk full", "cannot check", "unreadable"])
def test_library_that_cannot_be_put_back_now(w, monkeypatch, what):
    w.song("A")
    monkeypatch.setattr(rd, "_verify", lambda *a: 1 / 0)
    if what == "disk full":
        real = shutil.copy2

        def copy(a, b):
            if str(b).endswith(".cdpart"):
                raise OSError(28, "No space left")
            return real(a, b)
        monkeypatch.setattr(rd.shutil, "copy2", copy)
    elif what == "cannot check":
        answers = iter([False, False])

        def check():
            for a in answers:
                return a
            raise rd.RekordboxError("could not check")
        monkeypatch.setattr(rd, "is_open", check)
    else:
        def unreadable(*a):
            raise rd.Unsupported("cannot be read")
        monkeypatch.setattr(rd, "_verify", unreadable)
        with pytest.raises(rd.RekordboxError, match="put back as it was"):
            w.send()
        monkeypatch.undo()
        assert rd.read(w.rb).target_named("Friday") is None
        return
    with pytest.raises(rd.RekordboxError) as e:
        w.send()
    assert str(w.backups) in str(e.value)
    monkeypatch.undo()
    monkeypatch.setattr(rd, "is_open", lambda: False)
    rd.recover(rd.unfinished(w.backups))
    assert rd.read(w.rb).target_named("Friday") is None


def test_our_own_list_fails_after_a_good_send(w, monkeypatch):
    w.song("A")

    def tx():
        raise sqlite3.OperationalError("database is locked")
    with monkeypatch.context() as m:
        m.setattr(w.db, "tx", tx)
        res = w.send()
    assert w.contents("Friday")[0] == ["A"] and "could not note" in res["notes"][-1]
    rd.undo(w.db, res["backup"])


def test_undoing_a_second_send_keeps_the_first(w):
    w.song("A")
    first = w.send()
    tid = w.contents("Friday")[1]
    w.song("B")
    second = w.send((w.pid, tid))
    rd.undo(w.db, second["backup"])
    assert w.contents("Friday")[0] == ["A"]
    assert w.db.scalar("SELECT COUNT(*) FROM rekordbox_sent") == 1
    assert w.db.scalar("SELECT rb_playlist_id FROM rekordbox_targets") == tid
    rd.undo(w.db, first["backup"])
    assert w.db.scalar("SELECT COUNT(*) FROM rekordbox_targets") == 0


def test_deleted_artist_is_not_used_again(w):
    with rd._opened(w.rb) as rb:
        rb.add_artist("Mala").rb_local_deleted = 1
        rb.commit()
    w.song("A")
    w.send()
    with rd._opened(w.rb) as rb:
        c = rb.get_content(Title="A").one()
        assert c.Artist.rb_local_deleted == 0 and c.Artist.Name == "Mala"


def test_two_of_ours_are_one_song_there(w):
    f = w.music / "theirs.mp3"
    f.write_bytes(b"z")
    with rd._opened(w.rb) as rb:
        rb.add_content(f, Title="Dup", ArtistID=rb.add_artist("Mala").ID, Length=200)
        rb.commit()
    w.song("Dup", name="1.mp3")
    w.song("Dup", name="2.mp3")
    p = rd.plan(w.db, rd.read(w.rb), w.pid, None)
    assert (p.adds(True), p.adds(False)) == (1, 2)
    assert w.send(expected=[1])["playlists"] == [{"name": "Friday", "added": 1, "already": 0}]


def test_a_part_of_rekordbox_has_the_library_open(w, monkeypatch):
    w.song("A")
    monkeypatch.setattr(rd, "LET_GO_S", 0)
    monkeypatch.setattr(rd, "_users", lambda folder: ["Python", "rekordboxAgent"])
    with pytest.raises(rd.RekordboxOpen, match="rekordboxAgent"):
        w.send()


needs_lsof = pytest.mark.skipif(not shutil.which("lsof"), reason="needs lsof")


HOLDER = """
import sys
sys.path.insert(0, sys.argv[2])
from pathlib import Path
from pyrekordbox.masterdb import MasterDatabase, database
database.get_rekordbox_pid = lambda *a: 0
rb = MasterDatabase(path=Path(sys.argv[1]) / "master.db", db_dir=sys.argv[1])
for line in sys.stdin:
    what = line.strip()
    if what == "write":
        rb.create_playlist("Theirs")
        rb.commit()
    if what == "rate":          # a change that does not raise rekordbox's own counter
        rb.session.connection().exec_driver_sql("UPDATE djmdContent SET Rating=3")
        rb.session.commit()
    rb.session.rollback()
    names = sorted(p.Name for p in rb.get_playlist())
    if what == "keep reading":
        rb.session.connection().exec_driver_sql("BEGIN")
        rb.session.connection().exec_driver_sql("SELECT COUNT(*) FROM djmdContent").all()
    if what == "keep writing":
        rb.session.connection().exec_driver_sql("BEGIN IMMEDIATE")
    rated = any(c.Rating == 3 for c in rb.get_content())
    print("Friday" in names, "Theirs" in names, rated, flush=True)
"""


@pytest.fixture
def holder(w):
    """Another program, such as DJ Setbox, that keeps the library open all the time."""
    p = subprocess.Popen([sys.executable, "-c", HOLDER, str(w.rb), str(Path(rd.__file__).parents[2])], text=True,
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    def ask(what="look"):
        p.stdin.write(what + "\n")
        p.stdin.flush()
        return p.stdout.readline().split()
    ask.process = p
    ask()
    yield ask
    p.kill()
    p.wait()


@needs_lsof
def test_send_and_undo_while_another_app_has_the_library_open(w, holder):
    w.song("A")
    assert rd._users(w.rb)
    with rd._opened(w.rb) as rb:
        before = rd._digest(rb)
    res = w.send()
    assert holder("keep reading") == ["True", "False", "False"]
    assert rd.last_send(w.backups) == Path(res["backup"])
    rd.undo(w.db, res["backup"])
    assert holder() == ["False", "False", "False"]           # it sees the old library, in the same file
    with rd._opened(w.rb) as rb:
        assert rd._digest(rb) == before
    holder("write")                                 # and can go on with it
    w.send()
    assert holder() == ["True", "True", "False"]


@needs_lsof
def test_undo_after_the_other_app_closed_or_changed_the_library(w, holder):
    w.song("A")
    res = w.send()
    holder.process.stdin.close()                    # it closes normally, which tidies the library's files
    holder.process.wait()
    assert rd.last_send(w.backups)
    with rd._opened(w.rb) as rb:
        rb.create_playlist("Mine")
        rb.commit()
    assert rd.last_send(w.backups) is None
    with pytest.raises(rd.RekordboxError, match="changed since"):
        rd.undo(w.db, res["backup"])


@needs_lsof
def test_failed_send_is_put_back_while_another_app_has_it_open(w, holder, monkeypatch):
    w.song("A")
    monkeypatch.setattr(rd, "_verify", lambda *a: 1 / 0)
    with pytest.raises(rd.RekordboxError, match="put back as it was"):
        w.send()
    assert holder() == ["False", "False", "False"] and rd.unfinished(w.backups) is None


@needs_lsof
def test_other_app_changes_the_library_during_the_backup(w, holder, monkeypatch):
    w.song("A")
    real = rd._back_up

    def back_up(*a):
        dest = real(*a)
        holder("write")
        return dest
    monkeypatch.setattr(rd, "_back_up", back_up)
    with pytest.raises(rd.Changed, match="Another app"):
        w.send()
    assert holder() == ["False", "True", "False"]


@needs_lsof
@pytest.mark.parametrize("what, column", [("write", 1), ("rate", 2)])
def test_what_the_other_app_changed_is_never_lost(w, holder, tmp_path, monkeypatch, what, column):
    """Whatever goes wrong at that moment: a failed send, an undo, or a send that was cut off."""
    w.song("A")
    with monkeypatch.context() as m:
        m.setattr(rd, "_verify", lambda *a: (holder(what), 1 / 0))
        with pytest.raises(rd.RekordboxError, match="left as it is"):
            w.send()
    assert holder()[column] == "True" and rd.unfinished(w.backups) is None

    tid = rd.read(w.rb).target_named("Friday").id
    w.song("B")
    res, real = w.send((w.pid, tid)), rd._unchanged
    with monkeypatch.context() as m:
        def unchanged(*a):
            ok = real(*a)
            holder("write")
            return ok
        m.setattr(rd, "_unchanged", unchanged)
        with pytest.raises(rd.RekordboxError, match="changed since"):
            rd.undo(w.db, res["backup"])
    assert holder()[column] == "True" and rd.unfinished(w.backups) is None


@needs_lsof
@pytest.mark.parametrize("where", ["_verify", "_mark"])
@pytest.mark.parametrize("what, column", [("write", 1), ("rate", 2)])
def test_cut_off_and_then_the_other_app_changes_the_library(w, holder, tmp_path, where, what, column):
    w.song("A")
    die = "lambda *a: os._exit(9)" if where == "_verify" else "lambda *a, real=rd._mark: (real(*a), os._exit(9))"
    code = CRASH.replace("aux_files.MasterPlaylistXml.save = lambda self, *a, **k: os._exit(9)", f"rd.{where} = {die}")
    r = subprocess.run([sys.executable, "-c", code, str(tmp_path)], cwd=Path(__file__).parent.parent, capture_output=True)
    assert r.returncode == 9
    holder(what)
    with pytest.raises(rd.RekordboxError, match="as it is"):
        rd.recover(rd.unfinished(w.backups))
    assert holder()[column] == "True" and rd.unfinished(w.backups) is None


@needs_lsof
def test_busy_library_is_said_soon(w, holder):
    w.song("A")
    res = w.send()
    holder("keep writing")
    with pytest.raises(rd.Busy):
        rd.undo(w.db, res["backup"])
    with pytest.raises(rd.Busy):
        w.send()
    assert rd.unfinished(w.backups) is None
    holder()                                        # lets go
    rd.undo(w.db, res["backup"])
    assert holder() == ["False", "False", "False"]


@needs_lsof
def test_a_playlist_file_that_changed_since_is_kept(w, monkeypatch):
    w.song("A")
    monkeypatch.setattr(rd, "_verify", lambda *a: ((w.rb / rd.LISTS).write_text(XML % "7.1.0"), 1 / 0))
    with pytest.raises(rd.RekordboxError, match="put back"):
        w.send()
    assert "7.1.0" in (w.rb / rd.LISTS).read_text() and rd.read(w.rb).target_named("Friday") is None


@pytest.mark.parametrize("how", ["undo", "recover"])
def test_a_damaged_backup_never_replaces_a_good_library(w, tmp_path, how):
    w.song("A")
    if how == "undo":
        b = Path(w.send()["backup"])
    else:
        crash(tmp_path)
        b = rd.unfinished(w.backups)
    f = b / "master.db"
    f.write_bytes(f.read_bytes()[:5000] + b"\0" * 20000)
    with pytest.raises(rd.BadBackup):
        rd.undo(w.db, b) if how == "undo" else rd.recover(b)
    tid = rd.read(w.rb).target_named("Friday").id
    w.song("B")
    w.send((w.pid, tid))                             # and that is no dead end


def test_rekordbox_updated_after_a_cut_off_send(w, tmp_path, monkeypatch):
    from sqlalchemy import text
    w.song("A")
    crash(tmp_path)
    with rd._opened(w.rb) as rb:
        rb.session.execute(text("UPDATE djmdProperty SET DBVersion='7000'"))
        rb.session.commit()
    with pytest.raises(rd.Unsupported):
        rd.recover(rd.unfinished(w.backups))
    monkeypatch.setattr(rd, "_check_version", lambda rb: None)
    assert rd.read(w.rb).target_named("Friday")


def test_a_damaged_library_is_replaced_and_kept_aside(w, tmp_path):
    w.song("A")
    before = digest(w.rb)
    crash(tmp_path)
    b, bad = rd.unfinished(w.backups), b"x" * 5000
    (w.rb / "master.db").write_bytes(bad)
    (w.rb / "master.db-wal").unlink(missing_ok=True)
    rd.recover(b)
    assert digest(w.rb) == before and (b / "damaged" / "master.db").read_bytes() == bad and not rd.unfinished(w.backups)


def test_an_undo_that_was_cut_off_is_finished(w, monkeypatch):
    class Cut(BaseException):
        pass

    def cut(*a):
        raise Cut
    w.song("A")
    before = digest(w.rb)
    b = w.send()["backup"]
    with monkeypatch.context() as m:
        m.setattr(rd, "_replace", cut)
        with pytest.raises(Cut):
            rd.undo(w.db, b)
    rd.recover(rd.unfinished(w.backups))
    assert digest(w.rb) == before and not w.db.scalar("SELECT COUNT(*) FROM rekordbox_sent")


def test_cut_off_while_replacing_a_damaged_library(w, tmp_path, monkeypatch):
    class Cut(BaseException):
        pass

    def cut(*a):
        raise Cut
    w.song("A")
    before = digest(w.rb)
    crash(tmp_path)
    b, bad = rd.unfinished(w.backups), b"x" * 5000
    (w.rb / "master.db").write_bytes(bad)
    with monkeypatch.context() as m:
        m.setattr(rd.os, "replace", cut)
        with pytest.raises(Cut):
            rd.recover(b)
    (w.rb / "master.db").unlink()                   # even then
    rd.recover(b)
    assert digest(w.rb) == before and (b / "damaged" / "master.db").read_bytes() == bad
