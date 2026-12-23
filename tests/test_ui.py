"""The real window, off-screen, on made-up data."""
import os
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
QtWidgets = pytest.importorskip("PySide6.QtWidgets", exc_type=ImportError)

from PySide6 import QtCore, QtTest  # noqa: E402
from PySide6.QtCore import Qt  # noqa: E402

from cratedigger.core.bridge import NicotineBridge  # noqa: E402
from cratedigger.core.config import Settings  # noqa: E402
from cratedigger.core.db import Database  # noqa: E402
from cratedigger.core.service import Service  # noqa: E402


@pytest.fixture(scope="session")
def app():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


@pytest.fixture
def win(app, tmp_path, monkeypatch):
    from cratedigger.core import config, security
    from cratedigger.ui.main_window import MainWindow
    monkeypatch.setattr(config, "INBOX_DIR", tmp_path / "inbox")
    monkeypatch.setattr(config, "APP_DIR", tmp_path)
    monkeypatch.setattr(security, "signatures_updated_today", lambda: True)
    svc = Service(Database(tmp_path / "u.sqlite3"),
                  Settings(library_root=str(tmp_path / "lib"), watch_folders=[], check_updates=False),
                  NicotineBridge(tmp_path / "bridge", tmp_path / "np"))
    pid = svc.db.exec("INSERT INTO playlists(name) VALUES ('Friday')")
    for i in range(40):
        tid = svc.db.exec("INSERT INTO tracks(title, artists, status, genre_folder) VALUES (?,?,?,'House')",
                          (f"Song {i}", f"Artist {i}", "new" if i >= 8 else "review"))
        svc.db.exec("INSERT INTO playlist_tracks VALUES (?,?,?)", (pid, tid, i))
        for u in range(3 if i < 8 else 0):
            svc.db.exec("INSERT INTO candidates(track_id, source, username, path, size, ext, score, quality_tier, flags) "
                        "VALUES (?,'soulseek',?,?,?,'flac',?,1,'[]')", (tid, f"u{u}", f"@@u\\s{i}.flac", 100 + u, 99 - u))
    w = MainWindow(svc)
    w.timer.stop()
    w.inbox_timer.stop()
    w.show()
    app.processEvents()
    yield w
    w.close()
    w.deleteLater()


def test_actions_use_only_the_rows_on_screen(win, monkeypatch):
    page = win.playlist
    win.goto("playlist")
    page.playlist_box.setCurrentIndex(1)
    page.text.setText("Song 1")   # 1 and 10..19
    asked = []
    monkeypatch.setattr(win.svc, "download_plan", lambda tids: (asked.append(tids), ([], {}))[1])
    monkeypatch.setattr(win.svc, "queue_search", lambda ids, **k: (asked.append(ids), 0)[1])
    monkeypatch.setattr(QtWidgets.QMessageBox, "information", lambda *a: None)
    page.download_ready()
    page.search_new()
    assert [len(x) for x in asked] == [1, 10]


def test_refresh_keeps_selection_and_sorting(win, app):
    win.open_track(1)
    view = win.review.cview
    view.sortByColumn(0, Qt.AscendingOrder)
    view.selectRow(0)
    before = win.review._cand()["id"]
    win.review.load_candidates()
    assert win.review._cand()["id"] == before
    assert view.horizontalHeader().sortIndicatorSection() == 0


@pytest.fixture
def files(win, app, tmp_path, monkeypatch):
    """Tracks 1 to 4 are downloaded: 1 and 2 pass the check, 3 has warnings, 4 is infected."""
    from cratedigger.core import security
    from cratedigger.core.security import ScanResult
    clean = ScanResult("clean", [], [], "test")
    monkeypatch.setattr(security, "scan_file", lambda p, **k: clean)
    svc = win.svc
    svc.downloads_to_analyze = lambda: []
    for i, (verdict, av) in enumerate((("ok", "clean"), ("ok", "clean"), ("warn", "clean"), ("bad", "infected")), 1):
        f = tmp_path / f"s{i}.flac"
        f.write_bytes(b"x" * i)
        cid = 3 * i - 2
        svc.db.exec("UPDATE candidates SET state='downloaded', local_path=? WHERE id=?", (str(f), cid))
        svc.db.exec("UPDATE tracks SET status='downloaded', duration_ms=300000 WHERE id=?", (i,))
        svc.db.exec("INSERT INTO local_files(track_id, candidate_id, path, sha1, verdict, av_status, flags, duration_s, "
                    "tag_artist, tag_title) VALUES (?,?,?,?,?,?,'[]',300,?,?)",
                    (i, cid, str(f), str(i), verdict, av, f"Artist {i - 1}", f"Song {i - 1}"))
    win.goto("review")

    def wait():
        for _ in range(500):
            if not win.review._running and not win.review._jobs:
                break
            app.processEvents()
            QtCore.QThread.msleep(5)
        else:
            raise AssertionError("approval did not finish")
    return wait


