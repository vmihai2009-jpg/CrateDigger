"""30-second official previews for songs without a file, from Deezer or else Apple's iTunes catalogue.

Both services answer without an account. The song's name is sent to them only when the user presses Play. Preview links
expire, so they are never stored. A preview of another version is worse than none (it is what a file is compared with),
so a hit must be the same recording (ISRC), or agree on artist, title, version words and length.
"""
from __future__ import annotations

import json
import logging
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, urlencode, urlparse

from rapidfuzz import fuzz

from .. import __version__
from .text import base_title, norm, remixer_from, split_artists, version_descriptor, version_kind
from .updater import _ssl_context

log = logging.getLogger(__name__)
MAX_CLIP = 8 * 1024 * 1024
LENGTH_TOLERANCE_S = 5
CLIP_HOSTS = ("dzcdn.net", "deezer.com", "apple.com", "mzstatic.com")  # where the two services keep their clips
PLAIN = {"", "original", "remaster", "clean"}
_NOISE = re.compile(r"\b(original|remaster(ed)?|clean|explicit|mono|stereo|\d{4})\b")


class PreviewError(Exception):
    """The preview services could not be reached."""


@dataclass
class Preview:
    url: str
    service: str        # "Deezer" | "Apple Music"
    artist: str
    title: str


def _get(url: str, limit: int = 2 * 1024 * 1024) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": f"CrateDigger/{__version__}"})
    with urllib.request.urlopen(req, timeout=12, context=_ssl_context()) as r:
        data = r.read(limit + 1)
    if len(data) > limit:
        raise PreviewError("the answer was larger than expected")
    return data


def _numbers(title: str) -> list[str]:
    """Part 1 is not Part 2, and II is not III."""
    return re.findall(r"\b(?:\d+|i{1,3}|iv|vi{0,3}|ix|x)\b", norm(base_title(title)))


def _same_version(track, title: str, seconds: float | None) -> bool:
    length = (track["duration_ms"] or 0) / 1000
    return _version(track["title"]) == _version(title) and _numbers(track["title"]) == _numbers(title) and (
        not (length and seconds) or abs(length - seconds) <= LENGTH_TOLERANCE_S)


def _version(title: str) -> tuple[str, str]:
    """What sets this version apart: its kind and the remixer or mix name."""
    desc = version_descriptor(title)
    kind = version_kind(desc)
    return "" if kind in PLAIN else kind, " ".join(_NOISE.sub("", remixer_from(desc)).split())


def same_recording(track, artist: str, title: str, seconds: float | None) -> bool:
    ours = [norm(a) for a in split_artists(track["artists"])]
    theirs = norm(artist)
    if not ours or not any(a and re.search(rf"(?<!\w){re.escape(a)}(?!\w)", theirs) for a in ours):
        return False
    return fuzz.ratio(norm(base_title(track["title"])), norm(base_title(title))) >= 92 and _same_version(track, title, seconds)


def _deezer(track) -> Preview | None:
    def answer(path: str) -> dict:
        d = json.loads(_get("https://api.deezer.com/" + path))
        return {} if d.get("error") else d

    def hit(d) -> Preview | None:
        artist = ", ".join(c["name"] for c in d.get("contributors") or []) or (d.get("artist") or {}).get("name", "")
        return Preview(d["preview"], "Deezer", artist, d.get("title", "")) if d.get("preview") else None
    if track["isrc"] and (d := answer("track/isrc:" + quote(track["isrc"], safe=""))) and (p := hit(d)) and \
            _same_version(track, p.title, d.get("duration")):
        return p
    # plain words: the documented artist:"…" track:"…" form finds nothing (tried December 2026)
    q = f'{split_artists(track["artists"])[0]} {base_title(track["title"])}'
    for d in answer("search?" + urlencode({"q": q, "limit": 25})).get("data") or []:
        p = hit(d)
        if p and same_recording(track, p.artist, p.title, d.get("duration")):
            return p
    return None


def _apple(track) -> Preview | None:
    q = f'{split_artists(track["artists"])[0]} {base_title(track["title"])}'
    url = "https://itunes.apple.com/search?" + urlencode({"term": q, "media": "music", "entity": "song", "limit": 25})
    for d in json.loads(_get(url)).get("results") or []:
        if d.get("previewUrl") and same_recording(track, d.get("artistName", ""), d.get("trackName", ""),
                                                  (d.get("trackTimeMillis") or 0) / 1000):
            return Preview(d["previewUrl"], "Apple Music", d["artistName"], d["trackName"])
    return None


def find(track) -> Preview | None:
    """None: neither service has this recording. PreviewError: nothing found, and not both could be asked."""
    failed = []
    if not split_artists(track["artists"] or ""):
        return None
    for service in (_deezer, _apple):
        try:
            if p := service(track):
                return p
        except (OSError, ValueError, KeyError, TypeError, PreviewError) as e:  # URLError and timeouts are OSErrors
            log.info("preview lookup (%s) failed: %s", service.__name__, e)
            failed.append(e)
    if len(failed) == 2:
        raise PreviewError("Could not reach Deezer or Apple for a preview. Check the internet connection.")
    if failed:                          # Apple refuses for a while after about 20 questions a minute
        raise PreviewError("No preview found yet: one of the two services did not answer. Try again in a minute.")
    return None


def download(p: Preview, folder: Path, name: str) -> Path:
    u = urlparse(p.url)
    if u.scheme != "https" or not any(u.hostname == h or (u.hostname or "").endswith("." + h) for h in CLIP_HOSTS):
        raise PreviewError("The preview is at an address CrateDigger does not know.")
    try:
        data = _get(p.url, MAX_CLIP)
    except OSError as e:
        raise PreviewError(f"The preview could not be fetched ({e}).")
    out = folder / f"{name}{Path(u.path).suffix[:5] or '.mp3'}"
    out.write_bytes(data)
    return out
