---
name: media-transcribe
description: 本机离线音视频转写，默认输出逐字稿纯文本；加 --timestamps 额外输出字级对齐的 SRT/VTT 字幕、逐字时间戳与分块时间。属于「个人音视频工作台专家」的 ① 音视频本机转写环节，产物写入产品根目录 materials 下按素材前缀分的子目录。当用户要求把本地音视频转成文字、生成字幕、做时间轴或补做字级对齐时使用。触发词：转写、逐字稿、字幕、字级时间戳、本机识别、音视频转文字。
---

# 音视频转写（media-transcribe）

「个人音视频工作台 · 音视频本机转写 · 智能精读 · 同步回放」的**环节 ①**。日常转写在本机离线完成。首次缺少运行时或模型时，通过同级 `media-model-setup` 联网补齐。语义大纲由当前助手生成，是否联网取决于助手配置。

## 何时使用

| 需求 | 用法 |
| --- | --- |
| 把本地音视频变成逐字稿 | 默认模式 |
| 需要字级对齐字幕 / 时间轴 | 加 `--timestamps` |
| 为工作台新增素材 | 使用 `media-workspace batch`，单条也可用 |
| 已有转写稿与分块、只想补字幕 | 使用 `media-workspace align --id <asset_id>` |

## 输入 / 输出

**输入**：只接受本地已存在的音视频文件；HTTP / 远程路径一律拒绝。由 `ffmpeg` 统一抽成 16 kHz 单声道。

**输出**（由调用方按 `config.json` 的 naming 规则指定目录与前缀）：

| 文件 | 说明 |
| --- | --- |
| `source.txt` | 逐字稿纯文本（唯一权威） |
| `<prefix>.md` | 带元信息的分段稿 |
| `<prefix>.chunks.json` | 分块起止时间，供时间轴图与事后补字幕 |
| `<prefix>.srt` / `.vtt` | 字级对齐字幕（`--timestamps`） |
| `<prefix>.words.json` / `.cues.json` / `.timeline.md` | 时间戳与表格（`--timestamps`） |
| `<prefix>.meta.json` | 聚合指标，不含路径 |

工作台约定的目录是 `个人音视频工作台/materials/<asset_id>/r1/attempts/<attempt_id>/`，但本 skill **不硬编码路径**——由 `media-workspace` 传入 `--output-dir`。

## 命令

```text
<已检查的推理 Python> scripts/transcribe.py --input "<本地音视频>" --output-dir "<独立输出目录>" --timestamps --chunk-sec 60
```

常用参数包括 `--prefix source`、`--max-new-tokens 768`、`--backend transformers|openvino`、`--device auto|cpu|gpu`、`--max-chars 28`、`--align-language Chinese`、`--align-dtype auto|fp32|bf16`、`--realign`、`--batch-file <json>`。工作台通过 `MEDIA_ASR_BACKEND` 和 `MEDIA_ASR_DEVICE` 设置相同选项。

`--realign` **跳过 ASR**：复用输出目录里已有的 `<prefix>.chunks.json`（分块文本与时间范围）重新抽音轨，只重做字级对齐并重产出 `srt/vtt/words/cues/timeline/meta`；必须同时带 `--timestamps`，缺 `chunks.json` 会明确报错。用于换精度重跑（省去 GPU 转写），日常由 `media-workspace realign` 调用即可。`meta.json` 会标记 `realign: true`、`asr_seconds: 0`。

对齐器输出越过实际分块音频时，先约束字级时间再统一生成 SRT、VTT、cues JSON 和时间轴。小幅越界截到分块边界，记为 `[info]`（`clipped`）。整段缩放（`rescaled`）或按文本量估算时间（`redistributed`）记为 `[warn]`，建议抽查该分块的字幕同步。发生修正的分块与模式记录在 `meta.alignment_adjustments`。字幕能否发布仍以时间轴和产物校验为准。

`--batch-file <json>` 供编排层在单路批处理时逐条处理并复用本批所需模型。每项有独立产物与结果，大批量和恢复场景通过 `media-workspace batch` 进入。多路时各路独立加载模型，内存随路数增加。`--batch-file` 与 `--realign` 互斥。