def _press(win, key):
    win.activateWindow()
    win.review.tview.setFocus()
    QtTest.QTest.keyClick(win.review.tview, key)


def test_review_approve_reject_undo(win, files, app):
    page, svc = win.review, win.svc
    assert page.tproxy.rowCount() == 4 and page.track_id == 1
    page.approve()
    assert page.track_id == 2  # already on the next one while the first is being copied
    files()
    assert svc.db.scalar("SELECT status FROM tracks WHERE id=1") == "in_library"
    page.tview.selectRow(1)
    assert page.track_id == 3
    page.approve()             # by hand: warnings don't stop it
    files()
    assert "with warnings" in page.result.text() and svc.db.scalar("SELECT COUNT(*) FROM library") == 2
    copy = svc.db.scalar("SELECT library_path FROM library WHERE track_id=3")
    page.undo()
    assert not os.path.exists(copy) and svc.db.scalar("SELECT status FROM tracks WHERE id=3") == "downloaded"
    page.show_track(2)
    page.reject()
    assert svc.db.scalar("SELECT state FROM candidates WHERE id=4") == "rejected"
    page.undo()
    assert svc.db.scalar("SELECT state FROM candidates WHERE id=4") == "downloaded"
    assert page.tproxy.rowCount() == 3 and page.b_undo.isHidden() is False  # the first approval can still be undone


def test_review_approve_all_and_infected(win, files):
    page, svc = win.review, win.svc
    page.approve_all()
    files()
    assert svc.db.scalar("SELECT COUNT(*) FROM library") == 2 and page.tproxy.rowCount() == 2
    assert "2 added" in page.result.text() and "2 not added" in page.result.text()
    page.tview.selectAll()
    assert page.b_approve.text() == "Approve 2 files"
    page.approve()
    files()
    assert svc.db.scalar("SELECT COUNT(*) FROM library") == 3  # the infected one never goes in
    assert "infected" in page.result.text()


def test_review_approve_every(win, files, monkeypatch):
    """One button for the whole list, warnings included, with one virus scan for all of it."""
    from cratedigger.core import service
    page, svc = win.review, win.svc
    batches = []
    monkeypatch.setattr(service, "scan_ahead", batches.append)
    assert page.b_every.text() == "Approve all 4"
    page.b_every.click()
    files()
    assert svc.db.scalar("SELECT COUNT(*) FROM library") == 3 and "infected" in page.result.text()
    assert len(batches) == 1 and len(batches[0]) == 4
    page.undo()
    assert svc.db.scalar("SELECT COUNT(*) FROM library") == 0 and page.tproxy.rowCount() == 4


def test_review_listening_goes_on(win, files, app, monkeypatch):
    import subprocess
    from cratedigger.ui import review
    page, cuts, players = win.review, [], []

    def until(ok):
        for _ in range(400):
            if ok():
                return
            app.processEvents()
            QtCore.QThread.msleep(5)
        raise AssertionError("waited too long")

    def cut(path, start, out):
        cuts.append((os.path.basename(path), round(start)))
        open(out, "w").close()
        return out
    real = subprocess.Popen
    monkeypatch.setattr(review, "cut_clip", cut)

    def popen(args, **k):
        if not str(args[0]).endswith("afplay"):
            return real(args, **k)
        players.append(real(["sleep", "30"]))
        return players[-1]
    monkeypatch.setattr(review.subprocess, "Popen", popen)
    _press(win, Qt.Key_Space)
    until(lambda: len(players) == 1)
    assert cuts == [("s1.flac", 100)] and page.b_play.text() == "■ Stop"
    _press(win, Qt.Key_Right)
    until(lambda: len(players) == 2)
    assert cuts[-1] == ("s1.flac", 130) and players[0].poll() is not None
    _press(win, Qt.Key_A)                      # approve: the next song starts
    until(lambda: len(players) == 3)
    assert cuts[-1] == ("s2.flac", 100) and players[1].poll() is not None
    _press(win, Qt.Key_R)
    until(lambda: len(players) == 4)
    assert cuts[-1] == ("s3.flac", 100)
    _press(win, Qt.Key_Space)                  # stop, and approving now stays silent
    assert players[3].poll() is not None and page.b_play.text() == "▶ Play"
    _press(win, Qt.Key_A)
    files()
    assert len(players) == 4
    _press(win, Qt.Key_Space)
    until(lambda: len(players) == 5)
    players[4].terminate()                     # the clip ends by itself
    until(lambda: page.b_play.text() == "▶ Play")
    assert not os.listdir(page._clips.name)


