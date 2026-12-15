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

## Splash launcher

The launcher starts Splash in the background by default, so closing the terminal or SSH session does not stop the model server.

```bash
./start-splash.sh                         # interactive setup, then start in background
./start-splash.sh --foreground            # keep the terminal attached and show live logs
./start-splash.sh --logs                  # follow the latest background log (default port 8000)
./start-splash.sh --logs --port 8001       # follow logs for another port
./start-splash.sh --status --port 8000    # inspect startup/readiness
./start-splash.sh --stop --port 8000      # stop the background server
./start-splash.sh --gpu-memory 24         # interactive setup, GPU limit set to 24 GiB
./start-splash.sh -y --gpu-memory 23      # non-interactive setup, GPU limit set to 23 GiB
```

The GPU limit accepts 17–24 GiB; the default remains 21 GiB. The limit is not preallocated memory. On a 24 GB unified-memory Mac, choosing 24 GiB can leave little practical headroom for macOS and other processes, so monitor memory pressure.

Background logs are stored in `~/Library/Logs/TTYTools/splash-<port>.log`. Use `--foreground` when you want the original interactive, live-log behavior.

## Menu

1. **System monitor** — opens macmon's live terminal monitor for memory, CPU/GPU activity, CPU/GPU temperatures, and fan RPM.
2. **AI Lite Mode** — manage third-party LaunchAgents, group Siri/AirDrop/FaceTime/iCloud controls in one Apple Services submenu, fully disable FaceTime media services, stop Spotlight indexing on a selected external model volume, inspect memory pressure, and restore TTYTools-managed changes.
0. **Exit**

## AI Lite Mode

This is a conservative, reversible system-trimming tool, not a bulk debloater.

- **Third-party LaunchAgents:** scans only `~/Library/LaunchAgents` and `/Library/LaunchAgents`, excludes Apple-owned labels, and lets the user disable one selected item at a time. It uses `launchctl disable` to persist the disabled state and `launchctl bootout` to unload the current instance. TTYTools records the exact label and plist path, then restores with `launchctl enable` and `launchctl bootstrap`.
- **Siri:** stores the current values of the user-level Siri preferences, then disables the main Siri switch, voice activation, Type to Siri, lock-screen access, and the menu-bar icon. Restore writes the exact previous Boolean values or removes keys that were originally unset. This is a user preference change, not an MDM-enforced restriction; a managed profile can override it. Dictation is not disabled.
- **AirDrop:** generates a macOS Restrictions profile (`com.apple.applicationaccess`, `allowAirDrop=false`) and opens it for user review and installation in System Settings → General → Device Management. This is the supported full AirDrop restriction; TTYTools verifies the profile identifier and removes only its own profile during restore. macOS 11 and later require profile installation through System Settings rather than the `profiles` CLI.
- **FaceTime (full disable):** requires the user to sign out in FaceTime, then quits FaceTime and disables the current user launchd service `com.apple.videoconference.camera` (`/System/Library/LaunchAgents/com.apple.avconferenced.plist`) with `launchctl disable`, followed by `bootout` to stop the current instance. If present, it also terminates the current `avconferenced` and `AvatarPickerMemojiPicker` processes. The avatar picker is a shared extension and may relaunch when another Apple app requests it. The AVConference service is shared by video-conferencing/camera features, so disabling it may break third-party meeting apps. Restore re-enables the service; FaceTime must be signed in again manually. TTYTools does not delete the system app or modify SIP.
- **iCloud:** opens Apple Account → iCloud for selective service toggles, or opens Apple Account settings for a manually confirmed full sign-out. Full sign-out also affects Find My, App Store, iMessage, FaceTime, iCloud Drive, Photos, Keychain and other services. macOS may remove iCloud data from the Mac unless the user chooses to keep a copy. TTYTools never clicks the final sign-out confirmation and cannot automatically restore Apple Account authentication.
- **Spotlight:** detects mounted external physical disks and lets the user select a model-only volume. It disables indexing for that entire volume with `mdutil -i off`; it does not touch the internal startup volume or erase index files. The exact volume is recorded for restoration with `mdutil -i on`.
- **Modern Login Items:** opens System Settings because some newer background items are registered through macOS Background Task Management rather than a standalone LaunchAgent plist.
- **Memory report:** displays memory pressure and the top RSS processes. RSS values may include shared mappings and must not be summed as unique physical memory.

Do not disable agents for software you rely on, including model runtimes, SSH/network tools, security software, input methods, backup/sync tools, or hardware utilities. Disabling a third-party agent may stop its updater, sync, menu-bar app, or background functionality.

TTYTools deliberately does not modify Apple system LaunchDaemons, Siri system daemons, third-party MDM profiles, SIP, FileVault, SSH, networking, GPU drivers, thermal/fan management, or model services. The only Apple launch service it disables is the per-user AVConference LaunchAgent when the user explicitly chooses full FaceTime disable; its prior launchd enabled/disabled state is recorded and restored. The only configuration profile it creates is its own removable AirDrop restriction profile. It does not promise a fixed RAM saving: the actual benefit depends on which selected agents were resident and how much memory they used.

## Design principles

- CLI-first; no always-running TTYTools daemon.
- No Docker, Node.js, Python runtime, or database is required.
- Changes are opt-in, recorded before application, and have an explicit restore path.
