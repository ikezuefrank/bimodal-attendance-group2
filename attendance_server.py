"""
Bimodal Attendance — web server (PC orchestrator).

Flask + Server-Sent-Events. Owns the serial link to the ESP32 terminal,
drives the enroll / attendance workflows, and pushes every prompt, countdown
and beep to BOTH the OLED (via SCREEN/BIG/BEEP commands) and the browser (via
SSE) at the same instant, so the two screens stay in sync.

Voice work reuses group2_app.VerificationEngine (no model code reimplemented).

Run:  venv\\Scripts\\python.exe attendance_server.py   then open http://127.0.0.1:5000
"""
import argparse, json, queue, re, socket, sys, threading, time
from datetime import datetime
from pathlib import Path

import serial
import serial.tools.list_ports as list_ports
from flask import Flask, request, jsonify, Response, send_file

ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT))
from group2_app import VerificationEngine, DATA_DIR, XLSX_PATH, CSV_PATH   # noqa: E402
from audio_common.audio_utils import cosine_similarity                     # noqa: E402

UI_HTML = ROOT / "attendance_ui.html"
BAUD = 921600
VOICE_THRESHOLD_PCT = 52   # voice ID passes only at >= 52% similarity to the enrolled voice
AP_HOST = "192.168.4.1"    # ESP32 SoftAP gateway (used when no USB is present)
AP_PORT = 3333

# ---------------------------------------------------------------- globals
engine = VerificationEngine()
esp = None
app = Flask(__name__)

subscribers = []
subscribers_lock = threading.Lock()

rows = []                       # attendance rows this session
session_present = set()         # names already marked present
enrolled = []                   # students enrolled this session
worker = None
ctrl = {"next": threading.Event(), "stop": threading.Event()}


# ---------------------------------------------------------------- SSE bus
def publish(msg):
    with subscribers_lock:
        for q in list(subscribers):
            q.put(msg)


def sse(msg):
    return "data: " + json.dumps(msg) + "\n\n"


def status_msg():
    return {"type": "status",
            "serial": bool(esp and esp.connected),
            "port": esp.name if esp else None,
            "mode": esp.mode if esp else "auto",
            "model": engine._wrapper is not None,
            "enrolled": len(engine.identities["fingers"]),
            "present": len(rows)}


# ---------------------------------------------------------------- serial
def find_esp_port(preferred=None):
    ports = list(list_ports.comports())
    if preferred:
        for p in ports:
            if p.device == preferred:
                return preferred
    for needle in ("303A", "55D3"):                  # native ESP USB, then CH343
        for p in ports:
            if needle in (p.hwid or "").upper():
                return p.device
    return ports[0].device if ports else None


def parse_event(text):
    if text == "READY":
        return {"type": "ready"}
    if text.startswith("LOG|"):
        return {"type": "log", "msg": text[4:]}
    if text.startswith("EVENT|"):
        parts = text[6:].split("|")
        head = parts[0]
        if head.startswith("finger="):
            d = {"type": "finger", "result": head.split("=", 1)[1]}
            for p in parts[1:]:
                if "=" in p:
                    k, v = p.split("=", 1)
                    d[k] = int(v) if v.lstrip("-").isdigit() else v
            return d
        if head.startswith("cap="):
            ok = len(parts) > 1 and parts[1] == "ok"
            d = {"type": "cap", "buf": int(head.split("=", 1)[1]), "ok": ok}
            if not ok:
                d["why"] = parts[2] if len(parts) > 2 else (parts[1] if len(parts) > 1 else "")
            return d
        if head == "store":
            ok = len(parts) > 1 and parts[1] == "ok"
            d = {"type": "store", "ok": ok}
            if ok and len(parts) > 2:
                d["id"] = int(parts[2])
            if not ok:
                d["why"] = parts[2] if len(parts) > 2 else (parts[1] if len(parts) > 1 else "")
            return d
    return {"type": "raw", "text": text}