def test_cut_clip(tmp_path):
    import subprocess
    from cratedigger.ui.review import cut_clip
    song = tmp_path / "s.flac"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=d=9", str(song)], check=True)
    out = cut_clip(str(song), 3, str(tmp_path / "c.wav"))
    assert abs(os.path.getsize(out) / (44100 * 4) - 6) < 0.1
    with pytest.raises(RuntimeError):
        cut_clip(str(tmp_path / "none.flac"), 0, str(tmp_path / "d.wav"))


def test_review_keys(win, files, app):
    _press(win, Qt.Key_R)
    assert win.svc.db.scalar("SELECT state FROM candidates WHERE id=1") == "rejected"
    _press(win, Qt.Key_A)
    files()
    assert win.svc.db.scalar("SELECT status FROM tracks WHERE id=2") == "in_library"


def test_review_updates_while_open(win, files):
    win.review.tview.selectRow(1)
    win.svc.db.exec("UPDATE candidates SET state='new', local_path=NULL WHERE id=1")
    win.svc.db.exec("UPDATE tracks SET status='review' WHERE id=1")
    win._mark_dirty()
    win.tick()
    win.tick()
    assert win.review.tproxy.rowCount() == 3 and win.review.track_id == 2
    assert "(3)" in win.nav.item(2).text()


def test_blank_library_folder_is_refused(win, monkeypatch):
    said = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "critical", lambda *a: said.append(a[1]))
    before = win.svc.settings.library_root
    win.settings_page.library_root.setText("  ")
    win.settings_page.save()
    assert said and win.svc.settings.library_root == before


def test_downloads_page(win, monkeypatch):
    from cratedigger.core.service import AUTH_BASES
    svc = win.svc
    for cid in (1, 4):
        svc.authorize(cid, AUTH_BASES[2])
        svc.request_download(cid, refresh_av=False)
    win.goto("downloads")
    page = win.downloads
    assert page.proxy.rowCount() == 2 and not page.notice.isHidden()  # Nicotine+ is not running here
    page.view.selectRow(0)
    assert page.b_cancel.isEnabled() and not page.b_again.isEnabled()
    page.b_cancel.click()
    assert page.count.text().startswith("1 running · 1 stopped")
    win._show_counts()
    assert "(1)" in win.nav.item(1).text() and "1 downloading" in win.dl_lbl.text()


def test_library_edits_and_rekordbox(win, files, app, tmp_path, monkeypatch):
    from cratedigger.core import rekordbox
    page, svc = win.library, win.svc
    win.review.approve_all()
    files()
    win.goto("library")
    asked = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "question",
                        lambda *a: (asked.append(a[1]), QtWidgets.QMessageBox.Yes)[1])
    path = lambda: svc.db.scalar("SELECT library_path FROM library WHERE track_id=1")  # noqa: E731
    monkeypatch.setattr("cratedigger.core.library.write_tags", lambda *a: None)

    def edit(col, value):
        page.proxy.setData(page.proxy.index([r["track_id"] for r in library_view_rows(page)].index(1), col), value)
        app.processEvents()
        app.processEvents()
    edit(3, "Fixed")
    assert Path(path()).parts[-3::2] == ("Friday", "Artist 0 - Fixed.flac") and not asked
    old = tmp_path / "lib" / "House" / "Artist 0 - Fixed.flac"  # as filed by 0.5.1
    old.parent.mkdir()
    Path(path()).rename(old)
    svc.db.exec("UPDATE library SET library_path=? WHERE track_id=1", (str(old),))
    page.refresh()
    assert not page.sort.isHidden()
    edit(1, "Afro")
    assert path().endswith("Afro/Artist 0 - Fixed.flac") and asked == ["New genre"]
    svc.export_rekordbox()
    edit(1, "House")
    assert asked == ["New genre", "Rekordbox uses these files"] and "House" in path()
    for _ in range(5):
        win.tick()
    QtCore.QThreadPool.globalInstance().waitForDone(5000)
    app.processEvents()
    assert "House" in open(rekordbox.xml_path(svc.settings)).read() and not svc.export_is_stale()


