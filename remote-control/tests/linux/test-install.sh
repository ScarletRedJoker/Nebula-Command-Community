#!/usr/bin/env bash
# Exercises linux/install.sh with stub claude, systemctl and journalctl in a throwaway HOME.
# Touches no real systemd user manager. Run as a normal user: bash tests/linux/test-install.sh
set -euo pipefail
# Keep the machine's git settings (signing, hooks) out of the throwaway repos.
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
inst="$(cd "$(dirname "$0")/../../linux" && pwd)/install.sh"
t="$(mktemp -d)"; trap 'rm -rf "$t"' EXIT
t="$(cd "$t" && pwd -P)"
pass=0; ok() { pass=$((pass+1)); echo "ok - $1"; }
fail() { echo "not ok - $1"; [[ -n "${out:-}" ]] && printf '%s\n' "$out" | sed 's/^/#   /'; exit 1; }

if [[ $EUID -eq 0 ]]; then echo "run as a normal user (the installer refuses root)"; exit 1; fi

bin="$t/bin"; mkdir -p "$bin"
cat > "$bin/claude" <<'EOF'
#!/usr/bin/env bash
[[ "${1:-}" == --version ]] && echo "${CLAUDE_VERSION:-2.1.300} (Claude Code)"
EOF
cat > "$bin/systemctl" <<'EOF'
#!/usr/bin/env bash
echo "$*" >> "$T/calls"
case "$*" in
  *"is-active -q graphical-session.target"*) exit "${GRAPHICAL_RC:-0}" ;;
  *"is-active -q claude-remote-control.service"*) exit "${RC_ACTIVE:-0}" ;;
