---
name: media-workspace
description: 个人音视频工作台的总入口和编排中枢。维护唯一产品根目录、config.json 默认规则与 manifest.json 唯一事实源，按清单 current 定位配套产物，调度 media-transcribe / media-reading / media-align 三个环节 skill 并生成唯一播放页；子进程失败会明确报错而非静默成功。完整的转写→精读→播放页流程从这里开始；模型准备按需交给 media-model-setup。当用户要求新增素材、统一目录、自动加载字幕与阅读版、重建播放页、查看工作台状态、排查转写失败时使用。触发词：工作台、工作目录、素材清单、自动发现、添加视频、重建播放页、统一口径、转写失败。
---

# 音视频工作台（media-workspace）

> **从这里开始。** 这是个人音视频工作台的总入口。完整任务先读本 Skill；模型检查与准备交给同级 `media-model-setup`，转写、精读和对齐由本 Skill 自动调度。只有只做单个环节时，才直接读对应的单环节 Skill。

「个人音视频工作台 · 音视频本机转写 · 智能精读 · 同步回放」的**横切环节 ④**，也是完整流程的总入口。另外三个 skill 都只读写它管理的产品根目录，彼此不互相猜路径。

## 入口与阅读顺序

1. **本 Skill（总入口）**：完整的「转写 → 精读 → 播放页」流程从这里开始，用 `pipeline.py add/batch` 调度下游。
2. **`media-model-setup`（按需）**：需要模型时，先按它的 `check`/`prepare` 检查并准备依赖与权重；本 Skill 的 `doctor`/`batch --dry-run` 会提示缺项。
3. **`media-transcribe` / `media-reading` / `media-align`**：通常由本 Skill 调用；只有用户明确只做单个环节时，才单独读对应 Skill。

日常处理由 `media-transcribe`（① 转写）、`media-reading`（② 精读）、`media-align`（③ 对齐）和 `media-workspace`（④ 工作台）完成。第五个 Skill `media-model-setup` 检查本地模型并补齐缺项。运行有模型任务前先用它检查，只有缺项才执行准备。

工作台接收本地视频和 WAV、MP3、M4A、FLAC 音频。`add --video` 与 `batch --videos` 都接受音频路径，音视频可混批。纯音频在播放页显示可点击定位的波形，字幕与精读随素材切换。已有音频工作台可运行 `rebuild` 更新播放页。

## 唯一根目录

产品名即根目录：`个人音视频工作台/`。定位优先级：

```
--home  >  MEDIA_WORKSPACE_HOME  >  cwd/个人音视频工作台  >  ~/个人音视频工作台
```

**不做多目录扫描**：本机可能同时存在多个同名目录，这是正常现象，规则是「**指定哪个用哪个，不指定就用默认解析结果**」。`add` 会显式回显当前解析到的根目录（未指定时附一句可指定的提示）；专家在第一次处理素材前问一次「是否指定工作根目录」即可，不要列举候选目录、不要加主工作台标记或额外确认步骤。

```
个人音视频工作台/
├── config.json          默认配置规则（唯一配置源）
├── manifest.json        唯一事实源（素材清单，全相对路径）
├── run.log              追加写的运行记录（含子进程 stdout/stderr）
├── index.html           唯一交付页
├── materials/<asset_id>/r1/attempts/<attempt_id>/    当前版本的全部中间产物
├── media/<asset_id>/rN/source.mp4     视频硬链（默认开启，零额外磁盘占用）
└── cache/               可再生的临时数据（subtitles.js）
```

`config.json` **不存自身绝对路径**；所有脚本通过 `config.py` 解析根目录。模型权重（`~/.openvino/models/`）是环境依赖，不搬入。

## 统一口径：8 条硬约束

1. 根目录唯一；2. 产物引用使用根目录相对路径；3. `asset_id` 是唯一身份，`current` 是可见内容的唯一事实源，`label` 只负责显示；4. 参与发现与补跑的后缀只认 `config.naming` 的 6 类；5. 脚本从 `config.json` 读命名、从 `manifest.json` 读素材；6. 缺字段显示空态；7. 演示阅读版内联进模板；8. 素材管理通过命令完成，播放页只展示已发布结果。

`config.json` 含 `layout / naming / extra_products / policy / skills` 五组规则；改目录结构只改 JSON，不改代码。

**产物目录分两层**（完整清单都在 `config.json`，不要另建后缀表）：

