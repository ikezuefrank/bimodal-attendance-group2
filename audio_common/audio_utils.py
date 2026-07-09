import io
import subprocess
from pathlib import Path

import soundfile as sf
import torch
import torchaudio
import torchaudio.compliance.kaldi as kaldi
import numpy as np

SAMPLE_RATE = 16000
NUM_MEL_BINS = 80

# Formats that torchaudio 2.x cannot decode without torchcodec
_FFMPEG_EXTS = {".aac", ".m4a", ".mp3", ".ogg", ".opus", ".wma"}


def _load_via_ffmpeg(path: str) -> torch.Tensor:
    """Decode any format to 16 kHz mono via ffmpeg subprocess."""
    proc = subprocess.run(
        [
            "ffmpeg", "-i", path,
            "-f", "wav", "-ar", str(SAMPLE_RATE), "-ac", "1",
            "-loglevel", "quiet", "-",
        ],
        capture_output=True,
        check=True,
    )
    data, _ = sf.read(io.BytesIO(proc.stdout), dtype="float32")
    return torch.from_numpy(data)  # [T]


def load_audio(path: str) -> torch.Tensor:
    """Load any audio file (wav/m4a/aac/mp3/flac) → 16 kHz mono [T] tensor."""
    if Path(path).suffix.lower() in _FFMPEG_EXTS:
        return _load_via_ffmpeg(path)
    # Use soundfile directly to avoid torchaudio 2.x torchcodec backend issues
    data, sr = sf.read(path, dtype="float32", always_2d=True)  # [T, C]
    wav = torch.from_numpy(data.mean(axis=1))  # [T] mono
    if sr != SAMPLE_RATE:
        wav = torchaudio.functional.resample(wav, sr, SAMPLE_RATE)
    return wav  # [T]


def extract_fbank(wav: torch.Tensor) -> torch.Tensor:
    """Extract 80-dim Kaldi-style fbank features from a [T] waveform tensor."""
    features = kaldi.fbank(
        wav.unsqueeze(0),
        num_mel_bins=NUM_MEL_BINS,
        sample_frequency=SAMPLE_RATE,
        use_energy=False,
    )
    return features  # [frames, 80]


def normalize(emb: np.ndarray) -> np.ndarray:
    return emb / (np.linalg.norm(emb) + 1e-8)


def cosine_similarity(a: np.ndarray, b: np.ndarray) -> float:
    return float(np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b) + 1e-8))
