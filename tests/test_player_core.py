import subprocess
import sys
import time
import types

import numpy as np
import pytest

from cratedigger.core import playback, previews


@pytest.fixture(scope="module")
def song(tmp_path_factory):
    f = tmp_path_factory.mktemp("s") / "s.flac"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "aevalsrc=0.5*sin(440*2*PI*t)*gt(t\\,5):d=10:s=44100", "-ac", "2", str(f)],
                   check=True)
    return str(f)


class FakeStream:
    opened = []

    def __init__(self, callback, **kw):
        self.callback, self.active = callback, False
        FakeStream.opened.append(self)

    def start(self):
        self.active = True

    def close(self):
        self.active = False

    def pull(self, seconds):
        n = int(seconds * playback.RATE)
        out = bytearray(n * playback.FRAME)
        self.callback(memoryview(out), n, None, None)
        return np.frombuffer(bytes(out), np.int16)


@pytest.fixture
def engine(monkeypatch):
    FakeStream.opened = []
    e = playback.Engine()
    e._sd = types.SimpleNamespace(RawOutputStream=FakeStream, _terminate=lambda: None, _initialize=lambda: None)
    yield e
    e.stop()


def decoded(e):
    e._src.proc.wait(10)
    return e._stream


def test_play_seek_pause_end(engine, song):
    import os
    engine.play(song)
    s = decoded(engine)
    assert abs(engine.duration - 10) < 0.1 and not s.pull(1).any() and abs(engine.position - 1) < 0.01
    engine.seek(6)
    loud = s.pull(1)
    assert abs(loud).max() > 10000 and abs(engine.position - 7) < 0.01
    engine.volume = 0.5
    assert abs(abs(s.pull(0.5)).max() / abs(loud).max() - 0.25) < 0.02
    engine.pause()
    assert not s.active and abs(engine.position - 7.5) < 0.01
    engine.resume()
    s = engine._stream
    s.pull(5)
    engine.tick()
    assert engine.ended and not engine.playing
    engine.resume()
    assert engine.position == 0 and engine.playing
    raw = engine._src.raw
    engine.stop()
    assert not os.path.exists(raw)


def test_output_that_went_away_is_opened_again(engine, song):
    engine.play(song, 3)
    decoded(engine).active = False
    engine.tick()
    assert len(FakeStream.opened) == 2 and engine._stream.active and engine.position == 3


def test_long_files_are_decoded_in_parts(engine, song, monkeypatch):
    monkeypatch.setattr(playback, "WINDOW_S", 4)
    engine.play(song)
    s = decoded(engine)
    s.pull(4)
    s.pull(0.1)
    engine.tick()
    assert engine.playing and engine._src.start == 4
    engine.seek(9)
    assert engine._src.start == 9 and engine.position == 9


def test_unreadable_file(engine, tmp_path):
    f = tmp_path / "x.mp3"
    f.write_bytes(b"nothing")
    with pytest.raises(playback.PlaybackError):
        engine.play(str(f))


def test_afplay_fallback(song, monkeypatch):
    launched = []
    real = subprocess.Popen

    def popen(args, **k):
        if args[0] != "afplay":
            return real(args, **k)
        launched.append(args)
        return real([sys.executable, "-c", "import time; time.sleep(30)"])
    e = playback.AfplayEngine()
    e._afplay = "afplay"
    monkeypatch.setattr(playback.subprocess, "Popen", popen)
    e.play(song, 2)
    e.seek(5)
    assert len(launched) == 2 and 5 <= e.position < 6
    e.pause()
    at = e.position
    time.sleep(0.05)
    assert e.position == at
    e.resume()
    e._stream.terminate()
    e._stream.wait()
    e.tick()
    assert e.ended and not e.playing


def test_waveform(song, tmp_path, monkeypatch):
    monkeypatch.setattr(playback.config, "APP_DIR", tmp_path)
    w = playback.waveform(song)
    assert w.shape == (2, playback.BARS) and w[0, :290].max() < 0.05 and w[0, 310:590].min() > 0.9 and w.max() <= 1
    monkeypatch.setattr(playback, "duration_of", lambda p: 1 / 0)
    assert (playback.waveform(song) == w).all()  # from the kept copy


# ------------------------------------------------------------------ previews
def T(title, artists="Tzusing", ms=200_000, isrc=None):
    return {"title": title, "artists": artists, "duration_ms": ms, "isrc": isrc}


