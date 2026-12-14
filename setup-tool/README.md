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

Builds are attached to this repository's GitHub Releases with a `SHA256SUMS` file. Check the checksum before running a build.
The current Windows build is **not code-signed**, so Windows SmartScreen shows an "unknown publisher" warning when it is opened.

## From source

Python 3.10 or newer, standard library only:

```sh
cd setup-tool
python -m community_setup            # guided setup
python -m unittest discover -s tests
```

Builds are made by `.github/workflows/setup-tool-release.yml` from this folder alone, with PyInstaller.