class SerialTransport:
    def __init__(self, port, baud=BAUD):
        self.ser = serial.Serial(port, baud, timeout=0.2)
        self.name = f"USB {port}"
        time.sleep(0.3)
        try:
            self.ser.reset_input_buffer()
        except Exception:
            pass

    def read(self, n):          # b"" on no-data; raises on disconnect
        return self.ser.read(n)

    def write(self, b):
        self.ser.write(b); self.ser.flush()

    def close(self):
        try:
            self.ser.close()
        except Exception:
            pass


class TcpTransport:
    def __init__(self, host, port):
        self.sock = socket.create_connection((host, port), timeout=4)
        self.sock.settimeout(0.2)
        self.name = f"WiFi {host}:{port}"

    def read(self, n):          # b"" on timeout; raises on close
        try:
            d = self.sock.recv(n)
            if d == b"":
                raise ConnectionError("peer closed")
            return d
        except socket.timeout:
            return b""

    def write(self, b):
        self.sock.sendall(b)

    def close(self):
        try:
            self.sock.close()
        except Exception:
            pass


class LinkManager(threading.Thread):
    """One link to the ESP, auto-selected: USB serial if plugged in, else WiFi TCP."""

    def __init__(self):
        super().__init__(daemon=True)
        self.t = None
        self.connected = False
        self.name = "—"
        self.mode = "auto"               # auto | usb | wifi (chosen from the GUI)
        self.inbox = queue.Queue()
        self._wlock = threading.Lock()
        self._stop = threading.Event()
        self._switch = threading.Event()

    def set_mode(self, mode):
        self.mode = mode
        self._switch.set()               # drop & reconnect using the new preference

    def _open(self):
        if self.mode in ("auto", "usb"):
            port = find_esp_port()
            if port:
                try:
                    return SerialTransport(port)
                except Exception as e:
                    publish({"type": "log", "msg": f"USB {port} open failed: {e}"})
            if self.mode == "usb":
                return None              # USB-only: don't fall back to WiFi
        if self.mode in ("auto", "wifi"):
            try:
                return TcpTransport(AP_HOST, AP_PORT)
            except Exception:
                return None
        return None

    def send(self, cmd):
        with self._wlock:
            if self.t:
                try:
                    self.t.write((cmd + "\n").encode())
                except Exception as e:
                    publish({"type": "log", "msg": f"link write err: {e}"})
        publish({"type": "tx", "cmd": cmd})

    def clear_inbox(self):
        try:
            while True:
                self.inbox.get_nowait()
        except queue.Empty:
            pass

    def wait_event(self, types, timeout):
        end = time.time() + timeout
        while time.time() < end:
            try:
                ev = self.inbox.get(timeout=max(0.05, end - time.time()))
            except queue.Empty:
                break
            if ev["type"] in types:
                return ev
        return None

    def _read_line(self):
        line = bytearray()
        while not self._stop.is_set():
            b = self.t.read(1)
            if not b:
                if line:
                    continue
                return None
            if b == b"\n":
                return bytes(line)
            if b != b"\r":
                line += b

    def _read_exact(self, n):
        out = bytearray()
        while len(out) < n and not self._stop.is_set():
            chunk = self.t.read(n - len(out))
            if chunk:
                out += chunk
        return bytes(out)

    def _handle_capture(self, header):
        kv = {}
        for part in header.split("|")[1:]:
            if "=" in part:
                k, v = part.split("=", 1); kv[k] = v
        try:
            n = int(kv["audio_len"]); sr = int(kv.get("sr", 16000))
        except (KeyError, ValueError):
            return
        pcm = self._read_exact(n)
        for _ in range(3):
            t = self._read_line()
            if t is not None and t.strip() == b"END":
                break
        if len(pcm) == n:
            self.inbox.put({"type": "capture", "pcm": pcm, "sr": sr})
        else:
            publish({"type": "log", "msg": f"short audio {len(pcm)}/{n}"})

    def _drop(self):
        if self.t:
            self.t.close()
        self.t = None
        self.connected = False
        self.name = "—"
        publish(status_msg())

    def run(self):
        while not self._stop.is_set():
            if self._switch.is_set():
                self._switch.clear()
                self._drop()
            if self.t is None:
                self.t = self._open()
                if self.t is None:
                    self.connected = False
                    time.sleep(1.5)
                    continue
                self.connected = True
                self.name = self.t.name
                publish({"type": "log", "msg": f"link up: {self.name}"})
                publish(status_msg())
            try:
                line = self._read_line()
                if line is None:
                    continue
                text = line.decode("latin1", "ignore").strip()
                if not text:
                    continue
                if text.startswith("CAPTURE|"):
                    self._handle_capture(text)
                else:
                    self.inbox.put(parse_event(text))
                    publish({"type": "esp", "line": text})
            except Exception as e:
                publish({"type": "log", "msg": f"link lost: {e}"})
                self._drop()
        self._drop()


