# Nebula node installer

Adds your own computer to someone's Nebula Command network as a **contributor node**. You choose what is installed and what is
shared. Nobody on the network gets a remote shell, your files or your screen.

This is separate from running the Community Edition yourself: you only need it when a Nebula Command owner has invited you to
join their network. The Community Edition app does not include the dashboard that approves nodes.

## Before you start

- 64-bit Windows 10 or 11, and an administrator account on that PC.
- To share AI compute: an NVIDIA or AMD graphics card with 6 GB of memory or more, and 8 GB of RAM.
- To download the recommended models: 20 GB of free disk.
- From the network's owner: the **dashboard address** and the **link relay address**. Some builds already contain both.
- Only if the owner asks for them: a one-time enrollment code, or a one-time Tailscale key. Tailscale is optional.

Setup makes the node's keys and share token on your PC and never shows them on screen. It sends them only to the dashboard you
name, along with the PC's name, graphics card, memory and free disk space, so the owner can recognise the PC and the pool can use
it. Never send anyone the files in `%ProgramData%\Nebula`.

## Install on Windows

1. Get `NebulaNodeSetup-<version>-unsigned.exe` and `SHA256SUMS-windows.txt` from this repository's **Releases** page
   (the `node-v...` releases).
2. Check the file in PowerShell; the result must match the line in `SHA256SUMS-windows.txt`:
   ```powershell
   (Get-FileHash .\NebulaNodeSetup-*-unsigned.exe).Hash.ToLower()
   ```
3. Run it. The build is **not code-signed**, so Windows shows an "unknown publisher" warning.
4. Leave **Open Nebula node setup now** ticked on the last page, or open *Nebula node setup* from the Start menu.
5. Choose the features, enter the addresses if asked, set your sharing limits, read the review page, then press **Install**.
6. Setup prints two **fingerprints**. Send those to the network's owner, who compares them and approves your PC. Until then
   nothing is shared.

If setup stops during enrollment, your choices are kept and nothing else has been installed. Fix the problem it names and run
setup again.

### What you can choose

| Feature | What it does |
|---|---|
| Join Nebula Command (required) | Creates this PC's identity and sends a join request |
| Local AI runtime | Installs Ollama with `winget` if it is missing, after you accept its terms |
| Share AI compute | A local gate in front of Ollama that enforces your limits |
| Connect to the pool (Nebula Link) | Connects **out** to the relay; no open port and no VPN |
| Download recommended models | Pulls the models in `models/models.json` that fit the memory you share |
| Join with Tailscale (optional) | Installs Tailscale, after you accept its terms, and joins with a one-time key |
| Split large models, run project tasks | Not available on Windows yet; shown greyed out |

What you pick is saved in `consent.json`. The dashboard cannot install anything outside that list.

### Your limits

You set the largest model, requests at once, context length, allowed models, hours, and whether sharing pauses while you use the
PC. The gate only answers chat, generate, embedding and model-list requests; it refuses to pull, delete or change models. It logs
the model and duration, never the prompt.

Run these in an administrator window, from `C:\Program Files\NebulaNode`:

```powershell
.\nebula-node.exe share-proxy pause     # stop sharing now
.\nebula-node.exe share-proxy resume
.\nebula-node.exe share-proxy status
.\nebula-node.exe setup --list-features # what this PC supports, and why not
.\nebula-node.exe sync                  # after approval: show what the dashboard asks for
```

Run setup again to change your choices. Uninstall from *Apps & features*; `uninstall.exe /S /PURGE` also deletes your keys,
choices and logs. Ollama, its models and Tailscale stay installed.

## Unattended install

```powershell
.\NebulaNodeSetup-<version>-unsigned.exe /S /CONFIG=C:\setup\node-config.json /ACCEPT_PACKAGE_AGREEMENTS
```

```json
{
  "portal": "https://dashboard.example.com",
  "relay": "https://link.example.com",
  "node_id": "my-desktop",
  "features": ["join", "ollama", "share", "link", "models"],
  "share": {"max_vram_mb": 6144, "max_parallel_jobs": 1, "max_ctx": 8192, "pause_when_busy": true}
}
```

The file must not hold secrets. Pass those with the environment variables `NEBULA_ENROLL_CODE`, `NEBULA_SHARE_TOKEN` and
`NEBULA_TS_AUTHKEY`. Exit codes: `0` done, `1` a step failed, `2` bad options, `3` an answer is missing (nothing changed),
`4` you said no. The result is also in `%ProgramData%\Nebula\setup-result.json`.

## From source

Python 3.10 or newer, standard library only (pytest for the tests). In an administrator window:

```powershell
cd node-installer
python nebula-install scan                 # read-only
python nebula-install setup --dry-run --portal https://dashboard.example.com --relay https://link.example.com
python nebula-install wizard
```

Keep the folder if you install from source: the background tasks run from it. The setup exe is the simpler choice.

## Add a model later

```
python nebula-install hub list                 # what is available and what fits this PC
python nebula-install hub install llama3.2-3b
python nebula-install hub remove llama3.2-3b
```

`hub gui` opens the same list in a window. Add `--dry-run` to see what would happen first. Models come from the Ollama library, so
Ollama must be installed.

## Releases (maintainers)

`.github/workflows/node-installer.yml` tests on Linux and Windows and builds the setup exe. A `node-v*` tag that matches
`__version__` also creates a **draft** release to check and publish by hand. The optional repository variables
`NODE_PORTAL_URL` and `NODE_RELAY_URL` build the two addresses into the exe, which makes them public.
Without them, setup asks.

Covered by this repository's [license](../LICENSE).
