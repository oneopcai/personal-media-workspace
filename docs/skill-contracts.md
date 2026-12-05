# 四环节 Skill 输入输出契约

本文件定义四个处理 Skill 之间的数据传递口径。第五个 Skill `media-model-setup` 负责准备运行环境。Doctor 只读检查。有模型任务且本机缺项时才运行准备命令，完成后继续原任务。
专家负责编排，各 skill 负责实现；**任何环节不得自行猜测文件名或另建输出目录**。

默认批处理优先评估已就绪的转写 GPU，分别评估对齐 GPU 和 CPU 的整批耗时及资源。准备好 GenAI 和兼容模型时，预计有收益且符合预算的批次用独立 GPU 对齐进程；失败可复用已校验的转写分块改走 CPU。分阶段预算取两阶段较大值。计划锁定两阶段路线、加载方式及预算，显式约束优先。仅精读、登记或重建回放页跳过模型加载。

## 1. 唯一事实源

```
<产品根目录>/                     由调用方解析并传给 --home
├── config.json                  ① 唯一配置源：layout / naming / policy / skills
├── manifest.json                ② 唯一事实源：素材清单，只存相对路径
├── run.log                      追加写的逐次运行摘要
├── index.html                   ③ 唯一交付页（layout.player）
├── materials/<asset_id>/r1/attempts/<attempt_id>/            当前版本的全部中间产物
├── media/<asset_id>/rN/source.mp4             托管视频（同盘硬链、跨盘复制）
└── cache/                       字幕超阈值时外置 subtitles.js，仅一份
```

优先级：用户显式指定 > `MEDIA_WORKSPACE_HOME` > `~/个人音视频工作台`（可由调用方显式传给 `--home`）。**不做多目录扫描**：本机可能有多个同名目录，规则是「指定哪个用哪个，不指定就用默认解析结果」；`add` 会显式回显当前根目录，专家第一次处理素材前问一次是否指定即可，不列举候选、不加主工作台标记。

### config.json 关键字段

| 组 | 键 | 值 |
| --- | --- | --- |
| layout | player / materials / media / cache / manifest / log | `index.html` / `materials` / `media` / `cache` / `manifest.json` / `run.log` |
| naming | transcript / subtitle / outline / reading / chunks / meta | `{prefix}.txt` / `{prefix}.srt` / `{prefix}.outline.json` / `{prefix}.reading.html` / `{prefix}.chunks.json` / `{prefix}.meta.json`（`prefix` 默认 `source`） |
| policy | demo_inline_srcdoc / external_subtitle_threshold_kb / external_subtitle_count / chunk_sec / max_new_tokens / on_missing / long_video_minutes / asr_minutes_per_hour / bf16_realtime_factor / resource_check | `true` / `hardlink` / `true` / 512 / 5 / 60 / 768 / `auto_generate` / 10 / 30 / 2.1 / `warn` |
| extra_products | subtitle_vtt / words / cues / timeline | `{stem}.vtt` / `{stem}.words.json` / `{stem}.cues.json` / `{stem}.timeline.md` |
| skills | transcribe / reading / align / workspace | `media-transcribe` / `media-reading` / `media-align` / `media-workspace` |

`asset_id` 是**唯一稳定身份**；`naming` 用 `{prefix}` 拼文件名（默认 `source`），不按视频文件名推断。所有脚本只从 `config.json` 拼文件名，不硬编码。

**产物两层**：`naming` 的 6 类是核心产物，`discover()` 只遍历这一组，缺失会触发补跑或显示空态；`extra_products` 的 4 类是 `media-transcribe --timestamps` 的附加产物，让 `config.json` 成为完整清单，但**只读、不计入缺项、不触发补跑**。

**显示名**。初次登记用输入文件名填 `label`。发布语义精读时自动用大纲标题替换编号式原文件名，保留已有的可读名称。显式使用 `--label` 或 `rename` 指定名称时，用 `label_locked` 保留人工命名。原始文件名由本机来源记录提供。

## 2. 数据流

```
本地音视频（默认硬链进 media/，manifest 存根内相对路径）
   │
   ├─ ① media-transcribe（--timestamps --chunk-sec 60）
   │      → source.txt / .srt / .vtt / .chunks.json / .words.json /
   │        .cues.json / .timeline.md / .meta.json
   │
   ├─ ② media-reading（专家语义整理 outline.json → 固定模板渲染）
   │      → source.outline.json → <prefix>.reading.html
   │        内含「转写原文」模式（#rawBody），播放页无需再单独加载一份原文
   │
   ├─ ③ media-align（make_player.py --workspace）
   │      → index.html：视频相对路径 + 内联/外置字幕 + 各素材阅读版相对文件名
   │        演示项阅读版以 srcdoc 内联，输出目录不落副本
   │
   └─ ④ media-workspace（贯穿全程）
         config.json / manifest.json / discover / pipeline add|rebuild|status
```

