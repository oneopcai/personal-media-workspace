# 个人音视频工作台 · 三阶段工作流

四个处理 Skill 与本地模型准备 Skill 组合成工作台。产物落在同一个已确定的产品根目录。

```
本地音视频
   │
   ├─ ① media-transcribe（本机转写，--timestamps）
   │     → materials/<asset_id>/r1/attempts/<attempt_id>/source.txt / .srt / .chunks.json / .meta.json
   │        附加：<prefix>.vtt / .words.json / .cues.json / .timeline.md
   │
   ├─ ② media-reading（智能精读）
   │     → materials/<asset_id>/r1/attempts/<attempt_id>/source.outline.json（Agent 语义整理）
   │     → materials/<asset_id>/r1/attempts/<attempt_id>/source.reading.html（整理阅读 ⇄ 转写原文）
   │
   ├─ ③ media-align（同步回放）
   │     → index.html（唯一，含全部素材；字幕列表 / 阅读页面双 tab）
   │
   └─ ④ media-workspace（横切）
         → config.json（默认规则）+ manifest.json（唯一事实源）+ run.log
         → 按清单定位、幂等登记、调度上面三个 skill、视频硬链进 media/
```

转写、字幕对齐、规则版排版与回放在本机执行。缺少模型或依赖时按需联网准备。语义精读由使用中的 Agent 根据本机生成的逐字稿整理。

## 一句话开始

```bash
python media-workspace/scripts/pipeline.py --home "<产品根目录>" batch --videos "<本地音视频>" --dry-run
```

即使只有一个新素材，也可用 `batch` 统一生成计划。只在计划有模型任务时按 [本机模型准备](../../media-model-setup/SKILL.md) 检查和按需安装对应模型。若计划使用 OpenVINO GenAI，核对 `execution.alignment_check`；需要单独复查时用 `check --only aligner --alignment-backend openvino-genai --json`。选好路线后重新保存最终计划，用 `batch --from-plan` 读取计划内的素材清单并执行。计划含本机路径，仅在本机保存。Windows 的 Git Bash 建议把计划存在工作区，传工作区相对路径或 Windows 绝对路径。长任务由 Agent 后台运行并报告进度。

## 工作站命令

| 命令 | 作用 |
| --- | --- |
| `init --home <dir>` | 创建根目录与默认 `config.json` |
| `add --video <path>` | 发现 + 补跑 + 登记 + 重生成播放页 |
| `add --video <path> --outline <json>` | 注入 **Agent 撰写的**语义大纲，跳过规则版并自动重渲染阅读版 |
| `add --video <path> --no-generate` | 只发现 / 登记，不补跑上游 |
| `add --video <path> --no-rebuild` | 只登记，不重生成播放页 |
| `rebuild` | 只从 manifest 重生成播放页 |
| `realign --video <path> [--align-dtype fp32]` | 仅重对齐：跳过 ASR，复用 `chunks.json` 重做字幕 / 时间轴，再登记并重建播放页 |
| `doctor` | 只读环境自检：venv / ffmpeg / 模型权重 / skill 脚本 / 播放页模板 / config / 可用内存，缺失项给修复清单 |
| `report [--last N] [--json]` | 只读批次汇总，分别显示执行墙钟、模型子进程、准入等待、其他执行耗时、模型阶段和资源峰值 |
| `status` | 打印素材清单 |
| `remove --id <asset_id>` | 移除一条素材并重生成 |
| `reset` | 清空素材清单 |
| `plan --videos <视频1> <视频2>` | 输出资源快照 + 并行计划 JSON（只含聚合指标） |
| `batch --videos <素材1> <素材2>` | 先用 `--dry-run` 保存计划，再用 `--from-plan` 执行并发布到同一个工作台 |

`realign` 用于**换精度重跑**：逐字稿与 `chunks.json` 已存在时跳过 ASR（省去 GPU 转写），只重做字级对齐并重产出字幕 / 时间轴，再更新 manifest 与 `index.html`。逐字稿、大纲、阅读版不依赖对齐结果，内容不变，因此不重渲染。缺 `chunks.json` 会明确报错；`--align-dtype` 默认 `auto`，可强制 `fp32` / `bf16`。

