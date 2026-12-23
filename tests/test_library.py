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


def test_genre_rules_grow_only_if_untouched(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SETTINGS_PATH", tmp_path / "s.json")
    save = lambda rules: (tmp_path / "s.json").write_text(json.dumps({"genre_rules": rules}))  # noqa: E731
    save(config._RULES_UNTIL_0_4_9)
    s = Settings.load()
    assert s.rules_extended and s.genre_rules == config.DEFAULT_GENRE_RULES
    save([["Mine", ["x"]]])
    s = Settings.load()
    assert not s.rules_extended and s.genre_rules == [["Mine", ["x"]]]


@pytest.mark.parametrize("genres,folder", [
    ("deep house", "House"), ("uk drill", "Hip-Hop"), ("electronic", "Electronic"), ("electropop", "Pop"),
    ("hardcore punk", "Rock"), ("nu disco", "Disco and Funk"), ("dub techno", "Techno"), ("drum and bass", "Drum and Bass"),
    ("electro house", "Electro"), ("polka", "Unsorted")])
def test_default_genre_folders(genres, folder):
    from cratedigger.core.genres import genre_folder_for
    assert genre_folder_for(genres, config.DEFAULT_GENRE_RULES) == folder


def test_import_again_keeps_what_is_known(lb, tmp_path):
    f = tmp_path / "x.csv"
    f.write_text("Track URI,Track Name,Artist Name(s),Genres,Duration (ms),Record Label\n"
                 "spotify:track:1,Song,X;Y,house,200000,Lab\n")
    pid = lb.import_csv(f).playlist_id
    tid = lb.db.scalar("SELECT id FROM tracks WHERE title='Song'")
    lb.db.exec("UPDATE tracks SET genre_folder='Mine' WHERE id=?", (tid,))
    # no Spotify link, other artist order, no label; a longer version is another song
    f.write_text("Track Name,Artist Name(s),Genres,Duration (ms)\nsong,Y;X,techno,201000\nSong,X;Y,,400000\n")
    res = lb.import_csv(f)
    assert (res.playlist_id, res.added, res.updated) == (pid, 1, 1)
    t = lb.db.one("SELECT * FROM tracks WHERE id=?", (tid,))
    assert (t["genre_folder"], t["label"], t["spotify_uri"]) == ("Mine", "Lab", "spotify:track:1")
    assert [r[0] for r in lb.db.q("SELECT position FROM playlist_tracks WHERE playlist_id=? ORDER BY 1", (pid,))] == [0, 2]


def test_one_virus_scan_for_an_unchanged_file(lb, tmp_path, monkeypatch):
    from cratedigger.core import security
    from cratedigger.core.audio_analysis import sha1_file
    from cratedigger.core.service import now
    scans = []
    monkeypatch.setattr(security, "scan_file", lambda p: (scans.append(p), security.ScanResult("infected", ["x"]))[1])
    monkeypatch.setattr(security, "definitions_changed_at", lambda: changed[0])
    changed = [0.0]
    f = tmp_path / "n.mp3"
    f.write_text("fresh")
    lb.db.exec("INSERT INTO tracks(id, title, artists, status) VALUES (9,'N','N','downloaded')")
    lb.db.exec("INSERT INTO local_files(id, track_id, path, sha1, av_status, analyzed_at) VALUES (9,9,?,?,'clean',?)",
               (str(f), sha1_file(f), now()))
    lid = lb.approve(9)
    assert not scans
    lib.remove_entry(lb.db, lb.settings, lid)
    changed[0] = 9e12                 # newer virus definitions: scan again
    with pytest.raises(lib.SecurityBlocked):
        lb.approve(9)
    changed[0] = 0.0
    lb.db.exec("UPDATE local_files SET av_status='clean'")
    f.write_text("changed")           # other content: scan again
    with pytest.raises(lib.SecurityBlocked):
        lb.approve(9)
    assert len(scans) == 2


def test_a_copy_picked_by_hand_is_downloaded(lb):
    lb.db.exec("INSERT INTO tracks(id, title, artists, status) VALUES (9,'N','N','selected')")
    for i, (score, flags) in enumerate(((95, "[]"), (60, "[]"))):
        lb.db.exec("INSERT INTO candidates(id, track_id, source, username, path, score, flags) VALUES (?,9,'soulseek','u',?,?,?)",
                   (90 + i, f"p{i}", score, flags))
    lb.set_candidate_state(91, "selected")
    assert lb.best_download_candidate(9)["id"] == 91
    assert lb.best_download_candidate(9, 90, picked_by_hand=False)["id"] == 90  # automatic mode keeps its minimum
    lb.db.exec("UPDATE candidates SET flags='[\"SECURITY: x\"]' WHERE id=91")
    assert lb.best_download_candidate(9)["id"] == 90


def _approve(lb, tmp_path, monkeypatch, tid, finished=None):
    from cratedigger.core import security
    monkeypatch.setattr(security, "scan_file", lambda p, **k: security.ScanResult("clean", [], [], "test"))
    src = tmp_path / f"dl{tid}.mp3"
    src.write_text(f"audio {tid}")
    cid = lb.db.exec("INSERT INTO candidates(track_id, source, username, path, state, local_path, dl_finished_at) "
                     "VALUES (?,'soulseek','u',?,'downloaded',?,?)", (tid, f"x{tid}", str(src), finished))
    lf = lb.db.exec("INSERT INTO local_files(track_id, candidate_id, path, sha1) VALUES (?,?,?,?)",
                    (tid, cid, str(src), f"s{tid}"))
    return lb.db.one("SELECT * FROM library WHERE id=?", (lb.approve(lf),))


def test_new_songs_go_under_playlist_and_day(lb, tmp_path, monkeypatch):
    from datetime import datetime
    late = datetime(2026, 12, 23, 23, 59).timestamp()  # the user's own clock counts, not UTC
    lb.db.exec("INSERT INTO playlists(id, name) VALUES (3, 'Peak / Time')")
    for tid in (10, 11):
        lb.db.exec("INSERT INTO tracks(id, title, artists, genre_folder) VALUES (?,?,'B','House')", (tid, f"N{tid}"))
    lb.db.exec("INSERT INTO playlist_tracks VALUES (1,10,9), (3,10,1)")
    root = Path(lb.settings.library_root)
    row = _approve(lb, tmp_path, monkeypatch, 10, late)
    assert Path(row["library_path"]) == root / "Peak Time" / "2026-12-23" / "B - N10.mp3"
    assert row["downloaded_at"] == "2026-12-23"
    other = _approve(lb, tmp_path, monkeypatch, 11)
    assert Path(other["library_path"]).parts[-3] == lib.NO_PLAYLIST
    assert 'DateAdded="2026-12-23"' in Path(lb.export_rekordbox()["xml"]).read_text()
    lb.set_genre_folder([10], "Techno")  # the genre is only a label now
    assert lb.db.scalar("SELECT library_path FROM library WHERE track_id=10") == row["library_path"]
    monkeypatch.setattr(lib, "move_to_trash", lambda p: p.unlink())
    lb.remove_from_library([row["id"]])
    assert not (root / "Peak Time").exists() and root.exists()


def test_older_songs_get_a_date_and_can_be_sorted(lb, tmp_path):
    import os
    from datetime import datetime
    src = tmp_path / "old.mp3"
    src.write_text("x")
    os.utime(src, (datetime(2026, 12, 4, 20).timestamp(),) * 2)
    lb.db.exec("UPDATE library SET source_path=? WHERE id=1", (str(src),))
    lb.db.exec("UPDATE library SET approved_at='2026-11-30 12:00:00', source_path='/gone.mp3' WHERE id=2")
    lb.db.exec("UPDATE library SET downloaded_at='2026-12-01' WHERE id=3")
    lb.fill_in_dates()
    assert [r[0] for r in lb.db.q("SELECT downloaded_at FROM library ORDER BY id")] == \
        ["2026-12-04", "2026-11-30", "2026-12-01"]
    root = Path(lb.settings.library_root)
    (root / "House" / ".DS_Store").write_text("")
    lb.export_rekordbox()
    assert lib.sort_by_date(lb.db, lb.settings, [1, 2]) == 2
    assert (root / "Friday" / "2026-12-04" / "A1 - T1.mp3").exists() and (root / "House" / "A3 - T3.mp3").exists()
    assert lb.export_is_stale()
    assert lib.sort_by_date(lb.db, lb.settings, [1, 2, 3]) == 1
    assert not (root / "House").exists() and not lib.to_sort(lb.db, lb.settings)
