# Bimodal Biometric Attendance System — Group 2

**Modalities:** Fingerprint (R307/R503, matched on-module) **+** Voice / Speaker (ECAPA‑TDNN, matched on PC)
**Board:** ESP32‑S3 (native USB‑C → PC serial)
**Engineer (wiring):** Olayinka Moyinoluwa · **Software:** this repo

---

## 1. The idea

A two‑factor attendance terminal. A student authenticates with **something they are** twice:

1. **Touch the fingerprint sensor.** The R307/R503 module matches the finger *on the module itself* and returns a stored **finger ID** + a confidence score. No fingerprint math ever happens on the PC.
2. **Speak after the prompt.** The instant the finger is recognised, the **OLED shows a short countdown** ("Speak your name in 3 … 2 … 1"), then "● Recording". The I²S microphone records ~3 s of the student saying their name. The ESP32 streams that audio over USB to the PC, which embeds it with **ECAPA‑TDNN** and compares it to the enrolled voice gallery.

The PC accepts the student **only if both factors agree on the same person**: the finger ID resolves to identity *X*, the voice also matches identity *X* above threshold, and *X*'s `{Name, Matric}` is logged to a live, exportable attendance table. This defeats buddy‑punching — a stolen/spoofed finger is useless without the matching voice, and vice‑versa.

```
┌─────────────┐  finger touch   ┌───────────────────────────┐
│  Student    │ ───────────────▶│ ESP32-S3                  │
│             │                 │  1. Fingerprint search    │  finger_id + conf (on-module)
│             │  OLED prompt    │  2. OLED countdown 3-2-1  │
│   "Frank"   │◀─── "Speak…" ───│  3. I2S record ~3s        │
│             │ ───── voice ───▶│  4. Stream over USB       │
└─────────────┘                 └────────────┬──────────────┘
                                              │ CAPTURE frame (USB serial, 921600)
                                              ▼
                              ┌────────────────────────────────┐
                              │ PC  (group2_app.py, venv)      │
                              │  • ECAPA-TDNN voice embedding  │
                              │  • match speaker gallery       │
                              │  • finger_id → identities.json │
                              │  • DECISION: both agree?       │
                              │  • log Name + Matric + scores  │
                              │  • live table → Excel/CSV      │
                              └────────────────────────────────┘
```

---

## 2. Hardware & wiring

