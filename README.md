# TTYTools

A lightweight macOS command-line toolbox.

## Requirements

- macOS 14 or later
- Apple Silicon (arm64) for the hardware monitor
- [Homebrew](https://brew.sh/)
- [macmon](https://github.com/vladkens/macmon) for the system monitor
- Xcode Command Line Tools for compiling the optional GPU fan controller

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
./start-splash.sh --model-dir /models/Qwen4 # launch an explicit local model path
./start-splash.sh -y --gpu-memory 23      # non-interactive setup, GPU limit set to 23 GiB
```

The GPU limit accepts 17–24 GiB; the default remains 21 GiB. The limit is not preallocated memory. On a 24 GB unified-memory Mac, choosing 24 GiB can leave little practical headroom for macOS and other processes, so monitor memory pressure.

Background logs are stored in `~/Library/Logs/TTYTools/splash-<port>.log`. Use `--foreground` when you want the original interactive, live-log behavior.

## Menu

1. **System monitor** — opens macmon's live terminal monitor for memory, CPU/GPU activity, CPU/GPU temperatures, and fan RPM.
2. **AI Lite Mode** — manage third-party LaunchAgents, group Siri/AirDrop/FaceTime/iCloud controls in one Apple Services submenu, fully disable FaceTime media services, stop Spotlight indexing on a selected external model volume, inspect memory pressure, and restore TTYTools-managed changes.
3. **Model publishing** — upgrade Splash, select a model from an external repository, reuse a matching local Splash model or copy it into Splash's model directory, then launch it through `start-splash.sh`; uninstall only removes TTYTools-managed copies.
4. **Model downloading** — planned, not implemented yet.
5. **GPU fan control** — run a background GPU-temperature fan curve with nine editable points from 20°C to 100°C; CPU/GPU thermal sensors remain active as an independent emergency full-speed override.
0. **Exit**

## Model publishing

Menu 3 uses one top-level repository folder per model. Configure an external repository in the menu; each folder may contain one or more GGUF quantizations or an MLX checkpoint. Publishing first searches Splash's model directory (including resolved GGUF targets) by model identity. If a match exists, choose the installed target; otherwise TTYTools copies the complete repository folder into `SPLASH_DATA_DIR/models/TTYTools/` (or `~/Library/Application Support/Splash/models/TTYTools/` by default), verifies the copy, and starts the selected local target through `start-splash.sh --model-dir PATH`. Interactive and saved-default startup modes are both available.

When setting the repository, option **1** discovers the external volume named `爱国者1T` with `diskutil`, verifies that its backing device is external, mounts it automatically when needed, and then selects its `模型` directory (normally `/Volumes/爱国者1T/模型`). Option **2** lets you enter a custom existing folder. If multiple external volumes have the same name, the script stops rather than mounting an arbitrary one.

Uninstall is deliberately limited to the `models/TTYTools/` directory created by this feature. It never removes Splash-managed `.resolved` caches, downloaded Hub snapshots, or the external repository source. Splash CLI upgrades use Homebrew when the `splash` formula is installed; Splash.app upgrades use the `splash-app` cask when present.

### Headless SMB sharing

The model repository submenu includes **5. SMB network sharing**. It uses macOS built-in `sharing`, `launchctl`, `pwpolicy`, `dscl`, and `smbutil`; no Samba package, desktop session, or GUI is required for creating/removing the share point and managing the `smbd` launchd service. The share is limited to the configured model repository, guest access is disabled, and read-only is the default. Read/write mode is available but remains subject to the mounted volume's filesystem ownership and ACLs.

The SMB share definition is stored in `~/.config/ttytools/model-smb-share.json` with mode `0600`; it contains no password. Disabling the feature removes only the share point whose record name and path both match the TTYTools configuration. It deliberately leaves the global SMB daemon enabled so other macOS shares are not disrupted. The configured external volume must be mounted before enabling the share.

For headless account setup, menu item **6. Initialize / check Mac SMB authentication** offers an explicit opt-in flow: it enables the legacy `SMB-NT` password-hash type through `pwpolicy`, then invokes `dscl` without a password argument so macOS prompts directly in the terminal. The user must re-enter the existing Mac account password as the password to apply; the secret is never passed in argv or saved by TTYTools. This legacy hash setup is not documented as a supported Apple automation API and must be validated on the target macOS release. Apple warns that Windows file-sharing passwords may be stored less securely; use this only on a trusted LAN. If the local macOS release rejects the legacy command, TTYTools reports the failure rather than attempting undocumented database edits.

After setup, use menu item **7. Test local SMB login** to validate the current account against the local SMB server. Windows connects using `\\<Mac-LAN-IP>\\<share-name>` and the Mac account credentials. TTYTools never opens firewall ports or configures router port forwarding.

## GPU fan control

Menu 5 builds a local AppleSMC controller on the Mac and installs an opt-in LaunchDaemon. The normal fan curve is driven only by detected GPU temperature sensors (Tg**), with editable speed percentages at 20, 30, 40, 50, 60, 70, 80, 90 and 100°C. Percentages are mapped from a 1000-RPM baseline to the hardware-detected maximum RPM.

The default curve is 0, 0, 10, 20, 35, 50, 70, 85 and 100 percent. The curve must be non-decreasing as temperature rises. It uses temperature smoothing, hysteresis, a short step-up delay and RPM ramp limiting to reduce oscillation and sudden fan noise.

A separate safety sensor set samples the available CPU, GPU and memory sensor families. If any selected safety sensor reaches 95°C, the controller requests maximum fan speed regardless of the GPU curve. If either the complete GPU control set or the safety set becomes unreadable for three consecutive polls, the controller releases fan control back to the SMC. The controller also returns the fan to macOS automatic control when stopped or paused.

The service runs independently of the terminal and is enabled at boot only after the user explicitly starts it. SMC writes require administrator privileges. Before starting, TTYTools checks for common competing fan-control apps and launchd helpers; do not run multiple SMC fan controllers at once. The feature currently targets Apple Silicon Macs; it does not modify GPU drivers, kernel extensions or thermal-management configuration.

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

TTYTools does not modify Apple system LaunchDaemons, Siri system daemons, third-party MDM profiles, SIP, FileVault, SSH, networking, GPU drivers, kernel extensions or thermal-management configuration. Fan SMC control is performed only through the explicitly enabled menu 5 feature; pausing, stopping, or losing readable thermal sensors returns control to macOS. The only Apple launch service the AI Lite Mode disables is the per-user AVConference LaunchAgent when the user explicitly chooses full FaceTime disable; its prior launchd enabled/disabled state is recorded and restored. The only configuration profile it creates is its own removable AirDrop restriction profile. It does not promise a fixed RAM saving: the actual benefit depends on which selected agents were resident and how much memory they used.

## Design principles

- CLI-first; no always-running TTYTools application daemon. The optional fan controller runs as a LaunchDaemon only after explicit activation.
- No Docker, Node.js, bundled Python runtime, or database is required; model publishing and the Splash launcher use the system/Homebrew Python 3.
- Changes are opt-in, recorded before application, and have an explicit restore path.
