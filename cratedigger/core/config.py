"""Paths and user settings.

Everything CrateDigger writes lives in one of two places:
  * APP_DIR      ~/Library/Application Support/CrateDigger  (database, logs, bridge spool)
  * library_root ~/Music/CrateDigger by default             (approved files, in <playlist>/<download date>)
                 with _Rekordbox (the rekordbox XML + M3U8 playlists) and _Reports inside
Source files (your existing collection, Nicotine+ downloads) are only ever read.
"""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path

HOME = Path.home()
APP_DIR = Path(os.environ.get("CRATEDIGGER_HOME", HOME / "Library" / "Application Support" / "CrateDigger"))
DB_PATH = APP_DIR / "cratedigger.sqlite3"
LOG_DIR = APP_DIR / "logs"
BRIDGE_DIR = APP_DIR / "bridge"
INBOX_DIR = APP_DIR / "inbox"          # other apps (Minapp) drop playlist CSVs here; they are imported automatically
SETTINGS_PATH = APP_DIR / "settings.json"

NICOTINE_DATA = HOME / ".local" / "share" / "nicotine"
NICOTINE_PLUGIN_DIR = NICOTINE_DATA / "plugins"
NICOTINE_DOWNLOADS = NICOTINE_DATA / "downloads"

# Genre folders, checked in order: the first rule whose keywords match one of the
# track's Spotify genres wins. Edit in settings.json to taste.
_RULES_UNTIL_0_4_9: list[list] = [
    ["Drum and Bass", ["drum and bass", "liquid funk", "neurofunk", "jump up", "dnb"]],
    ["Jungle", ["jungle", "ragga jungle"]],
    ["UK Garage", ["uk garage", "speed garage", "2-step", "bassline", "future garage"]],
    ["Dubstep", ["dubstep", "dub", "riddim", "deep dubstep"]],
    ["Breakbeat", ["breakbeat", "breaks", "big beat", "miami bass", "uk funky"]],
    ["Electro", ["electro", "electro house", "electroclash"]],
    ["Techno", ["techno", "dub techno", "minimal techno", "hard techno"]],
    ["House", ["house", "deep house", "tech house", "disco house"]],
]
DEFAULT_GENRE_RULES: list[list] = _RULES_UNTIL_0_4_9 + [
    ["Hardcore", ["hardcore", "gabber", "happy hardcore", "frenchcore", "hardstyle"]],
    ["Trance", ["trance", "progressive trance", "psytrance"]],
    ["Hip-Hop", ["hip hop", "hip-hop", "rap", "trap", "drill", "grime", "boom bap"]],
    ["R&B and Soul", ["r&b", "rnb", "soul", "neo soul", "motown"]],
    ["Disco and Funk", ["disco", "nu disco", "funk", "boogie", "italo disco"]],
    ["Reggae", ["reggae", "dancehall", "ska", "roots reggae", "rocksteady"]],
    ["Latin", ["latin", "reggaeton", "salsa", "cumbia", "bachata", "baile funk", "funk carioca"]],
    ["Ambient", ["ambient", "downtempo", "drone", "chillout", "trip hop"]],
    ["Rock", ["rock", "metal", "punk", "indie rock", "post-punk", "post-hardcore", "hardcore punk", "grunge"]],
    ["Pop", ["pop", "dance pop", "electropop", "synthpop", "indie pop"]],
    ["Electronic", ["electronic", "electronica", "edm", "idm", "indie dance"]],
]


@dataclass
class Settings:
    library_root: str = str(HOME / "Music" / "CrateDigger")
    watch_folders: list[str] = field(default_factory=lambda: [str(NICOTINE_DOWNLOADS)])
    existing_collection: list[str] = field(default_factory=list)  # read-only duplicate check
    search_interval_s: float = 6.0       # min gap between searches sent to Soulseek (avoid flooding)
    search_window_s: float = 30.0        # how long results are collected per search
    max_results_per_track: int = 200
    duration_tolerance_s: float = 6.0
    min_match_score: int = 55            # below this a candidate is hidden by default
    genre_rules: list[list] = field(default_factory=lambda: [list(r) for r in DEFAULT_GENRE_RULES])
    filename_pattern: str = "{artist} - {title}"
    previous_library_roots: list[str] = field(default_factory=list)  # files approved there stay editable
    rekordbox_folder_path: list[str] = field(default_factory=lambda: ["CrateDigger"])  # where playlists sit in the XML
    playlist_export_root: str = str(HOME / "Tracks")  # only read: playlist copies made before 0.4.9
    # Automatic approval of the best match (off by default). Enabling it in Settings requires choosing a
    # standing authorisation basis, which is recorded on every file it downloads.
    auto_approve_best: bool = False
    auto_basis: str = ""
    auto_note: str = ""
    auto_min_score: int = 90
    # Updates: check GitHub Releases at start-up; a version the user chose to skip is not offered again.
    check_updates: bool = True
    skipped_update: str = ""
    online_previews: bool = True         # play 30-second previews of songs without a file (asks Deezer, then Apple)
    volume: float = 1.0
    rules_extended = False  # set by load() when the genre rules just grew (not saved: no type annotation)

    @classmethod
    def load(cls) -> "Settings":
        s = cls()
        if SETTINGS_PATH.exists():
            try:
                data = json.loads(SETTINGS_PATH.read_text("utf-8"))
                for k, v in data.items():
                    if hasattr(s, k):
                        setattr(s, k, v)
                if s.genre_rules == _RULES_UNTIL_0_4_9:  # never edited: take the longer list
                    s.genre_rules = [list(r) for r in DEFAULT_GENRE_RULES]
                    s.rules_extended = True
                if "rekordbox_folder_path" not in data and (Path(s.playlist_export_root) / "CrateDigger_rekordbox.xml").exists():
                    s.rekordbox_folder_path = ["mihai", "Tracks"]  # the default until 0.4.8: keep the playlists in place
            except (OSError, ValueError):
                pass
        return s

    def save(self) -> None:
        APP_DIR.mkdir(parents=True, exist_ok=True)
        tmp = SETTINGS_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(self), indent=2), "utf-8")
        tmp.replace(SETTINGS_PATH)


def library_roots(settings) -> list[Path]:
    """The library folder, and the ones used before it."""
    return [Path(r).expanduser().resolve() for r in (settings.library_root, *settings.previous_library_roots) if r]


def ensure_dirs() -> None:
    for d in (APP_DIR, LOG_DIR, INBOX_DIR, BRIDGE_DIR / "requests", BRIDGE_DIR / "results"):
        d.mkdir(parents=True, exist_ok=True)