长音频可从 `--chunk-sec 60` 开始试验，显存或内存紧张时根据同机测试缩短分块。先按同级 `media-model-setup` 检查任务所需模型（`--only asr|aligner|all`），有缺项才准备。

## 环境与模型

| 项 | 值 |
| --- | --- |
| 通用 ASR | 官方 `Qwen3-ASR-0.6B`。无设备设置时用 Transformers CPU，兼容的 NVIDIA GPU 可显式选择 CUDA |
| Intel GPU ASR | `Qwen3-ASR-0.6B-fp16-ov`，OpenVINO IR |
| 强制对齐 | `Qwen3-ForcedAligner-0.6B`，PyTorch CPU；具备相应环境时，批处理支持 OpenVINO GenAI GPU FP16 |
| 模型目录 | 默认 `~/.openvino/models/`。支持模型准备 Skill 保存的路径和 `MEDIA_WORKSPACE_MODELS_DIR` 环境变量 |
| Python | Windows 用 `~/.openvino/venv/asr-cu/Scripts/python.exe`，POSIX 用 `~/.openvino/venv/asr-cu/bin/python`。可由 `LOCAL_AV_PYTHON` 覆盖 |

转写与对齐分别选路线。双 OpenVINO GPU 已就绪且内存满足预算时，工作台可在一个进程内同时加载 ASR 与 GenAI FP16 对齐，再逐条处理。内存不足时可选双 GPU 分阶段。普通独立补字幕与重对齐使用 PyTorch CPU。按 [本机模型准备](../media-model-setup/SKILL.md) 检查候选路线。

