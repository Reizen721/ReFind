# ReFind — Asynchronous Desktop Object-Finding Robot

> **First Prize, 16th China Educational Robot Contest** · Team Project  
> **Role:** Software architecture, FastAPI orchestrator, BLE-UART protocol, settle-gated temporal memory, Web/iPad console, hardware wiring, and automated verification (teammates handled mechanical chassis assembly, 3D-printed enclosure design, and bench operations).

## System Overview

ReFind addresses a common failure mode of tabletop single-frame vision: small personal items become hidden behind obstacles, papers, or outside the field of view.

- **Stage 1 (Fixed Pointer Prototype):** Fixed camera with pan servo and a three-state temporal memory (live visible, occluded history, and ambiguous re-check).
- **Stage 2 (Mobile Chassis):** Differential-drive tabletop robot driven by an **ATmega328P-based Arduino-compatible controller** powered by a **regulated 10,000 mAh Li-ion battery**, forward **HC-SR04** ultrasonic sensor, status LEDs, buzzer, **BLE-UART 9600 bps** link, and a front **ESP32-S3 Wi-Fi camera** (`320×240` MJPEG @ ~`0.5 Hz`).
- **Asynchronous Safety & Capture Sync:** Because the Wi-Fi stream lags BLE motion, firmware enforces a `1000 ms` quiet settle window after every wheel stop before capturing a new frame and strictly separates lost ultrasonic echoes from `< 150 mm` obstacle halts.

![ReFind Architecture](docs/images/architecture-en.png)

## Hardware Wiring & Power Supply

![Hardware Wiring Schematic](docs/images/wiring-schematic.png)

| Subsystem | Connection Role | Notes |
| --- | --- | --- |
| Main Power Supply | Regulated `10,000 mAh` Li-ion battery → controller board | Powers ATmega328P carrier and common `5 V / GND` peripheral bus |
| Left & Right Drive Servos | PWM control + power bus | Continuous-rotation servos (`1300 µs` / `1700 µs` fwd-rev, `1500 µs` stop) |
| Ultrasonic Ranger (HC-SR04) | Digital trigger & interrupt echo | ~`100 ms` polling, hard stop enforced at `< 150 mm` ahead |
| Tri-Color Status LEDs | Digital output channels | Red (found), Yellow (standby), Blue (active / scanning) |
| Passive Buzzer / Speaker | Audio PWM output | Target-found confirmation beep & bench tone |
| BLE-UART Bridge | `9600 bps` hardware UART (`TX ↔ RX`) | Async command & receipt link to PC / iPad console |
| ESP32-S3 Camera Module | Wireless `320×240` MJPEG (~`0.5 Hz`) | No hardware trigger wire; frame capture synced via `1000 ms` settle gate |

## Repository Structure

```text
ReFind/
├── refind/                   # Python / FastAPI backend & bilingual Web UI (/control, /demo)
│   └── static/               # Web workbench (with EN/CN i18n switcher) & demo views
├── firmware/
│   ├── ChassisController/    # ATmega328P differential drive, sonar & settle-gate firmware (.ino)
│   ├── ReFindNode/           # ESP32-S3 snapshot & pointer node sketch
│   ├── mechanics/            # 3D-printable brackets & mounts
│   └── probe_node.py         # Live HTTP snapshot & ACK latency probe
├── clients/
│   └── ipad-swift/           # Native iPad SwiftUI + CoreBluetooth bridge wrapper
├── docs/                     # Hardware notes, verification reports & wiring diagrams
├── tests/                    # Automated unit & workflow test suite
├── tools/                    # Black-box acceptance & demo helpers
├── config.example.toml       # Sample runtime configuration (no secrets committed)
├── requirements.txt
└── start.cmd
```

## Quick Start

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt
copy config.example.toml config.toml
$env:DEEPSEEK_API_KEY="your_api_key_here"   # Optional: offline fallback runs without a key
python -m refind --no-browser
```

Then open `http://127.0.0.1:8765/control?lang=en` (or `/demo?lang=en`) in your browser. Use the top-right `中文 / EN` toggle to switch languages.

## Verification Status & Known Limits

- **Verified:** Stage 1 unit & black-box retrieval checks (40 unit tests + 8/8 queries, 203 ms median), RC1 console test suite, BLE command receipts, 0.5 Hz camera synchronization, and `< 150 mm` forward sonar stops.
- **Open Hardware Limits:** Chassis currently uses timed open-loop pulses without encoders or an IMU and has no downward cliff sensors—end-to-end unassisted multi-surface autonomous patrol awaits P0 hardware upgrades.
