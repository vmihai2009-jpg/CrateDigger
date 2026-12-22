"""Download tracking: nothing is replayed, lost or stuck when CrateDigger or Nicotine+ restarts."""
import json

import pytest

from cratedigger.core.bridge import NicotineBridge
from cratedigger.core.config import Settings
from cratedigger.core.db import Database
from cratedigger.core.service import AUTH_BASES, Service

from . import nicotine_harness as nh

needs_nicotine = pytest.mark.skipif(not nh.available(), reason="Nicotine+ not installed")


@pytest.fixture
def make(tmp_path):
    """Open CrateDigger on the same data; call again to simulate quitting and reopening."""
    (tmp_path / "dl").mkdir()

    def _make():
        return Service(Database(tmp_path / "d.sqlite3"),
                       Settings(library_root=str(tmp_path / "lib"), watch_folders=[str(tmp_path / "dl")]),
                       NicotineBridge(tmp_path / "bridge", tmp_path / "np"))
    return _make


def _track(svc, title="Alma", users=("u1", "u2", "u3"), size=1000, same=False):
    tid = svc.db.exec("INSERT INTO tracks(title, artists, status) VALUES (?, 'JottaFrank', 'review')", (title,))
    ids = [svc.db.exec("INSERT INTO candidates(track_id, source, username, path, size, ext, score, quality_tier, flags) "
                       "VALUES (?,'soulseek',?,?,?,'flac',100,1,'[]')",
                       (tid, u, f"@@{u}\\JottaFrank - {title}.flac", size if same else size + i))
           for i, u in enumerate(users)]
    svc.mark_duplicates(tid)
    return tid, ids


def _event(svc, **ev):
    with open(svc.bridge.res_dir / "downloads.jsonl", "a") as fh:
        fh.write(json.dumps(ev) + "\n")
    svc.process_bridge_events()


def _start(svc, cid):
    svc.authorize(cid, AUTH_BASES[2])
    return svc.request_download(cid, refresh_av=False)


def _state(svc, cid):
    return svc.db.scalar("SELECT state FROM candidates WHERE id=?", (cid,))


def _status(svc, tid):
    return svc.db.scalar("SELECT status FROM tracks WHERE id=?", (tid,))


def _requests(svc, kind):
    return [r for r in (json.loads(p.read_text()) for p in sorted(svc.bridge.req_dir.glob("*.json"))) if r["type"] == kind]


def _in_library(svc, tid, path):
    svc.db.exec("INSERT INTO library(track_id, library_path) VALUES (?,?)", (tid, str(path)))
    svc.db.exec("UPDATE tracks SET status='in_library' WHERE id=?", (tid,))


@pytest.mark.parametrize("history", ["new", "from before 0.4.6"])
def test_reopening_replays_nothing(make, tmp_path, history):
    """u1 failed, u2 delivered, the track was approved. Reopening used to un-approve it and download from u3."""
    svc = make()
    tid, (a, b, c) = _track(svc)
    ra = _start(svc, a)
    _event(svc, ev="queued", id=ra)
    _event(svc, ev="status", id=ra, status="File not shared.")
    rb = svc.db.scalar("SELECT dl_request_id FROM candidates WHERE id=?", (b,))
    _event(svc, ev="queued", id=rb)
    _event(svc, ev="finished", id=rb, real_path=str(tmp_path / "x.flac"))
    assert _status(svc, tid) == "downloaded"
    _in_library(svc, tid, tmp_path / "lib" / "x.flac")
    if history != "new":  # an older version kept no reading position and had already damaged the status
        (svc.bridge.dir / "offsets.json").unlink()
        svc.db.exec("UPDATE candidates SET dl_request_id=NULL")
        svc.db.exec("UPDATE tracks SET status='downloaded'")
    for p in svc.bridge.req_dir.glob("*"):
        p.unlink()
    again = make()
    again.process_bridge_events()
    assert _status(again, tid) == "in_library" and not again.pending_files()
    assert [_state(again, x) for x in (a, b, c)] == ["abandoned", "downloaded", "new"]
    assert not _requests(again, "download")


def test_events_that_arrive_while_closed_are_not_lost(make, tmp_path):
    svc = make()
    tid, (a, *_) = _track(svc)
    rid = _start(svc, a)
    _event(svc, ev="queued", id=rid)
    with open(svc.bridge.res_dir / "downloads.jsonl", "a") as fh:
        fh.write(json.dumps({"ev": "finished", "id": rid, "real_path": str(tmp_path / "x.flac")}) + "\n")
    again = make()
    again.process_bridge_events()
    assert _status(again, tid) == "downloaded"