# ---------------------------------------------------------------- helpers
def format_name(name):
    """First letter of every word capitalised, the rest lower-cased, so the
    stored name is consistent no matter how the operator typed it
    ('FRANK ikezue' or 'frank IKEZUE' -> 'Frank Ikezue'). Hyphen/apostrophe
    compounds are capitalised per part (ada-obi -> Ada-Obi, n'goz -> N'Goz)."""
    titled = re.sub(r"[A-Za-z]+", lambda m: m.group(0).capitalize(), name or "")
    return " ".join(titled.split())          # also collapses stray whitespace


def format_matric(matric):
    """Matric numbers are stored upper-cased (cpe/2020/001 -> CPE/2020/001)."""
    return " ".join((matric or "").upper().split())


def screen(l1="", l2="", l3=""):
    esp.send(f"SCREEN|{l1}|{l2}|{l3}")
    publish({"type": "prompt", "line1": l1, "line2": l2, "line3": l3, "big": None})


def big_digit(d):
    esp.send(f"BIG {d}")
    publish({"type": "prompt", "big": str(d)})


def tone(name):
    """Named action sound — distinct rhythm on the buzzer + pitched tone in the UI."""
    esp.send(f"TONE {name}")
    publish({"type": "beep", "name": name})


_TONE_FOR_COUNT = {1: "prompt", 2: "ok", 3: "error"}

def beep(n=1):
    tone(_TONE_FOR_COUNT.get(n, "prompt"))


def countdown(n=3):
    for d in range(n, 0, -1):
        if ctrl["stop"].is_set():
            return
        big_digit(d); time.sleep(1)


def model_ready():
    return engine._wrapper is not None


def next_free_slot():
    used = {int(k) for k in engine.identities["fingers"]}
    i = 1
    while i in used:
        i += 1
    return i


def add_row(name, matric, fingerprint, speaker, finger_pct, voice_pct, status):
    row = {"n": len(rows) + 1, "name": name, "matric": matric,
           "fingerprint": "PASS" if fingerprint else "FAIL",
           "speaker": "—" if speaker is None else ("PASS" if speaker else "FAIL"),
           "finger_pct": finger_pct, "voice_pct": voice_pct,
           "time": datetime.now().strftime("%H:%M:%S"), "status": status}
    rows.append(row)
    publish({"type": "att_row", "row": row})
    _autosave()


def _autosave():
    try:
        import pandas as pd
        pd.DataFrame([{ "#": r["n"], "Name": r["name"], "Matric": r["matric"],
            "Fingerprint": r["fingerprint"], "Speaker": r["speaker"],
            "Finger %": r["finger_pct"], "Voice %": r["voice_pct"],
            "Time": r["time"], "Status": r["status"]} for r in rows]
        ).to_csv(CSV_PATH, index=False)
    except Exception:
        pass


def list_students():
    out = []
    for slot, label in engine.identities["fingers"].items():
        info = engine.identities["speakers"].get(label, {})
        out.append({"slot": int(slot), "name": info.get("name", label),
                    "matric": info.get("matric", "—")})
    out.sort(key=lambda s: s["slot"])
    return out


