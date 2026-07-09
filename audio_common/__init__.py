from .ecapa_tdnn_wrapper import ECAPATDNNWrapper
from .campp_wrapper import CAMPPWrapper

MODELS = {
    "ecapa": ECAPATDNNWrapper,
    "campp": CAMPPWrapper,
}

def get_wrapper(name: str, device: str = "cpu"):
    if name not in MODELS:
        raise ValueError(f"Unknown model '{name}'. Choose from: {list(MODELS)}")
    return MODELS[name](device=device)
