---
name: media-reading
description: 把逐字稿整理成单文件离线阅读 HTML：语义化标题、分段段落、摘要、亮点、目录、图表、总结，并支持「整理阅读 / 转写原文」双模式切换。阅读页框架是独立模板文件，内容按不同原文生成。属于「个人音视频工作台专家」的 ② 智能精读环节。当用户要求整理转写稿、做方便阅读的网页、生成摘要大纲图表、原文对照时使用。触发词：精读、整理转写稿、阅读版、摘要、大纲、总结、双模式切换。
---

# 音视频精读（media-reading）

「个人音视频工作台」的**环节 ②**：把 `media-transcribe` 的逐字稿变成层次分明、可对照校对的结构化阅读页。

## 核心设计：框架与内容分离

- **框架固定**：`assets/reading-template.html` 是独立模板文件，包含全部 CSS / JS / HTML 骨架，用 `<!--@SLOT:XXX-->` 注释锚点标记注入位。改样式只改这个文件，不动 Python。
- **内容随原文变化**。Agent 通读已发布逐字稿，写出语义大纲 JSON，通过 `pipeline.py read --id <asset_id> --outline <语义大纲.json>` 发布。编排层调用 `scripts/render.py` 生成 `source.reading.html`。
- **原文不丢**：逐字稿纯文本被渲染进「转写原文」模式（`#rawBody`），只断行不改字。阅读版一份数据、两种视图。

质量核心是 Agent 的语义整理；`quick_outline.py` 只是规则兜底（标题取首句、要点取长句），**不要用它替代语义整理**。字段规范见 `references/outline-schema.md`。

已有逐字稿时可直接补精读，字幕仍在待生成状态也可执行。渲染复用原稿和可用分块，跳过本地转写和对齐模型的检查、安装与推理。选择转写设备或精度只影响上游处理路线。精读按当前发布的逐字稿核对章节、摘要、引语和原文对照。

## 语义精读流程

1. 通过素材 ID 定位当前版本的完整逐字稿。优先在同一个模型上下文中通读全文，再写一份语义大纲。按当前模型和会话实际可用的输入空间判断，计入已有对话和工具输出，并预留大纲与校验所需空间。能获取实际 token 计数时用它估算；预算未知时先检查读取结果与截断提示。素材时长和字数只作参考。
   对已确认未检测到语音的素材，保留原媒体和空态阅读页，无需语义大纲。只有语气词或识别结果可疑时，可回听对应片段，保留模型原文并据实说明。篇幅很短但有明确内容时照常整理。
2. 单次读取工具截断时，按行号或偏移继续读取，核对覆盖范围从文件开头到结尾。全文仍能同时保留在当前上下文时，等原文取齐后统一整理。
3. 全文和大纲所需空间确实超过可用上下文时，先评估能否减少无关历史。仍放不下时，再沿主题边界或 `source.chunks.json` 的时间轴分段理解，记录分段原因、每段的覆盖范围、主题、要点和引语出处。没有时间信息时按原文段落顺序记录范围，使用有依据的时间锚点。核对从开头到结尾的覆盖后，合并为一份语义大纲。
4. 写时间徽标前先查看当前素材已发布的 `source.chunks.json` 起止时间，用对应主题的真实分块作锚点。缺少可核对的时间时可留空。内容简短、只有一个要点时，用一节精读讲清即可，篇幅比仅供参考。
5. 核对主题覆盖、时间顺序、引语和数字的原文出处，用 `validate-outline --id <asset_id> --outline <大纲.json>` 校验，再用 `read --id <asset_id> --outline <大纲.json>` 发布。时间校验失败时，按该条错误给出的时间参考回查分块。保留完整逐字稿用于「转写原文」视图。若要分次完成，先交付已完成的逐字稿和字幕，标注「语义精读待完成」，之后用同一素材 ID 和已保存原文续做。

## 输入 / 输出

| 输入 | 说明 |
| --- | --- |
| `--transcript` | `source.txt` 或 `source.md`，逐字稿正文 |
| `--outline` | 语义化大纲 JSON |
| `--chunks` | 可选，生成内容密度时间轴图 |
| `--meta` | 可选，补充聚合指标 |

输出：单个 `.reading.html`，UTF-8、`file://` 直接可用，**零 CDN / 字体 / 图片 / JS 库**，不含输入路径与文件名。日常定位一律按 `asset_id → current.artifacts.dir / current.files`，不要按视频文件名猜产物目录。

## 命令

```bash
python scripts/render.py \
  --transcript "<产品根目录>/materials/<asset_id>/rN/attempts/<attempt_id>/source.txt" \
  --outline "<产品根目录>/materials/<asset_id>/rN/attempts/<attempt_id>/source.outline.json" \
  --chunks "<产品根目录>/materials/<asset_id>/rN/attempts/<attempt_id>/source.chunks.json" \
  --output "<产品根目录>/materials/<asset_id>/rN/attempts/<attempt_id>/source.reading.html"
```

规则版兜底：

```bash
python scripts/quick_outline.py --transcript "source.txt" --chunks "source.chunks.json" --output "source.outline.json"
```

默认演示的原文和字幕时间以 `media-align/assets/demo/默认演示.srt` 为准。替换字幕时同步更新 `assets/demo-outline.json`；替换演示音频、字幕或阅读样式后，运行 `python scripts/make_demo_reading.py` 重新生成原文、精读页和模板中的演示数据。脚本使用 FFmpeg 生成波形，并保留原始 SRT 和大纲文件。

## 目录顺序（固定）

`摘要与要点 → 结构概览 → 各章节 → 总结`。前两项在章节上方（`tocHead`），总结保持在底部（`tocTail`）。

## 成品能力

整理阅读：摘要、亮点、统计卡、sticky 目录、章节层级、要点、引用、表格、篇幅条形图、时间轴密度柱、关键词、总结。
转写原文：完整逐字稿、段号、复制按钮。
交互：顶部双模式切换（或按 `1` / `2`）、目录跳转、阅读进度、深浅色、打印样式、响应式。

## 边界

- 整理版只做归纳，**不得编造原文没有的事实、数字或引语**；同音误识原样保留并提示校对。
- 不做事实核查、翻译、说话人分离。

## 纯 v3 布局（本版强校验）

- 可见媒体固定 `media/<asset_id>/rN[/<token>]/source.<ext>`；可见产物固定 `materials/<asset_id>/rN[/<token>][/attempts/<attempt_id>]/`，文件名按 `source` 前缀拼装。
- 读清单、写清单与构建播放页都执行同一份布局校验：version≠3 的清单结构、平铺路径、跨素材目录、顶层旧镜像字段（含 `video_name`）与仅引用媒体一律给明确格式错误，且绝不改写清单或已生成入口。
- 已发布资料按 `asset_id → current.artifacts.dir / current.files` 定位；迁移转换脚本与历史命令不随发布包分发。