# ---------------------------------------------------------------- workflows
def run_enroll(name, matric, voice_count):
    esp.clear_inbox()
    slot = next_free_slot()
    publish({"type": "phase", "mode": "enroll", "name": name, "matric": matric, "slot": slot})

    beep(1)
    screen("Enroll", name[:16], "Place finger 1/2")
    publish({"type": "enroll_step", "step": "Place your finger (scan 1 of 2)"})
    esp.send("CAP 1")
    ev = esp.wait_event(["cap"], 25)
    if not (ev and ev["ok"]):
        return _enroll_fail("First scan failed — try again.")

    beep(1)
    screen("Enroll", "Lift finger", "place again 2/2")
    publish({"type": "enroll_step", "step": "Lift, then place the same finger again (2 of 2)"})
    time.sleep(1.6)
    screen("Enroll", name[:16], "Place finger 2/2")
    esp.send("CAP 2")
    ev = esp.wait_event(["cap"], 25)
    if not (ev and ev["ok"]):
        return _enroll_fail("Second scan failed — try again.")

    esp.send(f"STORE {slot}")
    ev = esp.wait_event(["store"], 10)
    if not (ev and ev["ok"]):
        return _enroll_fail("Could not save the fingerprint — try again.")
    beep(2)
    screen("Finger OK", name[:16], "now your voice")
    publish({"type": "enroll_step", "step": "Fingerprint enrolled ✓ — now record your voice"})

    audio_dir = DATA_DIR / name / "audios"
    audio_dir.mkdir(parents=True, exist_ok=True)
    got = 0
    for i in range(1, voice_count + 1):
        if ctrl["stop"].is_set():
            return _enroll_fail("Cancelled.")
        screen(f"Voice {i}/{voice_count}", "Say your name", "after 3 - 2 - 1")
        publish({"type": "enroll_step", "step": f"Voice sample {i} of {voice_count}: get ready"})
        beep(1)
        countdown(3)
        screen("Recording...", "speak now", "")
        publish({"type": "enroll_step", "step": f"Recording voice {i}/{voice_count}…"})
        tone("record")
        esp.send("RECORD")
        cap = esp.wait_event(["capture"], 12)
        if not cap:
            publish({"type": "log", "msg": f"voice sample {i} not received"})
            continue
        engine.write_wav(audio_dir / f"enroll_{i:02d}.wav", cap["pcm"], cap["sr"])
        got += 1
        publish({"type": "enroll_progress", "voice_done": got, "voice_total": voice_count})

    if got == 0:
        return _enroll_fail("No voice samples captured.")

    screen("Building", "voice model...", "")
    publish({"type": "enroll_step", "step": "Building voice model…"})
    try:
        clips = engine.enroll_speaker_from_dir(name)
    except Exception as e:
        return _enroll_fail(f"Voice model failed: {e}")
    engine.bind_identity(slot, name, matric)

    tone("done")
    screen("Enrolled!", name[:16], "done")
    enrolled.append({"name": name, "matric": matric, "slot": slot, "clips": clips})
    publish({"type": "enroll_done", "name": name, "matric": matric,
             "slot": slot, "clips": clips, "list": enrolled})
    publish({"type": "students", "list": list_students()})
    esp.send("IDLE")
    publish(status_msg())
    publish({"type": "phase", "mode": "idle"})


def _enroll_fail(msg):
    beep(3)
    screen("Failed", msg[:16], "")
    publish({"type": "enroll_error", "error": msg})
    esp.send("IDLE")
    publish({"type": "phase", "mode": "idle"})


