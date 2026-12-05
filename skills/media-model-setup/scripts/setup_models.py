"""Check or prepare the local transcription runtime and its model files."""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

from model_layout import (
    BACKENDS, DEVICES, MODELS, asr_kind, asr_options, model_status,
    model_statuses, models_dir, preference_file, select_asr_device,
)

MODULES = ("qwen_asr", "torch", "numpy", "soundfile", "psutil", "transformers", "accelerate")
REQUIREMENTS = Path(__file__).resolve().parent.parent / "requirements.txt"
MANAGED_VENV = Path.home() / ".openvino" / "venv" / "asr-cu"
GENAI_VENV = MANAGED_VENV.with_name("align-genai")
GENAI_MODEL_NAME = "Qwen3-ForcedAligner-0.6B-genai-ov"
GENAI_NIGHTLY_INDEX = "https://storage.openvinotoolkit.org/simple/wheels/nightly"
GENAI_REQUIREMENT = "openvino-genai==2027.0.0.0.dev20261118"
GENAI_EXPORTER = ("optimum-intel[openvino] @ git+https://github.com/huggingface/"
                  "optimum-intel.git@d304fb56602d878547c3d416e875c02cfd5e5479")
DOWNLOAD_SOURCES = {
    "modelscope": ("ModelScope (modelscope.cn)", "modelscope", "modelscope>=1.36"),
    "huggingface": ("Hugging Face (huggingface.co)", "huggingface_hub", "huggingface-hub>=0.32"),
}
DEFAULT_SOURCE = "modelscope"


def interpreter() -> tuple[Path, bool]:
    override = os.environ.get("LOCAL_AV_PYTHON", "").strip()
    if override:
        return Path(override).expanduser().resolve(), False
    executable = "Scripts/python.exe" if os.name == "nt" else "bin/python"
    return MANAGED_VENV / executable, True


def genai_interpreter(fallback: Path | None = None) -> tuple[Path, bool]:
    override = os.environ.get("MEDIA_GENAI_ALIGN_PYTHON", "").strip()
    if override:
        return Path(override).expanduser().resolve(), False
    executable = "Scripts/python.exe" if os.name == "nt" else "bin/python"
    managed = GENAI_VENV / executable
    return (fallback, False) if fallback and not managed.is_file() else (managed, True)


def genai_model(root: Path) -> Path:
    return Path(os.environ.get("MEDIA_GENAI_ALIGN_MODEL") or root / GENAI_MODEL_NAME).expanduser().resolve()


def check_genai_alignment(python: Path, model: Path, script: Path | None = None) -> dict:
    script = script or Path(__file__).resolve().parents[2] / "media-transcribe/scripts/genai_align.py"
    report = {"ready": False, "backend": "openvino-genai", "python": str(python),
              "model": str(model), "device": None, "dtype": "fp16", "error": ""}
    if not python.is_file():
        report["error"] = "GenAI 对齐 Python 不存在，请检查 MEDIA_GENAI_ALIGN_PYTHON"
    elif not script.is_file():
        report["error"] = "缺少 media-transcribe 的 GenAI 对齐脚本"
    elif not model.is_dir():
        report["error"] = "GenAI 对齐模型目录不存在，请检查 MEDIA_GENAI_ALIGN_MODEL"
    else:
        try:
            result = subprocess.run([str(python), "-B", "-X", "utf8", str(script), str(model)],
                                    capture_output=True, encoding="utf-8", errors="replace", timeout=35)
            target = result.stdout.splitlines()
            device = next((line for line in target if re.fullmatch(r"GPU(?:\.\d+)?", line)), None)
            if result.returncode == 0 and device:
                report.update(ready=True, device=device)
            else:
                report["error"] = result.stderr.strip().splitlines()[-1] if result.stderr.strip() else "核显对齐自检失败"
        except (OSError, subprocess.SubprocessError) as exc:
            report["error"] = f"核显对齐自检无法执行：{exc}"
    return report


def missing_modules(python: Path, names: tuple[str, ...]) -> list[str]:
    if not python.is_file():
        return list(names)
    code = ("import importlib.util,json,sys; "
            "print(json.dumps([x for x in sys.argv[1:] if importlib.util.find_spec(x) is None]))")
    result = subprocess.run([str(python), "-I", "-B", "-X", "utf8", "-c", code, *names],
                            capture_output=True, encoding="utf-8", errors="replace",
                            check=True, timeout=20)
    return json.loads(result.stdout)