| 层 | 组 | 产物 | 是否参与发现/补跑 |
| --- | --- | --- | --- |
| 核心 6 类 | `naming` | `txt` / `srt` / `outline.json` / `reading.html` / `chunks.json` / `meta.json` | ✅ `discover()` 遍历；`txt` + `srt` 缺失会中止链，其余显示空态 |
| 转写附加 4 类 | `extra_products` | `vtt` / `words.json` / `cues.json` / `timeline.md` | ❌ 由 `media-transcribe --timestamps` 产出，只读，**不计入缺项、不触发补跑** |

`extra_products` 单独分组，是为了让 `config.json` 成为产物全集，同时不影响 `discover()` 的缺失判定；`config.named()` 两层都能解析。`policy` 关键键：

| 键 | 默认 | 含义 |
| --- | --- | --- |
| 托管媒体 | 固定 | 媒体一律进 `media/<asset_id>/rN[/<token>]/source.<ext>`；同盘优先硬链、跨盘或失败即复制，均失败返回明确错误 |
| 布局校验 | 固定 | 读清单、写清单、构建播放页都执行纯 v3 布局校验；平铺路径、顶层镜像、仅引用媒体一律拒绝 |
| `on_missing` | `auto_generate` | 缺产物时补跑上游 skill |
| `chunk_sec` / `max_new_tokens` | `60` / `768` | 长音频安全分块与生成上限 |
| `long_video_minutes` | `10` | 耗时与进度提示阈值，只影响提示 |
| `asr_minutes_per_hour` | `30` | OpenVINO Intel 核显转写与 CPU FP32 对齐的历史参考，约 0.5× 实时 |
| `resource_check` | `warn` | 资源预检策略：`warn`（默认，只提示）/ `strict`（不足即阻断）/ `off` |
| `bf16_realtime_factor` | `2.1` | BF16 端到端实时倍率（实测 1.8–2.4×），仅供 `batch` 预期估算 |
| `external_subtitle_threshold_kb` / `external_subtitle_count` | `512` / `5` | 聚合页体积上界：字幕总字节数或素材数超限即外置 `subtitles.js`；**阅读版本来就是相对路径按需加载，从不内联** |

## 命令

```bash
python scripts/pipeline.py init    --home "<根目录>"
python scripts/pipeline.py add     --home "<根目录>" --video "<视频路径>"
python scripts/pipeline.py add     --home "<根目录>" --video "<视频路径>" --outline "<语义大纲.json>"
python scripts/pipeline.py add     --home "<根目录>" --video "<视频路径>" --no-generate
python scripts/pipeline.py rebuild --home "<根目录>"
python scripts/pipeline.py realign --home "<根目录>" --video "<视频路径>" --align-dtype fp32
python scripts/pipeline.py doctor --home "<根目录>"
python scripts/pipeline.py report --home "<根目录>" [--last N | --run-id <批次运行ID>] [--json]
python scripts/pipeline.py status  --home "<根目录>"
python scripts/pipeline.py verify --home "<根目录>" --deliverable --json
python scripts/pipeline.py validate-outline --home "<根目录>" --id <asset_id> --outline "<大纲.json>" --json
python scripts/pipeline.py origins --home "<根目录>" --id <asset_id>
python scripts/pipeline.py rename  --home "<根目录>" --id <asset_id> --label "<新名称>"
python scripts/pipeline.py remove  --home "<根目录>" --id <asset_id>
python scripts/pipeline.py reset   --home "<根目录>"
python scripts/pipeline.py plan    --home "<根目录>" --videos "<视频1>" "<视频2>"
python scripts/pipeline.py batch --home "<根目录>" --videos "<素材1>" "<素材2>" --dry-run > "./batch.plan.json"
python scripts/pipeline.py batch --home "<根目录>" --from-plan "./batch.plan.json"
python scripts/pipeline.py report --home "<根目录>" --run-id "<批次运行ID>" --json > "./batch.report.json"
```

