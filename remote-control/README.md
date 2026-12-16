# Remote Control installers

Keeps [Claude Code Remote Control](https://code.claude.com/docs/en/remote-control) running, with Chrome, on a Linux
desktop or a Windows PC. Once it's installed, the computer's sessions show up at claude.ai/code and in the Claude app,
and Claude can use that computer's Chrome. It starts at logon and restarts by itself if it stops.

Each install runs under one user account with that person's own Claude sign-in. Nothing else connects to the computer:
sessions are reached through claude.ai, the same way as when you run `claude remote-control` by hand.

## What you need

- Claude Code 2.1.273 or later (`claude --version`; `claude update` to upgrade), signed in with `/login` on a claude.ai
  plan. API keys, `ANTHROPIC_AUTH_TOKEN`, `CLAUDE_CODE_OAUTH_TOKEN` and `apiKeyHelper` don't work with Remote Control.
- Chrome with the Claude extension, signed in to the same account.
- Linux: a desktop session with systemd (Ubuntu, Fedora and most others). Windows: Windows 10 or 11, no admin rights.

## Get it

Copy the `remote-control` folder from this repository, or take the zip from a `remote-control-v*` release and check it
against its `SHA256SUMS.txt`.

## Install on Linux

```bash
cd remote-control/linux
./install.sh --check                                  # checks only, changes nothing
./install.sh --folder ~/ClaudeRemote --name "My desktop"
```

It installs a systemd user service (`claude-remote-control.service`) tied to your desktop session. Logs:
`journalctl --user -u claude-remote-control -f`. Remove it with `./install.sh --uninstall`.

## Install on Windows

In PowerShell:

```powershell
cd remote-control\windows
powershell -ExecutionPolicy Bypass -File .\Install-ClaudeRemote.ps1 -Check
powershell -ExecutionPolicy Bypass -File .\Install-ClaudeRemote.ps1 -Folder "$env:USERPROFILE\ClaudeRemote" -Name "My PC"
```

It copies a small launcher to `%LOCALAPPDATA%\ClaudeRemote` and adds a shortcut to your Startup folder that runs it
hidden at logon. Logs are in `%LOCALAPPDATA%\ClaudeRemote\runs.log`. Remove it with `-Uninstall`.

## First run

Claude Code asks two questions the first time: whether to trust the folder, and whether to enable Remote Control.
A background service can't answer them, so the installer stops and prints the command to run once in a terminal.
Answer yes to both, wait for the session link, press Ctrl+C, then run the installer again.

## How it works

- **Folder:** Claude works in the folder you pass (default `~/ClaudeRemote`, created if missing; never your home
  folder). If it's a git repo with at least one commit, each session gets its own worktree under `.claude/worktrees/`.
- **Name:** the session title, which defaults to the computer's name.
- **Restarts:** after 15 seconds at first, backing off to every 10 minutes. Without a network, Remote Control stops after
  about 10 minutes and the service brings it back.
- **Stopping:** stopping the service ends its sessions cleanly; `claude remote-control --continue` in the folder brings
  them back for about 4 hours.

## Tests

`tests/linux` and `tests/windows` install the real scripts into a throwaway home folder with a stand-in `claude`, then
check what they did and remove it. GitHub runs both on fresh Linux and Windows machines for every change here.

```bash
bash tests/linux/test-install.sh          # Linux, as a normal user
```

```powershell
Invoke-Pester tests/windows               # Windows, Pester 5
```
