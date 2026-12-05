---
name: media-model-setup
description: 按任务检查本地 Qwen3 转写、字幕对齐模型和推理环境，根据设备与运行时选择转写路线。仅在所需依赖或权重缺失时安装。Windows、macOS 和 Linux 共用 Python 入口。
---

# 本地模型准备

最低要求 **Python 3.11**。从五个同级 Skill 的公共父目录运行，使用终端可用且满足最低要求的 `python`、`python3` 或已有推理解释器。`check --json` 的 `python` 字段是工作台选择的推理解释器路径。如果本机没有可用的 Python，引导用户从 [Python 官方下载页](https://www.python.org/downloads/) 或系统包管理器安装 Python 3.11 或更新版本，再验证 `python --version` 或 `python3 --version`。

```text
python media-model-setup/scripts/setup_models.py check --only all --json
```

1. 先按任务选择检查范围。新素材全流程用 `--only all`，仅转写用 `--only asr`，用已有逐字稿和分块补字幕用 `--only aligner`。批量先读取初次 `batch --dry-run` 的 `execution.pending_model_jobs`。复用、登记、已有原文精读和重建播放页直接执行。
2. 用候选路线运行只读 `check --json`。退出码 0 表示就绪，4 表示缺少依赖、权重或所选设备不可用，5 表示检查失败。`models` 检查模型文件，`missing_modules` 检查环境，`device_error` 指出设备问题。设备探测跳过时结合本机系统和驱动确认兼容性。
3. 兼容路线仅缺依赖或权重时，说明首次联网用途，将命令中的 `check` 换为 `prepare`，保留相同的 `--only`、后端和设备，去掉 `--json`，按需加 `--source modelscope`。准备后重跑同一路线的 `check`。已有依赖和完整权重直接复用。设备或驱动故障时查看对应官方文档或评估另一条已就绪路线。

## 模型下载源

中国大陆用户优先使用魔搭社区。`prepare` 省略 `--source` 时默认通过 ModelScope 下载，仅下载缺失或校验未通过的模型。Qwen 官方在魔搭发布了 [Qwen3-ASR-0.6B](https://www.modelscope.cn/models/Qwen/Qwen3-ASR-0.6B) 和 [Qwen3-ForcedAligner-0.6B](https://www.modelscope.cn/models/Qwen/Qwen3-ForcedAligner-0.6B)。

网络能访问 Hugging Face 时，可以显式运行 `python media-model-setup/scripts/setup_models.py prepare --source huggingface`，从 Qwen 在 Hugging Face 发布的同名仓库下载。Hugging Face 下载涉及模型站和独立的文件存储端点，中国大陆网络可能超时。两个来源按命令选择，默认执行魔搭流程时不会自动切换。可选 OpenVINO 的社区 IR 权重由魔搭提供，已有完整的本地 IR 也可复用。

如果已经自行下载，将两个完整快照分别放在同一模型根目录下的 `Qwen3-ASR-0.6B/` 和 `Qwen3-ForcedAligner-0.6B/`，再对该根目录运行 `check --models-dir <模型根目录> --json`。希望以后自动沿用该位置时，用同一个 `--models-dir` 运行 `prepare`，或设置 `MEDIA_WORKSPACE_MODELS_DIR`。`--source` 只选择权重来源，Python 依赖和 FFmpeg 按各自渠道安装。

首次创建托管虚拟环境时，`prepare` 使用启动它的 Python，并按该版本解析依赖。实际可安装的依赖还取决于系统、架构和所选后端。已有托管环境时复用其中的解释器，只读检查可继续用当前终端的 Python。

模型默认放在 `~/.openvino/models/`。用 `--models-dir <绝对目录>` 指定其他目录，准备成功后会保存给后续调用。环境变量 `MEDIA_WORKSPACE_MODELS_DIR` 可覆盖保存的目录。`LOCAL_AV_PYTHON` 可指定已配好的解释器，准备脚本只向产品托管的虚拟环境安装包。

## 根据本机硬件选择路线

先尊重用户明确指定的路线。其余情况优先探测兼容的 GPU。按实际设备、驱动、权重、可用内存、首次加载与编译、任务规模和同类实测排序。设备就绪且预计有收益时优先 GPU，短任务可选启动更快的路线。估时优先使用同一机器、后端、设备、精度、分块和加载方式的成功记录。无历史时用相同短音频做对照或引用开发样机区间。默认通用回退为 Transformers CPU。

| 本机情况 | 只读检查与选择 |
| --- | --- |
| 兼容 Intel 核显或独显 | 用 `check --backend openvino --device gpu --json` 验证工作台的 OpenVINO 转写路线。有相符 IR 的 OpenVINO CPU 也可显式检查。 [OpenVINO GPU 官方文档](https://docs.openvino.ai/2026/openvino-workflow/running-inference/inference-devices-and-modes/gpu-device.html) · [系统与驱动要求](https://docs.openvino.ai/2026/about-openvino/release-notes-openvino/system-requirements.html) |
| Intel GPU 与 PyTorch XPU | 用该候选解释器的 `torch.xpu.is_available()` 检查 XPU。当前工作台的 Transformers GPU 入口接的是 CUDA，XPU 属于需独立验证和接入的候选。这条路线达到模型、精度和产物验收后再纳入工作台。 [PyTorch Intel GPU 官方指南](https://docs.pytorch.org/docs/stable/notes/get_start_xpu.html) |
| 支持 CUDA 的 NVIDIA GPU | 用 `LOCAL_AV_PYTHON` 指向已有的 CUDA 版 PyTorch 环境，再运行 `check --backend transformers --device gpu --json`。在该机器上用短素材验证后选用。 [PyTorch 官方安装指南](https://docs.pytorch.org/get-started/locally/) |
| 通用 CPU 路线 | 用 `check --backend transformers --device cpu --json`。使用 Qwen 官方 ASR 和对齐器，适合仅 CPU 可用、GPU 启动开销较高或用户指定 CPU 的场景。 |

以上命令接在 `python media-model-setup/scripts/setup_models.py` 后。普通 OpenVINO 转写用 `prepare --only asr --backend openvino --device gpu --source modelscope` 安装运行时并准备转写模型。核显转写与 FP16 对齐同时驻留用同一套参数先检查，缺项时执行准备命令，再检查。

```text
python media-model-setup/scripts/setup_models.py check --only all --backend openvino --device gpu --alignment-backend openvino-genai --load-mode together --json
python media-model-setup/scripts/setup_models.py prepare --only all --backend openvino --device gpu --alignment-backend openvino-genai --load-mode together --source modelscope
```

`prepare` 复用已有环境和完整权重。首次安装时，托管 GenAI 环境使用已实测的 Intel 预发布运行时。缺少对齐 IR 时，从所选镜像获取 Qwen 原始对齐权重并用固定的 Optimum Intel 导出 FP16（导出器首次安装需要 Git 与网络）。导出在独立暂存目录校验后发布。模型默认放在配置的模型根目录，`MEDIA_GENAI_ALIGN_MODEL` 可指定已有导出模型。`MEDIA_GENAI_ALIGN_PYTHON` 可指定已准备好的解释器，默认使用托管 `align-genai`。已有不完整的 IR 由用户确认后另选目标目录重建。只做核显对齐时用 `--only aligner --alignment-backend openvino-genai`。检查不加载权重。正式批处理仍按阶段预算准入。 [Intel 官方对齐用法](https://openvinotoolkit.github.io/openvino.genai/docs/use-cases/speech-recognition/) · [Intel 运行时安装](https://docs.openvino.ai/nightly/get-started/install-openvino/install-openvino-genai.html)

普通 `check --json` 验证当前路线，未指定时检查 Transformers CPU。新素材的默认 `batch --dry-run` 检查已安装的 GPU 路线和内存，依次评估 GPU 同时加载、GPU 分阶段、CPU 路线，原因写入 `execution.asr_route_reason`。分阶段只改变加载顺序，转写仍沿用选中的 GPU。最终检查用计划中的后端、设备和解释器。准备新 GPU 环境按本 Skill 的 `prepare` 流程执行。

切换路线或解释器后，重新检查并生成最终执行计划。FFmpeg 和 FFprobe 按系统安装并加入 PATH。
核显路线的模型按 FP16 准备。通常保留 `MEDIA_ALIGN_BACKEND=auto`。`cpu` 固定用 PyTorch CPU，`openvino-genai` 显式请求 GPU 对齐。双 GPU 同时驻留要求两个模型在同一环境中可用且选中同一设备。选择自动精度，计划与实际设备以 `execution.alignment_reason` 和 `report` 为准。 [Intel OpenVINO GPU 性能指南](https://docs.openvino.ai/2026/openvino-workflow/running-inference/inference-devices-and-modes/gpu-device.html#gpu-performance-checklist-summary)