- `verify --deliverable` 只读核对交付页与清单、媒体和字幕引用、字幕外置文件，以及阅读页声明的资源。普通站外链接单独计数。检查通过返回 0，交付有缺项返回 5，清单格式错误返回 9。实际浏览器交互仍需实测。
- `validate-outline` 只读检查大纲结构；传 `--id` 可对照素材时长和原文，传 `--video` 可探测时长。篇幅比为参考。
- `--outline` 注入 **Agent 撰写的**语义大纲，跳过规则版 `quick_outline.py`；注入或大纲更新后会自动重渲染阅读版（见「语义大纲注入」）。
- 下拉显示名初次登记取输入文件名。用 `read --id … --outline …` 发布语义精读时，编号式原文件名默认换成简短的大纲标题。已有可读名称和用户指定的名称会保留。可用 `read --outline --label` 同时指定展示名，或用 `rename --id … --label …` 单独修改。对外分享时按需用中性标题，并将 `policy.show_original_filename` 设为 `false` 后重建。
- `--no-generate` 只发现与登记，不补跑任何上游 skill；适合「先单独转写，再登记」的稳妥路径。
- `--no-rebuild` 可用于逐条注入多份语义大纲，仍更新各自精读页。全部完成后执行一次 `rebuild`。
- `batch --dry-run` 只读输出执行计划。执行时用 `batch --from-plan` 读取计划内的素材清单，按内容指纹复核；发布顺序为生成、登记、重建播放页。计划和报告 JSON 保存在终端当前工作区，后续在同一目录用 `./文件名.json` 读取，也可传原生绝对路径。Windows 下从 Git Bash 调用 Windows Python 时，用工作区路径或 `C:/...` 传文件。计划含本机路径，仅在本机保存。
- `report` **只读批次汇总**。串行批次结束后，用 `report --run-id <批次运行ID> --json` 查看 `batch_runs` 执行耗时、`stage_runs` 阶段耗时与峰值、逐项统计及资源失败。`--last N` 取最近 N 条逐项记录，可能截在转写和对齐之间。`runs.wall_seconds` 是所选逐项耗时之和，`successful_job_seconds` 仅合计成功记录。`--run-id` 下的 `materials` 统计本批发布或更新的产物，早期记录可能不可用。普通 `report` 的 `materials` 统计当前全库。`materials.duration_seconds` 汇总发布素材的音轨时长，`runs.duration_seconds` 汇总所选运行记录的音轨时长。
- `batch_runs.unpublished_items` 按输入序号区分签收未确认、生成失败与登记失败。只有产物和成功回执都通过校验才自动登记。具备有效完成证明的待发布版本才进入 `pending_ready`。批次失败时回执保留在本机缓存，仅供排查。对首次未登记条目，确认归档产物与原素材对应且格式有效后，可按提示显式导入，随后核对精读页。有可辨认语音时继续发布语义精读。
- `batch_runs.execution_elapsed_seconds` 是生成计划后的执行阶段墙钟，沿用 `elapsed_seconds` 的值。`worker_seconds` 是串行复用模型子进程的墙钟，包含启动、读音频和推理。`admission_seconds` 是资源准入耗时。`other_execution_seconds` 是总耗时扣除前两项后的差值，涵盖执行准备、收尾排版、登记和重建等工作。比较 `estimated_total_seconds` 时，用一次正常跑完的 `worker_seconds`。纯推理时间单独查看 `stage_runs` 的 `asr_inference_seconds` 和 `align_inference_seconds`。Agent 后续语义精读另行报告。
- `stage_runs` 的 `alignment_clipped_chunks`、`alignment_rescaled_chunks`、`alignment_redistributed_chunks` 分别统计轻微截边、整段缩放、按文本量估算时间的分块数。`0` 表示该阶段已统计且没有该类修正，`null` 表示未记录，例如仅转写或旧报告。出现后两类时，可按素材 `meta.alignment_adjustments` 定位分块并抽查。
- `doctor` **只读全流程自检**。按批处理自动选路检查候选环境，再校验选中的路线、两阶段设备、模型及资源预算，以及 FFmpeg、工作台配置和模板。仅准备好 GenAI 环境时，可以直接识别已就绪的双 GPU 路线。仅转写或仅对齐时，用 `media-model-setup check --only asr|aligner` 核对所需模型。全通过返回 0，有缺失返回 4。批处理选择 GenAI 时，`execution.alignment_check` 给出实际对齐环境；执行已保存的计划前会复查。
- `realign` **仅重对齐**：逐字稿与 `chunks.json` 已存在时**跳过 ASR**，复用分块文本与时间范围只重做字级对齐，重产出字幕 / 时间轴，再更新 `manifest.json` 并重生成 `index.html`；换精度重跑可省去 GPU ASR 的时间。`--align-dtype fp32` 强制精度（默认 `auto`）。逐字稿、大纲、阅读版不依赖字级对齐结果，内容不变，因此不重渲染；缺 `chunks.json` 会明确报错而不是重跑 ASR。

