import os
import torch
import numpy as np
from .audio_utils import load_audio, normalize

_PRETRAINED_DIR = os.path.normpath(
    os.path.join(os.path.dirname(__file__), "..", "models", "ecapa_tdnn", "pretrained")
)


class ECAPATDNNWrapper:
    """ECAPA-TDNN speaker encoder from SpeechBrain (VoxCeleb pretrained).

    Downloads weights on first use (~80 MB) to models/ecapa_tdnn/pretrained/.
    Produces 192-dim L2-normalised embeddings.
    """

    MODEL_HUB = "speechbrain/spkrec-ecapa-voxceleb"

    def __init__(self, device: str = "cpu"):
        from speechbrain.inference.speaker import EncoderClassifier
        self.device = device
        self.model = EncoderClassifier.from_hparams(
            source=self.MODEL_HUB,
            savedir=_PRETRAINED_DIR,
            run_opts={"device": device},
        )
        self.model.eval()

    def get_embedding(self, audio_path: str) -> np.ndarray:
        wav = load_audio(audio_path).unsqueeze(0)  # [1, T]
        with torch.no_grad():
            emb = self.model.encode_batch(wav)  # [1, 1, 192]
        return normalize(emb.squeeze().cpu().numpy())