esac
exit 0
EOF
cat > "$bin/journalctl" <<'EOF'
#!/usr/bin/env bash
cat "$T/journal" 2>/dev/null || true
EOF
cat > "$bin/hostname" <<'EOF'
#!/usr/bin/env bash
echo test-box
EOF
chmod +x "$bin"/*
git_bin="$(command -v git)"

folder="$t/home/work"
reset() {
  rm -rf "${t:?}/home"; mkdir -p "$folder"; : > "$t/calls"; : > "$t/journal"
  trust "${1:-true}"
}
trust() {
  printf '{"projects": {"%s": {"hasTrustDialogAccepted": %s}}}\n' "$folder" "$1" > "$t/home/.claude.json"
}
run() {
  env -i PATH="$bin:$(dirname "$git_bin"):/usr/bin:/bin" HOME="$t/home" T="$t" WAIT_SECS=2 \
    SYSTEMD_ANALYZE=true CLAUDE_VERSION="${CLAUDE_VERSION:-2.1.300}" \
    GRAPHICAL_RC="${GRAPHICAL_RC:-0}" RC_ACTIVE="${RC_ACTIVE:-0}" \
    GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 bash "$inst" --folder "$folder" "$@" 2>&1
}
unit="$t/home/.config/systemd/user/claude-remote-control.service"
envf="$t/home/.config/claude-remote-control/env"

reset
out="$(run --check)" || fail "--check passes when everything is in place"
[[ "$out" == *"Checks passed. Nothing was changed."* ]] || fail "--check reports a pass"
if [[ -e "$unit" ]] || grep -q enable "$t/calls"; then fail "--check changes nothing"; fi
ok "--check passes and changes nothing"

reset
if out="$(CLAUDE_VERSION=2.1.200 run --check)"; then fail "old claude must fail --check"; fi
[[ "$out" == *"older than 2.1.273"* && "$out" == *"claude update"* ]] || fail "old version message"
ok "--check fails on a claude older than 2.1.273"

reset
out="$(run --name 'My desktop')" || fail "install succeeds"
[[ -f "$unit" ]] || fail "unit written"
grep -qx "WorkingDirectory=$folder" "$unit" || fail "WorkingDirectory is the folder"
grep -qx "ExecStart=$bin/claude remote-control --chrome --spawn \${RC_SPAWN} --name \${RC_NAME}" "$unit" || fail "ExecStart uses the found claude"
grep -q "Environment=PATH=$bin:" "$unit" || fail "PATH starts with claude's directory"
! grep -q '@[A-Z_]*@' "$unit" || fail "no placeholders left"
grep -qx 'RC_NAME="My desktop"' "$envf" || fail "session name written"
grep -qx 'RC_SPAWN=same-dir' "$envf" || fail "plain folder shares the folder"
grep -q -- "--user enable claude-remote-control.service" "$t/calls" || fail "enabled"
grep -q -- "--user restart claude-remote-control.service" "$t/calls" || fail "started"
[[ "$out" == *"running after 2s"* && "$out" == *'"My desktop" session'* ]] || fail "reports running"
ok "install renders the unit and settings, enables and starts it"

reset
out="$(run)" || fail "install with the default name"
grep -qx 'RC_NAME="test-box"' "$envf" || fail "default name is the computer's name"
ok "the session name defaults to the computer's name"

reset
git -C "$folder" init -q; printf '.claude/worktrees/\n' > "$folder/.gitignore"
git -C "$folder" add .gitignore
git -C "$folder" -c user.name=t -c user.email=t@example.com commit -q -m init
out="$(run)" || fail "install in a git repo"
grep -qx 'RC_SPAWN=worktree' "$envf" || fail "git repo with a commit uses worktrees"
ok "a git repo with a commit gets one worktree per session"

reset
rm -rf "$folder"
out="$(run)" || fail "install creates a missing folder"
[[ -d "$folder" ]] || fail "folder created"
ok "a missing folder is created"

reset
if out="$(run --name 'bad "name"')"; then fail "a quote in the name must be refused"; fi
[[ ! -e "$unit" ]] || fail "nothing installed for a bad name"
ok "a session name with quotes is refused"

reset false
out="$(run)" || fail "install with untrusted folder still installs"
[[ -f "$unit" ]] || fail "untrusted: unit written"
grep -q -- "--user enable" "$t/calls" || fail "untrusted: enabled"
! grep -q -- "--user restart" "$t/calls" || fail "untrusted: not started"
[[ "$out" == *"Enable Remote Control?"* && "$out" == *"systemctl --user start claude-remote-control.service"* ]] || fail "untrusted: first-run steps printed"
ok "untrusted folder: enabled but not started, first-run steps printed"

reset
echo 'Remote Control did not start: "Enable Remote Control?" got no answer. Run claude remote-control at a terminal and answer y once' > "$t/journal"
if out="$(run)"; then fail "unanswered consent must fail"; fi
grep -q -- "--user stop claude-remote-control.service" "$t/calls" || fail "stops the looping unit"
[[ "$out" == *"stopped at a first-run question"* && "$out" == *"Ctrl+C"* ]] || fail "explains the first-run step"
ok "a server stuck on a first-run question is stopped and the fix is printed"

reset
echo 'Remote Control requires claude.ai subscription auth. ANTHROPIC_API_KEY is set, so this session is using API-key auth' > "$t/journal"
if out="$(run)"; then fail "key auth must fail"; fi
[[ "$out" == *"auth login"* ]] || fail "key auth fix printed"
ok "a sign-in refusal is caught and the fix is printed"

reset
mkdir -p "$t/home/.claude"; echo '{"env": {"ANTHROPIC_API_KEY": "x"}}' > "$t/home/.claude/settings.json"
if out="$(run)"; then fail "API key in settings must block install"; fi
[[ ! -e "$unit" ]] || fail "nothing installed when blocked"
ok "an API key in settings blocks the install"

reset
out="$(GRAPHICAL_RC=3 run)" || fail "install without a desktop session"
grep -q -- "--user enable" "$t/calls" || fail "no session: enabled"
if grep -q -- "--user restart" "$t/calls"; then fail "no session: not started"; fi
ok "no active desktop session: enabled, starts at next login"

reset
if out="$(RC_ACTIVE=3 run)"; then fail "a unit that isn't running must fail"; fi
[[ "$out" == *"not running"* ]] || fail "not-running message"
ok "a unit that isn't running after the wait is reported"

reset; run >/dev/null
out="$(run --uninstall)" || fail "uninstall"
[[ ! -e "$unit" && ! -e "$envf" ]] || fail "uninstall removes the unit and settings"
[[ -d "$folder" ]] || fail "uninstall keeps the work folder"
grep -q -- "--user disable --now claude-remote-control.service" "$t/calls" || fail "uninstall disables"
ok "--uninstall disables and removes the unit, keeping the work folder"

# The rendered unit against the real systemd, where this machine has it. Any line that names the
# unit (a parse warning) fails the test, since systemd-analyze exits 0 on warnings.
if command -v systemd-analyze >/dev/null && systemd-analyze --version >/dev/null 2>&1; then
  reset; run >/dev/null
  xdg="${XDG_RUNTIME_DIR:-}"; [[ -n "$xdg" ]] || { xdg="$t/xdg"; mkdir -m 700 "$xdg"; }
  if v="$(HOME="$t/home" XDG_RUNTIME_DIR="$xdg" systemd-analyze --user verify "$unit" 2>&1)" && ! grep -q "claude-remote-control" <<<"$v"; then
    ok "systemd-analyze --user verify accepts the rendered unit with no warnings"
  else out="$v"; fail "systemd-analyze verify"; fi
fi

echo "$pass passed"