**`add` 是用户最少操作的入口**：只给一个视频路径 → 按清单 `current.artifacts.dir/prefix` 找字幕、逐字稿、大纲与阅读版 → 缺项按 `policy.on_missing` 补跑上游 skill → 幂等登记 manifest → 重生成唯一播放页。之后浏览器打开 `index.html` 即可，字幕、阅读版自动就位。

**素材管理交给 Agent**。单条或多条新素材统一用 `batch --videos`；注入大纲和显式导入走 `add`。查询用 `status` 或 `origins`，改名用 `rename`，移除用 `remove`，重做字幕用 `realign`。移除只变更清单和播放页，保留文件。页面只展示已发布结果。

已有逐字稿及 SRT 时，用 `add --video "<媒体>" --artifacts-dir "<根目录内产物目录>" --artifacts-prefix "<前缀>"` 正式收录。只有媒体和已准备好的字幕、仅需回放时，调用 `media-align` 单素材命令 `make_player.py --video "<媒体>" --subtitle "<字幕>" --output "<单素材回放页.html>"`，输出到工作台入口之外。

## 按阶段处理与续做

| 用户意图 | 命令 | 复用范围 |
| --- | --- | --- |
| 默认完整处理新素材 | `batch --videos <文件...>` | 转写、字幕对齐、规则版阅读预览；专家随后注入语义大纲并验收 |
| 只要逐字稿 | `transcribe --video <文件>` | 登记素材 ID，保存逐字稿和转写分块；字幕显示「待生成」 |
| 在已登记素材上补字幕 | `align --id <素材ID>` | 复用原文和分块；加载对齐模型，需要重做已有字幕时使用 `realign` |
| 只补精读 | `read --id <素材ID> [--outline <大纲.json>]` | 基于逐字稿渲染；已有精读且未传新大纲时直接复用 |
| 在已转写素材上补字幕和精读 | `complete --id <素材ID> [--outline <大纲.json>]` | 补齐缺失阶段，保存原文，完成后刷新播放页 |

`status --json` 中的 `current.files` 给出已生成产物。仅转写时 `current.alignment="pending"`。在同一根目录保存素材 ID，用户后续只需指出素材和所需阶段。分批时对已有逐字稿的待补字幕素材用 `complete --id` 续做，剩余新素材走 `batch`。调用 `add` 处理已转写的素材也会续做，传 `--outline` 时只更新精读。机器资源以当前检查为准，Skill 中的数字都是开发样机实测或规划参考。

## 资源预检与动态并行

资源模块为 `media-transcribe/scripts/resources.py`。Windows、Linux 与 macOS 都读取可用物理内存；Windows 同时考虑可提交内存。

1. 初次 `batch --dry-run` 用于判断待推理数。为 0 时直接处理已有产物。需要模型时，按 [本机模型准备](../media-model-setup/SKILL.md) 用 `check --json` 检查合适的设备与模型，有缺项才准备并复查。
2. 新素材默认批处理只读检查已安装的 CUDA 和 OpenVINO GPU。优先评估可用的 GPU 转写，再按本机耗时和阶段预算选择对齐设备与加载方式。CPU 回退原因见 `execution.asr_route_reason`。显式后端、设备和加载方式优先，`--load-mode staged` 仍可选 GPU。
3. 同一 GenAI 环境能在同一 GPU 加载两套模型且预算充足时，优先双 GPU 同时驻留。单进程按块读取音频，每条依次做转写与 FP16 对齐。规划取 7 GiB 开发参考和本机同路线成功峰值中的较大值，再留 5% 余量。双 GPU 同时驻留与分阶段均固定一路。在 `stage_runs` 中用 `both_models_resident` 和设备字段确认执行结果。内存不足时按计划使用 GPU 分阶段，先转写再释放进程，由另一进程对齐。CPU 对齐在 FP32 可运行时保留 FP32，采用 BF16 前确认 `bf16_tradeoff.fallback_fits`、耗时及用户同意。

