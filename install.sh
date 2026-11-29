#!/bin/bash
# CrateDigger installer for macOS. Installs everything CrateDigger needs, then CrateDigger itself:
#   Homebrew, Python 3.13, FFmpeg, ClamAV (+ virus signatures), Nicotine+, the CrateDigger app
#   in /Applications, and the CrateDigger Bridge plugin for Nicotine+.
#
# Run it in Terminal with:
#   /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/vmihai2009-jpg/CrateDigger/main/install.sh)"
#
# Safe to run again: anything already installed is kept, and CrateDigger is rebuilt at the newest release.
# Your CrateDigger database, settings and music library are never touched.
set -eo pipefail

REPO="vmihai2009-jpg/CrateDigger"

say()  { printf '\n\033[1;32m==> %s\033[0m\n' "$*"; }
note() { printf '\033[1;33m    %s\033[0m\n' "$*"; }
die()  { printf '\n\033[1;31mInstall stopped: %s\033[0m\n' "$*" >&2; exit 1; }

[ "$(uname -s)" = "Darwin" ] || die "this installer is for macOS only."
[ "$(id -u)" -ne 0 ] || die "please run it without 'sudo' (it asks for your password when it needs it)."

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

printf '\n\033[1mCrateDigger installer\033[0m\n'
echo "This takes about 10 to 20 minutes. Your Mac password may be asked for once or twice:"
echo "type it and press Return (nothing shows on screen while you type, that's normal)."

# --------------------------------------------------------------------------------------------- 1. Homebrew
for b in /opt/homebrew/bin/brew /usr/local/bin/brew; do
  if ! command -v brew >/dev/null 2>&1 && [ -x "$b" ]; then eval "$("$b" shellenv)"; fi
done
if command -v brew >/dev/null 2>&1; then
  say "Homebrew is already installed"
else
  say "Installing Homebrew (the standard Mac tool for installing the other parts)"
  echo "    Type your Mac password if asked:"
  sudo -v || die "your Mac password is needed to install Homebrew (your account must be an administrator)."
  NONINTERACTIVE=1 /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)" \
    || die "Homebrew could not be installed. Check your internet connection and run this again."
  for b in /opt/homebrew/bin/brew /usr/local/bin/brew; do
    if [ -x "$b" ]; then eval "$("$b" shellenv)"; break; fi
  done
  command -v brew >/dev/null 2>&1 || die "Homebrew was installed but can't be found. Close Terminal, open it again and re-run."
fi
# Make Homebrew available in every new Terminal window too.
BREW_LINE="eval \"\$($(command -v brew) shellenv)\""
if ! grep -qs "brew shellenv" "$HOME/.zprofile"; then
  echo "$BREW_LINE" >> "$HOME/.zprofile"
fi

# --------------------------------------------------------------------------------------- 2. Tools CrateDigger uses
say "Installing Python, FFmpeg (audio analysis) and ClamAV (virus scanner)"
brew install python@3.13 ffmpeg clamav || die "Homebrew could not install Python/FFmpeg/ClamAV."

CLAM_ETC="$(brew --prefix)/etc/clamav"
if [ ! -f "$CLAM_ETC/freshclam.conf" ] && [ -f "$CLAM_ETC/freshclam.conf.sample" ]; then
  sed 's/^Example/#Example/' "$CLAM_ETC/freshclam.conf.sample" > "$CLAM_ETC/freshclam.conf"
fi
say "Downloading the latest virus signatures"
freshclam || note "Couldn't download virus signatures right now. CrateDigger's Dashboard will remind you; run 'freshclam' in Terminal later."

# ------------------------------------------------------------------------------------------------- 3. Nicotine+
NICO_APP="/Applications/Nicotine+.app"
if [ -d "$NICO_APP" ]; then
  say "Nicotine+ is already installed"