def test_same_file_from_another_sharer_is_tried(make):
    svc = make()
    tid, ids = _track(svc, same=True)
    first = svc.best_download_candidate(tid)
    _event(svc, ev="status", id=_start(svc, first["id"]), status="File not shared.")
    assert sorted(_state(svc, i) for i in ids) == ["abandoned", "new", "queued_download"]
    assert _status(svc, tid) == "downloading"


def test_rejecting_a_download_frees_the_track(make, tmp_path):
    svc = make()
    tid, (a, b, c) = _track(svc)
    svc.db.exec("UPDATE candidates SET size=1000, dup_of=? WHERE id=?", (a, b))  # b shares the very same file
    _event(svc, ev="finished", id=_start(svc, a), real_path=str(tmp_path / "x.flac"))
    svc.set_candidate_state(a, "rejected")
    assert _state(svc, b) == "rejected"  # no point in fetching the same wrong file again
    assert _status(svc, tid) == "review"
    plan, _ = svc.download_plan([tid])
    assert [x["id"] for _, x in plan] == [c]


def test_download_plan_says_what_is_left_out(make, tmp_path):
    svc = make()
    good, _ = _track(svc, "One")
    unsearched, _ = _track(svc, "Two", users=())
    done, _ = _track(svc, "Three")
    _in_library(svc, done, tmp_path / "y.flac")
    plan, out = svc.download_plan([good, unsearched, done, good])
    assert [t for t, _ in plan] == [good]
    assert out == {"not searched yet": 1, "already in the library": 1}


def test_searching_again_keeps_a_running_download(make):
    svc = make()
    tid, (a, *_) = _track(svc)
    _start(svc, a)
    svc.queue_search([tid], query="x")
    assert _status(svc, tid) == "downloading"


def test_vpn_block_is_explained(make):
    svc = make()
    svc.bridge.install_plugin()
    (svc.bridge.dir / "heartbeat.json").write_text(json.dumps(
        {"ts": 9e12, "state": "running", "logged_in": False, "network_ok": False,
         "network_reason": "NordVPN exit country is DE, not RO"}))
    st = svc.bridge.status()
    assert st.blocked and not st.logged_in and "exit country is DE" in st.message


@needs_nicotine
def test_nicotine_restart_mid_download(make, tmp_path):
    """Three downloads are running when Nicotine+ restarts: one finished meanwhile, one goes on, one was cleared."""
    svc = make()
    svc.bridge.install_plugin()
    plugin, *_ = nh.load_plugin(svc.bridge.dir)
    core = plugin.core
    jobs = {n: _track(svc, n, users=("u",)) for n in ("Done", "Going", "Cleared")}
    for _, (cid,) in jobs.values():
        _start(svc, cid)
    plugin._tick()
    svc.check_timeouts()
    plugin._tick()
    svc.process_bridge_events()
    plugin.unloaded_notification()

    path = {n: svc.db.scalar("SELECT path FROM candidates WHERE id=?", (c[0],)) for n, (_, c) in jobs.items()}
    core.downloads.transfers[("u", path["Done"])].status = "Finished"
    core.downloads.on_disk[("u", path["Done"])] = str(tmp_path / "dl" / "done.flac")
    del core.downloads.transfers[("u", path["Cleared"])]
    plugin, *_ = nh.load_plugin(svc.bridge.dir, core)   # Nicotine+ starts again: a new, forgetful plugin
    svc.check_timeouts()
    for _ in range(4):
        plugin._tick()
    svc.process_bridge_events()
    assert {n: _status(svc, t) for n, (t, _) in jobs.items()} == {
        "Done": "downloaded", "Going": "downloading", "Cleared": "missing"}
    going = jobs["Going"][1][0]
    t = core.downloads.transfers[("u", path["Going"])]
    t.queue_position = 7
    plugin._tick()
    svc.process_bridge_events()
    assert svc.db.scalar("SELECT dl_place FROM candidates WHERE id=?", (going,)) == 7
    svc.set_candidate_state(going, "rejected")  # turning it down also takes it off Nicotine+'s list
    plugin._tick()
    assert ("u", path["Going"]) not in core.downloads.transfers
    plugin.unloaded_notification()


