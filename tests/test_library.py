"""One music folder and one rekordbox file."""
import json
import re
from pathlib import Path

import pytest

from cratedigger.core import config, library as lib, rekordbox
from cratedigger.core.bridge import NicotineBridge
from cratedigger.core.config import Settings
from cratedigger.core.db import Database
from cratedigger.core.service import Service


@pytest.fixture
def lb(tmp_path, monkeypatch):
    """Three approved songs, all in playlist 1; song 1 also in playlist 2, which has the same name."""
    monkeypatch.setattr(lib, "write_tags", lambda p, meta: p.write_text(f"{meta['artist']} - {meta['title']}"))
    db = Database(tmp_path / "l.sqlite3")
    st = Settings(library_root=str(tmp_path / "Music"), playlist_export_root=str(tmp_path / "Tracks"))
    svc = Service(db, st, NicotineBridge(tmp_path / "b", tmp_path / "np"))
    for p in (1, 2):
        db.exec("INSERT INTO playlists(id, name) VALUES (?, 'Friday')", (p,))
    for i in (1, 2, 3):
        f = tmp_path / "Music" / "House" / f"A{i} - T{i}.mp3"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("audio")
        db.exec("INSERT INTO tracks(id, title, artists, status, genre_folder) VALUES (?,?,?,'in_library','House')",
                (i, f"T{i}", f"A{i}"))
        db.exec("INSERT INTO playlist_tracks VALUES (1,?,?)", (i, i))
        db.exec("INSERT INTO library(id, track_id, library_path, genre_folder, artist, title) VALUES (?,?,?,'House',?,?)",
                (i, i, str(f), f"A{i}", f"T{i}"))
    db.exec("INSERT INTO playlist_tracks VALUES (2,1,1)")
    return svc


def _nodes(xml):
    return re.findall(r'<NODE [^>]*Name="([^"]+)"', xml) if 'Name="' in xml else []


def test_one_xml_with_every_playlist(lb):
    assert not lb.export_is_stale()  # never exported: nothing to keep up to date
    res = lb.export_rekordbox()
    xml = Path(res["xml"]).read_text()
    assert res["xml"].endswith("Music/_Rekordbox/CrateDigger.xml") and res["tracks"] == 3
    assert _nodes(xml) == ["ROOT", "CrateDigger", "Friday", "Friday (2)", "By genre", "House"]
    m3u = Path(res["xml"]).parent / "M3U8"
    assert (m3u / "Playlists" / "Friday (2).m3u8").read_text().count("#EXTINF") == 1
    assert not lb.export_is_stale()
    lb.db.exec("UPDATE playlists SET name='Saturday' WHERE id=2")
    assert lb.export_is_stale()
    lb.export_rekordbox()
    assert not (m3u / "Playlists" / "Friday (2).m3u8").exists() and (m3u / "Playlists" / "Saturday.m3u8").exists()


def test_songs_already_in_tracks_folder_keep_their_place(lb, tmp_path):
    """rekordbox knows ~/Tracks/Friday/... from an export before 0.4.9."""
    old = tmp_path / "Tracks" / "Friday" / "A1 - T1.mp3"
    old.parent.mkdir(parents=True)
    old.write_text("audio")
    old_xml = tmp_path / "Tracks" / "CrateDigger_rekordbox.xml"
    old_xml.write_text("old")
    lb.db.exec("INSERT INTO exported_files VALUES (1,1,?)", (str(old),))
    assert lb.export_is_stale()
    res = lb.export_rekordbox()
    xml = Path(res["xml"]).read_text()
    assert xml.count("Tracks/Friday/A1") == 1 and "House/A1" not in xml and "House/A2" in xml
    assert old_xml.read_text() == xml  # rekordbox may still be pointed at the old file
    lib.update_entry(lb.db, lb.settings, 1, {"title": "New"})
    assert old.read_text() == "A1 - New"
    assert rekordbox.files_rekordbox_knows(lb.db, [1, 2]) == [2]


def test_file_keeps_its_name_once_rekordbox_knows_it(lb):
    path = lambda i: lb.db.scalar("SELECT library_path FROM library WHERE id=?", (i,))  # noqa: E731
    lib.update_entry(lb.db, lb.settings, 1, {"title": "Better"})
    assert path(1).endswith("House/A1 - Better.mp3")
    lb.export_rekordbox()
    lib.update_entry(lb.db, lb.settings, 2, {"title": "Better"})
    assert path(2).endswith("House/A2 - T2.mp3") and Path(path(2)).read_text() == "A2 - Better"
    lb.set_genre_folder([2], "Techno")  # from the playlist: the song in the library moves too
    assert path(2).endswith("Techno/A2 - T2.mp3") and Path(path(2)).exists()


def test_old_music_folder_stays_editable(lb, tmp_path):
    lb.settings.previous_library_roots = [lb.settings.library_root]
    lb.settings.library_root = str(tmp_path / "Music2")  # not inside "Music", although the name starts the same
    lib.update_entry(lb.db, lb.settings, 1, {"genre_folder": "Techno"})
    assert (tmp_path / "Music" / "Techno" / "A1 - T1.mp3").exists()
    lb.settings.previous_library_roots = []
    with pytest.raises(lib.LibraryError):
        lib.update_entry(lb.db, lb.settings, 1, {"genre_folder": "House"})


def test_remove_uses_the_trash(lb, monkeypatch):
    trashed = []
    monkeypatch.setattr(lib, "move_to_trash", lambda p: (trashed.append(p.name), p.unlink()))
    lb.remove_from_library([1])
    assert trashed == ["A1 - T1.mp3"] and lb.db.scalar("SELECT status FROM tracks WHERE id=1") != "in_library"


def test_copy_to_usb(lb, tmp_path, monkeypatch):
    def no_links(*a):
        raise PermissionError("not supported")
    monkeypatch.setattr(lib.os, "link", no_links)  # exFAT
    usb = tmp_path / "USB"
    usb.mkdir()
    assert rekordbox.copy_playlist(lb.db, 1, usb)["copied"] == 3
    res = rekordbox.copy_playlist(lb.db, 1, usb)
    assert res["copied"] == 0 and res["already"] == 3
    assert sorted(p.name for p in (usb / "Friday").iterdir()) == ["A1 - T1.mp3", "A2 - T2.mp3", "A3 - T3.mp3",
                                                                  "Friday.m3u8"]
    assert "\nA2 - T2.mp3\n" in (usb / "Friday" / "Friday.m3u8").read_text()


def test_settings_keep_the_rekordbox_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SETTINGS_PATH", tmp_path / "s.json")
    (tmp_path / "s.json").write_text(json.dumps({"playlist_export_root": str(tmp_path)}))
    assert Settings.load().rekordbox_folder_path == ["CrateDigger"]
    (tmp_path / "CrateDigger_rekordbox.xml").write_text("x")
    assert Settings.load().rekordbox_folder_path == ["mihai", "Tracks"]