## 3. 逐节点契约表

| 节点 | 输入 | 输出 | 消费者 |
| --- | --- | --- | --- |
| ① 转写 | 本地音视频路径、`chunk_sec`、`--timestamps` | 上表 8 类产物，全部落在 `materials/<asset_id>/r1/attempts/<attempt_id>/` | ② 精读（txt / chunks）、③ 对齐（srt）、④ manifest（meta） |
| ② 语义整理 | `source.txt` + `<prefix>.chunks.json` | `source.outline.json`（章节 / 要点 / 摘要 / 总结 / 图表数据） | ② 渲染 |
| ② 渲染 | 大纲 + 逐字稿 + 可选 chunks/meta + 固定模板 `reading-template.html` | `<prefix>.reading.html`（整理阅读 ⇄ 转写原文） | ③ 对齐（iframe src） |
| ③ 生成播放页 | `manifest.json`（含各素材 video / subtitle / reading / duration / cue_count） | 唯一 `index.html` | 浏览器 `file://` 或 HTTP 静态服务 |
| ④ 发现与登记 | 一个视频路径 | 按清单 current 发现 6 类产物、条件 upsert manifest、触发 ③ 重生成 | 全链路 |

**缺项策略**：`on_missing=auto_generate` 时按 ① → ② 顺序补跑；字段缺失时播放页显示空态，**绝不回退演示数据**。

**失败策略（P0）**：编排层不静默吞错。所有子进程实时输出并追加写 `run.log`、检查返回码；任一非 0 退出立即中止整条链；转写返回 0 也会后置校验 `transcript`/`subtitle` 是否真的生成。关键产物缺失或子进程失败时，`add` 返回 **6**、打印明确 `ERROR` 并指向 `run.log`，**不登记空壳素材、不重建播放页**。可选产物缺失只提示空态。排查：每次会写日志的命令开头都有一行 `==== RUN <ISO时间戳> <命令> ====` 分隔头（不含文件名、stem 或路径），长任务先定位本次起点再看该段末尾；`tail -n 80 <根目录>/run.log` 只适合短任务。修复后重跑同一条 `add`（按 `asset_id` 幂等）。

## 4. 关键命令

```bash
# 对单条或多条新素材都用一次 batch；示例包含两条
python skills/media-workspace/scripts/pipeline.py --home "<产品根目录>" batch --videos "<素材1>" "<素材2>" --dry-run > "./batch.plan.json"
python skills/media-workspace/scripts/pipeline.py --home "<产品根目录>" batch --from-plan "./batch.plan.json"

# 注入 Agent 撰写的语义大纲（自动重渲染阅读版）/ 只登记不补跑
python skills/media-workspace/scripts/pipeline.py --home "<产品根目录>" add \
  --video "<本地视频路径>" --outline "<语义大纲.json>"
python skills/media-workspace/scripts/pipeline.py --home "<产品根目录>" add \
  --video "<本地视频路径>" --no-generate

# 状态 / 重生成 / 试跑发现
python skills/media-workspace/scripts/pipeline.py --home "<产品根目录>" status
python skills/media-workspace/scripts/pipeline.py rebuild --home "<产品根目录>"
# 仅重对齐：逐字稿 + chunks.json 已存在时跳过 ASR，只重做字级对齐并重建播放页
python skills/media-workspace/scripts/pipeline.py --home "<产品根目录>" realign \
  --video "<本地视频路径>" --align-dtype fp32
# 首次使用 / 排障：只读环境自检（venv/ffmpeg/权重/脚本/模板/config/内存），缺失给修复清单
python skills/media-workspace/scripts/pipeline.py --home "<产品根目录>" doctor
python skills/media-workspace/scripts/pipeline.py --home "<产品根目录>" report --run-id "<批次运行ID>" --json > "./batch.report.json"
python skills/media-workspace/scripts/pipeline.py --home "<产品根目录>" batch --dry-run --videos "<本地视频路径>"

# ① 只生成逐字稿
python skills/media-workspace/scripts/pipeline.py --home "<产品根目录>" transcribe --video "<音视频>"

# ② 复用已发布逐字稿添加精读
python skills/media-workspace/scripts/pipeline.py --home "<产品根目录>" read --id "<asset_id>" --outline "<语义大纲.json>"

# ③ 补字幕或单独重建播放页
python skills/media-workspace/scripts/pipeline.py --home "<产品根目录>" align --id "<asset_id>"
python skills/media-workspace/scripts/pipeline.py --home "<产品根目录>" rebuild
```

