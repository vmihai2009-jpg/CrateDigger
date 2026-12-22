"""Analyse a DJ set: find the tracks played in a mix.

Two independent sources are combined, so a set is covered even when one of them comes up empty:

  * Tracklist text. YouTube / SoundCloud / Mixcloud uploads often carry a tracklist in the description, the
    chapters or the comments ("12:34 Artist - Title"). It is read with yt-dlp (no download) and parsed here.
  * Listening. The set's audio is fetched to a temporary folder (or a local file is used), a short clip is cut
    every `step_s` seconds with ffmpeg, and each clip is identified with Shazam's public recognition service
    (through the `shazamio` library, no account). Consecutive clips that hit the same song become one entry.
    The temporary audio is deleted as soon as the analysis ends.

The result is a list of `SetTrack`s with the time each track starts, which the UI can turn into a normal
CrateDigger playlist (then searched and downloaded like an imported Spotify playlist).
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable

from rapidfuzz import fuzz

from . import deps
from .audio_analysis import FFMPEG, FFPROBE
from .genres import genre_folder_for
from .text import build_queries, norm

log = logging.getLogger(__name__)

Progress = Callable[[int, int, str], None]


class Cancelled(Exception):
    pass


@dataclass
class SetTrack:
    artist: str
    title: str
    start_s: float | None = None     # where the track starts in the set (None when the tracklist gave no time)
    label: str = ""
    album: str = ""
    isrc: str = ""
    genre: str = ""
    source: str = ""                 # "tracklist" | "listening" | "both"
    hits: int = 0                    # how many listened clips matched (more = more certain)
    link: str = ""                   # Shazam page for the track, when known

    @property
    def key(self) -> str:
        return f"{norm(self.artist)}|{norm(self.title)}"


@dataclass
class SetResult:
    name: str
    source: str                      # the link or file that was analysed
    duration_s: float | None
    tracks: list[SetTrack] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, indent=1)


# =========================================================================== tracklist text
_TS = r"\[?\(?(?P<ts>(?:\d{1,2}:)?\d{1,2}:\d{2})\)?\]?"
_NUM = r"(?P<num>\d{1,3})\s*[.)\]]"
_LINE_RE = re.compile(rf"^\s*(?:{_NUM}\s*)?(?:{_TS})?\s*[-–—|:.]?\s*(?P<rest>.+?)\s*$")
_SPLIT_RE = re.compile(r"\s+[-–—]\s+")
_ID_RE = re.compile(r"^\s*(id|unknown|\?+)\s*$", re.I)
_TRAILING_RE = re.compile(r"\s*[\[{]([^\]}]*)[\]}]\s*$")  # [Label] at the end of a line


def _ts_to_s(ts: str) -> float:
    parts = [int(p) for p in ts.split(":")]
    s = 0
    for p in parts:
        s = s * 60 + p
    return float(s)


def parse_tracklist(text: str) -> list[SetTrack]:
    """Pull "Artist - Title" lines out of free text (description, chapter list, comment).

    A line counts as a track when it has an " - " separator and either a timestamp or a track number in front,
    so ordinary sentences in a description are ignored. "ID - ID" placeholders are skipped."""
    out: list[SetTrack] = []
    for raw in (text or "").splitlines():
        m = _LINE_RE.match(raw)
        if not m or not (m.group("ts") or m.group("num")):
            continue
        rest = m.group("rest")
        label = ""
        lm = _TRAILING_RE.search(rest)
        if lm and _SPLIT_RE.search(rest[:lm.start()]):
            label = lm.group(1).strip()
            rest = rest[:lm.start()]
        bits = _SPLIT_RE.split(rest, maxsplit=1)
        if len(bits) != 2:
            continue
        artist, title = bits[0].strip(" \"'"), bits[1].strip(" \"'")
        if not artist or not title or (_ID_RE.match(artist) and _ID_RE.match(title)) or _ID_RE.match(title):
            continue
        if len(artist) > 120 or len(title) > 160 or "http" in rest.lower():
            continue
        out.append(SetTrack(artist=artist, title=title, label=label,
                            start_s=_ts_to_s(m.group("ts")) if m.group("ts") else None, source="tracklist"))
    return out


def best_tracklist(texts: list[str], min_tracks: int = 3) -> list[SetTrack]:
    """The longest tracklist found in any of the texts (description, chapters, each comment)."""
    best: list[SetTrack] = []
    for t in texts:
        tl = parse_tracklist(t)
        if len(tl) > len(best):
            best = tl
    return best if len(best) >= min_tracks else []


# =========================================================================== links (yt-dlp)
def _ydl(opts: dict):
    import yt_dlp  # made available by deps.ensure() in analyse_set
    base = {"quiet": True, "no_warnings": True, "noplaylist": True, "noprogress": True}
    base.update(opts)
    return yt_dlp.YoutubeDL(base)


def fetch_link_info(url: str, comments: bool = True) -> dict:
    """Title, duration and every text that may hold a tracklist. Nothing is downloaded."""
    opts: dict = {"skip_download": True}
    if comments:
        opts["getcomments"] = True
        opts["extractor_args"] = {"youtube": {"max_comments": ["300", "all", "0", "0"], "comment_sort": ["top"]}}
    with _ydl(opts) as y:
        info = y.extract_info(url, download=False)
    texts = [info.get("description") or ""]
    chapters = info.get("chapters") or []
    if chapters:
        texts.append("\n".join(f"{int(c.get('start_time') or 0) // 60}:{int(c.get('start_time') or 0) % 60:02d} "
                               f"{c.get('title', '')}" for c in chapters))
    for c in info.get("comments") or []:
        texts.append(c.get("text") or "")
    return {"title": info.get("title") or url, "duration": info.get("duration"), "texts": texts,
            "uploader": info.get("uploader") or ""}


def download_audio(url: str, folder: Path, progress: Progress | None = None,
                   stop: threading.Event | None = None) -> Path:
    def hook(d):
        if stop is not None and stop.is_set():
            raise Cancelled()
        if progress and d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            done = d.get("downloaded_bytes") or 0
            if total:
                progress(int(done), int(total), f"Fetching the set's audio… {done * 100 // total}%")

    opts = {"format": "bestaudio/best", "concurrent_fragment_downloads": 4, "outtmpl": str(folder / "set.%(ext)s"), "progress_hooks": [hook]}
    with _ydl(opts) as y:
        info = y.extract_info(url, download=True)
        path = Path(y.prepare_filename(info))
    if not path.exists():  # extension changed by the site
        found = sorted(folder.glob("set.*"))
        if not found:
            raise RuntimeError("The set's audio could not be fetched")
        path = found[0]
    return path


def audio_duration(path: Path) -> float | None:
    try:
        out = subprocess.run([FFPROBE, "-v", "error", "-show_entries", "format=duration", "-of", "json", str(path)],
                             capture_output=True, text=True, timeout=60)
        return float(json.loads(out.stdout)["format"]["duration"])
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        return None


BYTES_PER_S = 16000 * 2  # 16 kHz, mono, 16-bit


def decode_to_pcm(path: Path, out: Path, duration_s: float | None = None, progress: Progress | None = None,
                  stop: threading.Event | None = None) -> Path:
    """Decode the whole set once to raw 16 kHz mono samples.

    Cutting every clip straight from the downloaded file made ffmpeg seek into it again and again; in streamed
    YouTube audio a seek often means reading from the start, so each clip took longer than the last and long
    sets seemed to stall half way. One decode, then clips are just slices of this file."""
    cmd = [FFMPEG, "-v", "error", "-y", "-i", str(path), "-vn", "-ac", "1", "-ar", "16000", "-f", "s16le",
           "-progress", "pipe:1", "-nostats", str(out)]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        for line in proc.stdout:  # "-progress" prints key=value lines while decoding
            if stop is not None and stop.is_set():
                proc.kill()
                raise Cancelled()
            if progress and duration_s and line.startswith("out_time_us="):
                try:
                    done = int(line.split("=", 1)[1]) / 1e6
                except ValueError:
                    continue
                progress(int(done), int(duration_s), f"Preparing the audio… {min(99, int(done * 100 / duration_s))}%")
        proc.wait(timeout=60)
    finally:
        if proc.poll() is None:
            proc.kill()
    if proc.returncode != 0 or not out.exists() or out.stat().st_size < BYTES_PER_S:
        err = proc.stderr.read() if proc.stderr else ""
        raise RuntimeError(f"ffmpeg could not read the audio: {err[:300]}")
    return out


def pcm_clip(raw: Path, start_s: float, length_s: float) -> bytes:
    """A complete WAV file (with a proper header, which Shazam's decoder needs) cut from the decoded set."""
    import io
    import wave
    with open(raw, "rb") as fh:
        fh.seek(int(start_s) * BYTES_PER_S)
        frames = fh.read(int(length_s * BYTES_PER_S))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(frames)
    return buf.getvalue()


def cut_clip(path: Path, start_s: float, length_s: float) -> bytes:
    """One WAV clip straight from an audio file (handy for single lookups; set analysis uses decode_to_pcm)."""
    with tempfile.TemporaryDirectory(prefix="cratedigger-clip-") as tmp:
        clip = Path(tmp) / "clip.wav"
        out = subprocess.run([FFMPEG, "-v", "error", "-y", "-ss", f"{start_s:.1f}", "-t", f"{length_s:.1f}", "-i",
                              str(path), "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(clip)],
                             capture_output=True, timeout=120)
        if out.returncode != 0 or not clip.exists():
            raise RuntimeError(f"ffmpeg could not read the audio: {out.stderr.decode(errors='replace')[:300]}")
        return clip.read_bytes()


# =========================================================================== listening (Shazam)
def _from_shazam(res: dict) -> SetTrack | None:
    t = (res or {}).get("track")
    if not t:
        return None
    meta = {}
    for sec in t.get("sections") or []:
        for m in sec.get("metadata") or []:
            meta[(m.get("title") or "").lower()] = m.get("text") or ""
    return SetTrack(artist=t.get("subtitle") or "", title=t.get("title") or "", label=meta.get("label", ""),
                    album=meta.get("album", ""), isrc=t.get("isrc") or "",
                    genre=((t.get("genres") or {}).get("primary") or ""), link=t.get("url") or "",
                    source="listening", hits=1)


class RecognitionError(RuntimeError):
    """A clip could not be looked up at all (as opposed to "looked up, no match")."""


class ShazamRecognizer:
    """Identifies clips with Shazam. Several lookups run at once (that is what makes a long set quick), request
    starts are spaced out, every lookup has a time limit so one silent request can't stall the analysis, and
    "slow down" answers are retried with growing pauses."""

    def __init__(self, parallel: int = 4, spacing_s: float = 0.35, timeout_s: float = 25):
        from shazamio import Shazam  # made available by deps.ensure() in analyse_set
        self._shazam = Shazam()
        self._loop = asyncio.new_event_loop()
        self.parallel, self.spacing_s, self.timeout_s = parallel, spacing_s, timeout_s

    async def _one(self, wav: bytes, gate) -> SetTrack | None:
        try:  # made on this Mac; if this fails, retrying won't help
            signature = await asyncio.wait_for(
                self._shazam.core_recognizer.recognize_bytes(value=wav, options=None), self.timeout_s)
        except Exception as e:
            raise RecognitionError(f"could not prepare the audio sample: {e or type(e).__name__}") from e
        err: Exception | None = None
        for attempt in range(3):
            await gate()
            try:
                res = await asyncio.wait_for(self._shazam.send_recognize_request_v2(sig=signature), self.timeout_s)
                return _from_shazam(res)
            except Exception as e:  # timeout, network hiccup or "too many requests": wait and retry
                err = e
                log.info("Shazam lookup failed (attempt %d): %r", attempt + 1, e)
                await asyncio.sleep(3 * (attempt + 1))
        raise RecognitionError(f"Shazam did not answer: {err!r}")

    def recognize_many(self, clips, on_result, stop: threading.Event | None = None) -> None:
        """clips: iterable of (start_s, wav bytes) or (start_s, callable returning wav bytes).
        on_result(start_s, track or None, error or None) is called as each lookup finishes."""

        async def run():
            sem = asyncio.Semaphore(self.parallel)
            lock = asyncio.Lock()
            last = [0.0]

            async def gate():
                async with lock:
                    wait = self.spacing_s - (time.monotonic() - last[0])
                    if wait > 0:
                        await asyncio.sleep(wait)
                    last[0] = time.monotonic()

            async def job(t, wav):
                async with sem:
                    if stop is not None and stop.is_set():
                        return
                    try:
                        data = wav() if callable(wav) else wav
                        on_result(t, await self._one(data, gate), None)
                    except Exception as e:
                        on_result(t, None, e)

            await asyncio.gather(*(job(t, w) for t, w in clips))

        self._loop.run_until_complete(run())

    def recognize(self, wav: bytes) -> SetTrack | None:
        out: list = []
        self.recognize_many([(0, wav)], lambda t, tr, err: out.append((tr, err)))
        tr, err = out[0]
        if err:
            raise err
        return tr

    def close(self):
        try:
            self._loop.close()
        except Exception:
            pass


def merge_hits(hits: list[tuple[float, SetTrack | None]], gap_s: float = 400) -> list[SetTrack]:
    """Turn per-clip results into a tracklist: the same song heard in nearby clips is one entry, starting at its
    first clip. A song heard again much later (played twice) gets a second entry."""
    out: list[SetTrack] = []
    last_seen: dict[str, tuple[SetTrack, float]] = {}
    for t, tr in hits:
        if tr is None or not tr.title:
            continue
        prev = last_seen.get(tr.key)
        if prev and t - prev[1] <= gap_s:
            prev[0].hits += 1
            last_seen[tr.key] = (prev[0], t)
            continue
        tr.start_s = t
        tr.hits = 1
        out.append(tr)
        last_seen[tr.key] = (tr, t)
    return out


def combine(listened: list[SetTrack], tracklist: list[SetTrack]) -> list[SetTrack]:
    """Merge both sources. A tracklist line that matches a listened track marks it "both" (and fills its
    missing details); the rest of each list is kept. Sorted by start time, untimed tracklist lines last."""
    out = list(listened)
    for tl in tracklist:
        match = None
        for li in listened:
            a = fuzz.token_set_ratio(norm(tl.artist), norm(li.artist))
            b = fuzz.token_set_ratio(norm(tl.title), norm(li.title))
            if a >= 80 and b >= 80:
                match = li
                break
        if match:
            match.source = "both"
            match.label = match.label or tl.label
        else:
            out.append(tl)
    return sorted(out, key=lambda x: (x.start_s is None, x.start_s or 0))


# =========================================================================== the whole job
def analyse_set(source: str, *, listen: bool = True, read_text: bool = True, step_s: int = 60,
                clip_s: int = 12, progress: Progress | None = None, stop: threading.Event | None = None,
                recognizer=None, on_tracks: Callable[[list[SetTrack]], None] | None = None) -> SetResult:
    """`source` is a web link or a path to an audio file on this Mac. `on_tracks` receives the tracklist found so
    far each time a new track is recognised, so the screen can fill in while the set is analysed."""
    p = progress or (lambda i, n, msg="": None)
    is_file = Path(source).expanduser().exists()
    res = SetResult(name=Path(source).stem if is_file else source, source=source, duration_s=None)
    tracklist: list[SetTrack] = []

    def check():
        if stop is not None and stop.is_set():
            raise Cancelled()

    need = {}
    if not is_file:
        need["yt_dlp"] = "yt-dlp"
    if listen and recognizer is None:
        need["shazamio"] = "shazamio"
    if need:
        deps.ensure(need, progress=lambda msg: p(0, 0, msg))
    check()
    updated = False

    def with_fresh_yt_dlp(fn, *a, **kw):
        """Run a yt-dlp step; if it fails, get the newest yt-dlp once (sites change often) and try again."""
        nonlocal updated
        try:
            return fn(*a, **kw)
        except Cancelled:
            raise
        except Exception as e:
            if updated:
                raise
            updated = True
            log.info("yt-dlp failed (%s); updating it and retrying", e)
            p(0, 0, "Updating the link reader and trying again…")
            if not deps.update_yt_dlp():
                raise
            return fn(*a, **kw)

    if not is_file and read_text:
        p(0, 0, "Reading the description and comments…")
        try:
            info = with_fresh_yt_dlp(fetch_link_info, source)
            res.name, res.duration_s = info["title"], info.get("duration")
            tracklist = best_tracklist(info["texts"])
            if tracklist and on_tracks:
                on_tracks(list(tracklist))
            res.notes.append(f"Tracklist text: {len(tracklist)} tracks found" if tracklist
                             else "No tracklist in the description or comments")
        except Cancelled:
            raise
        except Exception as e:
            res.notes.append(f"Could not read the page: {e}")
            log.warning("set info failed for %s: %s", source, e)
    check()

    listened: list[SetTrack] = []
    if listen:
        tmp = Path(tempfile.mkdtemp(prefix="cratedigger-set-"))
        rec = None
        try:
            if is_file:
                audio = Path(source).expanduser()
            else:
                p(0, 0, "Fetching the set's audio…")
                audio = with_fresh_yt_dlp(download_audio, source, tmp, p, stop)
                if res.name == source:
                    res.name = audio.stem
            check()
            dur = audio_duration(audio) or res.duration_s
            raw = decode_to_pcm(audio, tmp / "set.pcm", dur, p, stop)
            dur = raw.stat().st_size / BYTES_PER_S
            res.duration_s = dur
            check()
            rec = recognizer or ShazamRecognizer()
            starts = list(range(int(min(30, dur / 2)), int(max(dur - clip_s, 1)), step_s))
            hits: dict[float, SetTrack | None] = {}
            state = {"done": 0, "errors": 0, "last_error": ""}
            lock = threading.Lock()
            abort = threading.Event()

            class _Halt:  # the user's Stop button, or "nothing works" above
                @staticmethod
                def is_set():
                    return abort.is_set() or (stop is not None and stop.is_set())

            def current() -> list[SetTrack]:
                return merge_hits([(t, SetTrack(**asdict(h)) if h else None) for t, h in sorted(hits.items())])

            def on_result(t, tr, err):
                with lock:
                    state["done"] += 1
                    hits[float(t)] = tr
                    if err is not None:
                        log.warning("sample at %ss failed: %s", t, err)
                        state["errors"] += 1
                        state["last_error"] = str(err)
                        if state["errors"] >= 5 and state["errors"] == state["done"]:
                            # nothing has worked yet: stop and say why instead of reporting "0 tracks"
                            state["fatal"] = True
                            abort.set()
                    found = current()
                p(state["done"], len(starts), f"Listening… {state['done']} of {len(starts)} samples checked "
                                              f"({len(found)} tracks so far)")
                if on_tracks and tr is not None:
                    on_tracks(combine(found, tracklist))

            p(0, len(starts), f"Listening… 0 of {len(starts)} samples checked")
            clips = [(t, (lambda t=t: pcm_clip(raw, t, clip_s))) for t in starts]
            if hasattr(rec, "recognize_many"):
                rec.recognize_many(clips, on_result, _Halt)
            else:  # simple recognisers (tests): one at a time
                for t, make in clips:
                    if _Halt.is_set():
                        break
                    try:
                        on_result(t, rec.recognize(make()), None)
                    except Exception as e:
                        on_result(t, None, e)
            if state.get("fatal"):
                raise RuntimeError(f"Listening is not working: {state['last_error']}")
            listened = current()
            p(len(starts), len(starts), "Done")
            if stop is not None and stop.is_set():  # stopped by the user: keep what was found so far
                res.notes.append(f"Stopped after {state['done']} of {len(starts)} samples")
            res.notes.append(f"Listening: {len(listened)} tracks recognised from {state['done']} samples"
                             + (f" ({state['errors']} samples could not be checked: {state['last_error']})"
                                if state["errors"] else ""))
        finally:
            if rec is not None and recognizer is None:
                rec.close()
            shutil.rmtree(tmp, ignore_errors=True)

    res.tracks = combine(listened, tracklist)
    return res


# =========================================================================== into CrateDigger
def add_to_playlist(db, settings, name: str, tracks: list[SetTrack]) -> tuple[int, int, int]:
    """Put these tracks in the playlist with this name, made if there is none (known tracks are reused). Returns (playlist id, added, reused)."""
    added = reused = 0
    with db.tx() as c:
        prev = c.execute("SELECT p.id, MAX(pt.position) FROM playlists p LEFT JOIN playlist_tracks pt ON "
                         "pt.playlist_id=p.id WHERE p.name=? GROUP BY p.id ORDER BY p.id LIMIT 1", (name,)).fetchone()
        pid = prev[0] if prev else c.execute("INSERT INTO playlists(name, source_path) VALUES (?,?)",
                                             (name, "set analysis")).lastrowid
        for pos, t in enumerate(tracks, start=0 if not prev or prev[1] is None else prev[1] + 1):
            existing = None
            if t.isrc:
                existing = c.execute("SELECT id FROM tracks WHERE isrc=?", (t.isrc,)).fetchone()
            if existing is None:
                for r in c.execute("SELECT id, artists, title FROM tracks WHERE lower(title)=lower(?)", (t.title,)):
                    if norm(r["artists"].replace(";", " ")) == norm(t.artist):
                        existing = r
                        break
            if existing:
                tid = existing[0]
                reused += 1
            else:
                artists = ";".join(a.strip() for a in re.split(r"\s*(?:,|&| x | feat\.? | ft\.? )\s*", t.artist,
                                                                  flags=re.I) if a.strip()) or t.artist
                tid = c.execute(
                    "INSERT INTO tracks(isrc, title, artists, album, label, genres, genre_folder, search_query, notes) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    (t.isrc or None, t.title, artists, t.album or None, t.label or None, t.genre or None,
                     genre_folder_for(t.genre or "", settings.genre_rules), build_queries(t.title, artists)[0],
                     f"From set: {name}")).lastrowid
                added += 1
            c.execute("INSERT OR IGNORE INTO playlist_tracks(playlist_id, track_id, position) VALUES (?,?,?)",
                      (pid, tid, pos))
    log.info("Set %s: playlist %s with %d new and %d known tracks", name, pid, added, reused)
    return pid, added, reused
