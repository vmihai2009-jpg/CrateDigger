"""Set analysis (tracklist parsing, merging listened clips) and removing tracks from playlists."""
import shutil
import subprocess

import pytest

from cratedigger.core import set_analysis as sa
from cratedigger.core.bridge import NicotineBridge
from cratedigger.core.config import Settings
from cratedigger.core.db import Database
from cratedigger.core.service import Service

DESCRIPTION = """Recorded live at the warehouse. Thanks for listening!
Follow me on https://instagram.com/someone

Tracklist:
00:00 Mala - Anti War Dub [DMZ]
04:31 Dom Carlo – Tensor (LDN Mix)
1:02:10 ID - ID
1:05:00 Skream - Midnight Request Line
This sentence - has a dash but no timestamp
"""


def test_parse_tracklist_reads_timed_lines():
    tl = sa.parse_tracklist(DESCRIPTION)
    assert [(t.artist, t.title) for t in tl] == [("Mala", "Anti War Dub"), ("Dom Carlo", "Tensor (LDN Mix)"),
                                                 ("Skream", "Midnight Request Line")]
    assert tl[0].label == "DMZ"
    assert [t.start_s for t in tl] == [0, 271, 3900]


def test_parse_tracklist_numbered_lines_and_best_of_texts():
    numbered = "1. Burial - Archangel\n2) Kode9 - 9 Samurai\n3. Pinch - Qawwali"
    assert len(sa.parse_tracklist(numbered)) == 3
    assert sa.parse_tracklist(numbered)[0].start_s is None
    assert len(sa.best_tracklist(["nothing here", numbered, "01:00 A - B"])) == 3
    assert sa.best_tracklist(["01:00 A - B"]) == []  # one line is not a tracklist


def _t(a, t, **kw):
    return sa.SetTrack(artist=a, title=t, source="listening", **kw)


def test_merge_hits_groups_neighbouring_clips():
    hits = [(30, _t("Mala", "Anti War Dub")), (90, _t("Mala", "Anti War Dub")), (150, None),
            (210, _t("Skream", "Midnight Request Line")), (270, _t("Skream", "Midnight Request Line")),
            (3000, _t("Mala", "Anti War Dub"))]  # played again much later
    out = sa.merge_hits(hits)
    assert [(t.title, t.start_s, t.hits) for t in out] == [("Anti War Dub", 30, 2), ("Midnight Request Line", 210, 2),
                                                           ("Anti War Dub", 3000, 1)]


def test_combine_marks_tracks_found_both_ways():
    listened = [_t("Mala", "Anti War Dub", start_s=30), _t("Benga", "Night", start_s=600)]
    tracklist = sa.parse_tracklist(DESCRIPTION)
    out = sa.combine(listened, tracklist)
    by = {t.title: t for t in out}
    assert by["Anti War Dub"].source == "both" and by["Anti War Dub"].label == "DMZ"
    assert by["Night"].source == "listening"
    assert by["Tensor (LDN Mix)"].source == "tracklist"
    assert len(out) == 4
    assert [t.start_s for t in out] == sorted(t.start_s for t in out)


class FakeRecognizer:
    """Pretends the set has track A for its first 2 minutes and track B after."""

    def __init__(self):
        self.calls = 0

    def recognize(self, wav: bytes):
        assert wav[:4] == b"RIFF"
        self.calls += 1
        return _t("Artist A", "Song A") if self.calls <= 2 else _t("Artist B", "Song B", isrc="GBXXX0000001")


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_analyse_local_file_end_to_end(tmp_path):
    audio = tmp_path / "myset.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=300", str(audio)],
                   check=True)
    rec = FakeRecognizer()
    steps = []
    res = sa.analyse_set(str(audio), step_s=60, recognizer=rec, progress=lambda i, n, m="": steps.append((i, n)))
    assert rec.calls == 5  # 30, 90, 150, 210, 270 s
    assert [(t.title, t.start_s, t.hits) for t in res.tracks] == [("Song A", 30, 2), ("Song B", 150, 3)]
    assert res.name == "myset" and round(res.duration_s) == 300
    assert steps[-1] == (5, 5)

    db = Database(tmp_path / "db.sqlite3")
    pid, added, reused = sa.add_to_playlist(db, Settings(), "My set", res.tracks)
    assert (added, reused) == (2, 0)
    assert [r["title"] for r in db.q("SELECT t.title FROM playlist_tracks pt JOIN tracks t ON t.id=pt.track_id "
                                     "WHERE pt.playlist_id=? ORDER BY position", (pid,))] == ["Song A", "Song B"]
    _, added, reused = sa.add_to_playlist(db, Settings(), "Again", res.tracks)
    assert (added, reused) == (0, 2)  # known tracks are reused, not duplicated


