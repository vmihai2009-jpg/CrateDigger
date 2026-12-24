"""Playing audio files: ffmpeg decodes, sounddevice (PortAudio) plays.

ffmpeg writes plain samples to a temporary file while the sound callback already reads from it, so playing starts at
once, any format ffmpeg knows works, and jumping to another place is instant. At most WINDOW_S is decoded in one go (a
DJ set of hours would fill the disk); jumping outside that part decodes from there.

If sounddevice cannot be installed or finds no output, AfplayEngine does the same with the Mac's own afplay command.
"""
from __future__ import annotations

import hashlib
import logging
import os
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import numpy as np

from . import config, deps
from .audio_analysis import FFMPEG, FFPROBE

log = logging.getLogger(__name__)
RATE, FRAME = 44100, 4                 # samples a second; bytes per stereo 16-bit frame
WINDOW_S = 20 * 60


class PlaybackError(Exception):
    pass


def duration_of(path: str) -> float:
    p = subprocess.run([FFPROBE, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                       capture_output=True, text=True, timeout=30)
    try:
        return float(p.stdout.strip())
    except ValueError:
        raise PlaybackError("This file could not be read.")


class _Decoded:
    """The part of a song from `start` on, being written to a temporary file."""

    def __init__(self, path: str, start: float):
        self.start = start
        fd, self.raw = tempfile.mkstemp(prefix="cratedigger-", suffix=".pcm")
        self._out = os.fdopen(fd, "wb")
        self.proc = subprocess.Popen(
            [FFMPEG, "-v", "error", "-nostdin", "-ss", f"{start:.3f}", "-i", str(path), "-t", str(WINDOW_S), "-map", "0:a:0",
             "-ac", "2", "-ar", str(RATE), "-f", "s16le", "-"], stdout=self._out, stderr=subprocess.DEVNULL)
        self._in = open(self.raw, "rb", buffering=0)

    @property
    def done(self) -> bool:
        return self.proc.poll() is not None

    @property
    def frames(self) -> int:
        return os.fstat(self._in.fileno()).st_size // FRAME

    def read(self, frame: int, n: int) -> bytes:
        return os.pread(self._in.fileno(), n * FRAME, frame * FRAME)

    def close(self) -> None:
        if not self.done:
            self.proc.kill()
        self.proc.wait(5)
        self._out.close()
        self._in.close()
        Path(self.raw).unlink(missing_ok=True)


class Engine:
    """One song at a time. Everything but the callback is called from the UI thread."""

    def __init__(self):
        self.volume = 1.0
        self.duration = 0.0
        self.path = ""
        self.playing = False
        self.ended = False
        self._src: _Decoded | None = None
        self._frame = 0                 # next frame to play, counted from the start of _src
        self._stream = None
        self._lock = threading.Lock()   # guards _src and _frame, which the sound callback also uses
        self._retry_at = 0.0
        self._sd = None

    def prepare(self, progress=None) -> None:
        """Slow the first time (a download). Safe to call from a worker thread."""
        deps.ensure(deps.PLAYER, progress, "the music player")
        import sounddevice
        self._sd = sounddevice

    # ------------------------------------------------------------ control
    def play(self, path: str, start: float = 0.0, duration: float | None = None) -> None:
        self.stop()
        self.path = str(path)
        self.duration = duration or duration_of(path)
        self._load(min(max(0.0, start), max(0.0, self.duration - 1)))
        self.playing = True
        self._open()

    def _load(self, start: float) -> None:
        new = _Decoded(self.path, start)
        with self._lock:
            old, self._src, self._frame, self.ended = self._src, new, 0, False
        if old:
            old.close()

    def seek(self, seconds: float) -> None:
        if self._src is None:
            return
        seconds = min(max(0.0, seconds), max(0.0, self.duration - 0.5))
        rel = seconds - self._src.start
        if 0 <= rel < WINDOW_S and (rel * RATE < self._src.frames or not self._src.done):
            with self._lock:
                self._frame, self.ended = int(rel * RATE), False
        else:
            self._load(seconds)

    def pause(self) -> None:
        self.playing = False
        self._close()

    def resume(self) -> None:
        if self._src is None:
            return
        if self.ended:
            self.seek(0)
        self.playing = True
        self._open()

    def stop(self) -> None:
        self.playing = False
        self._close()
        with self._lock:
            src, self._src = self._src, None
        if src:
            src.close()

    @property
    def position(self) -> float:
        src = self._src
        return min(src.start + self._frame / RATE, self.duration) if src else 0.0

    def tick(self) -> None:
        """Call this a few times a second. Notices the end, and an output that went away (headphones unplugged).
        PlaybackError: it is paused now, and the message says why."""
        if not self.playing:
            return
        if self.ended:
            if self._src and self._src.start + self._frame / RATE < self.duration - 2 and self._frame >= WINDOW_S * RATE:
                self._load(self._src.start + WINDOW_S)  # a long set: go on with the next part
            else:
                src, frames = self._src, self._frame
                self.pause()
                if src and (not frames or src.proc.returncode):
                    raise PlaybackError("The rest of this file cannot be played: it is damaged." if frames else
                                        "This file cannot be played: it is damaged.")
        elif (self._stream is None or not self._stream.active) and time.monotonic() > self._retry_at:
            self._retry_at = time.monotonic() + 1
            log.info("sound output stopped; opening it again")
            try:
                self._open()
            except PlaybackError:
                self.pause()
                raise

    # ------------------------------------------------------------ output
    def _open(self) -> None:
        self._close()
        sd = self._sd
        try:
            sd._terminate()     # PortAudio lists the outputs only when it starts, and the default one may have changed
            sd._initialize()
            self._stream = sd.RawOutputStream(samplerate=RATE, channels=2, dtype="int16", latency="high",
                                              callback=self._callback)
            self._stream.start()
        except Exception as e:
            log.warning("no sound output: %s", e)
            self._stream = None
            raise PlaybackError(f"No sound output was found ({e}).")

    def _close(self) -> None:
        s, self._stream = self._stream, None
        if s is not None:
            try:
                s.close()
            except Exception as e:  # the device may be gone
                log.info("closing the sound output: %s", e)

    def _callback(self, out, n, _time, _status) -> None:
        with self._lock:
            src = self._src
            data = b""
            if src is not None and not self.ended:
                done = src.done         # asked first: whatever is there after that is all there is
                data = src.read(self._frame, n)
                data = data[:len(data) // FRAME * FRAME]
                self._frame += len(data) // FRAME
                if done and len(data) < n * FRAME:
                    self.ended = True
        if data and self.volume < 0.999:
            data = (np.frombuffer(data, np.int16) * self.volume ** 2).astype(np.int16).tobytes()
        out[:len(data)] = data
        out[len(data):] = bytes(n * FRAME - len(data))


class AfplayEngine(Engine):
    """The Mac's own player, started again for every jump. The volume cannot change while it plays."""
    PART_S = 300                        # decoded in one go, before it sounds

    def prepare(self, progress=None) -> None:
        self._afplay = shutil.which("afplay") or "/usr/bin/afplay"
        if not Path(self._afplay).exists():
            raise PlaybackError("Songs cannot be played on this computer.")

    def play(self, path, start=0.0, duration=None):
        self.stop()
        self.path, self.duration = str(path), duration or duration_of(path)
        self._from, self.playing = min(max(0.0, start), max(0.0, self.duration - 1)), True
        self._launch()

    def _launch(self):
        self._halt()
        fd, self._wav = tempfile.mkstemp(prefix="cratedigger-", suffix=".wav")
        os.close(fd)
        p = subprocess.run([FFMPEG, "-v", "error", "-nostdin", "-y", "-ss", f"{self._from:.2f}", "-i", self.path, "-t", str(self.PART_S),
                            "-map", "0:a:0", "-ac", "2", "-ar", str(RATE), self._wav], capture_output=True, text=True)
        if p.returncode:
            raise PlaybackError("This file could not be read.")
        self._began, self.ended = time.monotonic(), False
        self._stream = subprocess.Popen([self._afplay, "-v", f"{self.volume ** 2:.3f}", self._wav])

    def _halt(self):
        s, self._stream = self._stream, None
        if s is not None:
            if s.poll() is None:
                s.terminate()
            s.wait(5)
            Path(self._wav).unlink(missing_ok=True)

    def seek(self, seconds):
        self._from = min(max(0.0, seconds), max(0.0, self.duration - 0.5))
        self.ended = False
        if self.playing:
            self._launch()

    def pause(self):
        self._from, self.playing = self.position, False
        self._halt()

    def resume(self):
        if self.path:
            if self.ended:
                self._from = 0.0
            self.playing = True
            self._launch()

    def stop(self):
        self.playing, self.path, self._from = False, "", 0.0
        self._halt()

    @property
    def position(self):
        if not self.path:
            return 0.0
        return min(self._from + (time.monotonic() - self._began if self.playing else 0), self.duration)

    def tick(self):
        if self.playing and self._stream is not None and self._stream.poll() is not None:
            if self.position < self.duration - 2 and time.monotonic() - self._began > self.PART_S - 2:
                self._from = self.position  # a long song: go on with the next part
                self._launch()
            else:
                self.pause()
                self.ended = True


# ------------------------------------------------------------------ waveform
BARS = 600
_WAVE_RATE = 8000


def _wave_file(path: Path) -> Path:
    st = path.stat()
    return config.APP_DIR / "waveforms" / (hashlib.sha1(f"{path}|{st.st_size}|{st.st_mtime_ns}".encode()).hexdigest() + ".npy")


def waveform(path: str, keep: bool = True) -> np.ndarray:
    """(2, BARS) values from 0 to 1: how loud the whole sound and the bass are along the song. Kept for next time."""
    path = Path(path)
    f = _wave_file(path)
    if f.exists():
        try:
            return np.load(f)
        except (OSError, ValueError):
            f.unlink(missing_ok=True)
    step = max(1, int(duration_of(str(path)) * _WAVE_RATE / BARS))
    proc = subprocess.Popen([FFMPEG, "-v", "error", "-nostdin", "-i", str(path), "-map", "0:a:0", "-ac", "1", "-ar", str(_WAVE_RATE),
                             "-f", "s16le", "-"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    full, bass = [], []
    k = min(40, step)                   # a 40-sample mean at 8 kHz leaves what is below about 100 Hz
    with proc.stdout:
        while len(full) < BARS and (b := proc.stdout.read(step * 2)):
            x = np.frombuffer(b[:len(b) // 2 * 2], np.int16).astype(np.float32) / 32768
            if not len(x):
                break
            full.append(float(np.sqrt((x ** 2).mean())))
            low = x[:len(x) // k * k].reshape(-1, k).mean(axis=1) if len(x) >= k else x[:1]
            bass.append(float(np.sqrt((low ** 2).mean())))
    proc.kill()
    proc.wait()
    if not full:
        raise PlaybackError("This file could not be read.")
    out = np.zeros((2, BARS), np.float32)
    out[0, :len(full)], out[1, :len(bass)] = full, bass
    out /= max(float(out[0].max()), 1e-6)
    if keep:
        f.parent.mkdir(parents=True, exist_ok=True)
        np.save(f, out)
    return out


def remove_leftovers() -> None:
    """Temporary sound files from a run that did not end normally."""
    for p in Path(tempfile.gettempdir()).glob("cratedigger-*"):
        if p.suffix in (".pcm", ".wav") and time.time() - p.stat().st_mtime > 86400:
            p.unlink(missing_ok=True)