根目录定位：`--home` > `MEDIA_WORKSPACE_HOME` > cwd 下同名目录 > `~/个人音视频工作台`。

## 资源预检与动态并行

跨平台资源探测统一由 `media-transcribe/scripts/resources.py` 提供。Windows 同时考虑可用物理与可提交内存；Linux 和 macOS 使用本机可用内存。资源探测无法确认预算时，批量模型阶段不启动。

工作台优先评估可用的转写 GPU，再按阶段预算与估时选择对齐设备和加载方式。分阶段时选定设备先完成整批转写并退出，下一进程用选定的 GPU 或 CPU 对齐。两个阶段分别做内存准入，规划取各阶段预算的较大值，同时加载的峰值另记。核显对齐使用 GenAI FP16，先比较 CPU 与核显对齐在本机相近批次的耗时（含初始化），再核对环境与阶段预算。估时、样本数和折算范围见 `execution.alignment_comparison`。可降档的计划另列 `execution.staged_fallback`。比较计划与实测时用正常单次运行的模型子进程耗时，其他执行耗时与纯推理时间按 [report 说明](../SKILL.md) 分别查看。CPU 对齐在 FP32 可常规运行或试跑时保留 FP32。

先保存 `batch --dry-run` 的 JSON，再向实际 `batch` 传入 `--from-plan`，同一计划锁定精度、加载方式、路数上限和预算。执行前和分阶段启动对齐前检查资源，预算不足每 5 秒复查，最多重试 3 次，仍不足则退出并给出缺口。用户自行腾出资源后可重跑原计划。

分阶段先把 16 kHz 单声道 PCM 存在磁盘，模型只读取有限长度的波形。每个素材的临时 PCM 约 32,000 字节/秒；托管空间由原素材大小与保存方式决定。分阶段的内存取 ASR 与对齐阶段预算的较高者，字幕与检查点元数据仍随时长增长。每个阶段显示规划下限、实际 RSS 峰值和预算；峰值加 256 MiB 高于规划下限时才上调预算。BF16 对齐省内存但可能不降低整批预算，只有 FP32 放不下且 BF16 能跑时才建议切换，先说明可比耗时与来源，获得用户同意后执行。估时按本机同路线、同阶段的历史数据计算。`doctor --video` 分别给出这些参考。
## 失败与排查（P0 修复）

编排层不再静默吞错。子进程返回码、产物存在性都会检查：

| 情况 | 行为 |
| --- | --- |
| 转写 / 大纲 / 渲染任一子进程非 0 退出 | 立即中止链，输出落 `run.log`，`add` 返回 **6** |
| 转写返回 0 但 `transcript`/`subtitle` 没生成 | 后置校验拦截，同样返回 6 |
| 关键产物缺失 | **不登记 manifest、不重建播放页**，打印明确 `ERROR` |
| 可选产物（outline/reading/chunks/meta）缺失 | 提示空态，仍正常登记 |

首次生成或登记失败的产物保存在 `cache/failed-materials/<asset_id>/`，终端会给出本次尝试路径。在清单中已登记的素材和待发布版本继续留在各自的目录。失败产物的逐字稿与字幕若齐备且校验通过，可用终端提示的 `add --video ... --artifacts-dir ... --artifacts-prefix ...` 显式导入，无需加载模型。重跑普通 `batch` 会重新按清单规划。 `doctor` 只列出 `materials/` 中未登记的 UUID 目录，检查时若有任务在跑，应等任务结束后再判断。

每次会写日志的命令（`add` / `batch` / `rebuild` / `remove` / `reset`）开头都有一行 `==== RUN <ISO时间戳> <命令> ====` 分隔头（不含文件名、stem 或路径）；长任务先在日志里定位本次起点，再看该段末尾，不用在几十分钟的进度输出里翻找。

排查命令：