@contextlib.contextmanager
def setup_lock():
    path = preference_file().with_name("model-setup.lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        if os.name == "nt":
            import msvcrt
            if stream.seek(0, os.SEEK_END) == 0:
                stream.write(b"0")
                stream.flush()
            stream.seek(0)
            try:
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise RuntimeError("Model setup is already running. Wait and check again.") from exc
            try:
                yield
            finally:
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError("Model setup is already running. Wait and check again.") from exc
            yield


def install_runtime(python: Path, managed: bool, modules: tuple[str, ...]) -> None:
    if not python.is_file() and managed:
        subprocess.run([sys.executable, "-m", "venv", str(python.parent.parent)], check=True)
    missing = missing_modules(python, modules)
    if not missing:
        return
    if not managed:
        raise RuntimeError(f"The selected Python is missing dependencies: {', '.join(missing)}. "
                           "Repair the selected interpreter or use the managed one.")
    pip = [str(python), "-m", "pip", "install"]
    if "torch" in missing:
        custom = os.environ.get("LOCAL_AV_TORCH_SPEC", "").strip()
        torch_args = shlex.split(custom) if custom else ["torch"]
        if not custom and sys.platform in ("win32", "linux"):
            torch_args += ["--index-url", "https://download.pytorch.org/whl/cpu"]
        subprocess.run([*pip, *torch_args], check=True)
    if any(name in MODULES and name != "torch" for name in missing):
        subprocess.run([*pip, "-r", str(REQUIREMENTS)], check=True)
    if "openvino_genai" in missing:
        subprocess.run([*pip, "--extra-index-url", GENAI_NIGHTLY_INDEX, GENAI_REQUIREMENT], check=True)
    elif "openvino" in missing:
        subprocess.run([*pip, "openvino>=2026.2"], check=True)
    if remaining := missing_modules(python, modules):
        raise RuntimeError(f"Runtime installation incomplete: {', '.join(remaining)}")


def probe_device(python: Path, backend: str, device: str) -> tuple[str | None, str]:
    code = (
        "import sys; sys.path.insert(0, sys.argv[1]); "
        "from model_layout import select_asr_device; "
        "print(select_asr_device(sys.argv[2], sys.argv[3]))"
    )
    result = subprocess.run([str(python), "-I", "-B", "-X", "utf8", "-c", code,
                             str(Path(__file__).parent), backend, device],
                            capture_output=True, encoding="utf-8", errors="replace", timeout=25)
    if result.returncode:
        lines = result.stderr.strip().splitlines()
        return None, lines[-1] if lines else "Selected device is unavailable"
    return result.stdout.strip(), ""


def download_one(python: Path, root: Path, kind: str, target: Path, source: str) -> None:
    repo, name = MODELS[kind]
    hub, module, _ = DOWNLOAD_SOURCES[source]
    code = ("import sys; from importlib import import_module; "
            "import_module(sys.argv[1]).snapshot_download(sys.argv[2], local_dir=sys.argv[3])")
    # Keep incomplete downloads separate. Replace the target only after
    # all model files pass the same check used by inference and doctor.
    with tempfile.TemporaryDirectory(prefix=f".{kind}-download-", dir=root) as temp:
        staging = Path(temp) / name
        try:
            subprocess.run([str(python), "-B", "-c", code, module, repo, str(staging)], check=True)
        except subprocess.CalledProcessError as exc:
            if source == "huggingface":
                hint = "Retry with prepare --source modelscope."
            elif kind == "asr_openvino":
                hint = "Retry using ModelScope or provide a complete local OpenVINO snapshot."
            else:
                hint = "If your network can reach Hugging Face, retry with prepare --source huggingface."
            raise RuntimeError(f"Download from {hub} failed for {repo}. {hint}") from exc
        verified = model_status(kind, staging)
        if verified["state"] != "ready":
            raise RuntimeError(f"Downloaded {kind} from {hub} is incomplete: {verified['detail']}")
        previous = root / f".{name}-incomplete-{uuid.uuid4().hex[:8]}"
        if target.exists():
            target.replace(previous)
        try:
            staging.replace(target)
        except OSError:
            if previous.exists():
                previous.replace(target)
            raise
        if previous.exists():
            print(f"Previous incomplete files retained at {previous}", flush=True)


def save_preference(root: Path) -> None:
    p = preference_file()
    old = p.read_text(encoding="utf-8") if p.is_file() else ""
    value = json.dumps({"models_dir": str(root)}, ensure_ascii=False, indent=2) + "\n"
    if old == value:
        return
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=p.parent,
                                     delete=False) as stream:
        temp = Path(stream.name)
        stream.write(value)
    try:
        temp.replace(p)
    finally:
        temp.unlink(missing_ok=True)


