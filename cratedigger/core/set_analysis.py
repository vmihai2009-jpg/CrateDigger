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

    opts = {"format": "bestaudio/best", "outtmpl": str(folder / "set.%(ext)s"), "progress_hooks": [hook]}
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


def cut_clip(path: Path, start_s: float, length_s: float) -> bytes:
    """A mono 16 kHz WAV clip of the set, as bytes.

    Written to a temporary file rather than piped: a piped WAV has no length in its header, and Shazam's decoder
    then rejects it ("unexpected end of file"), which made every clip come back unrecognised."""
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
    """Identifies one clip at a time. Paces requests and backs off when the service asks to slow down."""

    def __init__(self, pause_s: float = 1.2):
        from shazamio import Shazam  # made available by deps.ensure() in analyse_set
        self._shazam = Shazam()
        self._loop = asyncio.new_event_loop()
        self.pause_s = pause_s
        self._last = 0.0

    def _signature(self, wav: bytes):
        async def sig():
            return await self._shazam.core_recognizer.recognize_bytes(value=wav, options=None)
        return self._loop.run_until_complete(sig())

    def recognize(self, wav: bytes) -> SetTrack | None:
        try:  # made on this Mac; if this fails, retrying won't help
            signature = self._signature(wav)
        except Exception as e:
            raise RecognitionError(f"could not prepare the audio sample: {e}") from e
        err: Exception | None = None
        for attempt in range(3):
            wait = self.pause_s - (time.monotonic() - self._last)
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
            try:
                res = self._loop.run_until_complete(self._shazam.send_recognize_request_v2(sig=signature))
                return _from_shazam(res)
            except Exception as e:  # network hiccup or "too many requests": wait and retry
                err = e
                log.info("Shazam lookup failed (attempt %d): %s", attempt + 1, e)
                time.sleep(4 * (attempt + 1))
        raise RecognitionError(f"Shazam did not answer: {err}")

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
                recognizer=None) -> SetResult:
    """`source` is a web link or a path to an audio file on this Mac."""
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
            if not dur:
                raise RuntimeError("Could not tell how long the set is")
            res.duration_s = dur
            rec = recognizer or ShazamRecognizer()
            starts = list(range(int(min(30, dur / 2)), int(max(dur - clip_s, 1)), step_s))
            hits: list[tuple[float, SetTrack | None]] = []
            found = failures = errors = 0
            last_error = ""
            for i, t in enumerate(starts):
                check()
                p(i, len(starts), f"Listening at {int(t) // 3600}:{int(t) % 3600 // 60:02d}:{int(t) % 60:02d} "
                                  f"({found} tracks so far)")
                try:
                    tr = rec.recognize(cut_clip(audio, t, clip_s))
                    failures = 0
                except RuntimeError as e:
                    log.warning("clip at %ss failed: %s", t, e)
                    tr = None
                    failures += 1
                    errors += 1
                    last_error = str(e)
                    if failures >= 5 and errors == i + 1:  # nothing has worked yet: say why instead of "0 tracks"
                        raise RuntimeError(f"Listening is not working: {last_error}")
                hits.append((float(t), tr))
                found = len({h.key for _, h in hits if h is not None})
            listened = merge_hits(hits)
            p(len(starts), len(starts), "Done")
            res.notes.append(f"Listening: {len(listened)} tracks recognised from {len(starts)} samples"
                             + (f" ({errors} samples could not be checked: {last_error})" if errors else ""))
        finally:
            if rec is not None and recognizer is None:
                rec.close()
            shutil.rmtree(tmp, ignore_errors=True)

    res.tracks = combine(listened, tracklist)
    return res


# =========================================================================== into CrateDigger
def add_to_playlist(db, settings, name: str, tracks: list[SetTrack]) -> tuple[int, int, int]:
    """Create a playlist holding these tracks (known tracks are reused). Returns (playlist id, added, reused)."""
    added = reused = 0
    with db.tx() as c:
        pid = c.execute("INSERT INTO playlists(name, source_path) VALUES (?,?)", (name, "set analysis")).lastrowid
        for pos, t in enumerate(tracks):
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