```bash
tail -n 80 "<产品根目录>/run.log"
python ./media-workspace/scripts/pipeline.py add \
  --home "<产品根目录>" --video "<本地视频>"     # 修复后重跑，幂等
```

## 稳妥工作流（长视频 / 需高质量精读）

长视频（45 分钟约 20+ 分钟）建议把转写单独跑，让真实错误直接暴露，也便于 Agent 先通读逐字稿撰写语义大纲：

```bash
# 1) 单独转写（直接调 transcribe.py，真实退出码可见）
<venv>/python.exe <media-transcribe>/scripts/transcribe.py \
  --input "<视频>" --output-dir "<根目录>/materials/<asset_id>/r1" \
  --prefix source --timestamps --chunk-sec 60

# 2) 可选：Agent 通读逐字稿后撰写 source.outline.json 放进同一目录
#    schema 见 media-reading/references/outline-schema.md（skill 不生成大纲）

# 3) 登记 + 重建（产物齐全会自动跳过补跑）
python ./media-workspace/scripts/pipeline.py \
  add --home "<根目录>" --video "<视频>"
```

第 2 步用 `read --id "<asset_id>" --outline "<语义大纲.json>"` 正式发布，编排层同步更新清单大纲与精读页。批量注入可逐条带 `--no-rebuild`，收尾统一刷新播放页。逐字稿与字幕字节不变。

**职责边界**：语义大纲由调用 skill 的 Agent 撰写；skill 只提供大纲 schema、`render.py` 渲染与 `quick_outline.py` 规则版占位，**不生成大纲、不调用任何 LLM 接口、不需要人工审核环节**。Agent 写大纲就是标准流程。

**2 小时级长视频不要省第 2 步**：默认 `add` 的自动补跑会用规则版 `quick_outline.py`，只能机械分章、读不出主题层次；`add` 的时长提示里也会明确建议注入语义大纲。实测 2 小时级长视频端到端可一次跑通（约 55 分钟、零错误、零重叠），耗时不是瓶颈，**精读质量取决于 Agent 撰写的大纲**。短视频重视精读质量时同样适用，没有时长门槛；只有明确要「快速可用」时才落到规则版兜底。

**下拉显示名**。初次登记用文件名。发布语义精读时，编号式原文件名默认换成大纲标题。可读文件名和显式指定的展示名会保留。可在 `read --id … --outline …` 同时加 `--label`，仅改名称用 `rename`。批量改名可逐条传 `--no-rebuild`，最后统一 `rebuild`。原始文件名在音视频信息中单独展示。

## 中间节点契约

| 节点 | 输入 | 输出 | 消费者 |
| --- | --- | --- | --- |
| ① `media-transcribe` | 本地音视频 | 核心 `source.txt/.srt/.chunks.json/.meta.json`；附加 `<prefix>.vtt/.words.json/.cues.json/.timeline.md` | ② 读 txt/chunks；③ 读 srt |
| ② 语义整理（Agent） | `source.txt` + `.chunks.json` | `source.outline.json` | ② 渲染器 |
| ② `media-reading` | txt + outline + `reading-template.html` | `<prefix>.reading.html` | ③ iframe |
| ③ `media-align` | manifest + `player.html` + 各 `<prefix>.srt` | `index.html` | 浏览器 |
| ④ `media-workspace` | 以上全部 | `config.json` / `manifest.json` / `run.log` / `media/` | 三个环节 |

所有文件名来自 `config.json`：`naming` 的 6 类核心产物参与发现与补跑，`extra_products` 的 4 类转写附加产物只读、不计缺项、不触发补跑。所有素材路径来自 `manifest.json`。脚本不硬编码文件名、不猜后缀。

## 根目录结构

```
个人音视频工作台/
├── config.json          默认配置规则（唯一配置源）
├── manifest.json        唯一事实源（v3，全相对路径，按 asset_id 幂等）
├── run.log              追加写的运行记录（含子进程 stdout/stderr）
├── index.html           唯一交付页
├── materials/<asset_id>/r1/attempts/<attempt_id>/    当前版本的全部中间产物
├── media/<asset_id>/rN/source.mp4     视频硬链（默认，零额外磁盘占用）
└── cache/subtitles.js   字幕超阈值时外置，仅一份
```

