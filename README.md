# TTYTools

A lightweight macOS command-line toolbox.

## Requirements

- macOS 14 or later
- Apple Silicon (arm64) for the hardware monitor
- [Homebrew](https://brew.sh/)
- [macmon](https://github.com/vladkens/macmon) for hardware metrics

Install the monitor dependency:

```bash
brew install macmon
```

## Run

```bash
git clone https://github.com/CiBeDerORG/TTYTools.git
cd TTYTools
./ttytools
```

## Menu

1. **System monitor** — opens macmon's live terminal monitor for memory, CPU/GPU activity, CPU/GPU temperatures, and fan RPM.
2. **AI Lite Mode** — conservative macOS housekeeping with a restore path.
0. **Exit**

## AI Lite Mode

The first version intentionally avoids disabling Apple system daemons or changing SIP.

- **Spotlight on external model volumes:** detects mounted external physical disks and lets the user explicitly select a model-only volume. It runs `sudo mdutil -i off <volume>` to stop indexing that volume. It does not touch the internal startup volume, erase the existing index, or disable Spotlight globally.
- **Restore:** TTYTools records only volumes it changed. The restore action runs `sudo mdutil -i on <volume>` for those volumes. If a volume is disconnected, its restore entry is retained.
- **Memory/process report:** displays memory pressure and the top RSS processes. RSS values must not be summed as unique physical memory because processes can share mapped pages.
- **Login Items:** opens macOS System Settings so the user can manually disable unnecessary third-party login/background items.

Spotlight indexing changes mainly reduce background indexing I/O/CPU activity; they do not guarantee a fixed RAM saving. Do not select an external disk that also contains documents you rely on finding through Spotlight.

TTYTools does not automatically disable Siri, Apple Intelligence, iCloud, network services, SSH, GPU drivers, thermal management, system LaunchDaemons, or SIP. These are deliberately left untouched because their effects vary by macOS version and they may affect features or model operation.

## Design principles

- CLI-first and no always-running TTYTools daemon.
- System features are invoked only when selected.
- Changes made by TTYTools are recorded and reversible.
- No Docker, Node.js, Python runtime, or database is required.
