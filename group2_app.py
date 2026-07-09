"""
Bimodal Biometric Attendance — Group 2  (PC app)
Speaker (ECAPA-TDNN) + Fingerprint (R307/R503 on the ESP32-S3).

Run:  venv\\Scripts\\python.exe group2_app.py

The ESP32 streams a CAPTURE frame (finger_id + ~3s of 16kHz/16-bit/mono PCM)
over USB serial. This app embeds the voice with ECAPA-TDNN (reusing
audio_common.ecapa_tdnn_wrapper — model loading is NOT reimplemented),
matches it against audio_gallery/gallery_ecapa.npz, resolves the finger_id
via identities.json, and accepts ONLY if both factors agree on the same
person. Accepted rows go to a live table exportable to attendance.xlsx.

The verification engine (VerificationEngine.process_capture) has no GUI/serial
dependency, so test_group2_pipeline.py can exercise it without hardware.
"""

import io
import json
import queue
import sys
import tempfile
import threading
import time
import wave
from datetime import datetime
from pathlib import Path

import numpy as np

ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT))

from audio_common.audio_utils import cosine_similarity  # noqa: E402

GALLERY_PATH    = ROOT / "audio_gallery" / "gallery_ecapa.npz"
LABELS_PATH     = ROOT / "audio_gallery" / "labels.json"
IDENTITIES_PATH = ROOT / "identities.json"
DATA_DIR        = ROOT / "Data"
XLSX_PATH       = ROOT / "attendance.xlsx"
CSV_PATH        = ROOT / "attendance.csv"

AUDIO_EXTS = {".wav", ".m4a", ".aac", ".mp3", ".flac", ".ogg"}

SPEAKER_THRESHOLD = 0.35   # cosine; ECAPA same-speaker clips typically 0.4-0.8
DEFAULT_BAUD      = 921600

COLUMNS = ["#", "Name", "Matric", "Modalities", "FingerConf",
           "SpeakerScore", "Timestamp", "Status"]