@pytest.mark.parametrize("title, artist, theirs, seconds, ok", [
    ("Residual Stress", "Tzusing", "Residual Stress", 201, True),
    ("Moaner (Remastered)", "Tzusing", "Moaner", 201, True),
    ("Firestarter (Empirion Mix)", "Tzusing", "Firestarter - Empirion Mix", 199, True),
    ("Firestarter (Empirion Mix)", "Tzusing", "Firestarter", 200, False),
    ("Firestarter", "Tzusing", "Firestarter (Empirion Mix)", 200, False),
    ("I Have a Love (Overmono Remix)", "Tzusing", "I Have a Love (Other Remix)", 200, False),
    ("Residual Stress", "Tzusing", "Residual Stress (Mixed)", 200, False),
    ("Residual Stress", "Tzusing", "Residual Stress", 300, False),
    ("Residual Stress", "Tzusingen", "Residual Stress", 200, False),
    ("Residual Stress", "Other, Tzusing", "Residual Stress", 200, True)])
def test_same_recording(title, artist, theirs, seconds, ok):
    assert previews.same_recording(T(title), artist, theirs, seconds) is ok


def test_find(monkeypatch):
    import json
    asked = []
    answers = {}

    def get(url, limit=0):
        asked.append(url)
        a = next((v for k, v in answers.items() if k in url), {})
        if isinstance(a, Exception):
            raise a
        return json.dumps(a).encode()
    monkeypatch.setattr(previews, "_get", get)
    answers["isrc:GB1"] = {"title": "X", "artist": {"name": "Y"}, "preview": "https://cdn.dzcdn.net/a.mp3"}
    assert previews.find(T("X", isrc="GB1")).service == "Deezer" and len(asked) == 1
    answers["isrc:GB1"] = {"error": {"code": 800}}
    answers["itunes"] = {"results": [
        {"artistName": "Tzusing", "trackName": "X (Live)", "trackTimeMillis": 200_000, "previewUrl": "https://a.apple.com/1.m4a"},
        {"artistName": "Tzusing", "trackName": "X", "trackTimeMillis": 200_000, "previewUrl": "https://a.apple.com/2.m4a"}]}
    assert previews.find(T("X", isrc="GB1")).url.endswith("2.m4a")
    answers["itunes"] = {"results": []}
    assert previews.find(T("X")) is None
    answers["search?"] = {}
    assert "artist%3A" not in " ".join(asked)       # that form finds nothing at Deezer
    answers["itunes"] = OSError("refused")
    with pytest.raises(previews.PreviewError, match="did not answer"):      # not the same as "there is none"
        previews.find(T("X"))
    answers["deezer"] = OSError("offline")
    answers.pop("search?")
    with pytest.raises(previews.PreviewError):
        previews.find(T("X"))


def test_download_only_from_known_places(tmp_path, monkeypatch):
    monkeypatch.setattr(previews, "_get", lambda u, n=0: b"mp3")
    good = previews.Preview("https://cdnt-preview.dzcdn.net/api/1/a.mp3?hdnea=1", "Deezer", "a", "t")
    assert previews.download(good, tmp_path, "7").name == "7.mp3"
    for bad in ("http://cdn.dzcdn.net/a.mp3", "https://evil.test/a.mp3", "https://xdzcdn.net/a.mp3", "file:///etc/passwd"):
        with pytest.raises(previews.PreviewError):
            previews.download(previews.Preview(bad, "Deezer", "a", "t"), tmp_path, "8")


@pytest.mark.parametrize("ours, theirs", [("Song Part 1", "Song Part 2"), ("Line II", "Line III")])
def test_other_part_is_another_song(ours, theirs):
    t = {"artists": "Mala", "title": ours, "duration_ms": 200000, "isrc": None}
    assert previews.same_recording(t, "Mala", ours, 200) and not previews.same_recording(t, "Mala", theirs, 200)


def test_damaged_file_and_lost_output_say_so(engine, tmp_path):
    f = tmp_path / "x.mp3"
    f.write_bytes(b"nothing")
    engine.play(str(f), 0, 200)
    engine._src.proc.wait()
    engine._stream.pull(1)
    with pytest.raises(playback.PlaybackError, match="damaged"):
        engine.tick()
    assert not engine.playing