`make_player.py` 另保留单素材兼容模式：`--video` + `--subtitle` + 可选 `--reading` + `--output`。

**大纲职责边界**：语义大纲由**调用 skill 的 Agent** 通读逐字稿后撰写；skill 只提供大纲 schema、`render.py` 渲染与 `quick_outline.py` 规则版占位，**不生成大纲、不调用任何 LLM 接口、不需要人工审核环节**。已有素材的大纲用 `read --id ... --outline ...` 正式发布：编排层同步更新 `current.files.outline` 与精读页（非关键产物，不触发 ASR、TXT/SRT 字节不变）；禁止直接写产物目录作等价注入。

## 5. 播放器能力清单（③ 产物）

- 点字幕跳视频时间；拖动时间轴 / 播放时高亮并居中滚动当前字幕；句间空隙不高亮。
- 下拉素材列表：多条素材一一对应「视频 + 字幕 + 阅读版」，切换时三者同步更换；每条素材独立记忆播放位置与播放/暂停状态。
- 宽屏左右可拖动分栏（默认 62:38，1px 分隔线，双击复原）；窄屏三个面板融合为 tab 组。
- 右列「字幕列表 ⇄ 阅读页面」互斥；阅读页 iframe + ⛶ 全屏阅读 + ↗ 新窗口打开；全屏时只显示「阅读页面」标签。
- 精确字面搜索（片段级高亮、n/N 计数、Enter / Shift+Enter 导航）；画面点击播放/暂停；控制条自动隐藏浮层；全屏；倍速；快捷键。
- 播放页负责展示。素材增删改查都走工作台命令，文件夹由 Agent 在本机枚举媒体后传给 `batch --videos`。首次收录已有逐字稿和 SRT 用 `add --artifacts-dir`；仅用已有媒体与字幕回放时可通过 `media-align` 生成独立播放页。

## 6. 资源预算、预检与动态并行（2026-11-13）

单一跨平台模块 `media-transcribe/scripts/resources.py`，工作台通过 `config.skill_script()` 动态加载（零副本）：Windows `ctypes.GlobalMemoryStatusEx`、Linux `/proc/meminfo`、macOS `sysctl/vm_stat`，`psutil` 可选，探测项缺失即跳过且不中断主流程。

**资源预算**。通过 `doctor --video` 区分冷启动 RSS 参考、完整处理规划、按时长增长的音频开销、临时音频格式和按源文件大小计算的托管空间，再用 `batch --dry-run` 确定路线和预计耗时。单素材的时长与大小按本机资源和计划判断。参见 `media-transcribe` 的单素材实测。精读优先全文通读，可用上下文不足时按 `media-reading` 的语义精读流程处理。

Transformers CPU 默认一路。预算足够时同一进程加载 ASR 和 FP32 对齐器；预算较紧时先让 ASR 处理本批，再退出并启动 FP32 对齐。两个阶段各最多加载一次模型。资源再不足时可先比较显式 BF16 计划的整批预算，只有确认更省且接受耗时后才使用。

先保存 `batch --dry-run` 的本机 JSON，再以 `batch --from-plan` 执行。同一计划锁定输入指纹、设备路线、精度、加载方式、路数上限和预算。计划含本机路径，避免共享。执行前和分阶段启动对齐前检查资源，预算不足每 5 秒复查，最多重试 3 次，仍不足则退出并给出缺口。用户自行腾出资源后可重跑原计划。

GenAI GPU 对齐的预检见 `execution.alignment_check`。单独复查使用 `check --only aligner --alignment-backend openvino-genai --json`。

先读 `execution.pending_model_jobs`。为 0 时跳过模型准入与预算检查。各路独立加载。阶段预算用较高者，`phase_memory` 区分启动预算、试跑参考与本机观测峰值。`execution.estimated_phase_seconds` 按相同设备、精度和加载方式的本机记录估算。核显对齐使用 GenAI FP16，CPU 对齐默认 FP32。对 CPU 推荐 BF16 前先确认 FP32 无法按计划试跑、`bf16_tradeoff.fallback_fits` 为真，说明耗时和数据来源，并获得用户同意。恢复时复用已校验的 ASR 检查点。

**资源记录**。`resource-log.jsonl` 随工作台记录后端、设备策略与聚合指标。批处理前读取 `plan.asr_backend`、`per_job_source` 和实际并行数。预算来自 `provisional` 初始规划、`baseline` 静态基准或 `observed` 同后端同设备策略的本机观测。

**耗时**。受控硬件上的 OpenVINO 历史耗时见 `media-transcribe/references/benchmark-notes.md`。`execution.estimated_total_minutes` 为空时按实际进度反馈。替换对齐精度可用 `realign --align-dtype fp32`。