**核显对齐用 FP16。** OpenVINO GenAI 核显对齐使用 FP16 导出的模型，CPU 对齐默认 FP32。开发机 Intel Arc 核显对照 6 条素材（共 21 分 21 秒），两种精度各测两轮。FP16 对齐推理 32.6–33.3 秒、进程 RSS 峰值 3.25–3.31 GiB；FP32 分别为 144.5–148.9 秒和 6.72–6.83 GiB。最终字幕 582 个起止点有 4 个不同，最大差 80 毫秒。这些数据供本机选路参考，比较整批耗时时计入模型初始化。[Intel OpenVINO GPU 性能指南](https://docs.openvino.ai/2026/openvino-workflow/running-inference/inference-devices-and-modes/gpu-device.html#gpu-performance-checklist-summary) · [实测与复现](references/benchmark-notes.md#genai-核显对齐)

### 单素材时长与文件大小

- **本机分块处理**。工作台在本机后台分块转写和对齐，默认每块约 60 秒，可处理长时间的音视频。单个素材可处理的长度和文件大小由本机内存、磁盘、临时音频格式和执行计划决定。Qwen 官方给出的 **20 分钟**适用于 `Qwen3-ASR-0.6B` 单次推理。[Qwen3-ASR 技术报告](https://arxiv.org/html/2601.21337v2#S2.SS3) · [Qwen 官方推理实现](https://github.com/QwenLM/Qwen3-ASR/blob/main/qwen_asr/inference/qwen3_asr.py)
- **工作台完整实测**。单素材已完成 **2 小时 11 分钟**的转写、字幕对齐和播放页交付。更长素材用 `doctor --video` 核算内存、临时音频和媒体托管空间，再用 `batch --dry-run` 给出本次路线与预计耗时。实测只公布时长、阶段与性能参考。

## 资源预算

以下为开发样机实测和初始规划参考。每次以当前机器的资源探测、本机观测和所需阶段判断。工作台的 `transcribe` 只加载 ASR，保留逐字稿与分块；`align` 根据原分块只加载对齐模型。精读渲染无需加载这两套模型。

OpenVINO、Transformers 的批处理均支持同时或分阶段加载。分阶段固定一路，选定设备完成整批转写后退出，再由新进程加载计划选中的对齐器，保留 CPU 回退。每个阶段看本机物理内存与可获取的可提交余量，单卡显存与进程树 RSS 各有测量范围。CPU 对齐在 FP32 可按计划运行或试跑时保留 FP32。只有 CPU FP32 无法运行、BF16 能降低预算且用户接受耗时，才显式选择 BF16。

### 分阶段内存参考（Windows · Transformers CPU）

下表记录同一开发机的进程树 RSS 峰值。短素材对照的转写栏取每轮较高值。185 秒片段来自同一条长片。

| 阶段 | 两轮短素材对照 | 185 秒片段 | 2 小时 11 分长片 | 正常规划初值 |
| --- | ---: | ---: | ---: | ---: |
| FP32 语音转写（ASR） | 5.79 / 5.77 GiB | 5.86 GiB | 5.67 GiB | 6.25 GiB |
| FP32 字幕对齐 | 5.42 / 5.58 GiB | 5.73 GiB | 5.62 GiB | 6.25 GiB |
| BF16 字幕对齐 | 2.45 / 2.28 GiB | — | — | 5.00 GiB |

两个阶段分别准入，整批正常规划取较高预算。表中的 6.25 GiB 是 Transformers CPU 的初值，5.89 GiB 和 5.63 GiB 是其中 ASR 与 FP32 对齐的试跑参考。OpenVINO GPU 转写以独立 ASR 的 4.08 GiB 历史峰值为临时参考，正常规划初值含 256 MiB 余量。试跑取参考与本机阶段峰值较高者再减 64 MiB，规划取初值与本机峰值加 256 MiB 中较高者。ASR 峰值按后端、设备策略匹配，对齐阶段复用同精度 CPU 峰值。用 `doctor` 或 `batch --dry-run` 查看当前计划。

**权重体积与进程峰值**。权重可以按张量元素数乘以每个元素的字节数计算。开发机安装的 Qwen3-ASR 和对齐模型虽都标作 0.6B，权重文件头分别记录约 9.38 亿和 9.18 亿个 BF16 张量元素。按 FP32 折算，权重本身分别约 3.49 GiB 和 3.42 GiB。进程峰值还计入 Python、推理框架、模型加载期间的临时分配、推理张量和缓存。分阶段用短音频块读取，峰值会随运行时、实际分块和采样变化。Windows 还要同时检查可用物理内存与可提交余量。

同机只加载模型、未执行推理的对照中，ASR 加载完成后的进程 RSS 为 4.17 GiB，采样峰值为 5.77 GiB。对齐器分别为 4.10 GiB 和 5.74 GiB。两阶段分开测量。

两轮短素材对照中，BF16 字幕对齐耗时分别为 FP32 的 8.9 倍和 7.7 倍。这个倍数适用于对齐阶段，整批耗时还包括转写与其他处理。只有 FP32 放不下、BF16 能让整批跑起来时才建议切换，先向用户说明耗时并获得同意。

下表是 OpenVINO Intel GPU 路径在 Intel Core Ultra 5 125H / 31.5 GB / Arc iGPU / `torch 2.15.0+cpu` 的历史进程树 RSS 实测。带字幕的两行涵盖同一进程加载的 ASR 和 CPU 对齐器。

| 模式 | 参考峰值 | 系统可用内存下降 | 备注 |
| --- | --- | --- | --- |
| 纯转写（无 `--timestamps`） | **4.08 GiB** | 4.00 GiB | 只加载 OpenVINO ASR |
| 字级对齐 · FP32 | **6.14 GiB** | 6.11 GiB | 最快 |
| 字级对齐 · BF16 | **4.08 GiB** | 4.02 GiB | 省内存，CPU 上对齐约慢 7 倍 |

同一开发机用当前环境复跑 185 秒片段时，OpenVINO 核显转写和 CPU FP32 对齐同时加载的进程树峰值为 **7.95 GiB**。上表的 6.14 GiB 适用于当时的历史样本，当前环境的准入要结合本机观测和可用资源。

**视频文件大小与时长**。FFmpeg 以流方式抽取 16 kHz 单声道 PCM，临时 WAV 约 32,000 字节/秒。分阶段和双 GPU 同时驻留均按块读取；GPU 转写加 CPU 对齐的普通同时加载和独立调用会将整段波形读为 float32，以下公式适用于整段读取。

```
per_job ≈ baseline(mode, dtype) + 16000 × 4 × max(0, duration_sec − 110.5)
```
两小时音轨约占 230.4 MB 临时磁盘和 460.8 MB 原始波形内存，模型与字幕中间产物另计。

估时指资源充足、一次完成的模型子进程耗时，包含启动。优先用本工作台同后端、设备策略、阶段、精度和相近时长的成功记录，排除明确标记为内存紧张或重试的样本。对齐估时报告样本数，1–2 个样本标为有限，缺样本时用开发参考。约 0.5 倍实时来自 OpenVINO 在 Intel 核显上转写、CPU 用 FP32 对齐的样本。同一条 2 小时 11 分素材在该路线实测约 55 分钟，在 Transformers CPU 分阶段路线实测约 2 小时 21 分，两次对齐均使用 FP32。资源等待、重试、生成阅读页和重建播放页另计。内存偏紧时提醒实际可能更慢。串行长素材在分块完成后限频更新当前位置。分阶段模式按实际处理速度提示剩余时间，恢复的转写检查点计入完成进度。

### 同机 CPU 和 Intel 核显耗时对照

Windows 开发机配备 Intel Core Ultra 5 125H 和 Arc 核显。两条路线使用同一条 2 小时 11 分原片的 185 秒片段，字幕对齐均为 CPU FP32。整批耗时含推理进程启动、模型加载和交付页生成。

| 185 秒片段 | 转写 | 字幕对齐 | 整批墙钟 |
| --- | ---: | ---: | ---: |
| Transformers CPU，分阶段 | 110.9 秒 | 39.1 秒 | 190.5 秒 |
| OpenVINO Intel Arc 核显，同时加载 | 36.9 秒 | 37.8 秒 | 108.6 秒 |

这次核显转写耗时约为 CPU 的三分之一，整批用时减少约四成。用户机器的选择依据为本机检查和同路线实测。

## 资源预检（默认 `warn`）

`scripts/resources.py` 是**跨平台**模块，纯标准库为主（`psutil` 已在依赖里但缺失也能降级）：

| 平台 | 内存 / 提交内存 | CPU / 加速器 |
| --- | --- | --- |
| Windows | `ctypes.GlobalMemoryStatusEx`（`ullAvailPhys` / `ullAvailPageFile`） | `PROCESSOR_IDENTIFIER` |
| Linux | `/proc/meminfo`（`MemAvailable` / `CommitLimit` / `Committed_AS`） | `/proc/cpuinfo` |
| macOS | `sysctl hw.memsize` + `vm_stat` | `sysctl` / Apple Silicon 判定 |

OpenVINO `available_devices`、`nvidia-smi`（仅 `shutil.which()` 存在时）用于加速器探测；**任何一项缺失只记 `unavailable`，绝不因预检中断主流程**，不依赖 PowerShell / wmic / 注册表。

- **时机**：`transcribe.py` 读权重前、`media-workspace` 派发补跑 / batch 前。
- **策略**。默认 `warn`，距内存规划值不超过 64 MiB 时提示接近预算。显式 `strict` 低于预算时拦截，`off` 静默。规划同时考虑可用物理内存和可提交余量，缺失的指标不参与计算。
- **精度**。直接调用转写脚本时，PyTorch CPU 对齐的 `auto` 使用 FP32。`--align-dtype` 或 `MEDIA_ALIGN_DTYPE` 可明确选择 BF16。低内存按预检策略提示或中止，采用 BF16 前比较总预算及速度。
- **耗时**。OpenVINO Intel GPU 路径的历史样本见 `references/benchmark-notes.md`。Transformers 按实际进度反馈。对齐使用 CPU，BF16 在部分 CPU 上会比 FP32 慢。
- 阈值可用 `MEDIA_BASELINE_PLAIN_GIB` / `MEDIA_BASELINE_TS_FP32_GIB` / `MEDIA_BASELINE_TS_BF16_GIB` 按机器校准，不改动代码。

## 并行方案与原始运行数据

- `resources.py --plan --mode timestamps --duration <秒> --input-bytes <字节> --jobs N` 输出并行计划：`per_job_bytes`、`usable_bytes`、`memory_parallel` / `cpu_parallel`（逻辑核 ÷ `MEDIA_CORES_PER_JOB`，默认 4）、共享 GPU 上限 2、`suggested_parallel` 与 `batches`。
- `media-workspace plan --videos ...` 输出同样的 JSON（只含聚合指标）；`batch --videos ... [--parallel N] [--dry-run]` 按计划生成产物（各素材独立的 UUID 目录），完成后**串行登记 manifest + 一次 rebuild**，避免写竞态。判定**多路**时各路独立进程分别加载模型、其余视频等待空位；判定**单路**时自动改用 `--batch-file`，在**同一次单路批处理**内只加载一次权重。**单路批处理**时，转写和对齐模型在本批各加载一次，视频逐条处理。**多路批处理**时，各路独立加载模型，其余视频等待空位。实际跑几路，以本批开跑前的资源计划为准。 启动前会回显本批路数、批次数与预计总耗时；`--dry-run` 的 JSON 带 `execution` 汇总。
- **`resource-log.jsonl`**（`MEDIA_RESOURCE_LOG` / `MEDIA_WORKSPACE_HOME` 指定）记录每次 `preflight` 与 `job` 的原始数据：`duration_sec` / `input_bytes` / `rss_peak_bytes` / `available_min_bytes` / `wall_seconds` / `rc` / `dtype` / `parallel` 等，**只含聚合指标，无路径、文件名或正文**。
- **预算来源**。`provisional` 为 Transformers 的初始规划值，`baseline` 为 OpenVINO 的静态实测参考，`observed` 来自同一后端及设备策略的本机成功运行。Transformers 的实测峰值可上调初始规划值。
- **Agent 动态调整**：`resources.py --show-log` 读历史；资源是动态的，Agent 应在每次批量前重新跑 `plan`，按当前可用内存和最近的真实峰值决定并发数，而不是沿用旧值。跑完用 `media-workspace report` 一次拿到批次汇总。

## 边界

- 不做跨语种翻译、说话人分离、在线分享。
- ASR 对专有名词 / 数字有同音误识，逐字稿原样保留，交给 `media-reading` 在「转写原文」模式里对照校对。
- 输出不含输入文件绝对路径与运行环境信息；`resource-log.jsonl` 同样不含。

## 编排层下发精度与日志脱敏

- **精度由父进程决定**：`pipeline.py` 在加锁后的新快照上选定 `dtype`，通过 `--align-dtype` 传给 `transcribe.py`（`add` / `batch` / `realign` 一致），子进程不再各自按即时内存重选；实际值仍写回 `meta.json` 供 `report` 汇总。
- **批量清单唯一**：`--batch-file` 的清单由编排层用「进程号 + 随机后缀」生成，退出即回收；两个并发 batch 不会共用一个固定文件名。单路批处理复用下坏输入写 `rc=1 / skipped` 观测，不影响其余条目。
- **日志只含聚合数字**：`write_outputs()` 只打印产物**数量**（不再列出文件名），`meta.json` 增加 `ok` 标志；编排层 `sanitize()` 进一步剥离文件名与视频 ID。`resource-log.jsonl` 的历史校准样本会排除 `realign` / `skipped` 记录，避免仅对齐或失败样本压低全链路预算。
- **预算余量可配但不默认加**：`MEDIA_RESERVE_GIB`（默认 0）可另设调度预留，`plan` 输出 `scheduling_reserve_bytes`；默认仍严格用实测峰值、不加余量。可用内存明确为 0 与探测未知在 `plan()` 中分开处理。

## 运行契约与能力边界

- **`replace` 与 `relink` 仍为实验性功能，未作为正式能力发布。** `replace` 只登记 `pending` 待处理新版本，可见版本（媒体 / 逐字稿 / 字幕 / 精读）保持旧版且内部一致；只有 `add` / `batch` 生成并严格校验新版本后才在短事务里切换。`relink` 只接受同一内容摘要，并带条件版本校验。
- **单一运行契约（v3）**：清单 `version=3`，每条用 `asset_id` 定位、`label` 负责显示、`current` 负责可见内容、`pending` 负责未发布的新内容。媒体、产物目录、前缀与逐项文件清单**只读 `current`**；不读、不写任何顶层镜像字段，不依赖输入文件名推断，没有兼容分支也没有迁移入口。非 v3 清单给明确格式错误（退出码 9），损坏清单绝不退化成空库。
- **预留 / 生成 / 提交契约**：预留按「素材 ID + 当前版本 + 内容寻址 token + 目标摘要」，`relink` / `replace` / `publish_revision` 都在短事务内核对身份、预期版本、内容摘要、token、run_id 与暂存描述；读到 r1 而 r2 已发布的迟到操作返回可重试结果并保留当前版本。生成优先使用已核验的托管快照，写结构化逐项状态与 `.complete.json` 完成标记；提交时任一不符即丢弃过期结果，旧版保持可播。
- **只接受 v3 清单**：本版不含旧格式兼容分支、迁移命令或迁移入口；旧格式转换、备份与复评报告都在交付包外。
- **媒体快照与不可变外置字幕**：`ingest_media()` 用唯一暂存文件 + 完整 SHA-256 校验 + `os.replace` 原子就位；`replace` / `relink` 一律使用独立副本（不走硬链接），避免原地编辑源文件导致字节漂移；`doctor` 分别报告「已验证 / 文件失联 / 内容已变 / 无可信指纹」。外置字幕 sidecar 文件名由**序列化内容**的 SHA-256 生成，先写新 sidecar 再原子切换入口，旧 sidecar 一律保留；入口写失败时旧页与旧字幕仍可用，空清单也走原子写。仅引用模式仍需 `policy.allow_external_reference` 显式开启。
- **用法变化**：`realign` 支持 `--id`，并按内容指纹校验「传入视频 == 清单当前版本」，改名或使用托管 `source.mp4` 不再绑错分块；`batch --dry-run` 的 stdout 只输出单个 JSON（人读提示走 stderr）；无模型任务时跳过资源预检。
- **完成签名与产物绑定**：`sign_completion()` 只由**真正执行了生成**的路径调用一次（`add` 允许生成时、`batch` 的逐项生成器），逐项记录文件名 / 字节数 / SHA-256，附 `attempt_id` 与产物聚合摘要；签发前二次读取磁盘并与生成校验时的文件描述比对，中途串改直接拒绝签发。`add --no-generate`、显式导入与普通更新**只能消费已有证明**，绝不重新签发；标记缺失 / 截断 / 错配时返回非零，保留上一版与 `pending` 并提示重新生成。提交端 `commit_entry()` 只读核验，不改写标记。
- **批处理遵守分类结果**：`classify_tasks()` 按生命周期分五种状态——`complete`（已发布齐备，短路且不改写清单）、`pending_ready`（有效完成证明，零模型直接验证并发布）、`reading_only`（只重排版）、`register_only`（只登记）、`needs_model`（派发 ASR）。`pending` 无有效证明时只能进 `needs_model`，绝不落到普通 `reading_only` / `register_only` / `complete`；全批齐备时零模型启动、跳过 rebuild，清单与播放页字节不变。串行复用预批复用同一分类，子进程为每项原子落盘独立成功回执（`--result-dir`），执行器只按回执继续，绝不靠现存文件推断成功或失败。
- **字幕、静音与重建**：cue 解析与播放器共用时间戳语法，校验分钟 / 秒 < 60、有限数、结束不早于开始、cue 文本非空、时间不倒序；重叠与零长度 cue 单独报告。转写器 `write_outputs()` 明确输出 `no_speech`（空逐字稿 / 零 cue / 成功状态三者一致才为真），`versions.assess()` 要求静音三者一致，`verify_published()` 只在清单声明 `current.silent` 时接受空字幕，否则按损坏处理。播放页把「此素材未检测到语音」作为下拉与字幕来源的状态，不塞合成 cue。重建时媒体或字幕缺失返回非零并保留旧 `index.html`；`--artifacts-dir` 根目录内绝对路径自动规范为相对，越界或根目录外拒绝。
- **格式错误统一**：清单校验先做类型与取值检查（`version` / `revision` / `asset_id` 唯一 / 摘要一致 / `state` / 相对路径），并覆盖嵌套字段（`verification` / `complete` / `silent` / `cue_count` / `files` / `pending.media` / `pending.artifacts`）；畸形一律转成 `ManifestFormatError` 与退出码 9，所有读入口不出现 traceback；播放器构建失败时保留此前成功的 `index.html`。
- **共享模型并行仍未实施**：共用一套热模型同时并行属后续排期，需两路真实模型实测（设备追踪、峰值内存、逐字稿/时间戳正确性对照）才能启用对应话术。

## 静音状态（no_speech）

`write_outputs()` 在 `meta.json` 明确写出 `no_speech`：只有当本次转写成功、逐字稿为空且零字幕 cue 时才为真；`--realign` 或对齐报错时为假。编排层据此接受空字幕产物，避免把失败或截断的输出误判成静音。真实短静音样本与对齐失败样本的端到端实测仍待验收。


## 当前支持范围与验收状态

- **单一运行契约**：清单 `version=3`，以 `asset_id` 定位、`current` 为可见内容。每次完整生成写入独立尝试目录；发布只接受与本次任务 / 尝试绑定的成功回执，回执里的产物哈希作为基线贯穿精读排版、完成证明签发与最终提交。回执缺失、损坏或错配时保留上一版，不重新签发成功证明。
- **批处理口径**：单路批处理时转写与对齐模型在本批各加载一次、视频逐条处理；多路批处理时各路独立进程分别加载模型，其余视频等待空位。实际跑几路，以本批开跑前的资源计划为准。先看 `batch --dry-run` 的 `execution.pending_model_jobs`：为 0 时直接说明「本批无需转写」，不为 0 才按路数说明模式。
- **字幕与播放页**：cue 校验与发布闸门共用同一套严格规则；聚合页写入当前清单的摘要标签，外置字幕 sidecar 缺失或损坏时零模型重建。单件与 `--batch-file` 每项产物写完且成功后原子写 `<result-dir>/<task_id>.receipt.json`，子进程用 `--expected-sha256` 复核本次实际读取的输入。
- **仅重对齐**：只切换字幕与时间轴产物，显式保留大纲、精读与自定义文件名；重建逐字稿与已发布 TXT 不一致时返回 6 并保留原版。
- **自定义精读资源**：支持 HTML 的 `src` / `href` / `poster` / `data-src` / `srcset`（候选子集），CSS 的 `url()` 与 `@import`（字符串、`url()` 两种写法）；按文档类型解析，跳过 CSS 注释与字符串伪引用，HTML 实体与百分号路径各解码一次，畸形 URL 返回结构化错误。递归扫描有上限；超预算、依赖缺失、嵌套文件不可读或 URL 异常时返回 6 并保留旧版。SVG 的 `xlink:href`、脚本动态资源、复杂 CSS 规则与任意自定义 HTML 不在支持范围；资源解析改造已冻结。
- **未实施 / 待验收**：共用一套热模型同时并行、跨批次常驻模型与共享模型并行均未实施。真实短有声 / 纯静音 / 对齐失败样本的模型端到端、浏览器回放与失败回退仍待验收；本机多路并行待实测。`replace` / `relink` 继续为实验性功能，不作为默认操作推荐。
- 历次整改与复评记录不随发布包分发；包内只保留当前操作与支持范围。

## 纯 v3 布局（本版强校验）

- 可见媒体固定 `media/<asset_id>/rN[/<token>]/source.<ext>`；可见产物固定 `materials/<asset_id>/rN[/<token>][/attempts/<attempt_id>]/`，文件名按 `source` 前缀拼装。
- 读清单、写清单与构建播放页都执行同一份布局校验：version≠3 的清单结构、平铺路径、跨素材目录、顶层旧镜像字段（含 `video_name`）与仅引用媒体一律给明确格式错误，且绝不改写清单或已生成入口。
- 已发布资料按 `asset_id → current.artifacts.dir / current.files` 定位；迁移转换脚本与历史命令不随发布包分发。