def run_attendance(mode):
    esp.clear_inbox()
    publish({"type": "phase", "mode": "attendance", "att_mode": mode})
    beep(1)
    misses = 0
    while not ctrl["stop"].is_set():
        screen("Attendance", "Place finger", "")
        publish({"type": "att_status", "msg": "Waiting for fingerprint…"})
        esp.send("SCAN ON")
        ev = esp.wait_event(["finger"], 5)
        esp.send("SCAN OFF")

        if ev is None:
            if mode == "live":
                misses += 1
                beep(1)
                publish({"type": "att_status", "msg": f"No finger detected — prompt {misses}/10"})
                if misses >= 10:
                    publish({"type": "att_end", "reason": "No fingerprint after 10 prompts — session ended."})
                    break
            continue
        misses = 0

        if ev["result"] == "nomatch":
            beep(3)
            screen("REJECTED", "not recognised", "try again")
            publish({"type": "att_reject", "msg": "Fingerprint not recognised — not added."})
            if not _advance(mode):
                break
            continue

        fid = int(ev.get("id", -1)); conf = int(ev.get("conf", 0))
        label = engine.label_for_finger(fid)
        if not label:
            beep(3)
            screen("REJECTED", f"finger #{fid}", "not enrolled")
            publish({"type": "att_reject", "msg": f"Finger #{fid} is not enrolled — not added."})
            if not _advance(mode):
                break
            continue

        name, matric = engine.person_for_label(label)
        if name in session_present:
            beep(1)
            publish({"type": "att_status", "msg": f"{name} already marked present"})
            if not _advance(mode):
                break
            continue

        # voice (advisory)
        screen(f"Hi {name[:12]}", "Say your name", "after 3 - 2 - 1")
        publish({"type": "att_status", "msg": f"{name} identified — recording voice"})
        beep(1)
        countdown(3)
        screen("Recording...", "speak now", "")
        tone("record")
        esp.send("RECORD")
        cap = esp.wait_event(["capture"], 12)
        speaker = None; voice_pct = 0
        if cap and model_ready():
            try:
                emb = engine.embed_pcm(cap["pcm"], cap["sr"])
                person_emb = engine.gallery.get(label)
                if person_emb is not None:
                    score = float(cosine_similarity(emb, person_emb))   # match to the CLAIMED person
                    voice_pct = max(0, min(100, round(score * 100)))
                    speaker = voice_pct >= VOICE_THRESHOLD_PCT
            except Exception as e:
                publish({"type": "log", "msg": f"voice verify error: {e}"})

        finger_pct = min(100, round(conf / 2))      # sensor match score -> %
        session_present.add(name)
        add_row(name, matric, True, speaker, finger_pct, voice_pct, "Present")
        tone("done")
        screen(name[:16], "PRESENT", f"voice {voice_pct}%")
        if not _advance(mode):
            break

    esp.send("IDLE")
    publish({"type": "phase", "mode": "idle"})
    publish(status_msg())


def _advance(mode):
    if ctrl["stop"].is_set():
        return False
    if mode == "manual":
        publish({"type": "att_status", "msg": "Click NEXT for the next student"})
        ctrl["next"].clear()
        while not ctrl["next"].wait(0.2):
            if ctrl["stop"].is_set():
                return False
        return True
    beep(1)
    publish({"type": "att_status", "msg": "Next student — step forward"})
    for _ in range(15):
        if ctrl["stop"].is_set():
            return False
        time.sleep(0.2)
    return True


def start_job(target, *args):
    global worker
    if worker and worker.is_alive():
        return False, "A session is already running — End it first."
    if not (esp and esp.connected):
        return False, "ESP32 not connected."
    ctrl["stop"].clear(); ctrl["next"].clear()
    worker = threading.Thread(target=target, args=args, daemon=True)
    worker.start()
    return True, "started"


# ---------------------------------------------------------------- routes
@app.route("/")
def index():
    return send_file(UI_HTML)


@app.route("/events")
def events():
    def stream():
        q = queue.Queue()
        with subscribers_lock:
            subscribers.append(q)
        try:
            yield sse(status_msg())
            while True:
                try:
                    yield sse(q.get(timeout=15))
                except queue.Empty:
                    yield ": ping\n\n"
        finally:
            with subscribers_lock:
                if q in subscribers:
                    subscribers.remove(q)
    return Response(stream(), mimetype="text/event-stream")


@app.route("/api/status")
def api_status():
    return jsonify(status_msg())


@app.route("/api/enroll/start", methods=["POST"])
def api_enroll():
    d = request.get_json(force=True)
    name = format_name(d.get("name"))
    matric = format_matric(d.get("matric")) or "—"
    vc = max(1, min(int(d.get("voice_count", 3)), 10))
    if not name:
        return jsonify(ok=False, error="Name is required"), 400
    ok, msg = start_job(run_enroll, name, matric, vc)
    return jsonify(ok=ok, error=None if ok else msg)