def prepare(root: Path, kinds: dict, explicit: bool, modules: tuple[str, ...],
            backend: str, device: str, source: str = DEFAULT_SOURCE, *, genai: bool = False,
            alignment_script: Path | None = None) -> int:
    with setup_lock():
        python, managed = genai_interpreter() if genai else interpreter()
        model = genai_model(root) if genai else None
        if model is not None and not model.exists():
            kinds = {**kinds, "aligner_export_source": "aligner"}
        states = model_statuses(root, kinds.values())
        missing = [kind for kind, item in states.items() if item["state"] != "ready"]
        if source == "huggingface" and "asr_openvino" in missing:
            raise RuntimeError("The OpenVINO ASR snapshot uses ModelScope. "
                               "Run prepare --backend openvino --source modelscope "
                               "or supply a complete local OpenVINO snapshot.")
        install_runtime(python, managed, modules)
        if "asr" in kinds:
            _, problem = probe_device(python, backend, device)
            if problem:
                raise RuntimeError(problem)
        if missing:
            hub, module, requirement = DOWNLOAD_SOURCES[source]
            if missing_modules(python, (module,)):
                if not managed:
                    raise RuntimeError(f"Install {requirement} in LOCAL_AV_PYTHON for {hub} "
                                       "or use the managed runtime.")
                subprocess.run([str(python), "-m", "pip", "install", requirement], check=True)
            root.mkdir(parents=True, exist_ok=True)
            for kind in missing:
                print(f"Preparing {kind} from {hub}: {MODELS[kind][0]}", flush=True)
                download_one(python, root, kind, Path(states[kind]["path"]), source)
        if model is not None:
            if not model.exists():
                export_genai_alignment(python, managed, root / MODELS["aligner"][1], model, alignment_script)
            alignment = check_genai_alignment(python, model, alignment_script)
            if not alignment["ready"]:
                raise RuntimeError(alignment["error"])
            print(f"GenAI FP16 alignment ready: {model} ({alignment['device']})")
        for kind, item in model_statuses(root, kinds.values()).items():
            if item["state"] != "ready":
                raise RuntimeError(f"{kind}: {item['detail']}")
            print(f"{kind}: ready at {item['path']}")
        if explicit:
            save_preference(root)
        print(f"Offline runtime ready: {python}")
        return 0


def export_genai_alignment(python: Path, managed: bool, weights: Path, target: Path,
                           script: Path | None) -> None:
    if managed:
        subprocess.run([str(python), "-m", "pip", "install", GENAI_EXPORTER,
                        "transformers==4.57.6"], check=True)
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".genai-export-", dir=target.parent) as temp:
        staging = Path(temp) / target.name
        subprocess.run([str(python), "-c", "from optimum.commands.optimum_cli import main; main()",
                        "export", "openvino",
                        "--model", str(weights), "--task", "automatic-speech-recognition-with-past",
                        "--trust-remote-code", "--weight-format", "fp16", str(staging)],
                       check=True, env={**os.environ, "HF_HUB_OFFLINE": "1"})
        report = check_genai_alignment(python, staging, script)
        if not report["ready"]:
            raise RuntimeError(report["error"])
        staging.rename(target)