def library_view_rows(page):
    from cratedigger.ui.common import visible_rows
    return visible_rows(page.proxy)


def test_main_button_follows_the_work(win, monkeypatch):
    page, svc = win.playlist, win.svc
    win.goto("playlist")
    page.show_playlist(1)
    seen = []

    def now(sql=None):
        if sql:
            svc.db.exec(sql)
            page.refresh()
        seen.append(page.main.text())
    now()
    now("UPDATE tracks SET status='searching' WHERE status='new'")
    now("UPDATE tracks SET status='missing' WHERE status='searching'")
    now("UPDATE tracks SET status='downloaded' WHERE status='review'")
    now("UPDATE tracks SET status='in_library' WHERE status='downloaded'")
    now("UPDATE tracks SET status='in_library'")
    assert seen == ["Search for 32 new songs", "Searching, 32 to go…", "Download 8…", "Review 8", "Search again for 32",
                    "Send to Rekordbox"]
    svc.db.exec("UPDATE tracks SET status='new'")
    page.refresh()
    assert page.main.text() == "Get this playlist" and "40 not searched" in page.summary.text()
    win.goto("review:choose")
    assert win.stack.currentWidget() is win.review and win.review._scope == "choose"


def test_failed_download_is_visible(win):
    page = win.playlist
    win.svc.db.exec("UPDATE candidates SET state='abandoned', dl_status='File not shared.', dl_failed_at=1 WHERE id=1")
    page.refresh()
    from cratedigger.ui.playlist import plain_status
    assert plain_status(page.model.rows[0]) == "Download failed"
    assert page.model.data(page.model.index(0, 1), Qt.ToolTipRole) == "This person no longer shares the file"


def test_permission_starts_empty(win):
    from cratedigger.ui.review import BulkAuthorizeDialog
    plan, _ = win.svc.download_plan([1, 2])
    dlg = BulkAuthorizeDialog(win.svc, plan, win)
    dlg.confirm.setChecked(True)
    assert not dlg.basis.currentData() and not dlg.ok.isEnabled()
    dlg.basis.setCurrentIndex(3)
    assert dlg.ok.isEnabled() and dlg.answer()[0]


def test_import_again_updates_the_playlist(win, tmp_path, monkeypatch):
    csv = tmp_path / "Sunday.csv"
    csv.write_text("Track Name,Artist Name(s),Genres\nOne,A,house\n")
    win.playlist.import_files([str(csv)])
    assert win.playlist.playlist_box.currentText() == "Sunday (1)"
    csv.write_text("Track Name,Artist Name(s),Genres\nOne,A,house\nTwo,B,techno\n")
    said = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "exec", lambda self: 0)
    monkeypatch.setattr(QtWidgets.QMessageBox, "clickedButton", lambda self: self.buttons()[0])
    monkeypatch.setattr(QtWidgets.QMessageBox, "information", lambda *a: said.append(a[2]))
    win.playlist.import_files([str(csv)])
    assert win.playlist.playlist_box.currentText() == "Sunday (2)" and "1 new songs, 1 you had" in said[0]
    monkeypatch.setattr(QtWidgets.QMessageBox, "question", lambda *a: QtWidgets.QMessageBox.Yes)
    win.playlist.delete_playlist()
    assert win.svc.playlist_named("Sunday") is None
    assert win.svc.db.scalar("SELECT COUNT(*) FROM tracks") == 40


