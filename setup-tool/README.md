# Community setup tool

`nebula-community-setup` gets a computer ready to run the Nebula Command Community Edition with local AI:

1. **Scan** (read-only): CPU, memory, free disk, GPUs and VRAM, and which of Ollama, Docker, Git and Node are installed.
   The report stays on your computer and holds no computer name, user name, address or serial number.
2. **Ollama**: on Windows it can install Ollama with `winget`, only after you agree to Ollama's terms. On Linux and macOS it
   tells you to install Ollama from https://ollama.com and changes nothing.
3. **Models**: it lists the models in `community_setup/models.json` that fit your largest GPU and downloads the missing ones
   with `ollama pull`, only when you say yes. It never removes a model.
4. **Settings**: `env --dir <Community Edition folder>` creates `.env` from `.env.community.example` with a fresh database
   password. An existing `.env` is never changed.

Run it with no arguments for a guided setup, or use the commands:

```sh
nebula-community-setup scan [--json]
nebula-community-setup recommend
nebula-community-setup install-ollama --accept-package-agreements   # Windows
nebula-community-setup pull --yes
nebula-community-setup env --dir path/to/community-edition
```

Exit codes: 0 done, 1 a step failed, 2 bad arguments, 3 an answer was needed but `--yes` was not given (nothing changed).

## Downloads

Manual builds are test artifacts. A matching `setup-vX.Y.Z` tag on a commit with successful Community CI on main can create an **unsigned draft prerelease**, not a stable public download. Both native builds must pass the executable scan, and the final packages must match their hashes and payload scan reports. Candidates include a Windows unsigned EXE, a Linux x86_64 tarball, and a Debian amd64 package (Debian 12 or compatible distributions with glibc 2.35 or newer). The Debian package installs only a command-line setup executable and license, with no maintainer scripts, services, or automatic node enrollment.

After a candidate has been cleared for publication, verify its SHA256 checksum before installing the Debian package with `sudo apt install ./nebula-community-setup_0.1.1_amd64.deb`. Remove it with `sudo apt remove nebula-community-setup`. The setup tool is not the standalone desktop interface or Android companion, and does not automatically share resources or enable cloud providers.

Before publishing stable downloads, maintainers must validate clean-machine install, upgrade, repair and uninstall; local-only operation and network behavior; dependency licenses and vulnerability reports; platform signing and provenance; and the exact final signed package digests. A scan passing is not a guarantee that the binary is free of sensitive data or vulnerabilities. Do not publish an unsigned candidate as a stable installer.

## From source

Python 3.10 or newer, standard library only:

```sh
cd setup-tool
python -m community_setup            # guided setup
python -m unittest discover -s tests
```

Builds are made by `.github/workflows/setup-tool-release.yml` from this folder alone, with PyInstaller.

