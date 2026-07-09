"""
Hardware-free end-to-end test for the Group 2 bimodal pipeline.

It does NOT need the ESP32. It takes a real voice clip from Data/, encodes it
to the exact 16 kHz/16-bit mono PCM the firmware streams, builds a real
CAPTURE serial frame (header + PCM + CRC + END), feeds it through the SAME
SerialReader framing path the live app uses, and checks the two-factor
decision for three cases:

  1. finger + voice agree            -> Present
  2. finger says a different person  -> Rejected (voice/finger mismatch)
  3. unknown finger id               -> Rejected (unknown finger)

Run:  venv\\Scripts\\python.exe test_group2_pipeline.py
"""

import queue
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT))

from audio_common.audio_utils import load_audio
from group2_app import VerificationEngine, SerialReader, DATA_DIR, AUDIO_EXTS


class FakeSerial:
    """Minimal serial stand-in: serves bytes from a buffer; '' when drained."""
    def __init__(self, data: bytes):
        self.buf = data
        self.i = 0

    def read(self, n=1):
        chunk = self.buf[self.i:self.i + n]
        self.i += len(chunk)
        return chunk


def clip_to_pcm(path: Path) -> bytes:
    wav = load_audio(str(path)).numpy()            # float32 [T] @ 16 kHz
    return (np.clip(wav, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()


def build_frame(finger_id: int, conf: int, pcm: bytes, sr: int = 16000) -> tuple[str, bytes]:
    """Return (header_line, body_bytes) exactly as the firmware emits them."""
    crc = sum(pcm) & 0xFFFF
    header = (f"CAPTURE|finger_id={finger_id}|finger_conf={conf}|sr={sr}"
              f"|bits=16|ch=1|audio_len={len(pcm)}|crc={crc}")
    body = pcm + b"\nEND\n"
    return header, body


def run_capture_through_reader(engine, finger_id, conf, pcm):
    """Drive a real SerialReader frame parse with a FakeSerial, return the result."""
    out_q = queue.Queue()
    reader = SerialReader(port=None, baud=0, out_q=out_q, engine=engine)
    header, body = build_frame(finger_id, conf, pcm)
    reader.ser = FakeSerial(body)
    reader._handle_capture(header)               # parses PCM + CRC, runs decision
    while not out_q.empty():
        kind, payload = out_q.get_nowait()
        if kind == "result":
            return payload
    raise AssertionError("no result produced (CRC/framing failure?)")


def main():
    print("Loading engine + ECAPA-TDNN (first load ~10s)…")
    engine = VerificationEngine()
    engine.load_model()

    # Find a speaker that has BOTH a finger mapping and audio clips.
    fingers = engine.identities["fingers"]
    target_fid = target_name = clip = None
    for fid, label in fingers.items():
        d = DATA_DIR / label / "audios"
        clips = [p for p in d.glob("*") if p.suffix.lower() in AUDIO_EXTS] if d.exists() else []
        if label in engine.gallery and clips:
            target_fid, target_name, clip = int(fid), label, clips[0]
            break
    if not target_name:
        sys.exit("No enrolled speaker with a finger mapping + clips found. "
                 "Build the gallery and check identities.json.")

    # A DIFFERENT finger id (someone else) for the mismatch case.
    other_fid = next((int(f) for f, l in fingers.items() if l != target_name), None)

    print(f"Target speaker : {target_name}  (finger #{target_fid})")
    print(f"Test clip      : {clip.name}")
    pcm = clip_to_pcm(clip)
    print(f"PCM bytes      : {len(pcm)}  (~{len(pcm)/2/16000:.1f}s @16k)\n")

    passed = True

    # --- Case 1: agree -> Present ---
    r = run_capture_through_reader(engine, target_fid, 90, pcm)
    ok = r["status"] == "Present" and r["voice_label"] == target_name
    passed &= ok
    print(f"[1] finger+voice agree     -> {r['status']:8} "
          f"(voice={r['voice_score']:.3f} vs {r['voice_label']})  "
          f"{'PASS' if ok else 'FAIL'}")
    print(f"    logged: {r['name']} | {r['matric']}")

    # --- Case 2: mismatch -> Rejected ---
    if other_fid is not None:
        r2 = run_capture_through_reader(engine, other_fid, 90, pcm)
        ok2 = r2["status"] == "Rejected" and r2["reason"] == "voice/finger mismatch"
        passed &= ok2
        print(f"[2] finger says someone else-> {r2['status']:8} "
              f"({r2['reason']})  {'PASS' if ok2 else 'FAIL'}")
    else:
        print("[2] skipped (need >=2 mapped fingers)")

    # --- Case 3: unknown finger -> Rejected ---
    r3 = run_capture_through_reader(engine, 999, 90, pcm)
    ok3 = r3["status"] == "Rejected" and r3["reason"] == "unknown finger"
    passed &= ok3
    print(f"[3] unknown finger id      -> {r3['status']:8} "
          f"({r3['reason']})  {'PASS' if ok3 else 'FAIL'}")

    # --- CRC corruption is rejected by the reader ---
    out_q = queue.Queue()
    reader = SerialReader(port=None, baud=0, out_q=out_q, engine=engine)
    header, body = build_frame(target_fid, 90, pcm)
    header = header.rsplit("|crc=", 1)[0] + "|crc=1"      # wrong crc
    reader.ser = FakeSerial(body)
    reader._handle_capture(header)
    msgs = [out_q.get_nowait() for _ in range(out_q.qsize())]
    crc_dropped = any(k == "log" and "CRC mismatch" in p for k, p in msgs) \
        and not any(k == "result" for k, p in msgs)
    passed &= crc_dropped
    print(f"[4] corrupt CRC frame      -> {'dropped' if crc_dropped else 'NOT dropped'}  "
          f"{'PASS' if crc_dropped else 'FAIL'}")

    print("\n" + ("ALL TESTS PASSED ✓" if passed else "SOME TESTS FAILED ✗"))
    sys.exit(0 if passed else 1)


if __name__ == "__main__":
    main()