`policy` 关键键：`on_missing=auto_generate`、`chunk_sec=60`、`max_new_tokens=768`、`long_video_minutes=10`、`asr_minutes_per_hour=30`。`long_video_minutes` 只控制耗时与进度提示。素材可处理的时长与大小由 `doctor --video` 和 `batch --dry-run` 按本机资源和执行路线判断。语义精读优先通读全文，按 [精读流程](../../media-reading/SKILL.md#语义精读流程) 区分读取工具截断与模型可用上下文不足。

**演示阅读版不落副本**：它内联在 `media-align/assets/player.html` 的 `#demo-reading-data` 数据块里，用 `iframe.srcdoc` 加载。

## 使用提醒

- 视频一律**托管**进 `media/<asset_id>/rN/`（同卷 NTFS 优先硬链、只加目录项不复制字节；跨盘或硬链失败即复制），播放页引用根内相对路径，因此 **`file://` 与 HTTP 预览都能播放**。原位引用、仅引用媒体与旧配置开关都已被纯 v3 拒绝。
- 硬链与复制都失败时返回明确错误并保留上一版，不再回退 symlink 或原位引用。
- 播放页与视频、`materials/` 的目录关系不能变；整个根目录一起搬可以。
- 播放页只用于回放、搜索字幕和阅读。Agent 接收文件夹时在本机确认媒体清单，再调用 `batch --videos`。已有逐字稿和 SRT 用 `add --artifacts-dir` 首次收录。需要查找、改名、移除或重做字幕时，分别用 `status` / `origins`、`rename`、`remove` 和 `realign`。已有条目可用 `rebuild` 更新播放页。
- 长任务会同步等待并实时打印进度。`ffprobe` 提供素材时长，有后端耗时基准时给出估计。Agent 可后台运行并查看实际进度。
- `index.html` 与阅读版中**无任何绝对本地路径**，改动时不得破坏。

## 数据一致性、稳定身份与准入

- **命令**：`init` / `add` / `batch` / `plan` / `rebuild` / `status` / `doctor` / `report` / `realign` / `remove` / `reset` / `rename` / `relink` / `replace`。`add` 另支持 `--artifacts-dir` / `--artifacts-prefix` 首次显式导入；`batch --dry-run` 不写 `run.log`。

- **事务**：清单读-改-写与播放页发布共用根目录跨进程锁，同目录临时文件 + `os.replace` 原子发布；清单损坏时拒绝写入并保留原文件，`doctor` 显示损坏状态。发布失败要明确提示「素材已登记、执行 `rebuild`」。
- **准入**：`add` / `batch` / `realign` 在用户+机器维度全局互斥，第二个重任务在加载模型前返回可重试的「忙」（退出码 8）；`--no-generate` 纯登记不占额度。`batch --dry-run` 不写 `run.log`。
- **稳定身份**：每条素材有唯一 `asset_id`(uuid4)，首次登记写入 `materials/<asset_id>/r1/attempts/<attempt_id>/`（UUID 目录、`source` 前缀）；`--artifacts-dir` / `--artifacts-prefix` 只作首次导入的**输入源**，产物会校验后落进该素材自己的 UUID 尝试目录再登记，不按文件名推断。后续定位一律读清单 `current.artifacts.dir/prefix`。
- **日志**：`run.log` 只含聚合数字，素材文件名、视频 ID 与绝对路径一律脱敏；历史日志已按同一规则清洗。
- **共用一套热模型同时并行 / 跨批次常驻模型**未实施，属后续排期，包内不提供、不承诺交付时间；需两路真实模型验收后才能启用对应话术。当前 `--batch-file` 只覆盖**同一次单路批处理**内的复用；多路批处理是各路独立进程分别加载模型。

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