保存最终 `batch --dry-run` 的 JSON，并用 `--from-plan` 执行。按 `phase_memory` 区分规划预算、试跑参考和本机观测，按 `estimated_total_range_seconds` 及 `estimated_phase_seconds` 说明估时和来源。分阶段转写与对齐分别准入，接近实测时可按计划的探测容差单路试跑。资源明显不足时最多复查三次。运行中确认内存分配失败时，同一批最多三次内存失败（包含首次）。计划允许时，可因内存压力、内存分配失败或双 GPU 同时驻留子进程失败切换到分阶段。已成功的条目保留回执，未确认项用独立目录重试并复用有效检查点。`batch_runs.staged_fallback_reason` 记录触发原因。仍失败时说明阶段、当前资源与已保留进度。

估时按资源充足、一次完成的模型子进程耗时计算。处理速度优先用本工作台同后端、设备策略、阶段、精度和相近时长的成功记录，排除明确标记为内存紧张或重试的样本。`execution.alignment_comparison` 分别估算 CPU 与核显对齐，包含初始化。0 个样本用开发参考，1–2 个标为有限样本。至少 2 个样本时，`observed_range_seconds` 给出各样本按本批时长折算的范围。可降档时查看 `execution.staged_fallback` 的分阶段估时。资源等待、重试、规则版排版、登记、播放页重建和语义精读另计。内存偏紧时提醒实际可能更慢，运行中看阶段进度与剩余时间。

`staged_provisional` 在计划和报告中均表示「分阶段规划预算」。每个阶段的观测峰值与规划预算分别显示，可用 `phase_memory` 查看相关数据。

