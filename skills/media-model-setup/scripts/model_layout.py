"""Shared, read-only location and integrity checks for the product's models."""
from __future__ import annotations

import json
import os
from pathlib import Path
from xml.etree import ElementTree

MODELS = {
    "asr": ("Qwen/Qwen3-ASR-0.6B", "Qwen3-ASR-0.6B"),
    "asr_openvino": ("snake7gun/Qwen3-ASR-0.6B-fp16-ov", "Qwen3-ASR-0.6B-fp16-ov"),
    "aligner": ("Qwen/Qwen3-ForcedAligner-0.6B", "Qwen3-ForcedAligner-0.6B"),
}
BACKENDS = ("transformers", "openvino")
DEVICES = ("auto", "cpu", "gpu")
ASR_GRAPHS = {
    "frontend": ("openvino_audio_conv_model.xml", "thinker/openvino_thinker_audio_model.xml"),
    "encoder": ("openvino_audio_encoder_model.xml", "thinker/openvino_thinker_audio_encoder_model.xml"),
    "embedding": ("openvino_text_embeddings_model.xml", "thinker/openvino_thinker_embedding_model.xml"),
    "decoder": ("openvino_language_model.xml", "thinker/openvino_thinker_language_model.xml"),
}
MODELS_ENV = "MEDIA_WORKSPACE_MODELS_DIR"


def asr_options(backend: str | None = None, device: str | None = None) -> tuple[str, str]:
    backend = backend or os.environ.get("MEDIA_ASR_BACKEND", "").strip().lower() or "transformers"
    device = device or os.environ.get("MEDIA_ASR_DEVICE", "").strip().lower() or "auto"
    if backend not in BACKENDS or device not in DEVICES:
        raise ValueError("Use MEDIA_ASR_BACKEND=transformers|openvino and MEDIA_ASR_DEVICE=auto|cpu|gpu")
    return backend, device


def asr_kind(backend: str) -> str:
    return "asr_openvino" if backend == "openvino" else "asr"


def select_asr_device(backend: str, preference: str) -> str:
    if backend == "openvino":
        import openvino
        devices = openvino.Core().available_devices
        gpu = next((item for item in devices if item.split(".")[0] == "GPU"), None)
        if preference != "cpu" and gpu:
            return gpu
        if preference != "gpu" and "CPU" in devices:
            return "CPU"
        raise RuntimeError(f"OpenVINO cannot use {preference}; available devices: {devices}")
    import torch
    if preference == "gpu":
        if not torch.cuda.is_available():
            raise RuntimeError("Transformers GPU requires CUDA-enabled PyTorch and a compatible driver. Use CPU or prepare a CUDA runtime.")
        return "cuda:0"
    return "cpu"


def preference_file() -> Path:
    return Path.home() / ".personal-media-workspace" / "model-setup.json"


def models_dir(explicit: str | None = None) -> Path:
    override = explicit or os.environ.get(MODELS_ENV, "").strip()
    if override:
        return Path(override).expanduser().resolve()
    path = preference_file()
    if path.is_file():
        data = json.loads(path.read_text(encoding="utf-8"))
        value = data.get("models_dir") if isinstance(data, dict) else None
        if not isinstance(value, str) or not Path(value).is_absolute():
            raise ValueError(f"Invalid model directory preference: {path}")
        return Path(value).resolve()
    return (Path.home() / ".openvino" / "models").resolve()


def _json_object(path: Path) -> dict:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or not value:
        raise ValueError(f"{path.name} is not a nonempty JSON object")
    return value


def _nonempty(path: Path) -> bool:
    return path.is_file() and path.stat().st_size > 0


def graph_path(root: Path, role: str) -> Path:
    paths = [root / item for item in ASR_GRAPHS[role]]
    for path in paths:
        if path.is_file():
            return path
    raise FileNotFoundError(f"Missing {role} graph ({' or '.join(ASR_GRAPHS[role])})")


def _check_ir(graph: Path) -> None:
    # The IR declares the byte ranges it references in its companion BIN.
    # A stat plus the XML is sufficient to catch interrupted BIN downloads.
    required = 0
    ir = ElementTree.parse(graph)
    if ir.getroot().tag != "net":
        raise ValueError(f"{graph.name} is not an OpenVINO IR graph")
    for el in ir.iter("data"):
        if "offset" in el.attrib and "size" in el.attrib:
            required = max(required, int(el.attrib["offset"]) + int(el.attrib["size"]))
    weights = graph.with_suffix(".bin")
    if required == 0 or not _nonempty(weights) or weights.stat().st_size < required:
        raise ValueError(f"{weights.name} is missing or truncated")


def _check_safetensors(path: Path) -> None:
    with path.open("rb") as stream:
        length = int.from_bytes(stream.read(8), "little")
        if not 0 < length <= 100_000_000:
            raise ValueError(f"{path.name} has an invalid header")
        raw_header = stream.read(length)
    if len(raw_header) != length:
        raise ValueError(f"{path.name} has a truncated header")
    header = json.loads(raw_header)
    if not isinstance(header, dict):
        raise ValueError(f"{path.name} has an invalid header")
    offsets = [value.get("data_offsets") if isinstance(value, dict) else None
               for name, value in header.items() if name != "__metadata__"]
    if not offsets or any(not isinstance(pair, list) or len(pair) != 2
                          or any(type(n) is not int for n in pair)
                          or not 0 <= pair[0] <= pair[1] for pair in offsets):
        raise ValueError(f"{path.name} has invalid tensor offsets")
    if path.stat().st_size != 8 + length + max(pair[1] for pair in offsets):
        raise ValueError(f"{path.name} does not match the declared tensor size")


def _check_weights(root: Path) -> None:
    index = root / "model.safetensors.index.json"
    if not index.is_file():
        _check_safetensors(root / "model.safetensors")
        return
    weight_map = _json_object(index).get("weight_map")
    if not isinstance(weight_map, dict) or not weight_map:
        raise ValueError("Missing model weight map")
    for name in dict.fromkeys(weight_map.values()):
        if not isinstance(name, str) or "/" in name or "\\" in name or not name.endswith(".safetensors"):
            raise ValueError("Invalid model shard path")
        _check_safetensors(root / name)


def model_status(kind: str, path: Path) -> dict:
    if not path.exists():
        return {"state": "missing", "path": str(path), "detail": "model directory missing"}
    try:
        cfg = _json_object(path / "config.json")
        if not isinstance(cfg.get("thinker_config"), dict):
            raise ValueError("config.json is not a Qwen3-ASR model configuration")
        for name in ("preprocessor_config.json", "tokenizer_config.json"):
            _json_object(path / name)
        if not (_nonempty(path / "tokenizer.json") or
                (_nonempty(path / "vocab.json") and _nonempty(path / "merges.txt"))):
            raise FileNotFoundError("tokenizer files missing")
        if kind == "asr_openvino":
            for role in ASR_GRAPHS:
                _check_ir(graph_path(path, role))
        elif kind in ("asr", "aligner"):
            _check_weights(path)
        else:
            raise ValueError(f"Unknown model kind: {kind}")
    except (OSError, ValueError, TypeError, AttributeError, ElementTree.ParseError) as exc:
        return {"state": "incomplete", "path": str(path), "detail": str(exc)}
    return {"state": "ready", "path": str(path), "detail": ""}


def model_statuses(root: Path, kinds=MODELS) -> dict:
    return {kind: model_status(kind, root / MODELS[kind][1]) for kind in kinds}
