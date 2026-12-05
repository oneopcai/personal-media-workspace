# 环境准备、模型文件与官方下载地址

本文件是 `SKILL.md`「环境准备」章节的完整版。所有路径使用 `~` / `%USERPROFILE%` 通用写法，**不包含任何用户目录名或本地媒体路径**。

工作台由 `media-model-setup` 按任务检查和准备候选路线。未设置转写路线时使用 Transformers CPU。兼容的 Intel GPU 可选择 OpenVINO，兼容 CUDA 的 NVIDIA GPU 可选择 Transformers CUDA。分阶段批处理的核显对齐使用 OpenVINO GenAI FP16，PyTorch CPU 对齐默认 FP32。参见 [Intel OpenVINO GPU 性能指南](https://docs.openvino.ai/2026/openvino-workflow/running-inference/inference-devices-and-modes/gpu-device.html#gpu-performance-checklist-summary) 与 [同机对照](benchmark-notes.md#genai-核显对齐)。

---

## 1. 已验证的硬件配置

| 项 | 实测配置 | 备注 |
| --- | --- | --- |
| CPU | Intel Core Ultra 5 125H（Meteor Lake） | 14 核 / 带 NPU |
| 内存 | 31.5 GB | 物理内存总量。分路线的历史进程峰值见 §5，运行前以本机实时资源快照为准 |
| GPU | Intel Arc 核显（共享系统内存） | **无 NVIDIA CUDA**，`torch.cuda.is_available() == False` |
| 系统 | Windows 11 家庭版 中文版 | Git Bash / PowerShell 均可用 |
| OpenVINO 可见设备 | `['CPU', 'GPU', 'NPU']` | 选用 OpenVINO 后优先用 Intel GPU；对齐器固定走 CPU |
| 磁盘 | 系统盘 300 GB，实测前约 19 GB 可用 | 两个模型合计约 3.7 GB，建议预留 ≥10 GB |

**为什么这套配置够用**：ASR 是 0.8B 级的 FP16 模型，OpenVINO 在核显上跑得动；强制对齐器是非自回归（NAR）单次前向，PyTorch CPU 版单次处理 60 秒音频约 10 秒。整套流程不依赖 CUDA、不需要独立显卡。

分块长度会影响转写缓存峰值。核显或共享内存较紧时，可先用 60 秒分块做短测，必要时缩短分块并重新验证产物。

---

## 2. 软件栈

| 组件 | 版本 / 说明 |
| --- | --- |
| Python | 实测为 3.11，最低版本为 3.11，venv 位于 `~/.openvino/venv/asr-cu` |
| torch | `2.15.0+cpu`（CPU wheel），`cuda_available=False` |
| openvino | `>=2026.2` |
| transformers | `4.57.6` |
| accelerate | `1.12.0` |
| qwen-asr | `0.0.6` |
| modelscope | `1.40.3`（仅 prepare 阶段用） |
| nagisa | `0.2.11`（对齐器日语分词依赖） |
| 其他 | NumPy（按 Python 版本解析）、`soundfile`、`scipy`、`librosa`、`moviepy`、`psutil` |
| 外部工具 | `ffmpeg` / `ffprobe`，必须在 PATH 上 |
| 编译工具链 | **没有** `cmake` / MSVC `cl` / `gcc` —— 因此任何需要源码编译 C++ 的方案在本机不可行 |

torch 建议用 CPU 专用源安装，避免拉取巨大的 CUDA 包：

```bash
pip install torch --index-url https://download.pytorch.org/whl/cpu
```

在支持 CUDA 的 NVIDIA 机器上，优先用 `LOCAL_AV_PYTHON` 指向已按 PyTorch 官方说明配置的 CUDA 环境，再运行 `check --backend transformers --device gpu --json`。

---

## 3. 模型文件清单与官方地址

### 3.1 ASR：Qwen3-ASR-0.6B（OpenVINO FP16 IR）

| 项 | 内容 |
| --- | --- |
| 本地目录 | `~/.openvino/models/Qwen3-ASR-0.6B-fp16-ov` |
| 下载仓库（ModelScope，社区转换版） | `snake7gun/Qwen3-ASR-0.6B-fp16-ov` |
| 网页 | <https://www.modelscope.cn/models/snake7gun/Qwen3-ASR-0.6B-fp16-ov> |
| 上游官方权重（Hugging Face） | <https://huggingface.co/Qwen/Qwen3-ASR-0.6B> |
| 上游官方仓库（GitHub） | <https://github.com/QwenLM/Qwen3-ASR> |
| 技术报告 | arXiv:2601.21337 <https://arxiv.org/abs/2601.21337> |
| 许可 | Apache-2.0 |
| 体积 | 约 **1.8 GB** |
| 是否必需 | 选用 OpenVINO 时需要此 IR 权重 |

> 注意：这是 ModelScope 社区把 Qwen 官方权重转成 OpenVINO IR 的 FP16 版本，**不是 Qwen 官方发布的格式**。官方发布的是 PyTorch/BF16 权重；转换版精度基本一致，但官方未对转换版单独背书。

**为什么 1.8 GB**：模型卡标称 `0.6B` 只是语言部分的名义参数量，实际（含音频编码器）约 **0.8B 参数**；FP16 每参数 2 字节 ≈ 1.6 GB。本地 IR 拆成 4 份权重：

| 文件 | 体积 |
| --- | --- |
| `thinker/openvino_thinker_language_model.bin` | 1.2 GB |
| `thinker/openvino_thinker_audio_encoder_model.bin` | 335 MB |
| `thinker/openvino_thinker_embedding_model.bin` | 297 MB |
| `thinker/openvino_thinker_audio_model.bin` | 22 MB |
| XML / tokenizer / 词表 | 约 16 MB |

### 3.2 字级时间戳：Qwen3-ForcedAligner-0.6B（官方 PyTorch 权重）

| 项 | 内容 |
| --- | --- |
| 本地目录 | `~/.openvino/models/Qwen3-ForcedAligner-0.6B` |
| ModelScope | <https://www.modelscope.cn/models/Qwen/Qwen3-ForcedAligner-0.6B> |
| Hugging Face | <https://huggingface.co/Qwen/Qwen3-ForcedAligner-0.6B> |
| 仓库 ID | `Qwen/Qwen3-ForcedAligner-0.6B` |
| 许可 | Apache-2.0 |
| 体积 | 约 **1.84 GB**（`model.safetensors` 1.83 GB + 配置/词表） |
| 是否必需 | 仅 `--timestamps` 模式 |

能力边界（官方模型卡）：

- 输入「音频 + 已知文本」，输出**词级或字级**时间戳；中文由 `split_segment_with_chinese()` 逐字切分。
- **单次最长 5 分钟**语音 → 长音频必须分块对齐再合并（本技能已实现）。
- 支持 **11 种语言**：Chinese、English、Cantonese、French、German、Italian、Japanese、Korean、Portuguese、Russian、Spanish；**不支持方言**。
- 推理模式 NAR（单次前向），时间戳分辨率 **80 ms**；官方 AAS 基准平均 32.4–52.9 ms。
- 官方 README 的时间戳示例全部使用 `device_map="cuda:0"` / vLLM，**未文档化 CPU 用法**；但源码 `Qwen3ForcedAligner.__init__` 有 `torch.device("cpu")` 回退、`align()` 用 `inputs.to(self.model.device)` 且无 CUDA 硬编码，本机 CPU 实测通过。
- **Streaming 模式不支持返回时间戳**。

### 3.3 下载命令

```text
python media-model-setup/scripts/setup_models.py prepare --source modelscope
python media-model-setup/scripts/setup_models.py prepare --backend openvino --source modelscope
python media-model-setup/scripts/setup_models.py prepare --source huggingface
```

先用 `check --json` 检查同一 `--only`、后端和设备，有缺项时才准备。大陆用户按选定路线优先用 ModelScope。Hugging Face 适用于 Qwen 官方 ASR 和对齐权重。完整的本地 OpenVINO IR 可继续复用。目录和设备的判定统一见 [本机模型准备](../../media-model-setup/SKILL.md)。

---

## 4. 一次性准备步骤

从同级 Skill 的公共父目录运行 `python media-model-setup/scripts/setup_models.py check --json`。使用本机可用 Python 3.11 或更新版本。只为所需任务补齐依赖和模型，完成后用相同参数复查。读取报告中的解释器、权重状态、转写设备和对齐设备，通过后保留该环境给工作台执行。FFmpeg 与 FFprobe 均应在本机 PATH 中。

---

## 5. 历史资源测量

> 旧版本此处写的是「估算，合计建议 ≥16 GB（总内存）」。现改为按**可用内存**分模式的实测峰值，见 `SKILL.md` 与 `resources.py` 的 `BASELINES`。

| 项 | 实测值 |
| --- | --- |
| 模型磁盘 | ASR 1.8 GB + 对齐器 1.8 GB ≈ **3.6 GB** |
| 中间 WAV | 16 kHz 单声道 **float32** ≈ **3.84 MB / 分钟**（44 分钟约 169 MB），默认临时目录、结束即删 |
| 纯转写进程峰值 | **4.08 GiB**（系统可用内存下降 4.00 GiB） |
| 字级对齐 · FP32 峰值 | **6.14 GiB**（下降 6.11 GiB） |
| 字级对齐 · BF16 峰值 | **4.08 GiB**（下降 4.02 GiB），但 CPU 上对齐慢约 7 倍 |
| 单独加载对齐器 | FP32 **5.72 GiB** / BF16 **0.72 GiB** |
| CPU 占用 | 对齐阶段多线程接近满载，属正常 |

**为什么 1.8 GB 权重需要 6 GiB**：权重是 bfloat16，FP32 加载翻倍到约 3.6 GB；`from_pretrained` 期间 state_dict 与模型并存；ASR 的 OpenVINO IR (1.8 GB) 与对齐器在同一进程。曾出现「物理空闲 5.64 GiB 却 OOM」——因为峰值需求是 6.11 GiB，且 Windows 的**可提交内存**比物理空闲更关键。报错中的 4 MB 只是单次张量分配大小。

**输入文件大小 vs 时长**：视频压缩体积不影响运行内存（解码后统一 16 kHz 单声道 float32），只影响解码时间与磁盘；时长决定 WAV 常驻大小。`per_job ≈ baseline + 16000×4×max(0, duration−110.5)`。

**并行度**：`floor(min(可用物理内存, 可提交内存) / per_job)`，再与 CPU 逻辑核 ÷ 4、共享 GPU 上限 2 取最小值。资源充足时可多条并行；具体由 `resources.py --plan` 与 `media-workspace plan/batch` 动态计算，Agent 应结合 `resource-log.jsonl` 的历史实测峰值调整。

### 5.1 实测耗时基准（脱敏聚合数据，2026-11-13）

> 只含时长、字数、耗时、内存、精度与返回码；不含素材名称、正文或路径。完整对照见 `benchmark-notes.md` 案例 C / D。

| 音频时长 | 对齐精度 | ASR（GPU） | 字级对齐（CPU） | 端到端墙钟 | RSS 峰值 | 最低可用内存 | rc |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 227.72 s（3:47） | **BF16** | ≈ 48 s | ≈ 445 s（≈1.95× 实时） | **509.09 s** | 4.09 GiB | 0.38 GiB | 0 |
| 227.72 s（3:47） | **FP32** | ≈ 48 s | ≈ 43 s（≈0.19× 实时） | **102.81 s** | 5.42 GiB | 7.54 GiB | 0 |
| 7,895.36 s（2:11:35） | FP32 | — | — | 3,286.51 s（≈54.8 min） | 5.99 GiB | 2.95 GiB | 0 |
| 110.46 s（1:50） | FP32 | — | — | 59.04 s（≈0.53× 实时） | 5.94 GiB | 3.88 GiB | 0 |
| 400.24 s（6:40） | **BF16** | — | — | 751.03 s（12:31） | 4.13 GiB | 3.52 GiB | 0 |
| 444.9 s（7:25） | FP32 | 102.4 s | 78.5 s（≈0.18× 实时） | 199.2 s | 6.10 GiB | — | 0 |
| 436.6 s（7:17） | FP32 | 90.7 s | 82.1 s（≈0.19× 实时） | 187.9 s | 6.13 GiB | — | 0 |

2 小时级素材曾产出 37,301 字、1,860 条字幕和 32,353 个字级单元，0 错误、0 时间重叠。BF16 样本记录了当时的实验条件。当前默认 FP32，先比较本机同类试跑预算和预计耗时，再决定是否明确选择 BF16。

案例 D 的两条素材合计 881.5 秒，串行 FP32 耗时 387.1 秒，约为素材时长的 0.44 倍。两个输入大小分别为 47 MB 和 12 MB，RSS 峰值 6.10 和 6.13 GiB。磁盘预算按源文件和 PCM 大小计算。进程内存受模型、分块与缓存影响，不能从容器大小直接推算。

**预算双口径**：`plan()` 的 `per_job` 有两个来源——`baseline` 是本节静态实测峰值；同类 `(mode, dtype)` 成功 ≥3 次后自动切到 `observed`（本机最近实测 RSS 最大值）。两者数值不同属正常：`plan` / `batch --dry-run` 的 JSON 带 `per_job_source` 与 `observed.samples`，`add` / `batch` / `doctor` / `report` 均标注来源；`report` 按本批**实际 dtype** 取对应预算算偏差，避免拿 FP32 峰值去比 BF16 预算。

**批量转写**：`transcribe.py --batch-file <json>` 支持单进程加载一次 ASR 与对齐器后串行处理多个素材，省去每条重复 `from_pretrained` / OpenVINO 编译；`media-workspace batch` 在资源计划判定串行时自动启用。**这只省加载时间，不解锁真并行**——N 路并行仍需 N × 单任务内存。

当转写后端、设备和输入相同时，对齐精度可能显著影响总耗时。表中的约 0.5 倍实时来自 OpenVINO 核显转写与 CPU FP32 对齐。更换为 Transformers CPU 转写时应根据同路线的记录估时。6.14 GiB 是表中核显路线的历史进程树 RSS 参考。CPU 对齐路线优先 FP32。

---

## 6. 备选：GGUF 路线（本机不推荐）

如果换到**没有 Python / 想要更小体积**的环境，社区有 ForcedAligner 的 GGUF 量化版：

| 量化 | 体积 |
| --- | --- |
| F16 | 1.84 GB |
| Q8_0 | 0.99 GB |
| Q5_0 | 0.64 GB |
| Q4_K | 0.53 GB |
| Q4_K_M（OpenVoiceOS） | 616 MB |

| 路径 | 本机可行性 |
| --- | --- |
| `py-qwen3-asr-cpp` | **不可行**：PyPI 上不存在该包，必须 `git+` 源码编译（CMake + pybind11 + C++ submodule），本机无 cmake/MSVC |
| CrispASR | 可行：有 `crispasr-windows-x86_64-cpu.zip` 预编译二进制，解压即用；`-am <aligner.gguf> -osrt` 直出 SRT。但 C++ 侧中文用空白分词，字级不如官方 Python 实现干净 |
| 42ailab GGUF + 42model | 可行但要装其桌面应用（1.2 GB F16，非命令行工具），日/韩会降级 |

相关地址（仅供备选，本技能不使用）：

- <https://huggingface.co/OpenVoiceOS/qwen3-forced-aligner-0.6b-q8-0>
- <https://huggingface.co/42ailab/Qwen3-ForcedAligner-0.6B-GGUF>
- <https://github.com/CrispStrobe/CrispASR>
- <https://github.com/femelo/py-qwen3-asr-cpp>

**结论**：本机已有 `qwen-asr` + CPU torch，官方 PyTorch 路径零编译、零新依赖、中文按字级，是最省事的方案。

---

## 7. 关于 Whisper 系（为何不用）

| 工具 | 时间戳 | 是否原生 |
| --- | --- | --- |
| faster-whisper | `word_timestamps=True` | 是，一个 flag；但由注意力推导（通常 <200 ms，静音后漂移），非强制对齐 |
| whisper.cpp | token 级 + `--output-srt` | 是（word boundary 实验性） |
| WhisperX | 词级 | **否**，外挂每语言一个 wav2vec2 音素模型做第二遍 |

中文场景两个问题：Whisper 系按「词/子词」而非「汉字」；且中文识别准确率明显低于 Qwen3-ASR。故本技能不采用。
