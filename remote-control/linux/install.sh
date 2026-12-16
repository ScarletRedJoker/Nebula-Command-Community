#!/usr/bin/env bash
# Install the Claude Code Remote Control server (with Chrome) as a systemd --user service, so it
# starts with your desktop session and stays up. Run it as yourself, not with sudo.
#
#   ./install.sh                         # check, install, enable, start (folder ~/ClaudeRemote)
#   ./install.sh --folder DIR --name "My desktop"
#   ./install.sh --check                 # checks only, changes nothing
#   ./install.sh --uninstall             # stop, disable, remove the service
#
# --folder is where Claude works (created if missing; not your home folder). If it is a git repo
# with a commit, each session gets its own worktree; otherwise sessions share the folder.
# --name is the session title (default: this computer's name). CLAUDE_BIN overrides where claude is.
set -euo pipefail

UNIT=claude-remote-control.service
MIN_VERSION=2.1.273   # --chrome on `claude remote-control`
SYSTEMCTL="${SYSTEMCTL:-systemctl}"
JOURNALCTL="${JOURNALCTL:-journalctl}"
SYSTEMD_ANALYZE="${SYSTEMD_ANALYZE:-systemd-analyze}"
WAIT_SECS="${WAIT_SECS:-25}"

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
template="$here/$UNIT.in"
unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
unit_path="$unit_dir/$UNIT"
env_dir="$HOME/.config/claude-remote-control"
env_path="$env_dir/env"