def test_analyse_stops_when_asked(tmp_path):
    import threading
    stop = threading.Event()
    stop.set()
    audio = tmp_path / "x.wav"
    audio.write_bytes(b"")
    with pytest.raises(sa.Cancelled):
        sa.analyse_set(str(audio), stop=stop, recognizer=FakeRecognizer())


def _svc(tmp_path):
    return Service(Database(tmp_path / "r.sqlite3"), Settings(),
                   NicotineBridge(tmp_path / "bridge", tmp_path / "plugins"))


def test_remove_tracks_from_playlist(tmp_path):
    svc = _svc(tmp_path)
    tracks = [_t("A", "One"), _t("B", "Two"), _t("C", "Three")]
    p1, *_ = sa.add_to_playlist(svc.db, svc.settings, "P1", tracks)
    p2, *_ = sa.add_to_playlist(svc.db, svc.settings, "P2", tracks[:1])  # "One" is in both playlists
    ids = {r["title"]: r["id"] for r in svc.db.q("SELECT id, title FROM tracks")}
    svc.db.exec("INSERT INTO candidates(track_id, source, username, path, state) "
                "VALUES (?,'soulseek','u','@@u/three.flac','downloading')", (ids["Three"],))
    svc.queue_search([ids["Two"]])
    assert svc.db.scalar("SELECT status FROM searches WHERE track_id=?", (ids["Two"],)) == "sent"

    res = svc.remove_tracks([ids["One"], ids["Two"], ids["Three"]], p1)
    assert res == {"removed": 3, "deleted": 2, "cancelled": 1}
    left = {r[0] for r in svc.db.q("SELECT t.title FROM tracks t")}
    assert left == {"One"}  # still in P2; the download of "Three" was cancelled
    assert {r[0] for r in svc.db.q("SELECT track_id FROM playlist_tracks WHERE playlist_id=?", (p1,))} == set()
    assert svc.db.scalar("SELECT COUNT(*) FROM searches WHERE track_id=?", (ids["Two"],)) == 0  # deleted with track

    res = svc.remove_tracks([ids["One"]])  # "All tracks" view: delete everywhere
    assert res == {"removed": 1, "deleted": 1, "cancelled": 0}
    assert svc.db.scalar("SELECT COUNT(*) FROM playlist_tracks WHERE playlist_id=?", (p2,)) == 0


def test_missing_packages_are_installed_automatically(tmp_path, monkeypatch):
    from cratedigger.core import deps
    monkeypatch.setattr(deps, "PYLIB", tmp_path / "pylib")
    calls = []

    def fake_install(reqs, upgrade=False):  # "installs" a tiny module into pylib, like pip --target would
        calls.append(reqs)
        (tmp_path / "pylib").mkdir(exist_ok=True)
        (tmp_path / "pylib" / "cd_fake_pkg.py").write_text("OK = True\n")
        deps.add_to_path()

    monkeypatch.setattr(deps, "install", fake_install)
    msgs = []
    deps.ensure({"cd_fake_pkg": "cd-fake-pkg", "json": "json"}, progress=msgs.append)
    assert calls == [["cd-fake-pkg"]]  # only the missing one
    assert msgs and "one time" in msgs[0]
    import cd_fake_pkg
    assert cd_fake_pkg.OK
    deps.ensure({"cd_fake_pkg": "cd-fake-pkg"})
    assert len(calls) == 1  # already there: nothing to do


def test_link_analysis_sets_up_packages_first(monkeypatch):
    from cratedigger.core import deps
    asked = []
    monkeypatch.setattr(deps, "ensure", lambda need, progress=None: asked.append(dict(need)))
    monkeypatch.setattr(sa, "fetch_link_info", lambda url: {"title": "Set", "duration": 60, "texts": [DESCRIPTION]})
    res = sa.analyse_set("https://example.com/set", listen=False)
    assert asked == [{"yt_dlp": "yt-dlp"}]
    assert len(res.tracks) == 3 and res.name == "Set"


