#!/usr/bin/env bash
# Install Codex auto-resume: a background service that resumes Codex sessions stopped by a usage limit.
# Linux (systemd --user) and macOS (launchd). Re-run any time to update: the previous copy is backed up.
set -euo pipefail
umask 077

usage() {
  cat <<'EOF'
Usage: ./install.sh [options]

  --resume-closed         also resume Codex chats that no client (terminal, VS Code) has open
  --since YYYY-MM-DD      only usage limits hit from this date (default: today)
  --telegram-config PATH  send notices through this agent-telegram-bridge config
                          (default: the only ~/.local/state/codex-telegram/bot-*/config.json, if any)
  --no-telegram           no Telegram notices
  --skill-only            copy the skill and run the tests, do not install the service
  --no-tests              skip the unit tests
  -h, --help              show this help
EOF
}

RESUME_CLOSED=0 SINCE="" TELEGRAM="" NO_TELEGRAM=0 SKILL_ONLY=0 TESTS=1
while [ $# -gt 0 ]; do
  case "$1" in
    --resume-closed) RESUME_CLOSED=1; shift ;;
    --since) SINCE="${2:?--since needs a date}"; shift 2 ;;
    --telegram-config) TELEGRAM="${2:?--telegram-config needs a path}"; shift 2 ;;
    --no-telegram) NO_TELEGRAM=1; shift ;;
    --skill-only) SKILL_ONLY=1; shift ;;
    --no-tests) TESTS=0; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

say() { printf '\n==> %s\n' "$*"; }
die() { printf 'Error: %s\n' "$*" >&2; exit 1; }

REPO="$(cd "$(dirname "$0")" && pwd)"
AUTORESUME_CODEX_HOME="${CODEX_HOME:-$HOME/.codex}"
DEST="$AUTORESUME_CODEX_HOME/skills/codex-autoresume"

case "$(uname -s)" in
  Linux) command -v systemctl >/dev/null || die "systemd is required on Linux (systemctl --user)" ;;
  Darwin) command -v launchctl >/dev/null || die "launchctl not found" ;;
  *) die "Only Linux and macOS are supported" ;;
esac

# Python 3.10+ (macOS ships 3.9: install a newer one, e.g. `brew install python@3.12`).
PY=""
for candidate in python3.13 python3.12 python3.11 python3.10 python3 /opt/homebrew/bin/python3 /usr/local/bin/python3; do
  if command -v "$candidate" >/dev/null 2>&1 &&
     "$candidate" -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>/dev/null; then
    PY="$(command -v "$candidate")"; break
  fi
done
[ -n "$PY" ] || die "Python 3.10+ not found (macOS: brew install python@3.12)"
say "Python: $PY ($("$PY" -c 'import platform; print(platform.python_version())'))"

if [ "$SKILL_ONLY" = 0 ] && [ ! -x "$AUTORESUME_CODEX_HOME/packages/app-server-daemon/current/bin/codex" ] && ! command -v codex >/dev/null; then
  die "Codex CLI not found (https://github.com/openai/codex)"
fi

if [ "$SKILL_ONLY" = 0 ]; then
  SINCE="${SINCE:-$(date +%Y-%m-%d)}"
  "$PY" -c 'import datetime, sys; datetime.date.fromisoformat(sys.argv[1])' "$SINCE" 2>/dev/null || die "Invalid --since date: expected YYYY-MM-DD"
  if [ "$NO_TELEGRAM" = 0 ]; then
    if [ -z "$TELEGRAM" ]; then
      FOUND="$(ls "$HOME"/.local/state/codex-telegram/bot-*/config.json 2>/dev/null || true)"
      if [ -n "$FOUND" ] && [ "$(printf '%s\n' "$FOUND" | wc -l | tr -d ' ')" = 1 ]; then TELEGRAM="$FOUND"; fi
    fi
    if [ -n "$TELEGRAM" ]; then
      [ -f "$TELEGRAM" ] || die "$TELEGRAM not found"
    fi
  fi
fi

# Check the candidate source before touching the installed skill. Explicit failure handling is
# required: Bash 3.2 can ignore errexit for a failing pipeline inside a subshell.
if [ "$TESTS" = 1 ]; then
  say "Testing the candidate version before installation"
  (cd "$REPO/codex/skills/codex-autoresume/scripts" && "$PY" -m unittest -q test_autoresume test_appserver) || die "Auto-resume tests failed; installed files unchanged"
fi

# The backup lives outside the skills folder: a copy inside it would be loaded as a duplicate skill.
say "Installing the skill"
if [ -d "$DEST" ]; then
  BACKUP="$HOME/.local/state/codex-autoresume/backups/$(date +%Y%m%d-%H%M%S)"
  mkdir -p "$BACKUP"
  cp -R "$DEST" "$BACKUP/"
  rm -rf "$DEST"
  echo "   previous version saved in $BACKUP"
fi
mkdir -p "$DEST"
cp -R "$REPO/codex/skills/codex-autoresume/." "$DEST/"
find "$DEST" -name __pycache__ -type d -prune -exec rm -rf {} +
echo "   $DEST"

# The command: ~/.local/bin/codex-autoresume runs the skill with the Python chosen above.
LAUNCHER_DIR="$HOME/.local/bin"
mkdir -p "$LAUNCHER_DIR"
ln -sf "$PY" "$DEST/bin/python3"
ln -sf "$DEST/bin/codex-autoresume" "$LAUNCHER_DIR/codex-autoresume"
echo "   command: $LAUNCHER_DIR/codex-autoresume (codex-autoresume --list)"
case ":$PATH:" in *":$LAUNCHER_DIR:"*) ;; *) echo "   note: $LAUNCHER_DIR is not in PATH" ;; esac

[ "$SKILL_ONLY" = 1 ] && { say "Done (skill only)"; exit 0; }

set -- --since "$SINCE"
[ "$RESUME_CLOSED" = 1 ] && set -- "$@" --resume-closed
if [ "$NO_TELEGRAM" = 0 ] && [ -n "$TELEGRAM" ]; then
  set -- "$@" --telegram-config "$TELEGRAM"
fi

say "Installing the service"
"$PY" "$DEST/scripts/autoresume.py" install "$@"

say "Done"
if [ -n "$TELEGRAM" ] && [ "$NO_TELEGRAM" = 0 ]; then
  echo "Notices go to Telegram through $TELEGRAM"
else
  echo "No Telegram notices (install agent-telegram-bridge, then re-run this script, to get them)."
fi
echo "Auto-resumes: codex-autoresume --list (switch them on or off), codex-autoresume status"