def test_cleared_download_that_is_on_disk_is_picked_up(make, tmp_path):
    svc = make()
    tid, (a, *_) = _track(svc, size=5)
    rid = _start(svc, a)
    (tmp_path / "dl" / "JottaFrank - Alma.flac").write_bytes(b"12345")
    _event(svc, ev="gone", id=rid)
    assert _status(svc, tid) == "downloaded"


# ------------------------------------------------------------------ Downloads page
def test_cancel_and_try_another_copy(make):
    svc = make()
    tid, (a, b, c) = _track(svc)
    _start(svc, a)
    assert [r["group"] for r in svc.downloads()] == ["active"]
    assert svc.try_another_copy(a) == b
    assert _state(svc, a) == "cancelled" and _requests(svc, "cancel_download")[0]["username"] == "u1"
    assert "another copy" in svc.authorization_for(b)["note"]
    svc.cancel_download(b)
    assert _status(svc, tid) == "review"
    row, = svc.downloads()
    assert row["id"] in (a, b) and row["group"] == "stopped"
    svc.dismiss_download(row["id"])
    assert svc.downloads() == []
    svc.authorize(c, AUTH_BASES[2])
    svc.request_download(c, refresh_av=False)
    svc.db.exec("UPDATE candidates SET dl_status='File not shared.', state='abandoned' WHERE id=?", (c,))
    assert svc.try_another_copy(c) is None


def test_plain_download_status():
    pytest.importorskip("PySide6.QtWidgets", exc_type=ImportError)
    from cratedigger.ui.downloads import status_text
    r = dict(state="downloading", dl_status="Transferring", dl_percent=45, dl_place=None)
    assert status_text(r) == "Downloading 45%"
    assert status_text(dict(r, state="queued_download", dl_status="Queued", dl_place=7)).endswith("queue (place 7)")
    assert status_text(dict(r, state="abandoned", dl_status="File not shared.")) == \
        "Failed: this person no longer shares the file"
    assert "Trying again" in status_text(dict(r, state="failed", dl_status="Connection timeout"))


# ------------------------------------------------------------------ a download the track had lost sight of (before 0.5.1)
def test_track_follows_its_running_download(make):
    """0.4.5 could leave a copy queued while its track said 'choose a copy': nothing could be chosen then."""
    svc = make()
    tid, (a, b, c) = _track(svc)
    _start(svc, a)
    svc.db.exec("UPDATE tracks SET status='review' WHERE id=?", (tid,))
    assert svc.repair_statuses() == 1 and _status(svc, tid) == "downloading"
    svc.db.exec("UPDATE tracks SET status='review' WHERE id=?", (tid,))
    rid = svc.db.scalar("SELECT dl_request_id FROM candidates WHERE id=?", (a,))
    svc._download_event({"ev": "status", "id": rid, "status": "Queued", "place": 8})
    assert _status(svc, tid) == "downloading"
    svc.cancel_download(a)  # and it can be let go
    assert _status(svc, tid) == "review" and svc.best_download_candidate(tid) is not None


@pytest.mark.skipif(not nh.available(), reason="Nicotine+.app not installed")
def test_asking_again_really_asks_again(make):
    """Nicotine+ ignores a request for a file it already lists, so the old entry has to go first."""
    svc = make()
    svc.bridge.install_plugin()
    plugin, *_ = nh.load_plugin(svc.bridge.dir)
    core = plugin.core
    tid, (a,) = _track(svc, users=("u",))
    key = ("u", svc.db.scalar("SELECT path FROM candidates WHERE id=?", (a,)))

    def ask():
        _start(svc, a)
        plugin._tick()
        svc.process_bridge_events()
        return len(core.enqueued), svc.db.scalar("SELECT state FROM candidates WHERE id=?", (a,))
    assert ask() == (1, "queued_download")
    core.downloads.transfers[key].status = "File not shared."
    plugin._tick()
    svc.process_bridge_events()
    assert svc.db.scalar("SELECT state FROM candidates WHERE id=?", (a,)) == "abandoned"
    assert ask() == (2, "queued_download")
    core.downloads.transfers[key].status = "Finished"      # finished, and then the file was deleted
    svc.db.exec("UPDATE candidates SET state='downloaded', local_path='/gone.flac' WHERE id=?", (a,))
    assert ask() == (3, "queued_download")
    plugin.unloaded_notification()