def test_link_reader_is_updated_once_when_it_fails(monkeypatch):
    from cratedigger.core import deps
    monkeypatch.setattr(deps, "ensure", lambda need, progress=None: None)
    updates = []
    monkeypatch.setattr(deps, "update_yt_dlp", lambda: updates.append(1) or True)
    tries = []

    def flaky(url):
        tries.append(url)
        if len(tries) == 1:
            raise RuntimeError("Sign in to confirm you're not a bot")
        return {"title": "Set", "duration": 60, "texts": [DESCRIPTION]}

    monkeypatch.setattr(sa, "fetch_link_info", flaky)
    res = sa.analyse_set("https://example.com/set", listen=False)
    assert len(tries) == 2 and updates == [1] and len(res.tracks) == 3


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_real_shazam_signature_from_clip(tmp_path, monkeypatch):
    """Regression: clips piped from ffmpeg had no length in the WAV header, Shazam's decoder rejected every one,
    and the set showed '0 tracks'. The network call is replaced; the signature is made for real."""
    shazamio = pytest.importorskip("shazamio")
    audio = tmp_path / "set.m4a"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=40", "-c:a", "aac",
                    str(audio)], check=True)
    sent = []

    async def fake_send(self, sig, proxy=None):
        sent.append(sig.signature.samples)
        return {"track": {"title": "Song", "subtitle": "Artist", "isrc": "X1", "url": "https://shazam/x",
                          "sections": [{"metadata": [{"title": "Label", "text": "DMZ"}]}]}}

    monkeypatch.setattr(shazamio.Shazam, "send_recognize_request_v2", fake_send)
    rec = sa.ShazamRecognizer(spacing_s=0)
    tr = rec.recognize(sa.cut_clip(audio, 10, 12))
    assert sent and (tr.artist, tr.title, tr.label) == ("Artist", "Song", "DMZ")


class BrokenRecognizer:
    def recognize(self, wav):
        raise sa.RecognitionError("Shazam did not answer: 429 Too Many Requests")


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_listening_that_never_works_says_why(tmp_path):
    audio = tmp_path / "s.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=duration=600", str(audio)], check=True)
    with pytest.raises(RuntimeError, match="Listening is not working: Shazam did not answer"):
        sa.analyse_set(str(audio), step_s=60, recognizer=BrokenRecognizer())


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_parallel_listening_is_quick_survives_a_hung_request_and_reports_live(tmp_path, monkeypatch):
    """A 30-minute set: 30 samples looked up 4 at a time; one request never answers and must not stall the run;
    the screen gets the tracks found so far while it runs."""
    import asyncio
    import time as _time
    shazamio = pytest.importorskip("shazamio")
    audio = tmp_path / "long.m4a"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=300:duration=1800", "-c:a", "aac",
                    "-b:a", "48k", str(audio)], check=True)
    calls = []

    async def fake_send(self, sig, proxy=None):
        calls.append(1)
        n = len(calls)
        if n == 7:
            await asyncio.sleep(3600)  # a request that hangs
        await asyncio.sleep(0.3)  # network latency
        return {"track": {"title": f"Song {min(n // 5, 5)}", "subtitle": "Artist"}}

    monkeypatch.setattr(shazamio.Shazam, "send_recognize_request_v2", fake_send)
    rec = sa.ShazamRecognizer(parallel=4, spacing_s=0, timeout_s=2)
    live = []
    t0 = _time.monotonic()
    res = sa.analyse_set(str(audio), recognizer=rec, on_tracks=lambda tr: live.append(len(tr)))
    took = _time.monotonic() - t0
    assert len(calls) >= 30
    assert took < 30, took  # one at a time with 0.3 s each plus the hung one would take far longer
    assert live and live == sorted(live) and live[-1] == len(res.tracks)
    assert 3 <= len(res.tracks) <= 12
    assert res.tracks == sorted(res.tracks, key=lambda t: t.start_s)


def test_stopping_keeps_what_was_found(tmp_path):
    import threading
    audio = tmp_path / "s.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=duration=600", str(audio)], check=True)
    stop = threading.Event()

    class StopAfterThree(FakeRecognizer):
        def recognize(self, wav):
            tr = super().recognize(wav)
            if self.calls == 3:
                stop.set()
            return tr

    res = sa.analyse_set(str(audio), recognizer=StopAfterThree(), stop=stop)
    assert [t.title for t in res.tracks] == ["Song A", "Song B"]
    assert any("Stopped after 3" in n for n in res.notes)