## 7. 边界与验证要点

- `file://` 下 `fetch` 本地字幕会被 CORS 拦截，因此字幕内联（超阈值外置 `subtitles.js` 用 `<script src>`）；视频用相对路径 `<video src>`；**阅读版始终是相对文件名 + iframe 按需加载，从不内联**——聚合页体积主要由模板与字幕全文构成，阈值由 `policy.external_subtitle_threshold_kb` / `external_subtitle_count` 控制并已透传到 `make_player.py`，不会随素材数无限膨胀。
- `file://` 下 iframe 是独立 origin（`contentDocument === null`），阅读页**不与字幕联动**，只随下拉整页替换。
- 视频一律托管进 `media/<asset_id>/rN/`（同卷零额外字节），播放页引用**根目录内**相对路径，因此 `file://` 与 HTTP 预览都能播放。旧的 `../../Downloads/...` 式路径与仅引用媒体都已被纯 v3 拒绝。
- 硬链失败即复制，两者都失败返回明确错误并保留上一版；不再回退 symlink 或原位引用。
- 播放页与视频、`materials/`、`media/` 的相对目录关系不能改；整个根目录一起搬可以。
- 长视频 `add` 通过 ffprobe 确认时长并输出实际进度。有后端基准时附耗时估计。
- 交付前检查：manifest 条数 + 演示项 = 下拉条目数；字幕条数与时长与各素材一致；全目录无绝对路径；目录顺序为「摘要与要点 → 结构概览 → 章节 → 总结」；根目录只有一份 `index.html`、无 `demo-reading.html` 副本。

## 8. 隐私

- 转写、字幕对齐、规则版排版与回放在本机完成。环境或权重缺项时，由模型准备 Skill 联网补齐。语义大纲由当前助手生成，是否联网取决于模型配置。
- `config.json` / `manifest.json` / `.meta.json` / `run.log` / `resource-log.jsonl` 只存相对路径与聚合指标。
- 自动加载页含视频**纯文件名 + 相对路径**与字幕全文，**不含绝对路径**；模板本身不含文件名。
- 专家包、skill 包、交付物内不得出现本地媒体绝对路径、真实文件主题或用户隐私内容。

## 9. 数据一致性、稳定身份与准入

- **事务**：`manifest.py` 的读-改-写与播放页发布共用根目录跨进程锁（`locks.root_lock`，POSIX flock / Windows msvcrt），同目录临时文件 + `os.replace` 原子发布；进程异常退出由 OS 自动释放锁，残留锁文件不代表任务仍在运行。清单损坏时 `load_for_write()` 抛错、**保留原文件**，所有写入路径拒绝覆盖；`doctor` 显示损坏并指向恢复副本。
- **重任务准入**：`locks.heavy_lock()` 按「用户 + 机器」全局互斥，覆盖不同 `--home` 的 `add` / `batch` / `realign`，从模型加载前持有到子进程退出；子进程沿用父进程额度、不重复加锁。第二个重任务在加载模型前返回可重试的「忙」（`EXIT_BUSY=8`）。轻量登记只走清单事务锁。
- **稳定身份**：每条素材有唯一 `asset_id`(uuid4)，首次登记写入 `materials/<asset_id>/r1/attempts/<attempt_id>/`（UUID 目录、`source` 前缀）；首次导入已生成产物用 `add --artifacts-dir <目录> --artifacts-prefix <前缀>` 显式给出，不按文件名推断。后续定位一律读清单 `current.artifacts.dir/prefix`。
- **冲突防护**：`identity.classify_inputs()` 在 discover / 大纲注入 / 模型派发前按内容 SHA-256 去重并拒绝「同批或已有清单里同名不同内容」；同路径内容变化用 `replace` 登记待处理新版本；同一内容重跑保持幂等。同一路径重跑保留用户改过的 `label`。
- **命令**：`init` / `add` / `batch` / `plan` / `rebuild` / `status` / `doctor` / `report` / `realign` / `remove` / `reset` / `rename` / `relink` / `replace`。`add` 另支持 `--artifacts-dir` / `--artifacts-prefix` 首次显式导入；`batch --dry-run` 不写 `run.log`。
- **日志脱敏**：`sanitize()` 除绝对路径外还剥离素材文件名与视频 ID；`transcribe.py` 只打印产物数量，并在 `meta.json` 写 `ok` 标志，避免「产物已落盘但对齐失败」被按存在性当成成功。`run.log` 只含聚合数字。
- **两份 manifest.py**：工作台版独占写入（严格 v3 校验 / 事务 / 条件提交），播放器版为只读 `load()` + `player_key()` + `current_view()`；读取口径一致，不各自维护兼容分支。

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
