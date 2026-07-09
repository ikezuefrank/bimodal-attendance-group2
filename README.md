# Bimodal Attendance — Group 2

Two-factor classroom attendance: an **R503 fingerprint module** establishes who you
claim to be, and an **ECAPA-TDNN speaker model** checks that your voice agrees.
An ESP32-S3 handles the sensors and the OLED; a Flask server on the PC runs the
matching and keeps the browser and the device screen in sync.

Fingerprint gates identity — an unrecognised finger is rejected outright. The voice
score is advisory: it is shown as PASS/FAIL per row but does not remove you from the
register. That split is deliberate, and it defeats buddy-punching, since a lifted
fingerprint is useless without the matching voice.

## Get it

Scan to open this repository, or grab the ZIP directly:

| Repository | Download ZIP |
|:---:|:---:|
| <img src="qr/qr_repo.png" width="180" alt="QR to the repository"> | <img src="qr/qr_download_zip.png" width="180" alt="QR to the source ZIP"> |

## Install

You need **Python 3.12** (exactly — not 3.11, not 3.13) with *Add python.exe to PATH*
ticked during setup.

Download this repository, then double-click **`install.bat`**. It builds a virtual
environment, installs the CPU build of PyTorch, then the rest of the packages, and
verifies that every import the server performs at boot succeeds. Budget 10–20 minutes
and about 1 GB of download on the first run.

The ECAPA-TDNN weights are fetched from HuggingFace the first time the server starts,
so leave the internet on for that run. Everything after that is offline.

## Run

1. Wire and flash the ESP32-S3 — see [`Bimodal_Attendance_Group2.md`](Bimodal_Attendance_Group2.md) §2.
   The wire colours on the 6-pin R503 are not what the usual guides claim: **RXD is
   white**, and the green wire is tied to ground.
2. Plug the board in.
3. Double-click **`run_attendance.bat`** and open <http://127.0.0.1:5000>.

Enrol a student (fingerprint + a few voice samples), then start an attendance session.
Export to `.csv` or `.xlsx` from the page.

### Over USB or over WiFi

The firmware raises a SoftAP (`Attendance-G2`, password `attend1234`) alongside the USB
link and serves the same command protocol on `192.168.4.1:3333`. The server picks USB
when a serial port is present, otherwise WiFi; the header buttons force one or the other.

The board has no battery. Running it untethered over WiFi means powering it from a
charger or power bank — pulling the PC's USB cable with no other supply kills it.

## Layout

| Path | What it is |
|---|---|
| `install.bat` | First-time installer |
| `run_attendance.bat` | Launcher |
| `attendance_server.py` | Flask + SSE server; owns the serial/TCP link and the session state |
| `attendance_ui.html` | The single-page UI, mirrored to the device OLED |
| `group2_app.py` | `VerificationEngine` — matching, gallery, identity binding |
| `audio_common/` | ECAPA-TDNN and CAM++ wrappers, audio loading, cosine similarity |
| `esp32_group2/` | ESP32-S3 firmware: fingerprint, I2S mic, OLED, buzzer, SoftAP |
| `test_group2_pipeline.py` | Exercises the engine with no hardware attached |

## A note on data

Enrolment writes `identities.json`, `audio_gallery/` and `Data/` into this folder.
Those hold names, matric numbers, voice recordings and voice embeddings — biometric
identifiers belonging to real people. `.gitignore` keeps all of it out of the
repository, and it should stay that way.