def test_sort_button_leaves_rekordbox_songs_unless_told(win, files, app, monkeypatch):
    page, svc = win.library, win.svc
    monkeypatch.setattr("cratedigger.core.library.write_tags", lambda *a: None)
    win.review.approve_all()
    files()
    win.goto("library")
    assert page.sort.isHidden()  # new songs are filed by date already
    for r in svc.db.q("SELECT * FROM library"):
        old = Path(svc.settings.library_root) / "House" / Path(r["library_path"]).name
        old.parent.mkdir(exist_ok=True)
        Path(r["library_path"]).rename(old)
        svc.db.exec("UPDATE library SET library_path=? WHERE id=?", (str(old), r["id"]))
    svc.db.exec("UPDATE library SET exported_at=datetime('now') WHERE track_id=1")
    page.refresh()
    in_genre = lambda: [r[0] for r in svc.db.q("SELECT track_id FROM library WHERE library_path LIKE '%/House/%'")]  # noqa
    n = len(in_genre())
    press = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "exec", lambda box: None)
    monkeypatch.setattr(QtWidgets.QMessageBox, "clickedButton",
                        lambda box: next((b for b in box.buttons() if b.text().startswith(press[0])), None))
    for text, left in (("Cancel", n), ("Move the other", 1), ("Move all", 0)):
        press[:] = [text]
        page.sort_by_date()
        assert len(in_genre()) == left
    assert page.sort.isHidden()


def test_settings_rules_and_reload(win, tmp_path, monkeypatch):
    from cratedigger.core import config
    monkeypatch.setattr(config, "SETTINGS_PATH", tmp_path / "s.json")
    said = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "information", lambda *a: said.append(a[2]))
    svc, page = win.svc, win.settings_page
    svc.db.exec("UPDATE tracks SET genres='bossa nova', genre_folder='Unsorted' WHERE id=1")
    svc.settings.auto_note = "changed elsewhere"
    win.goto("settings")
    page.refresh()
    assert page.auto_note.text() == "changed elsewhere"
    page.rules._append("Bossa", "bossa nova, mpb")
    page.rules.table.setCurrentCell(page.rules.table.rowCount() - 1, 0)
    page.rules.move_row(-1)
    page.refresh()
    assert not page.unsaved.isHidden()
    page.save()
    assert svc.settings.genre_rules[-2] == ["Bossa", ["bossa nova", "mpb"]] and "1 unsorted" in said[0]
    assert svc.db.scalar("SELECT genre_folder FROM tracks WHERE id=1") == "Bossa"


def test_window_layout_is_remembered(win):
    from cratedigger.ui.main_window import MainWindow
    win.library.view.setColumnWidth(2, 333)
    win._save_layout()
    again = MainWindow(win.svc)
    again.timer.stop()
    again.inbox_timer.stop()
    assert again.library.view.columnWidth(2) == 333
    again.close()
    again.deleteLater()


def test_first_run_starts_in_settings(win):
    assert win.stack.currentWidget() is win.settings_page  # the plugin is not installed in this test


def test_virus_update_can_be_skipped(win, app, monkeypatch):
    import threading
    from cratedigger.core import security
    from cratedigger.ui.common import needs_fresh_av
    monkeypatch.setattr(security, "_skip_until", 0.0)
    monkeypatch.setattr(security, "signatures_updated_today", lambda: False)
    hold, ran = threading.Event(), []
    monkeypatch.setattr(security, "update_signatures_if_new_day",
                        lambda: (hold.wait(5), security.UpdateResult(True, True, ""))[1])
    needs_fresh_av(lambda self: ran.append(1))(win)
    app.processEvents()
    win.findChild(QtWidgets.QProgressDialog).canceled.emit()  # the button
    assert ran == [1] and security._skip_until > 0
    hold.set()
    QtCore.QThreadPool.globalInstance().waitForDone(5000)
    app.processEvents()
    assert ran == [1]  # not a second time when the update finishes


def test_download_button_always_leads_somewhere(win):
    page, svc = win.review, win.svc

    def button(state):
        svc.db.exec("UPDATE candidates SET state=? WHERE id=1", (state,))
        win.goto("review")
        page.set_scope("all")
        page.show_track(1)
        page.cview.selectRow([r["id"] for r in page.cmodel.rows].index(1))
        return page.b_dl.text() if page.b_dl.isEnabled() and not page.b_dl.isHidden() else None
    assert button("new") == "Download this copy…"
    assert button("abandoned") == "Download this copy…"
    assert button("downloaded") == "Download again…"  # the file is gone
    assert button("queued_download") == "See in Downloads"
    page.b_dl.click()
    assert win.stack.currentWidget() is win.downloads
    assert [r["track_id"] for r in win.downloads._rows()] == [1]
