"""Sending playlists into a real (small, encrypted) rekordbox library.

The library is the test library from pyrekordbox's source package. Set REKORDBOX_TEST_DB to its master_locked.db:
    pip download pyrekordbox==0.5.0 --no-deps --no-binary :all:   (then unpack it)
"""
import os
import shutil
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
    monkeypatch.setattr(rd, "is_open", lambda: False)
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
    return {f: (folder / f).read_bytes() for f in ("master.db", "masterPlaylists6.xml")}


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
    with pytest.raises(rd.RekordboxError, match="put back"):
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
    before = digest(w.rb)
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
    assert (w.rb / "master.db").read_bytes() == before["master.db"] and not list(w.backups.iterdir())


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