mode=install
folder="$HOME/ClaudeRemote"
name="$(hostname 2>/dev/null || echo desktop)"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --check) mode=check ;;
    --uninstall) mode=uninstall ;;
    --folder) [[ $# -ge 2 ]] || { echo "--folder needs a path" >&2; exit 2; }; folder="$2"; shift ;;
    --name) [[ $# -ge 2 ]] || { echo "--name needs a value" >&2; exit 2; }; name="$2"; shift ;;
    -h|--help) sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown argument: $1 (see --help)" >&2; exit 2 ;;
  esac
  shift
done

problems=0
say()  { printf '%s\n' "$*"; }
good() { printf '  ok    %s\n' "$*"; }
warn() { printf '  WARN  %s\n' "$*"; }
bad()  { printf '  FAIL  %s\n' "$*"; problems=$((problems + 1)); }

if [[ $EUID -eq 0 ]]; then
  echo "Run this as your own user, not root: it installs a --user service." >&2
  exit 2
fi

if [[ $mode == uninstall ]]; then
  "$SYSTEMCTL" --user disable --now "$UNIT" 2>/dev/null || true
  rm -f "$unit_path" "$env_path"
  rmdir "$env_dir" 2>/dev/null || true
  "$SYSTEMCTL" --user daemon-reload
  say "Removed $UNIT. Your work folder was left as it is. Sessions it served can still be"
  say "brought back for about 4 hours with:  cd <folder> && claude remote-control --continue"
  exit 0
fi

say "Checks"

# 1. The folder the server works in, and the session name.
if [[ "$name" == *[\"\\]* || "$name" == *$'\n'* || -z "$name" ]]; then
  bad "the session name can't be empty or hold quotes, backslashes or line breaks"; exit 1
fi
if [[ $mode == install ]]; then mkdir -p "$folder"; fi
if [[ ! -d "$folder" ]]; then
  warn "folder $folder doesn't exist yet; the install creates it"
  folder_ok=no
else
  folder="$(cd "$folder" && pwd -P)"
  folder_ok=yes
fi
if [[ "$folder" == *$'\n'* || "$folder" == *'|'* || "$folder" == *'%'* ]]; then
  bad "folder path has a character a unit file can't hold: $folder"; exit 1
fi
spawn=same-dir
if [[ $folder_ok == yes ]]; then
  if [[ "$folder" == "$(cd "$HOME" && pwd -P)" ]]; then
    bad "the folder is your home directory; Remote Control never saves trust there, so pick another"
  else
    good "folder $folder"
  fi
  if git -C "$folder" rev-parse --verify -q HEAD >/dev/null 2>&1; then
    spawn=worktree
    good "git repo with a commit: each session gets its own worktree"
    if ! git -C "$folder" check-ignore -q .claude/worktrees/x 2>/dev/null; then
      warn ".claude/worktrees/ is not git-ignored here; session worktrees will show as untracked"
    fi
  else
    good "not a git repo with a commit: sessions share the folder"
  fi
fi
good "session name \"$name\""
# 2. The claude binary and its version.
claude_bin="${CLAUDE_BIN:-}"
if [[ -z "$claude_bin" ]]; then
  claude_bin="$(command -v claude 2>/dev/null || true)"
fi
for c in "$HOME/.local/bin/claude" "$HOME/.claude/local/claude"; do
  [[ -n "$claude_bin" ]] && break
  [[ -x "$c" ]] && claude_bin="$c"
done
if [[ -z "$claude_bin" || ! -x "$claude_bin" ]]; then
  bad "claude not found on PATH or in ~/.local/bin; install Claude Code or set CLAUDE_BIN"
  exit 1
fi
if [[ "$claude_bin" != /* ]]; then claude_bin="$(cd "$(dirname "$claude_bin")" && pwd -P)/$(basename "$claude_bin")"; fi
if [[ "$claude_bin" == *$'\n'* || "$claude_bin" == *'|'* || "$claude_bin" == *'%'* ]]; then
  bad "claude path has a character a unit file can't hold: $claude_bin"; exit 1
fi
version="$("$claude_bin" --version 2>/dev/null | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | head -1 || true)"
if [[ -z "$version" ]]; then
  bad "could not read the version from: $claude_bin --version"
elif [[ "$(printf '%s\n%s\n' "$MIN_VERSION" "$version" | sort -V | head -1)" != "$MIN_VERSION" ]]; then
  bad "claude $version is older than $MIN_VERSION, which --chrome needs; run: claude update"
else
  good "claude $version at $claude_bin"
fi

# 3. Sign-in. Remote Control and --chrome refuse API keys and setup-token tokens.
for v in ANTHROPIC_API_KEY ANTHROPIC_AUTH_TOKEN CLAUDE_CODE_OAUTH_TOKEN; do
  if [[ -n "${!v:-}" ]]; then
    warn "$v is set in this shell; the service unsets it, but interactive runs here will use key auth"
  fi
done
for f in "$HOME/.claude/settings.json" "$HOME/.claude/settings.local.json" \
         "$folder/.claude/settings.json" "$folder/.claude/settings.local.json"; do
  if [[ -f "$f" ]] && grep -qE '"(ANTHROPIC_API_KEY|ANTHROPIC_AUTH_TOKEN|CLAUDE_CODE_OAUTH_TOKEN|apiKeyHelper)"' "$f"; then
    bad "$f sets an API key, token or apiKeyHelper; Remote Control needs the /login sign-in, so remove it"
  fi
done

# 4. First-run trust for the checkout. Best effort: reads Claude Code's own state file.
trust="unknown"
if [[ $folder_ok == yes && -f "$HOME/.claude.json" ]] && command -v python3 >/dev/null; then
  trust="$(python3 -I - "$HOME/.claude.json" "$folder" <<'PY' 2>/dev/null || echo unknown
import json, sys
try:
    data = json.load(open(sys.argv[1]))
except Exception:
    print("unknown"); sys.exit()
p = (data.get("projects") or {}).get(sys.argv[2]) or {}
print("yes" if p.get("hasTrustDialogAccepted") is True else "no")
PY
)"
fi
case "$trust" in
  yes) good "workspace trust accepted for $folder" ;;
  no)  bad "workspace trust not accepted for $folder yet (first-run step below)" ;;
  *)   warn "can't tell whether $folder is trusted; the start check below will" ;;
esac

# 5. Chrome side. Claude Code writes this file the first time it runs with --chrome.
host=""
for d in google-chrome chromium microsoft-edge BraveSoftware/Brave-Browser; do
  f="$HOME/.config/$d/NativeMessagingHosts/com.anthropic.claude_code_browser_extension.json"
  [[ -f "$f" ]] && host="$f" && break
done
if [[ -n "$host" ]]; then
  good "Chrome native messaging host present"
else
  warn "no Chrome native messaging host yet; the first --chrome run writes it (then restart Chrome)"
fi

first_run() {
  say ""
  say "One-time step, in a terminal on the desktop (the service can't answer these questions):"
  say "  cd \"$folder\""
  say "  $claude_bin remote-control --chrome --spawn $spawn --name \"$name\""
  say "Answer y to \"Trust $folder?\" and y to \"Enable Remote Control?\", wait for the URL, then Ctrl+C."
  say "If it says you're not signed in, run: $claude_bin auth login   (pick the claude.ai option)"
  say "Chrome must be open with the Claude extension signed in to the same account and organization."
}

if [[ $mode == check ]]; then
  [[ $trust == yes ]] || first_run
  say ""
  if [[ $problems -eq 0 ]]; then say "Checks passed. Nothing was changed."; else say "$problems check(s) failed. Nothing was changed."; fi
  [[ $problems -eq 0 ]]
  exit
fi

# An untrusted checkout doesn't block the install: the unit is enabled but not started until the
# one-time step is done. Anything else that failed does.
blockers=$problems
[[ $trust == no ]] && blockers=$((blockers - 1))
if [[ $blockers -gt 0 ]]; then
  say ""
  say "Not installing: fix the FAIL lines above first."
  exit 1
fi

# Install the unit.
say ""
say "Install"
mkdir -p "$unit_dir"
tmp="$(mktemp)"; trap 'rm -f "$tmp"' EXIT
sed -e "s|@CLAUDE_BIN@|$claude_bin|g" \
    -e "s|@CLAUDE_DIR@|$(dirname "$claude_bin")|g" \
    -e "s|@FOLDER@|$folder|g" "$template" > "$tmp"
if grep -q '@[A-Z_]*@' "$tmp"; then bad "template placeholder left unfilled"; exit 1; fi
if command -v "$SYSTEMD_ANALYZE" >/dev/null 2>&1; then
  vdir="$(mktemp -d)"; cp "$tmp" "$vdir/$UNIT"
  if ! "$SYSTEMD_ANALYZE" --user verify "$vdir/$UNIT"; then
    rm -rf "$vdir"; bad "systemd-analyze verify rejected the unit"; exit 1
  fi
  rm -rf "$vdir"
fi
install -m 644 "$tmp" "$unit_path"
good "wrote $unit_path"
mkdir -p "$env_dir"
printf 'RC_NAME="%s"\nRC_SPAWN=%s\n' "$name" "$spawn" > "$env_path"
good "wrote $env_path"
"$SYSTEMCTL" --user daemon-reload
"$SYSTEMCTL" --user enable "$UNIT" >/dev/null
good "enabled; it starts with your desktop session from now on"

if [[ $trust == no ]]; then
  first_run
  say ""
  say "Then start it:  systemctl --user start $UNIT"
  exit 0
fi

if ! "$SYSTEMCTL" --user is-active -q graphical-session.target 2>/dev/null; then
  say "No desktop session is active for this user, so it isn't started now. It starts at your next desktop login."
  exit 0
fi

# Start (or restart onto the new unit) and watch the log for the known first-run and sign-in errors.
since="$(date '+%Y-%m-%d %H:%M:%S')"
"$SYSTEMCTL" --user restart "$UNIT"
say "Started; watching the log for ${WAIT_SECS}s..."
log=""
for ((i = 0; i < WAIT_SECS; i++)); do
  sleep 1
  log="$("$JOURNALCTL" --user -u "$UNIT" --since "$since" --no-pager -o cat 2>/dev/null || true)"
  if grep -qE 'Workspace not trusted|got no answer|requires claude\.ai subscription auth|full-scope login token' <<<"$log"; then
    break
  fi
done
if grep -qE 'Workspace not trusted|got no answer' <<<"$log"; then
  bad "the server stopped at a first-run question:"
  grep -E 'Workspace not trusted|got no answer' <<<"$log" | tail -2 | sed 's/^/        /'
  "$SYSTEMCTL" --user stop "$UNIT" || true
  first_run
  say ""
  say "Then start it:  systemctl --user start $UNIT"
  exit 1
fi
if grep -qE 'requires claude\.ai subscription auth|full-scope login token' <<<"$log"; then
  bad "the server refused the sign-in:"
  grep -E 'subscription auth|login token|API|TOKEN' <<<"$log" | tail -2 | sed 's/^/        /'
  "$SYSTEMCTL" --user stop "$UNIT" || true
  say "Run: $claude_bin auth login   (pick the claude.ai option), then: systemctl --user start $UNIT"
  exit 1
fi
if "$SYSTEMCTL" --user is-active -q "$UNIT"; then
  good "running after ${WAIT_SECS}s"
  say ""
  say "Open claude.ai/code or the Claude app and look for the \"$name\" session."
  say "Logs: journalctl --user -u $UNIT -f"
else
  bad "not running; last log lines:"
  tail -5 <<<"$log" | sed 's/^/        /'
  exit 1
fi
