"""Local OpenVINO GenAI forced alignment for the staged alignment worker."""
from pathlib import Path


def check_model(model: Path):
    from openvino import Core
    from openvino_genai import ASRForcedAligner

    for name in ("audio_encoder_model", "text_embeddings_model", "language_model",
                 "tokenizer", "detokenizer"):
        for ext in (".xml", ".bin"):
            file = model / ("openvino_" + name + ext)
            if not file.is_file() or file.stat().st_size == 0:
                raise ValueError(f"Missing OpenVINO GenAI graph: {file.name}")
    device = next((name for name in Core().available_devices if name.split(".")[0] == "GPU"), None)
    if device is None:
        raise ValueError("OpenVINO GenAI GPU unavailable")
    return ASRForcedAligner, device


class GenAIAligner:
    def __init__(self, model: Path):
        factory, self.device = check_model(model)
        self.aligner = factory(str(model), self.device)

    def align_units(self, samples, text: str, language: str, chunk: int) -> list[dict]:
        return [{"text": item.text, "start": item.start_ts, "end": item.end_ts, "chunk": chunk}
                for item in self.aligner.align(samples.tolist(), text, language=language)]


if __name__ == "__main__":
    import sys

    try:
        # The staged worker needs these packages as well as the GPU runtime.
        import qwen_asr.inference.utils
        import soundfile

        _, target = check_model(Path(sys.argv[1]))
        print(target)
    except (ImportError, OSError, RuntimeError, ValueError) as problem:
        print(str(problem), file=sys.stderr)
        sys.exit(4)
