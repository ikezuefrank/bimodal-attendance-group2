import os
from pathlib import Path

import torch
import numpy as np
from .audio_utils import load_audio, normalize

_MODELSCOPE_CACHE = (
    Path.home() / ".cache" / "modelscope" / "hub" / "models"
    / "damo" / "speech_campplus_sv_zh_en_16k-common_advanced"
)


class CAMPPWrapper:
    """CAM++ speaker encoder from Alibaba DAMO Academy via modelscope.

    Uses locally cached weights to avoid network calls.
    Produces 192-dim L2-normalised embeddings.
    """

    MODEL_ID = "damo/speech_campplus_sv_zh_en_16k-common_advanced"

    def __init__(self, device: str = "cpu"):
        from modelscope.pipelines import pipeline
        from modelscope.utils.constant import Tasks
        self.device = device
        # Prefer local cache path; passing a directory path skips the network lookup
        model_src = str(_MODELSCOPE_CACHE) if _MODELSCOPE_CACHE.exists() else self.MODEL_ID
        self._pipe = pipeline(
            task=Tasks.speaker_verification,
            model=model_src,
        )
        self._model = self._pipe.model
        self._model.eval()

    def get_embedding(self, audio_path: str) -> np.ndarray:
        wav = load_audio(audio_path).unsqueeze(0).to(self.device)  # [1, T]

        with torch.no_grad():
            out = self._model(wav)

        # Unwrap dict or tensor output
        if isinstance(out, dict):
            emb = (
                out.get("embedding")
                or out.get("spk_embedding")
                or out.get("pooled_output")
                or next(iter(out.values()))
            )
        else:
            emb = out

        return normalize(emb.squeeze().cpu().numpy())
