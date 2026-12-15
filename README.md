# TTYTools

A lightweight macOS command-line toolbox. The first iteration provides an interactive menu and a system-monitor entry.

## Requirements

- macOS 14 or later
- Apple Silicon (arm64)
- [Homebrew](https://brew.sh/)
- [macmon](https://github.com/vladkens/macmon) for hardware metrics

Install the metrics provider:

```bash
brew install macmon
```

## Run

```bash
git clone https://github.com/CiBeDerORG/TTYTools.git
cd TTYTools
./ttytools
```

If the executable bit was not preserved:

```bash
chmod +x ./ttytools
./ttytools
```

## Menu

1. **System monitor** — opens macmon's live terminal monitor for memory, CPU/GPU activity, CPU/GPU temperatures, and fan RPM.
0. **Exit**

The monitor is read-only. It does not change fan speeds or system settings. TTYTools itself does not require `sudo`; if macmon is missing, the menu offers to install it with Homebrew after confirmation.

## Design note

This first version deliberately reuses macmon as the sensor provider instead of reimplementing Apple Silicon's private sensor interfaces. That keeps the initial script small and avoids a privileged helper. The provider can later be replaced by the macmon Rust library or a native TTYTools implementation without changing the menu contract.