`doctor --video` 分别报告规划内存、临时 PCM、临时音频格式和托管磁盘。单素材按本机资源与执行计划决定可处理的时长和大小，已有实测见 [转写 Skill 的时长说明](../media-transcribe/SKILL.md#单素材时长与文件大小)。实测进程树 RSS、系统可用物理内存和可提交内存各自记录，核显共享内存和独显显存另按设备实际检测。试跑门槛取参考与本机阶段峰值中较大者，再减去 64 MiB 探测容差。`report --run-id <批次ID> --json` 的 `stage_runs` 分别给出同时加载、转写或对齐阶段的运行设备、初始化、推理时间和进程树峰值。独立 `add`、`realign` 与底层 CLI 有各自预检参数。新素材走上述批处理入口。

## 失败处理（P0 修复，务必保留）

编排层**绝不静默吞错**：

- 所有子进程（转写、大纲、渲染、重建）都实时打印输出、追加写 `run.log`，并检查返回码；
- 任一子进程非 0 退出 → 立即中止整条生成链，不再用缺失的逐字稿去跑精读；
- 转写子进程即使返回 0，也会**后置校验** `transcript` / `subtitle` 是否真的生成；
- 关键产物缺失或子进程失败时，`add` 返回 **6**，打印明确 `ERROR`、指向 `run.log`，且**不登记空壳素材、不重建播放页**；
- 可选产物（outline/reading/chunks/meta）缺失只提示空态，不阻断登记。

排查：每次会写日志的命令（`add` / `batch` / `rebuild` / `remove` / `reset`）开头都有一行 `==== RUN <ISO时间戳> <命令> ====` 分隔头（**不含文件名、stem 或路径**，保持日志脱敏口径）；长任务先用它定位本次运行起点，再看该段末尾，`tail -n 80 <根目录>/run.log` 只适合短任务。修复后重新执行同一条 `add`（幂等，按 asset_id 更新而非新增）。

## 语义大纲注入（高质量精读）

**职责边界**：语义大纲由**调用本 skill 的 Agent** 阅读 `source.txt` / `<prefix>.chunks.json` 后撰写成 `outline.json`（结构契约见 `media-reading/references/outline-schema.md`）。本 skill 只提供三样东西：大纲 schema、`render.py` 渲染能力、以及没有 Agent 大纲时的 `quick_outline.py` **规则版占位**。skill **不生成语义大纲、不内置也不调用任何 LLM 接口、不需要「人工审核」这一步**——Agent 撰写大纲本身就是标准流程，不是额外的人工环节。

流程：

1. Agent 按[精读流程](../media-reading/SKILL.md#语义精读流程)读完逐字稿，先核对每条素材的分块时间，再按 schema 撰写 `source.outline.json`。`validate-outline --id ... --outline ... --json` 在时间校验失败时返回 `time_reference`，可用 `chunk_ranges` 里的真实起止秒数修正。最多显示 8 个分块，`chunk_count` 是可用分块总数。
2. 用正式入口 `pipeline.py --home "<根目录>" read --id "<asset_id>" --outline "<语义大纲.json>"` 发布，由编排层写入 `current.files.outline` 并重渲染精读；
3. 不得直接写工作台产物再用 `render.py` / `rebuild` 作等价注入：那样清单引用不变，后续重渲染会退回规则版；
4. **注入或大纲更新后 `add` 会自动重渲染阅读版**（只把 `reading` 标为待重渲染，不重跑 ASR、不覆盖大纲）；产物齐全且大纲未变时仍走幂等跳过。

默认完整流程包含语义精读，具体范围以用户要求为准。规则版大纲用于阶段性预览或用户明确要求的快速版。优先通读全文。读取工具截断时续读原文，全文能保留在同一上下文时统一整理。只有模型可用上下文确实不足时才分段理解并汇总，最终通过 `read --id ... --outline ...` 发布一份精读页。可先交付已完成的逐字稿和字幕，注明语义精读待完成，后续沿用同一素材 ID 续做。

## 稳妥工作流（长视频推荐）

长视频（如 45 分钟约需 20+ 分钟）建议**先单独转写**，让真实错误直接暴露，再登记：

```bash
<venv>/python.exe <media-transcribe>/scripts/transcribe.py \
  --input "<视频>" --output-dir "<根目录>/materials/<asset_id>/r1" \
  --prefix source --timestamps --chunk-sec 60
# 可选：Agent 通读逐字稿后撰写 source.outline.json（skill 不生成大纲）
python <media-workspace>/scripts/pipeline.py add --home "<根目录>" --video "<视频>"
```

`add` 在处理前获取素材时长，有后端基准时给出耗时估计。长任务实时打印进度。

## 脚本

| 文件 | 职责 |
| --- | --- |
| `config.py` / `layout.py` | 默认规则、根目录解析、`{prefix}` 命名拼装、skill 路径定位；纯 v3 布局强校验 |
| `manifest.py` | v3 单一契约（严格校验 / 事务 / 条件提交）、remove / reset |
| `identity.py` | 内容 SHA-256、`asset_id` 解析、托管媒体快照、预留 token |
| `locks.py` | 根目录跨进程事务锁与全局重任务准入 |
| `versions.py` | 完成标记三态、字幕真解析、逐项完成性 / 溯源校验、`current` 描述构造 |
| `discover.py` | 按 `current.artifacts.dir/prefix` 发现 `naming` 的 6 类核心产物、列出缺项、读 meta 指标；`extra_products` 不参与判定 |
| `pipeline.py` | init / add / batch / plan / rebuild / realign / doctor / report / status / remove / reset / rename / relink / replace 编排 + 失败处理 + 资源计划 + 批次汇总 |

跨 Skill 调用通过 `config.skills_root()` 定位同级目录。编排层用已检查的推理解释器直接运行 `transcribe.py`。ASR 子进程以产品根目录为工作目录并接收绝对路径参数，让 OpenVINO 的诊断文件留在工作台。

## manifest v3 字段

`version = 3`；每条素材：`asset_id`（唯一稳定身份）/ `label`（显示名）/ `revision` / `content_sha256` / `current` / 可选 `pending`。`current` 内含 `media`（相对根目录的托管路径、revision、content_sha256）、`artifacts`（`dir` / `prefix` / `revision`）、`files`（逐字稿 / 字幕 / 大纲 / 阅读版 / 分块 / 元信息的相对文件名）、`state`、`verification` 与生成溯源。所有路径可整体搬运；运行时只读写 `current`。顶层镜像字段（含 `video_name`）会被布局校验直接拒绝，不参与任何判断。

## 查询本机素材来源

`add`、`batch` 首次登记时记录用户提交的绝对路径及工作台内的实际托管路径；`relink` 记录新位置，`replace` 的来源随待处理版本登记。改名、更新字幕或精读时保留来源关系。原文件移动后，播放仍使用工作台中的文件。

根目录的 `config.json` 保存 `workspace_id`，清单的媒体描述用可选的 `origin_id` 关联本机记录。用户目录下的 `~/.personal-media-workspace/origins/<workspace_id>/media-origins.json` 保存 `origin_id`、`asset_id`、`revision`、`original_path`（绝对路径）、`managed_path`（相对工作台根目录）、`storage`（`copy` 或 `hardlink`）、`content_sha256` 和 `recorded_at`。

运行 `python scripts/pipeline.py origins --home "<根目录>" --id "<素材ID>"` 查看当前和待处理版本的本机记录。查询结果可能包含私有路径，仅用于本机核对；未记录时对应项为 `null`。来源记录由工作台入库命令维护。播放页默认从本机记录读取当前版本的原始文件名（含扩展名），以便与下拉标题对照；生成页不会写入来源目录。来源缺失或关闭展示时显示「未显示」。

Agent 通过 `pipeline.py` 操作工作台数据。新增用 `add` 或 `batch`，查询用 `status` 或 `origins`，改名、换源和移除分别用 `rename`、`relink` / `replace` 和 `remove`。清单与来源记录由程序读写和校验，Agent 不直接编辑、拼接或覆盖这些 JSON，也不直接改写 `config.json`。`remove` 从清单移除素材，来源文件中的历史记录仍保留。遇到格式错误时，保留原文件并报告错误。

## 边界

- 媒体由 `identity.ingest_media()` 托管进 `media/<asset_id>/rN[/<token>]/`（同盘优先硬链、失败或跨盘复制，**不使用软链接**）；`replace` / `relink` 一律用独立副本，避免原地编辑源文件导致字节漂移。仅引用模式需 `policy.allow_external_reference` 显式开启。
- 播放页 `file://` 与 HTTP 预览都能播放（视频路径在根目录内）；但页面与视频、`materials/` 的相对目录关系不能改，整目录一起搬可以。
- 不做云端同步、不做跨语种翻译。
- `index.html` 与阅读版中**无任何绝对本地路径**，改动播放页时不得破坏。

## 数据一致性、稳定身份与准入

- **事务写入**：`locks.py` 提供根目录跨进程锁与全局重任务准入；`manifest.py` 的 `transaction()` 在锁内读-改-写并用 `os.replace` 原子发布。清单损坏时 `load_for_write()` 抛 `CorruptManifestError`、保留原文件，任何写入都拒绝覆盖；`doctor` 会显示损坏。
- **稳定身份**：每条素材有唯一 `asset_id`(uuid4)，首次登记写入 `materials/<asset_id>/r1/attempts/<attempt_id>/`（UUID 目录、`source` 前缀）；首次导入已生成产物用 `add --artifacts-dir <目录> --artifacts-prefix <前缀>` 显式给出，不按文件名推断。后续定位一律读清单 `current.artifacts.dir/prefix`。
- **托管媒体**：`identity.ingest_media()` 写入 `media/<asset_id>/rN/source<ext>`，同盘硬链接、跨盘或失败降级复制，**不使用软链接**；`config.rel()` 跨盘返回空串。绝对路径不进清单 / 日志 / 播放页。
- **冲突与替换**：`identity.classify_inputs()` 按内容 SHA-256 去重、拒绝同批同名不同内容；定位只按内容摘要匹配清单，不依赖文件名绑定。`relink` 核对同一内容摘要并带条件版本校验，`replace` 只登记 `pending` 待处理版本。`rename` 只改 `label`。
- **命令**：`init` / `add` / `batch` / `plan` / `rebuild` / `status` / `doctor` / `report` / `realign` / `remove` / `reset` / `rename` / `relink` / `replace`。`add` 另支持 `--artifacts-dir` / `--artifacts-prefix` 首次显式导入；`batch --dry-run` 不写 `run.log`。
- **重任务准入**：`add` / `batch` / `realign` 在用户+机器维度互斥（`EXIT_BUSY=8`），子进程沿用父进程额度；`--no-generate` 的纯登记不占额度。
- **日志只含聚合数字**：`sanitize()` 剥离绝对路径、素材文件名与视频 ID；`transcribe.py` 只打印产物数量并写 `meta.ok`。
- **共用一套热模型同时并行 / 跨批次常驻模型（未实施，后续排期）**：需先在目标机器完成两路真实模型实测（设备追踪、峰值内存、逐字稿/时间戳正确性对照），包内不提供、不承诺交付时间。当前`--batch-file` 只覆盖**同一次单路批处理**内的复用；多路批处理是各路独立进程分别加载模型。在两路验收通过前，禁止使用「共用一套热模型同时并行」的话术。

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