> **⚠️ Fingerprint wiring corrected 2026-06-17 — verified on hardware.**
> The original `Bimodal_System_Wiring_Guide.docx` color map was **wrong for this R503 unit**: it had **green = RX** and **white = touch power**. In reality, on this module **green is tied to ground** and the true **RXD is the WHITE wire**.
> Proven by driving the sensor directly from a USB‑TTL adapter (ESP32 bypassed): `VerifyPassword` ACKed at **57600 baud**, and a full **enroll + match** succeeded (id #1, confidence 294) — but only once **white** was used as RX. The table below is the corrected, verified wiring; any reference to *green→GPIO1* or *white = touch power* in the §2.1 notes is **superseded** by this table.
>
> **Firmware:** set `PIN_FP_TX = 18` in `esp32_group2.ino` (was `1`) to match white→GPIO18. `PIN_FP_RX = 2` and `PIN_FP_WAKE = 5` are already correct.

Everything runs on **3.3 V** — the breadboard rails fan out the ESP32‑S3's single `3v3` and `GND` pins. **Do not use 5 V** on any of these parts.

| Subsystem | Signal | ESP32‑S3 GPIO | Notes |
|---|---|---|---|
| **OLED** (SSD1306, I²C) | SCL | **GPIO 42** | I²C clock |
| | SDA | **GPIO 41** | I²C data |
| | VCC / GND | 3v3 rail / GND rail | addr `0x3C` |
| **I²S mic** (INMP441) | SCK (BCLK) | **GPIO 15** | bit clock |
| | WS (LRCL) | **GPIO 16** | word select |
| | SD (DOUT) | **GPIO 17** | data out → ESP |
| | VDD / GND | 3v3 rail / GND rail | |
| **Fingerprint** (R503, UART) | 🟡 Yellow = sensor **TX** | **GPIO 2** (ESP **RX**) | crossover! |
| | ⚪ White = sensor **RX** | **GPIO 18** (ESP **TX**) | crossover! — corrected (was green→GPIO1) |
| | 🔵 Blue = touch **wakeup** | **GPIO 5** | HIGH when touched |
| | 🟢 Green = internal GND / shield | — | **NOT used — leave unconnected** |
| | 🔴 Red / ⚫ Black | 3v3 rail / GND rail | 3.3 V logic only |
| **Buzzer** (2‑pin) | + | **GPIO 4** | driven from GPIO |
| | − | GND rail | |

### 2.1 Connection review — what's correct, what to double‑check

✅ **Correct as drawn**
- **UART crossover** (sensor‑TX→GPIO2, sensor‑RX→GPIO18) is right. Adafruit_Fingerprint runs on `Serial1` at 57600 baud here. *(Sensor‑RX is the **white** wire on GPIO18 — see the §2 correction.)*
- **I²C remap** to GPIO41/42 is fine on the S3 (we call `Wire.begin(41, 42)`).
- **I²S pins** 15/16/17 are valid output/input‑capable GPIOs — fine.
- **Wakeup on GPIO5** is fine as a digital input and is RTC‑capable (can also wake the S3 from deep sleep later).
- **All‑3.3 V** rail is the correct choice for R503 and the INMP441.

⚠️ **Check these before powering on**
1. **INMP441 `L/R` pin is not in the guide.** The mic has a 6th pin (`L/R`, channel select) that *must* be tied somewhere. **Tie `L/R` → GND** (left channel) to match the firmware (`I2S_STD_SLOT_LEFT`). Left floating, the mic output is undefined and you may get silence/noise. *This is the one wiring item I'd add to the guide.*
2. **GPIO2 / GPIO18 for the fingerprint UART are safe general‑purpose pins on the ESP32‑S3.** The board's USB‑to‑PC serial is the **CH343 on UART0 (GPIO43/44)**, so GPIO2 and GPIO18 stay free. (ESP‑TX was originally GPIO1 — a perfectly healthy pin — but the green wire on it read grounded; the real RX is **white**, now on GPIO18, see the §2 correction.) Don't reuse a GPIO1/GPIO3 pinout on a **classic ESP32**, where those are the USB‑serial UART0.
3. **Buzzer straight off GPIO4.** Fine for a tiny passive/active buzzer, but an active buzzer can pull 30–40 mA, near the GPIO limit. If it's weak or the ESP browns out when it beeps, drive it through an NPN transistor (base→GPIO4 via 1 kΩ, buzzer on collector) or a small MOSFET. Not a wiring error — just a robustness note.
4. **GPIO5 must read LOW at idle.** The R503 "wakeup/touch" line should idle low and go HIGH on touch. Add a pull‑down (`INPUT_PULLDOWN`) — the firmware does this — so a floating wire doesn't false‑trigger.
5. **3v3 current budget.** Fingerprint scan (~50 mA peak) + OLED (~20 mA) + mic (~1.5 mA) is comfortably under a typical S3 dev‑board 3.3 V regulator (≥ 600 mA). Only a concern if you also add the buzzer beep at the same instant as a scan — stagger them (the firmware beeps *after* the scan).

> **Bottom line:** the documented wiring is sound for an ESP32‑S3. The single must‑fix is **tie the mic's `L/R` pin to GND**; everything else is optional hardening.

---

## 3. Serial protocol (ESP32 → PC)

USB‑CDC serial at **921600 baud**. One successful interaction emits one length‑prefixed binary frame:

```
CAPTURE|finger_id=<id>|finger_conf=<c>|sr=16000|bits=16|ch=1|audio_len=<M>|crc=<sum16>\n
<M raw little-endian int16 PCM bytes>
\nEND\n
```

- `crc` = sum of all PCM bytes modulo 65536 (cheap integrity check; PC re‑computes and rejects mismatches).
- Non‑capture lines are human‑readable status/telemetry the PC just logs:
  - `LOG|...` free text (boot, mic init, etc.)
  - `EVENT|finger=nomatch` — finger touched but not recognised (no audio sent).
  - `ENROLL|...` — replies during a PC‑triggered fingerprint enrolment.

PC → ESP32 commands (newline‑terminated text):
- `PING` → ESP replies `LOG|pong`.
- `ENROLL <id>` → start on‑module fingerprint enrolment into slot `<id>` (two finger presses); ESP streams `ENROLL|step=...` lines and finally `ENROLL|ok=<id>` or `ENROLL|fail=<reason>`.

---

## 4. ESP32 firmware (`esp32_group2.ino`)

Arduino‑ESP32 core **3.x**. Libraries: **Adafruit Fingerprint Sensor Library**, **Adafruit SSD1306** + **Adafruit GFX**, and the core's **`ESP_I2S`** (`#include <ESP_I2S.h>`).

Loop:
1. OLED idle screen: *"Place finger"*.
2. Wait for `GPIO5` HIGH (touch) **or** a positive `finger.getImage()`.
3. `finger.fingerSearch()` → `finger_id`, `confidence`.
   - No match → error beep, OLED *"Not recognized"*, send `EVENT|finger=nomatch`.
4. Match → success beep, OLED *"Hi #id"*, then **countdown 3‑2‑1** on the OLED, then *"● Recording"*.
5. Record ~3 s from the I²S mic into a PCM buffer (16 kHz, 16‑bit, mono, left slot).
6. Emit the `CAPTURE` frame, OLED *"Sent ✓ — verifying"*, return to idle.

Also services `ENROLL <id>` from the PC for adding new fingers.

---

## 5. PC app (`group2_app.py`)

Tkinter desktop app (Tkinter ships with Python — no extra install). Reuses **`audio_common.ecapa_tdnn_wrapper.ECAPATDNNWrapper`** — model loading is **not** re‑implemented.

- **Serial thread** parses `CAPTURE` frames, verifies `crc`, writes the PCM to a temp `.wav`.
- **Voice match:** `ECAPATDNNWrapper.get_embedding(wav)` → cosine vs. `audio_gallery/gallery_ecapa.npz`.
- **Identity resolution:** `identities.json` maps **`finger_id → {name, matric}`** *and* **`speaker_label → {name, matric}`**.
- **Decision** (`process_capture`, importable & unit‑testable without hardware):
  - finger must be a known id, **and**
  - speaker cosine ≥ `SPEAKER_THRESHOLD` (default **0.35**), **and**
  - the speaker's matched label resolves to the **same person** as the finger id.
  - else `Status = Rejected` with the reason (`unknown finger`, `voice below threshold`, `voice/finger mismatch`).
- **Live table** (Treeview): `# · Name · Matric · Modalities · FingerConf · SpeakerScore · Timestamp · Status`.
- **Download Excel** → `attendance.xlsx` (pandas + openpyxl); auto‑saves `attendance.csv` after every row.
- **De‑dup:** each identity logged once per session (toggle in the UI).

### Decision matrix

| Finger | Voice ≥ thr | Same person | Result |
|---|---|---|---|
| known | ✓ | ✓ | ✅ **Present** |
| known | ✓ | ✗ | ❌ Rejected — voice/finger mismatch |
| known | ✗ | — | ❌ Rejected — voice below threshold |
| unknown | — | — | ❌ Rejected — unknown finger |

---

## 6. Enrollment

Two things must be enrolled per student: the **fingerprint** (on the module) and the **voice** (in the gallery), both bound to the same `{Name, Matric}`.

1. **Fingerprint:** in the app, *Enroll Finger* → enter slot id → follow OLED prompts (two presses). Note the assigned `finger_id`.
2. **Voice:** drop 10–20 short clips of the student saying their name into `Data/<Name>/audios/`, then rebuild:
   ```
   venv\Scripts\python.exe build_audio_gallery.py --model ecapa
   ```
3. **Bind identity:** add the mapping to `identities.json`:
   ```json
   {
     "fingers": { "1": "Frank Ikezue" },
     "speakers": {
       "Frank Ikezue": { "name": "Frank Ikezue", "matric": "CPE/2020/001" }
     }
   }
   ```
   (`fingers` maps the module slot id to a speaker‑gallery label; `speakers` maps that label to the printed Name + Matric.)

---

## 7. Run & test

```bat
:: 1. one-time: gallery + deps (deps already installed: pyserial, openpyxl)
venv\Scripts\python.exe build_audio_gallery.py --model ecapa

:: 2. offline pipeline self-test (no hardware needed) — proves ECAPA + decision logic
venv\Scripts\python.exe test_group2_pipeline.py

:: 3. live: flash esp32_group2.ino, plug the S3 in, then
venv\Scripts\python.exe group2_app.py
```

`test_group2_pipeline.py` synthesises a `CAPTURE` frame from a real clip in `Data/`, runs it through the exact `process_capture()` path the live app uses, and prints the decision — so you can validate the software before the board is wired.

---

## 8. Files

| File | What |
|---|---|
| `esp32_group2.ino` | ESP32‑S3 firmware (fingerprint + OLED countdown + I²S record + serial stream) |
| `group2_app.py` | PC Tkinter app (serial, ECAPA verify, decision, live table, Excel export, enroll) |
| `test_group2_pipeline.py` | Hardware‑free end‑to‑end test of the verify/decision pipeline |
| `identities.json` | finger_id → person and speaker_label → {name, matric} |
| `audio_gallery/gallery_ecapa.npz` | enrolled voice embeddings (built from `Data/`) |
</content>
</invoke>
