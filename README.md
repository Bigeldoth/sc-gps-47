# SpaceDrive GPS

> GPS navigation overlay for Star Citizen, based on OCR of the debug HUD `r_DisplayInfo 2`.

[![License: GPL v3](https://img.shields.io/badge/License-GPLv3-blue.svg)](LICENSE.txt)
[![Python: 3.10–3.14](https://img.shields.io/badge/Python-3.10%E2%80%933.14-yellow.svg)](https://www.python.org/)
[![Download](https://img.shields.io/github/v/release/Bigeldoth/sc-gps-47?label=download&include_prereleases)](https://github.com/Bigeldoth/sc-gps-47/releases/latest)

> **Installer hosted on the project VPS** — see the [latest release](https://github.com/Bigeldoth/sc-gps-47/releases/latest) for the direct download link, or fetch the always-current pointer at [`/releases/latest.json`](https://padek-interactive.tech/releases/latest.json).

SpaceDrive continuously reads local coordinates from the game's debug HUD (`Zone: <name> Pos: X Y Z`) and provides an always-on-top overlay with distance, heading and data freshness indicator. The zone name may vary. No `OOC` prefix is required.

## SpaceDrive 2.0 navigation modes

**Live** is the default, including after an update. It uses the existing OCR navigation.
**Beta** adds local ship instruments from the [Star Citizen Telemetry API](https://developers.robertsspaceindustries.com/sc/sdk/5.0.0/telemetry/).

1. Keep `r_DisplayInfo 2` enabled for coordinates. In Star Citizen, open Options → Comms, FOIP, VR & Head Tracking, select Local Only and enable Game Telemetry. Actions can stay off.
2. Press Shift+F2 in SpaceDrive. Under Navigation select Beta, enter the Game Telemetry Passphrase and save. Windows Credential Manager stores it under `SpaceDrive/StarCitizen/Telemetry`. To replace a regenerated passphrase enter the new one and save again.
3. In the pilot seat, HDG shows the compass heading. The speed readout is in m/s. SpaceDrive integrates recent speed samples to check for impossible jumps in OCR positions. On foot, during quantum travel or if the feed drops, regular OCR guidance takes over.
4. For a surface destination in the same known coordinate frame, BRG shows the experimental bearing and turn from the ship's nose when planetary altitude is available. The local north convention (+Z) still needs verification in game. TRK shows the turn from the direction of travel, which may differ during lateral or decoupled flight.
5. To display the optional **3D guidance arrow**, enable **Show arrow** under **Navigation** in Beta and save. Select a surface POI and press **GO**. Look near the bottom centre of the screen. The movable dial shows an orange **WAIT** reticle until it has a valid turn, then a turquoise arrow. Drag it to move it. **Lock position** lets clicks pass through to the game. Size ranges from 50% to 200%. **Recenter** returns it to the lower centre of the display after saving.

If coordinates or flight instruments become unavailable, the dial turns orange and shows **LOST**. It freezes the last valid turn for that destination until guidance resumes. The frozen angle is for reference only. It never feeds back into the bearing calculation or telemetry logs. Arrival, a confirmed zone change, changing the destination or resetting navigation clears the previous turn.

The flight line identifies missing inputs. **GPS** needs fresh HUD coordinates, **HDG** needs a valid ship heading, **ALT** needs planetary altitude, **ZONE** needs a matching coordinate frame, **SYNC** needs instruments paired with a new capture, and **BRG** needs a usable surface bearing. The application log records dial state changes and window position even when detailed flight recording is off.

The heading and arrow use the latest ship heading every 50 ms. Below 1 m/s,
only the surface bearing is smoothed, following the shortest arc across north.
At rest, a brief OCR dropout can retain guidance for up to 1.25 seconds from
the last fix while the instruments remain live. A new zone requires two
consistent fixes before the tracker changes frames. The displacement check
allows 3 m at rest and increases its margin with speed up to 20 m.

Switch back to Live and save to disconnect. Flight data stays on this computer.
SpaceDrive is an independent, free community project, unaffiliated with RSI and Cloud Imperium Games.

### Logging a flight test

Enable **Options → Debug → Record navigation telemetry** and save. Each OCR
result adds a line to `%LOCALAPPDATA%\SpaceDrive\logs\telemetry-*.jsonl`.
Disable recording after the flight. The log contains coordinates and target names.

- `hdg_deg` and `ship_speed_m_s` come from the nearest local game sample within
  100 ms of the screenshot. `speed_km_s` remains the OCR tracker estimate in km/s.
- `brg_deg` is the calculated surface bearing for a valid accepted fix.
  `heading_correction_deg` is the shortest signed turn from HDG to BRG (positive right).
  `raw_brg_deg` is the bearing before angular smoothing. The `filtered_x`,
  `filtered_y` and `filtered_z` fields identify the position used for guidance.
  `zone_pending` marks an unconfirmed change of coordinate frame.
- `t_capture` and `t_telemetry` are local monotonic seconds. A positive
  `telemetry_offset_ms` means the game sample arrived after capture.
  `telemetry_epoch` separates discontinuous streams.
- When speed validation runs, compare `ocr_displacement_m` with `travel_limit_m`
  over `fix_interval_s` since the last accepted fix. A failed speed check sets
  `reason` to `telemetry_speed`. Unavailable fields are null. Zero is a valid reading.

Use `python tools/replay_beta_flight.py --help` to replay a JSONL recording
offline with the relevant POIs and filter settings. Without a high-rate
instrument trace, the tool interpolates speed between recorded samples.

---

## Overview

```
┌─────────────────────────────────┐  ← MFD-style amber border
│ X:   4133.56   Y:  -1964.13    │  ← color evolves with freshness
│ Z:   -529.89                   │     (green → yellow → orange → red)
├─────────────────────────────────┤
│ ▶ asop hurL2                   │  ← current target
│   17 m   ↗▲   →42° ↑12°        │  ← distance + 3D arrow + relative heading
└─────────────────────────────────┘
```

**Indicator legend:**
- **Coordinate color**: continuous time interpolation. Green = fresh data (<3 s), yellow (3-7 s), orange (7-12 s), red = needs refresh.
- **3D arrow `↗▲`**: combined world direction. 8 cardinal directions (`↑↗→↘↓↙←↖`) in X/Y, plus `▲`/`▼` if Z elevation is significant.
- **Relative heading `→42° ↑12°`**: yaw/pitch offset from direction of movement (only when moving).

---

## Features

### Robust OCR reading
- **Hybrid OCR** identifies characters with the bundled ONNX `TinyGlyphCNN` model or NCC template matching. It locates glyphs on the Otsu image and classifies them on the enhanced grayscale image.
- **Tesseract** reads the navigation row using parallel Otsu and adaptive passes, plus a white-text pass when available. Hybrid mode skips this step when the glyph stage recovers both coordinates and zone. Full-text mode uses Tesseract alone.
- **Strict 3-4 decimal regex**: rejects degraded readings that caused ~17 m errors on saved POIs.
- **Post-OCR normalization**: fixes common artifacts (`Pos:_`, variants `lkm/Km/kn`, parasitic underscores).
- **Capture region**: width and height scale independently with the capture
  monitor's resolution (600x60 px at 1920x1080; 800x80 px at 2560x1440;
  1200x120 px at 3840x2160). The region starts at the top edge and reaches
  the right edge so trailing HUD units remain visible. Screenshot test mode
  uses the same geometry unless a custom crop is set.
- **Navigation line**: SpaceDrive looks for the matching coordinates on the
  SolarSystem and Root rows and reads the local row directly above them.
  This accounts for a Client header or an interior vehicle row. Short legacy
  captures retain the third-row fallback. SpaceDrive rejects meter-only
  vehicle rows with long instance IDs and converts units per axis.
  The cyan frame outlines the full capture.
- **Capture display**: choose **Options → General → Star Citizen display**, then
  save to switch the capture monitor without restarting. The default follows the
  primary display. Explicit choices are remembered by display identity rather
  than list order. Use **Refresh displays** after changing your display setup.
  If the selected display is unavailable, capture pauses until it reconnects or
  you choose another display. Use fullscreen or borderless mode so the HUD is at
  the top right of the selected display; window detection is not automatic.
- **Capture debug outline**: enable **Options → Debug → Show capture region** and save
  to show the actual OCR capture bounds. Disabled by default. The cyan outline
  stays outside the captured pixels, passes clicks through, and never takes focus.
  Edges outside the desktop are clipped. It follows the overlay visibility shortcut
  and is hidden in screenshot test mode. Save the option unchecked to remove it.

### Navigation
- **User POIs** stored in `%LOCALAPPDATA%\SpaceDrive\data\user_poi.json` — 8 community categories (hidden, cave, circuit, tactical, industry, logistics, loot, racing) shared with the SpaceDrive Community Hub.
- **3D Euclidean distance** in **planet-relative (OOC)** frame — invariant to planet orbits, unlike Root/SolarSystem frame.
- **Cross-OOC calculation refusal**: if target and player are not in the same ObjectContainer, overlay indicates this instead of showing false distance.
- **Import / export**: clipboard or JSON file, compatible with the SpaceDrive Community Hub.

### Quick snapshot hotkey
- `Shift+F3` freezes coordinates **at the exact moment of press** in a snapshot — value does not drift while dialog remains open.
- Refuses with overlay message if data is stale (red, > 9 s).

### Star Citizen MFD-style overlay
- Frame with fine amber border, semi-transparent black background.
- `WindowTransparentForInput` → never captures game mouse click.
- `WindowStaysOnTopHint` → stays visible over Star Citizen.
- Coordinate color progresses linearly with elapsed time since last valid OCR (dedicated 150 ms timer, independent of capture cycle).
- **Support on Tipeee** in the system-tray menu or the red button with the Tipeee
  logo in **Options → General** opens
  [Bigeldoth's support page](https://fr.tipeee.com/bigeldoth/) in your default browser.

---

## Installation

### Recommended: Windows installer (no Python required)

1. Go to the [latest release](https://github.com/Bigeldoth/sc-gps-47/releases/latest) and download **`SpaceDrive-Setup-vX.Y.Z.exe`** (~70 MB).
2. Double-click the installer and accept the UAC prompt.
3. The wizard installs SpaceDrive into `C:\Program Files\SpaceDrive\`. If Tesseract OCR is not already present, it is automatically downloaded from UB-Mannheim and installed silently — no extra step on your side.
4. Launch *SpaceDrive GPS* from the Start menu.

SpaceDrive 2.0 uses Tesseract for text recognition. The installer includes the ONNX glyph classifier and NCC templates. Choose **Options → OCR** to adjust the recognition mode.

On the first launch after an upgrade, older profiles automatically switch to Tesseract for text recognition. Your other settings, POIs and logs stay in `%LOCALAPPDATA%\SpaceDrive\`.

Requirements: Windows 10 / 11 (x64), internet during installation, ~150 MB of disk.

### From source (developers)

For contributors who want to run from a checkout instead of the installer.

Prerequisites:
- **Python 3.10–3.14** ([python.org](https://www.python.org/downloads/) — check "Add to PATH" at installation)
- **Tesseract OCR** ([UB-Mannheim build for Windows](https://github.com/UB-Mannheim/tesseract/wiki)) installed to `C:\Program Files\Tesseract-OCR\` (auto-detected)

```powershell
git clone https://github.com/Bigeldoth/sc-gps-47.git
cd sc-gps-47
python -m pip install -r requirements.txt
python src/main.py
```

### Build the installer yourself

```powershell
# Prerequisite: Inno Setup 6 (https://jrsoftware.org/isdl.php)
.\tools\build_installer.ps1
# -> dist\SpaceDrive-Setup-vX.Y.Z.exe
```

See [`docs/BUILD.md`](docs/BUILD.md) for the full build + Sandbox-test workflow.

---

## Application updates

Open **Options → Updates → Check for Updates** to check for a release. Optional startup checks are disabled by default; enabling them only notifies you when a newer, unskipped version is available.

- **Update Now** downloads and verifies a differential package for the exact installed version. Other versions use **Download Installer**. Existing releases need the full installer once to acquire the corrected updater.
- SpaceDrive GPS prepares the update, requests administrator permission when needed, and closes safely. A separate Windows helper replaces files after the application exits.
- **Wait for the completion confirmation, then reopen SpaceDrive GPS.** Starting the helper does not mean installation has completed.
- Replacements, additions and deletions are backed up or journaled. An application failure triggers restoration; an interrupted operation offers verified recovery actions or the full installer on the next launch.
- Preferences and personal POIs are preserved. Update logs are in `%LOCALAPPDATA%\SpaceDrive\logs\`; a source checkout is never patched in place.

See [the update audit](docs/UPDATE_AUDIT.md) for compatibility, validation and release details.

Releases follow [Semantic Versioning](https://semver.org/): compatible features increment MINOR, corrections alone increment PATCH, and incompatible changes increment MAJOR. See [the project versioning policy](docs/VERSIONING.md).

---

## In-game configuration

The overlay requires Star Citizen's **debug HUD** to be displayed:

1. Open the game console: **`** key (left of `1` on US keyboard, below `Esc` on FR keyboard).
2. Type `r_DisplayInfo 2` then Enter.
3. Debug HUD appears top right with `CamDir`, `Zone`, `Pos`, `FPS`, etc.

The overlay captures this area automatically.

---

## Keyboard shortcuts (default)

| Shortcut | Action |
|---|---|
| `Shift+F1` | Show/hide overlay |
| `Shift+F2` | Open options window |
| `Shift+F3` | **Quick snapshot** of current coordinates (POI saved at time T) |
| `Shift+F4` | Open POI manager |
| `Shift+F5` | **Stop navigation** (clear current target) |

Shortcuts are reconfigurable via `Shift+F2`.

---

## Configuration (`config.ini`)

| Section | Key | Default value | Description |
|---|---|---|---|
| `[OCR]` | `tesseract_path` | *(empty)* | Leave blank for automatic detection or enter the path to `tesseract.exe`. |
| `[OCR]` | `pipeline_mode` | `hybrid` | `hybrid` uses glyph recognition with Tesseract fallback. `full_text` runs Tesseract alone. |
| `[OCR]` | `glyph_engine` | `onnx` | In hybrid mode, choose `onnx` for the bundled classifier or `ncc` for template matching. |
| `[OCR]` | `scan_interval_ms` | `200` | Interval between two captures (ms) |
| `[Logging]` | `level` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` |
| `[Debug]` | `save_ocr_images` | `False` | Saves preprocessed images (`debug_capture_*.png`) on each scan |

---

## Architecture

```
┌──────────────────┐
│ ScreenCapture    │  mss → BGR → isolate_channel(auto) → upscale ×3 → CLAHE
│ (capture.py)     │  → 2 binary passes (Otsu / adaptive) + enhanced + raw BGR
└────────┬─────────┘
         ▼
┌──────────────────┐
│ OCRProcessor     │  Hybrid: ONNX or NCC glyph recognition, then Tesseract if needed
│ (ocr.py)         │  Full text: Tesseract alone
└────────┬─────────┘  → strict Pos regex + range validation
         ▼
┌──────────────────┐
│ NavigationEngine │  Load system + user POIs → set_target → distance
│ (navigation.py)  │  euclidienne planet-relative
└────────┬─────────┘
         ▼
┌──────────────────┐
│ VelocityTracker  │  Per-axis constant-velocity Kalman filter →
│ (velocity_tracker.py) │ movement heading + dead-reckoning (FRESH/COASTING/LOST)
└────────┬─────────┘
         ▼
┌──────────────────┐
│ GPSOverlay       │  PyQt6 transparent always-on-top → MFD frame
│ (main.py)        │  → color based on OCR age
└──────────────────┘
```

**Threading:**
- OCR worker on separate `QThread` (capture + OCR do not block UI).
- `HotkeyListener` (pynput) on its own thread → Qt signals with mandatory `QueuedConnection`.

**Coordinate frame:**
- SpaceDrive reads the **local zone coordinates** for POIs and
  navigation. Its zone name no longer needs an `OOC_` prefix. The interior
  container row above and the Root/SolarSystem rows below are not coordinate sources.
- The saved POI field `ooc` remains the zone identifier for compatibility.

---

## Anti-cheat security

SpaceDrive is **100% external**:
- Screenshot capture via `mss` (equivalent to Windows screenshot).
- No reading/writing in Star Citizen process.
- No DLL injection, hooks, or game file modification.
- PyQt6 overlay is a standard Windows window, transparent to clicks.

Beta mode reads the official local telemetry stream. It sends no gameplay commands.

---

## Contributing

1. Fork → branch `feat/...` or `fix/...`
2. Tests: `python -m pytest tests/`
3. Commits in English, conventional format (`feat:`, `fix:`, `refactor:`)
4. PR to `main`

User-facing code (displayed messages, logs) is in English. Code comments are also in English.

Bug reports and feature requests: [GitHub issues](https://github.com/Bigeldoth/sc-gps-47/issues). OCR pipeline design notes: [`docs/OCR_OPTIMIZATION_PLAN.md`](docs/OCR_OPTIMIZATION_PLAN.md).

---

## License

GNU General Public License v3.0 or later — see [LICENSE.txt](LICENSE.txt).

SpaceDrive depends on PyQt6 (GPL-3) for the overlay; the project is therefore
distributed under the same license to remain compatible.

---

## Credits

- **Tesseract OCR** — main OCR engine
- **mss** — fast screenshot capture
- **PyQt6** — overlay
- **pynput** — global hotkeys

Star Citizen community — `o7`