@app.route("/api/attendance/start", methods=["POST"])
def api_attendance():
    d = request.get_json(force=True)
    mode = "live" if d.get("mode") == "live" else "manual"
    rows.clear(); session_present.clear()
    publish({"type": "att_reset"})
    ok, msg = start_job(run_attendance, mode)
    return jsonify(ok=ok, error=None if ok else msg)


@app.route("/api/next", methods=["POST"])
def api_next():
    ctrl["next"].set()
    return jsonify(ok=True)


@app.route("/api/end", methods=["POST"])
def api_end():
    ctrl["stop"].set(); ctrl["next"].set()
    return jsonify(ok=True)


@app.route("/api/students")
def api_students():
    return jsonify(students=list_students())


@app.route("/api/student/delete", methods=["POST"])
def api_delete_student():
    if worker and worker.is_alive():
        return jsonify(ok=False, error="End the running session before deleting."), 409
    d = request.get_json(force=True)
    if d.get("slot") is None:
        return jsonify(ok=False, error="slot required"), 400
    slot = int(d["slot"])
    fingers = engine.identities["fingers"]
    label = fingers.get(str(slot))
    if label is None:
        return jsonify(ok=False, error="No student in that slot"), 404

    if esp and esp.connected:                       # remove template from sensor
        esp.send(f"DELETE {slot}")
        time.sleep(0.3)
    del fingers[str(slot)]                           # remove finger binding
    if label not in fingers.values():                # no other slot uses this person
        engine.identities["speakers"].pop(label, None)
        engine.gallery.pop(label, None)
    engine.save_identities()
    engine.save_gallery()
    publish({"type": "students", "list": list_students()})
    publish(status_msg())
    return jsonify(ok=True, students=list_students())


@app.route("/api/link", methods=["POST"])
def api_link():
    d = request.get_json(force=True)
    mode = d.get("mode", "auto")
    if mode not in ("auto", "usb", "wifi"):
        return jsonify(ok=False, error="bad mode"), 400
    if worker and worker.is_alive():
        return jsonify(ok=False, error="End the running session before switching the link."), 409
    esp.set_mode(mode)
    return jsonify(ok=True, mode=mode)


@app.route("/api/empty", methods=["POST"])
def api_empty():
    esp.send("EMPTY")
    return jsonify(ok=True)


@app.route("/api/export")
def api_export():
    if not rows:
        return jsonify(ok=False, error="No attendance rows yet"), 400
    import pandas as pd
    pd.DataFrame([{ "#": r["n"], "Name": r["name"], "Matric": r["matric"],
        "Fingerprint": r["fingerprint"], "Speaker": r["speaker"],
        "Finger %": r["finger_pct"], "Voice %": r["voice_pct"],
        "Time": r["time"], "Status": r["status"]} for r in rows]
    ).to_excel(XLSX_PATH, index=False)
    return send_file(XLSX_PATH, as_attachment=True, download_name="attendance.xlsx")


# ---------------------------------------------------------------- boot
def preload_model():
    publish({"type": "log", "msg": "loading ECAPA voice model…"})
    try:
        engine.load_model()
        publish({"type": "log", "msg": "voice model ready"})
    except Exception as e:
        publish({"type": "log", "msg": f"model load failed: {e}"})
    publish(status_msg())


def main():
    global esp
    ap = argparse.ArgumentParser()
    ap.add_argument("--http-port", type=int, default=5000)
    args = ap.parse_args()

    esp = LinkManager()
    esp.start()
    threading.Thread(target=preload_model, daemon=True).start()
    print(f"Link: USB if plugged in, else WiFi {AP_HOST}:{AP_PORT}")
    print(f"Open http://127.0.0.1:{args.http_port} in your browser.")
    app.run(host="127.0.0.1", port=args.http_port, threaded=True, debug=False)


if __name__ == "__main__":
    main()