# ====================================================================
#  Verification engine  (pure logic — importable, no Tk / no serial)
# ====================================================================
class VerificationEngine:
    def __init__(self, gallery_path=GALLERY_PATH, identities_path=IDENTITIES_PATH,
                 threshold=SPEAKER_THRESHOLD):
        self.threshold = threshold
        self.gallery = self._load_gallery(gallery_path)
        self.identities = self._load_identities(identities_path)
        self._wrapper = None  # lazy (SpeechBrain load is slow)

    @staticmethod
    def _load_gallery(path):
        # No gallery yet = fresh start with zero enrolled students; enrolling
        # the first student creates it.
        if not Path(path).exists():
            return {}
        data = np.load(path)
        return {k: data[k] for k in data.files}

    @staticmethod
    def _load_identities(path):
        if not Path(path).exists():
            return {"fingers": {}, "speakers": {}}
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
        return {"fingers": d.get("fingers", {}), "speakers": d.get("speakers", {})}

    # -- model (lazy) --------------------------------------------------
    def load_model(self):
        if self._wrapper is None:
            from audio_common.ecapa_tdnn_wrapper import ECAPATDNNWrapper
            self._wrapper = ECAPATDNNWrapper(device="cpu")
        return self._wrapper

    # -- helpers -------------------------------------------------------
    def person_for_label(self, label):
        info = self.identities["speakers"].get(label)
        if info:
            return info.get("name", label), info.get("matric", "—")
        return (label or "Unknown"), "—"

    def label_for_finger(self, finger_id):
        return self.identities["fingers"].get(str(finger_id))

    @staticmethod
    def write_wav(path, pcm_bytes, sample_rate=16000):
        """int16-LE mono PCM bytes -> a 16-bit PCM WAV at `path`."""
        samples = np.frombuffer(pcm_bytes, dtype="<i2")
        with wave.open(str(path), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(sample_rate)
            w.writeframes(samples.tobytes())

    def embed_pcm(self, pcm_bytes, sample_rate=16000):
        """int16-LE mono PCM bytes -> 192-d normalised embedding (via a temp WAV)."""
        wrapper = self.load_model()
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
            tmp_path = tmp.name
        try:
            self.write_wav(tmp_path, pcm_bytes, sample_rate)
            return wrapper.get_embedding(tmp_path)
        finally:
            try:
                Path(tmp_path).unlink()
            except OSError:
                pass

    # -- enrollment (writes gallery + identities) ----------------------
    def save_gallery(self):
        GALLERY_PATH.parent.mkdir(exist_ok=True)
        np.savez(GALLERY_PATH, **self.gallery)
        with open(LABELS_PATH, "w", encoding="utf-8") as f:
            json.dump(sorted(self.gallery.keys()), f, indent=2)

    def save_identities(self):
        with open(IDENTITIES_PATH, "w", encoding="utf-8") as f:
            json.dump({"fingers": self.identities["fingers"],
                       "speakers": self.identities["speakers"]}, f, indent=2)

    def bind_identity(self, finger_id, name, matric):
        self.identities["fingers"][str(finger_id)] = name
        self.identities["speakers"][name] = {"name": name, "matric": matric}
        self.save_identities()

    def enroll_speaker_from_dir(self, name):
        """Embed every clip in Data/<name>/audios, store the mean as that
        speaker's gallery entry, and persist. Returns the clip count used."""
        audio_dir = DATA_DIR / name / "audios"
        files = sorted(p for p in audio_dir.glob("*") if p.suffix.lower() in AUDIO_EXTS) \
            if audio_dir.exists() else []
        if not files:
            raise FileNotFoundError(f"No audio clips found in {audio_dir}")
        wrapper = self.load_model()
        embs = []
        for f in files:
            try:
                embs.append(wrapper.get_embedding(str(f)))
            except Exception:
                pass
        if not embs:
            raise RuntimeError(f"Could not embed any clips in {audio_dir}")
        mean = np.mean(embs, axis=0)
        self.gallery[name] = mean / (np.linalg.norm(mean) + 1e-8)
        self.save_gallery()
        return len(embs)

    def match_voice(self, emb):
        scores = {name: cosine_similarity(emb, gal) for name, gal in self.gallery.items()}
        if not scores:
            return None, 0.0, {}
        best = max(scores, key=scores.get)
        return best, scores[best], scores

    # -- the decision --------------------------------------------------
    def process_capture(self, finger_id, finger_conf, pcm_bytes, sample_rate=16000):
        """Returns a result dict (one attendance row's worth of info)."""
        finger_label = self.label_for_finger(finger_id)

        emb = self.embed_pcm(pcm_bytes, sample_rate)
        voice_label, voice_score, all_scores = self.match_voice(emb)

        # Whose attendance is this? The finger claims an identity; trust it for
        # the row label, but only mark Present if the voice confirms it.
        claim_label = finger_label or voice_label
        name, matric = self.person_for_label(claim_label)

        if finger_label is None:
            status, reason = "Rejected", "unknown finger"
        elif voice_score < self.threshold:
            status, reason = "Rejected", "voice below threshold"
        elif voice_label != finger_label:
            status, reason = "Rejected", "voice/finger mismatch"
        else:
            status, reason = "Present", "both factors agree"

        return {
            "name": name,
            "matric": matric,
            "finger_id": finger_id,
            "finger_conf": finger_conf,
            "finger_label": finger_label,
            "voice_label": voice_label,
            "voice_score": round(float(voice_score), 4),
            "all_scores": {k: round(float(v), 4) for k, v in all_scores.items()},
            "status": status,
            "reason": reason,
            "modalities": "Finger+Voice",
            "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }


# ====================================================================
#  Serial reader thread
# ====================================================================
class SerialReader(threading.Thread):
    """Reads CAPTURE frames + status lines; pushes events to a queue."""

    def __init__(self, port, baud, out_q, engine, enroll=None,
                 enroll_lock=None, check_crc=True):
        super().__init__(daemon=True)
        self.port, self.baud = port, baud
        self.out_q = out_q
        self.engine = engine
        # enroll = shared dict {"active":bool,"name":str,"dir":Path,"got":int}
        self.enroll = enroll if enroll is not None else {"active": False}
        self.enroll_lock = enroll_lock or threading.Lock()
        self.check_crc = check_crc
        self._stop = threading.Event()
        self.ser = None

    def send(self, text):
        if self.ser:
            self.ser.write((text + "\n").encode())

    def stop(self):
        self._stop.set()

    # -- low-level reads ----------------------------------------------
    def _read_line(self):
        line = bytearray()
        while not self._stop.is_set():
            b = self.ser.read(1)
            if not b:
                if line:
                    continue          # mid-line, keep waiting
                return None            # idle
            if b == b"\n":
                return bytes(line)
            if b != b"\r":
                line += b

    def _read_exact(self, n):
        out = bytearray()
        while len(out) < n and not self._stop.is_set():
            chunk = self.ser.read(n - len(out))
            if chunk:
                out += chunk
        return bytes(out)

    # -- main loop -----------------------------------------------------
    def run(self):
        import serial
        try:
            self.ser = serial.Serial(self.port, self.baud, timeout=0.1)
        except Exception as e:
            self.out_q.put(("log", f"[serial] cannot open {self.port}: {e}"))
            self.out_q.put(("disconnected", None))
            return

        self.out_q.put(("log", f"[serial] connected {self.port} @ {self.baud}"))
        time.sleep(0.3)
        try:
            self.ser.reset_input_buffer()
        except Exception:
            pass

        while not self._stop.is_set():
            line = self._read_line()
            if line is None:
                continue
            text = line.decode("latin1", "ignore").strip()
            if not text:
                continue

            if text.startswith("CAPTURE|"):
                self._handle_capture(text)
            else:
                self.out_q.put(("log", text))
                if text.startswith("EVENT|finger=nomatch"):
                    self.out_q.put(("nomatch", None))

        try:
            self.ser.close()
        except Exception:
            pass
        self.out_q.put(("disconnected", None))

    def _handle_capture(self, header):
        kv = {}
        for part in header.split("|")[1:]:
            if "=" in part:
                k, v = part.split("=", 1)
                kv[k] = v
        try:
            n  = int(kv["audio_len"])
            sr = int(kv.get("sr", 16000))
            fid = int(kv.get("finger_id", -1))
            conf = int(kv.get("finger_conf", 0))
        except (KeyError, ValueError) as e:
            self.out_q.put(("log", f"[serial] bad CAPTURE header: {e}"))
            return

        pcm = self._read_exact(n)
        # consume trailing blank line + END
        for _ in range(3):
            t = self._read_line()
            if t is not None and t.strip() == b"END":
                break

        if len(pcm) != n:
            self.out_q.put(("log", f"[serial] short audio {len(pcm)}/{n} — dropped"))
            return

        if self.check_crc and "crc" in kv:
            got = sum(pcm) & 0xFFFF
            if got != int(kv["crc"]):
                self.out_q.put(("log", f"[serial] CRC mismatch {got}!={kv['crc']} — dropped"))
                return

        # Enrollment mode: route this clip into the student's voice samples
        # instead of verifying it.
        with self.enroll_lock:
            enrolling = self.enroll.get("active")
            ename = self.enroll.get("name")
            edir = self.enroll.get("dir")
        if enrolling and edir is not None:
            try:
                edir.mkdir(parents=True, exist_ok=True)
                k = len(list(edir.glob("enroll_*.wav"))) + 1
                wav_path = edir / f"enroll_{k:02d}.wav"
                self.engine.write_wav(wav_path, pcm, sr)
                with self.enroll_lock:
                    self.enroll["got"] = k
                self.out_q.put(("enroll_sample", {"name": ename, "got": k,
                                                   "path": str(wav_path)}))
            except Exception as e:
                self.out_q.put(("log", f"[enroll] sample save failed: {e}"))
            return

        self.out_q.put(("log", f"[serial] CAPTURE finger={fid} conf={conf} bytes={n} — verifying"))
        try:
            result = self.engine.process_capture(fid, conf, pcm, sr)
            self.out_q.put(("result", result))
        except Exception as e:
            self.out_q.put(("log", f"[verify] error: {e}"))


# ====================================================================
#  Tkinter GUI
# ====================================================================
def run_gui():
    import tkinter as tk
    from tkinter import ttk, messagebox, simpledialog
    import serial.tools.list_ports

    engine = VerificationEngine()
    out_q = queue.Queue()
    reader = {"thread": None}
    rows = []                 # list of dicts (full results)
    logged = set()            # names already marked Present this session
    dedup = {"on": True}
    enroll = {"active": False, "name": None, "dir": None, "got": 0}
    enroll_lock = threading.Lock()

    root = tk.Tk()
    root.title("Bimodal Attendance — Group 2  (Voice + Fingerprint)")
    root.geometry("960x600")

    # -- top bar ------------------------------------------------------
    top = ttk.Frame(root, padding=8)
    top.pack(fill="x")

    ttk.Label(top, text="Port:").pack(side="left")
    port_var = tk.StringVar()
    port_cb = ttk.Combobox(top, textvariable=port_var, width=12, values=[])
    port_cb.pack(side="left", padx=(2, 8))

    def refresh_ports():
        ports = [p.device for p in serial.tools.list_ports.comports()]
        port_cb["values"] = ports
        if ports and not port_var.get():
            port_var.set(ports[0])
    refresh_ports()

    ttk.Button(top, text="↻", width=3, command=refresh_ports).pack(side="left")
    ttk.Label(top, text="Baud:").pack(side="left", padx=(8, 0))
    baud_var = tk.StringVar(value=str(DEFAULT_BAUD))
    ttk.Entry(top, textvariable=baud_var, width=8).pack(side="left", padx=2)

    status_var = tk.StringVar(value="model: not loaded   ·   serial: disconnected")
    connect_btn = ttk.Button(top, text="Connect")
    connect_btn.pack(side="left", padx=8)

    dedup_var = tk.BooleanVar(value=True)
    ttk.Checkbutton(top, text="De-dup (once/session)", variable=dedup_var,
                    command=lambda: dedup.update(on=dedup_var.get())).pack(side="left", padx=8)

    ttk.Button(top, text="Enroll Finger…",
               command=lambda: enroll_dialog()).pack(side="right")
    ttk.Button(top, text="Download Excel",
               command=lambda: export_excel()).pack(side="right", padx=6)

    # -- table --------------------------------------------------------
    table_frame = ttk.Frame(root, padding=(8, 0))
    table_frame.pack(fill="both", expand=True)
    tree = ttk.Treeview(table_frame, columns=COLUMNS, show="headings", height=14)
    widths = {"#": 36, "Name": 180, "Matric": 130, "Modalities": 100,
              "FingerConf": 80, "SpeakerScore": 90, "Timestamp": 150, "Status": 150}
    for c in COLUMNS:
        tree.heading(c, text=c)
        tree.column(c, width=widths[c], anchor="w")
    tree.tag_configure("present",  background="#e6f7e6")
    tree.tag_configure("rejected", background="#fdecea")
    vsb = ttk.Scrollbar(table_frame, orient="vertical", command=tree.yview)
    tree.configure(yscrollcommand=vsb.set)
    tree.pack(side="left", fill="both", expand=True)
    vsb.pack(side="right", fill="y")

    # -- status + log -------------------------------------------------
    ttk.Label(root, textvariable=status_var, padding=(8, 2)).pack(fill="x")
    log = tk.Text(root, height=8, bg="#111", fg="#9fe", font=("Consolas", 9))
    log.pack(fill="both", padx=8, pady=(0, 8))

    def log_line(msg):
        log.insert("end", msg + "\n")
        log.see("end")

    def set_status():
        m = "loaded" if engine._wrapper is not None else "not loaded"
        s = "connected" if reader["thread"] and reader["thread"].is_alive() else "disconnected"
        status_var.set(f"model: {m}   ·   serial: {s}   ·   threshold: {engine.threshold}")

    # -- add a row ----------------------------------------------------
    def add_row(res):
        if dedup["on"] and res["status"] == "Present" and res["name"] in logged:
            log_line(f"[dedup] {res['name']} already present — skipped")
            return
        if res["status"] == "Present":
            logged.add(res["name"])
        rows.append(res)
        tag = "present" if res["status"] == "Present" else "rejected"
        st = res["status"] if res["status"] == "Present" else f"{res['status']} — {res['reason']}"
        tree.insert("", "end", tags=(tag,), values=(
            len(rows), res["name"], res["matric"], res["modalities"],
            res["finger_conf"], f"{res['voice_score']:.3f}", res["timestamp"], st))
        tree.see(tree.get_children()[-1])
        autosave_csv()

    def autosave_csv():
        try:
            import pandas as pd
            pd.DataFrame([{
                "#": i + 1, "Name": r["name"], "Matric": r["matric"],
                "Modalities": r["modalities"], "FingerConf": r["finger_conf"],
                "SpeakerScore": r["voice_score"], "Timestamp": r["timestamp"],
                "Status": r["status"] if r["status"] == "Present"
                          else f"{r['status']} — {r['reason']}",
            } for i, r in enumerate(rows)]).to_csv(CSV_PATH, index=False)
        except Exception as e:
            log_line(f"[csv] {e}")

    def export_excel():
        if not rows:
            messagebox.showinfo("Export", "No rows to export yet.")
            return
        try:
            import pandas as pd
            pd.DataFrame([{
                "#": i + 1, "Name": r["name"], "Matric": r["matric"],
                "Modalities": r["modalities"], "FingerConf": r["finger_conf"],
                "SpeakerScore": r["voice_score"], "Timestamp": r["timestamp"],
                "Status": r["status"] if r["status"] == "Present"
                          else f"{r['status']} — {r['reason']}",
            } for i, r in enumerate(rows)]).to_excel(XLSX_PATH, index=False)
            messagebox.showinfo("Export", f"Saved {XLSX_PATH}")
            log_line(f"[excel] saved {XLSX_PATH}")
        except Exception as e:
            messagebox.showerror("Export failed", str(e))

    # -- model preload (background) -----------------------------------
    def preload_model():
        log_line("[model] loading ECAPA-TDNN (first time can take ~10s)…")
        try:
            engine.load_model()
            log_line("[model] ECAPA-TDNN ready")
        except Exception as e:
            log_line(f"[model] load failed: {e}")
        set_status()
    threading.Thread(target=preload_model, daemon=True).start()

    # -- connect / disconnect -----------------------------------------
    def toggle_connect():
        if reader["thread"] and reader["thread"].is_alive():
            reader["thread"].stop()
            connect_btn.config(text="Connect")
            return
        port = port_var.get().strip()
        if not port:
            messagebox.showwarning("Serial", "Pick a COM port first.")
            return
        try:
            baud = int(baud_var.get())
        except ValueError:
            baud = DEFAULT_BAUD
        t = SerialReader(port, baud, out_q, engine,
                         enroll=enroll, enroll_lock=enroll_lock)
        reader["thread"] = t
        t.start()
        connect_btn.config(text="Disconnect")
        set_status()
    connect_btn.config(command=toggle_connect)

    # -- enroll a new student, fully via the ESP32 --------------------
    enroll_win = {"ref": None}

    def enroll_dialog():
        if not (reader["thread"] and reader["thread"].is_alive()):
            messagebox.showwarning("Enroll", "Connect to the ESP32 first.")
            return
        if enroll_win["ref"] is not None:
            return
        fid = simpledialog.askinteger("Enroll student", "Fingerprint slot id (1..127):",
                                      minvalue=1, maxvalue=127)
        if not fid:
            return
        name = simpledialog.askstring("Enroll student", "Full name:")
        if not name or not name.strip():
            return
        name = name.strip()
        matric = (simpledialog.askstring("Enroll student", "Matric number:") or "—").strip()

        edir = DATA_DIR / name / "audios"
        with enroll_lock:
            enroll.update(active=True, name=name, dir=edir, got=0)

        # 1) on-module fingerprint enrolment
        reader["thread"].send(f"ENROLL {fid}")
        log_line(f"[enroll] slot {fid} -> {name} ({matric}). Scan the finger TWICE on the device.")

        # 2) voice-capture wizard
        win = tk.Toplevel(root)
        win.title(f"Enroll: {name}")
        win.geometry("420x260")
        win.transient(root)
        enroll_win["ref"] = win

        ttk.Label(win, text=f"Enrolling  {name}", font=("", 11, "bold")).pack(pady=(12, 2))
        ttk.Label(win, text=f"Matric: {matric}   ·   Finger slot: {fid}").pack()
        step = ttk.Label(win, text="Step 1 — scan the fingerprint twice on the device.",
                         wraplength=380, justify="center")
        step.pack(pady=8)
        count_var = tk.StringVar(value="Voice samples: 0 / 3")
        ttk.Label(win, textvariable=count_var, font=("", 10, "bold")).pack(pady=4)

        btns = ttk.Frame(win); btns.pack(pady=8)

        def record_sample():
            step.config(text="Speak your NAME after the 3-2-1 countdown on the device.")
            reader["thread"].send("RECORD")
            log_line("[enroll] requested a voice sample (RECORD)")

        def finish():
            with enroll_lock:
                got = enroll.get("got", 0)
            if got < 1:
                messagebox.showwarning("Enroll", "Record at least one voice sample first.")
                return
            rec_btn.config(state="disabled")
            fin_btn.config(state="disabled")
            step.config(text="Building voice model… (embedding clips)")

            def build():
                try:
                    used = engine.enroll_speaker_from_dir(name)
                    engine.bind_identity(fid, name, matric)
                    out_q.put(("enroll_done", {"name": name, "matric": matric,
                                               "fid": fid, "clips": used}))
                except Exception as e:
                    out_q.put(("enroll_error", str(e)))
            threading.Thread(target=build, daemon=True).start()

        rec_btn = ttk.Button(btns, text="Record voice sample", command=record_sample)
        rec_btn.pack(side="left", padx=6)
        fin_btn = ttk.Button(btns, text="Finish & build", command=finish)
        fin_btn.pack(side="left", padx=6)

        win.update_count = count_var.set  # used by the pump
        win.set_step = step.config

        def on_close():
            with enroll_lock:
                enroll.update(active=False, name=None, dir=None, got=0)
            enroll_win["ref"] = None
            win.destroy()
        win.protocol("WM_DELETE_WINDOW", on_close)
        win._on_close = on_close

    # -- queue pump ---------------------------------------------------
    def pump():
        try:
            while True:
                kind, payload = out_q.get_nowait()
                if kind == "log":
                    log_line(payload)
                elif kind == "result":
                    add_row(payload)
                    log_line(f"[decision] {payload['name']}: {payload['status']} "
                             f"({payload['reason']}; voice={payload['voice_score']:.3f} "
                             f"vs {payload['voice_label']})")
                elif kind == "nomatch":
                    log_line("[decision] fingerprint not recognised (no audio)")
                elif kind == "enroll_sample":
                    log_line(f"[enroll] saved voice sample {payload['got']} "
                             f"for {payload['name']}")
                    win = enroll_win["ref"]
                    if win is not None:
                        win.update_count(f"Voice samples: {payload['got']} / 3  "
                                         f"(3+ recommended)")
                        win.set_step(text="Recorded. Tap 'Record voice sample' again, "
                                          "or 'Finish & build' when you have 3+.")
                elif kind == "enroll_done":
                    with enroll_lock:
                        enroll.update(active=False, name=None, dir=None, got=0)
                    log_line(f"[enroll] DONE — {payload['name']} ({payload['matric']}) "
                             f"finger #{payload['fid']}, {payload['clips']} clips. "
                             f"Now verifiable.")
                    win = enroll_win["ref"]
                    if win is not None:
                        messagebox.showinfo("Enrolled",
                            f"{payload['name']} enrolled with {payload['clips']} "
                            f"voice clips and finger #{payload['fid']}.")
                        win._on_close()
                elif kind == "enroll_error":
                    log_line(f"[enroll] build failed: {payload}")
                    messagebox.showerror("Enroll failed", payload)
                    win = enroll_win["ref"]
                    if win is not None:
                        win._on_close()
                elif kind == "disconnected":
                    connect_btn.config(text="Connect")
                    set_status()
        except queue.Empty:
            pass
        set_status()
        root.after(120, pump)

    root.after(200, pump)
    root.mainloop()
    if reader["thread"]:
        reader["thread"].stop()


if __name__ == "__main__":
    run_gui()