else
  say "Installing Nicotine+ (the Soulseek app CrateDigger works through)"
  if ! brew install --cask nicotine-plus; then
    note "Homebrew couldn't install Nicotine+; downloading it from the Nicotine+ website instead."
    case "$(uname -m)" in arm64) ARCH="arm64" ;; *) ARCH="x86_64" ;; esac
    URLS="$(curl -fsSL https://api.github.com/repos/nicotine-plus/nicotine-plus/releases/latest \
            | grep -o '"browser_download_url": *"[^"]*"' | sed 's/.*"\(https[^"]*\)"/\1/' | grep -i 'macos' | grep -i '\.dmg$' || true)"
    DMG_URL="$(echo "$URLS" | grep -i "$ARCH" | head -1)"
    [ -n "$DMG_URL" ] || DMG_URL="$(echo "$URLS" | head -1)"
    [ -n "$DMG_URL" ] || die "couldn't find the Nicotine+ download. Install it from https://nicotine-plus.org and run this again."
    curl -fL --progress-bar -o "$TMP/nicotine.dmg" "$DMG_URL" || die "the Nicotine+ download failed."
    hdiutil attach -nobrowse -quiet -mountpoint "$TMP/nicotine-dmg" "$TMP/nicotine.dmg" || die "couldn't open the Nicotine+ download."
    SRC_APP="$(ls -d "$TMP/nicotine-dmg"/*.app | head -1)"
    ditto "$SRC_APP" "$NICO_APP"
    hdiutil detach -quiet "$TMP/nicotine-dmg" || true
  fi
  # Nicotine+ isn't notarised by Apple, so macOS would refuse to open it the first time. You chose to install it,
  # so mark it as allowed.
  xattr -dr com.apple.quarantine "$NICO_APP" 2>/dev/null || true
fi

# ------------------------------------------------------------------------------------------------ 4. CrateDigger
say "Downloading CrateDigger"
TAG="$(curl -fsSL "https://api.github.com/repos/$REPO/releases/latest" 2>/dev/null \
       | grep -o '"tag_name": *"[^"]*"' | sed 's/.*"\([^"]*\)"$/\1/' || true)"
if [ -n "$TAG" ]; then
  SRC_URL="https://github.com/$REPO/archive/refs/tags/$TAG.tar.gz"
  echo "    Version $TAG"
else
  SRC_URL="https://github.com/$REPO/archive/refs/heads/main.tar.gz"
  echo "    Latest code from the main branch"
fi
mkdir -p "$TMP/src"
curl -fsSL "$SRC_URL" | tar -xz -C "$TMP/src" --strip-components 1 || die "the CrateDigger download failed."

say "Building CrateDigger and putting it in Applications (a few minutes)"
( cd "$TMP/src" && /bin/zsh scripts/build_app.sh --install ) || die "building CrateDigger failed (see the messages above)."

# ------------------------------------------------------------------------------------- 5. Nicotine+ bridge plugin
say "Adding the CrateDigger Bridge plugin to Nicotine+"
PLUGIN_DIR="$HOME/.local/share/nicotine/plugins"
mkdir -p "$PLUGIN_DIR"
rm -rf "$PLUGIN_DIR/cratedigger_bridge"
ditto "$TMP/src/nicotine_plugin/cratedigger_bridge" "$PLUGIN_DIR/cratedigger_bridge"

# ------------------------------------------------------------------------------------------------------- Done
say "All done!"
cat <<'DONE'

    CrateDigger and Nicotine+ are now in your Applications folder. Two last steps, one time only:

      1. In Nicotine+, log in (or create a free Soulseek account when it asks).
      2. In Nicotine+, open Preferences > Plugins, tick "CrateDigger Bridge", and close the window.

    Then use CrateDigger. The dot on its Dashboard turns green when it can talk to Nicotine+.

DONE
open "$NICO_APP" 2>/dev/null || true
open "/Applications/CrateDigger.app" 2>/dev/null || true
