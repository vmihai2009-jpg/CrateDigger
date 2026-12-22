"""The real window, off-screen, on made-up data."""
import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
QtWidgets = pytest.importorskip("PySide6.QtWidgets", exc_type=ImportError)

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
    page.bulk_download()
    page.search_new()
    assert [len(x) for x in asked] == [11, 10]


def test_refresh_keeps_selection_and_sorting(win, app):
    win.open_track(1)
    view = win.results.cview
    view.sortByColumn(0, Qt.AscendingOrder)
    view.selectRow(0)
    before = win.results._cand()["id"]
    win.results.load_candidates()
    assert win.results._cand()["id"] == before
    assert view.horizontalHeader().sortIndicatorSection() == 0


def test_library_page_updates_while_open(win, tmp_path):
    win.goto("library")
    f = tmp_path / "s.flac"
    f.write_bytes(b"x")
    win.svc.db.exec("UPDATE candidates SET state='downloaded', local_path=? WHERE id=1", (str(f),))
    win.svc.db.exec("UPDATE tracks SET status='downloaded' WHERE id=1")
    win._mark_dirty()
    win.svc.downloads_to_analyze = lambda: []
    win.tick()
    win.tick()
    assert win.library.pending_model.rowCount() == 1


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
    win._show_download_counts()
    assert "(1)" in win.nav.item(3).text() and "1 downloading" in win.dl_lbl.text()