def main() -> int:
    if sys.version_info < (3, 11):
        print("ERROR: Python 3.11 or newer is required. Install a supported Python from "
              "https://www.python.org/downloads/ and rerun this command.", file=sys.stderr)
        return 5
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["check", "prepare"])
    parser.add_argument("--models-dir", "--root", dest="models_dir")
    parser.add_argument("--only", choices=["all", "asr", "aligner"], default="all")
    parser.add_argument("--backend", choices=BACKENDS)
    parser.add_argument("--device", choices=DEVICES)
    parser.add_argument("--alignment-backend", choices=["pytorch", "openvino-genai"],
                        help="alignment route to check or prepare")
    parser.add_argument("--load-mode", choices=["staged", "together"], default="staged",
                        help="use together to check both OpenVINO GPU models in the GenAI interpreter")
    parser.add_argument("--alignment-script", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--source", choices=DOWNLOAD_SOURCES,
                        help="model download source for prepare (default: modelscope; no automatic fallback)")
    parser.add_argument("--json", action="store_true", help="machine-readable check output")
    args = parser.parse_args()
    if args.json and args.action != "check":
        parser.error("--json is supported by check only")
    if args.source and args.action != "prepare":
        parser.error("--source is supported by prepare only")
    if args.alignment_backend and args.only == "asr":
        parser.error("--alignment-backend requires --only all or --only aligner")
    if args.alignment_script and args.alignment_backend != "openvino-genai":
        parser.error("--alignment-script requires the openvino-genai check")
    try:
        root = models_dir(args.models_dir)
        backend, device = asr_options(args.backend, args.device)
        kinds = {}
        if args.only != "aligner":
            kinds["asr"] = asr_kind(backend)
        genai = args.alignment_backend == "openvino-genai"
        together = args.load_mode == "together"
        if together and (not genai or args.only != "all" or backend != "openvino" or device != "gpu"):
            parser.error("--load-mode together requires --only all --backend openvino --device gpu --alignment-backend openvino-genai")
        if args.only != "asr" and not genai:
            kinds["aligner"] = "aligner"
        modules = MODULES + (("openvino",) if kinds.get("asr") == "asr_openvino" else ())
        if args.action == "prepare":
            if genai and not together and "asr" in kinds:
                prepare(root, kinds, False, modules, backend, device, args.source or DEFAULT_SOURCE)
                kinds = {}
            if genai:
                modules = (*MODULES, "openvino", "openvino_genai")
            return prepare(root, kinds, bool(args.models_dir), modules, backend, device,
                           args.source or DEFAULT_SOURCE, genai=genai, alignment_script=args.alignment_script)
        python, _ = interpreter()
        alignment_python = genai_interpreter(python)[0] if genai else None
        if together:
            python = alignment_python
        missing = missing_modules(python, modules) if kinds else []
        states = {label: model_status(kind, root / MODELS[kind][1]) for label, kind in kinds.items()}
        asr_device, device_error = (probe_device(python, backend, device)
                                    if "asr" in kinds and not missing else (None, ""))
        alignment = check_genai_alignment(alignment_python, genai_model(root), args.alignment_script) if genai else None
        if alignment is not None:
            states["aligner"] = {"state": "ready" if alignment["ready"] else "not_ready",
                                 "path": alignment["model"], "detail": alignment["error"]}
        same_gpu = not together or asr_device is not None and asr_device == alignment["device"]
        ready = same_gpu and not missing and not device_error and all(item["state"] == "ready" for item in states.values())
        report = {"ready": ready, "python": str(python) if kinds else alignment["python"],
                  "missing_modules": missing, "models": states,
                  "backend": backend, "requested_device": device, "asr_device": asr_device,
                  "aligner_device": (alignment["device"] if alignment else "cpu" if "aligner" in kinds else None),
                  "device_error": device_error}
        if together:
            report["same_gpu"] = same_gpu
        if alignment is not None:
            report["alignment"] = alignment
        if args.json:
            print(json.dumps(report, ensure_ascii=False))
        else:
            print(f"Python: {python}")
            if "asr" in kinds:
                print(f"ASR backend: {backend}; device: {asr_device or 'unavailable'}")
            if alignment is not None:
                print(f"Alignment: OpenVINO GenAI / {alignment['device'] or 'unavailable'} / FP16")
                print(f"Alignment Python: {alignment['python']}")
            if device_error:
                print(device_error)
            if missing:
                print("Missing runtime modules: " + ", ".join(missing))
            for kind, item in states.items():
                print(f"{kind}: {item['state']}  {item['path']}  {item['detail']}")
        return 0 if ready else 4
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 5


if __name__ == "__main__":
    raise SystemExit(main())
