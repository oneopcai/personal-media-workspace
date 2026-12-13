# 个人音视频工作台 · Personal Media Workspace

**音视频本机转写 · 智能精读 · 同步回放**

把本地视频变成逐字稿、精读页和能边看边对字幕的播放页。音视频在本机处理，不上传。「一人AI突围」出品。

> 平台状态：Windows 已实机验证；macOS / Linux / CUDA 路径待实机验证。详见[平台与已知限制](#平台与已知限制)。

## 总入口：从哪个 Skill 开始

**Agent 总入口是 [`skills/media-workspace/SKILL.md`](skills/media-workspace/SKILL.md)。** 完整的「转写 → 精读 → 播放页」任务都从这里开始；模型准备按需交给 `media-model-setup`，转写、精读、对齐由总入口自动调度。

| 你要做什么 | 从哪个 Skill 开始 |
| --- | --- |
| 完整处理一个视频（转写 → 精读 → 播放页） | `skills/media-workspace/SKILL.md` |
| 只转写 / 只要逐字稿 | `skills/media-transcribe/SKILL.md` |
| 只整理精读页 | `skills/media-reading/SKILL.md` |
| 只生成或重建播放页 | `skills/media-align/SKILL.md` |
| 检查或准备模型环境 | `skills/media-model-setup/SKILL.md` |

- **安装到 Agent**：先把整个仓库取到本机——五个 Skill 必须放在同一个公共父目录（本仓库的 `skills/` 已经满足）：

  ```bash
  git clone https://gitee.com/oneopcai/personal-media-workspace.git
  ```

  国外网络把地址换成 GitHub 的。取好后让 Agent 从上面的总入口开始；要让 Agent 自动发现时，把 `skills/media-*` 五个目录一起复制到它的技能目录，不要只装其中一个。
- **直接命令行使用**：留在仓库目录，按下面的「快速开始」执行；这也是本仓库验证过的方式。

推荐阅读顺序：`media-workspace` → `media-model-setup`（按需）→ `docs/skill-contracts.md`（需要核对编排细节时）。

## 它能做什么

- **「帮我把这个视频转成文字」** → 逐字稿，以及 SRT / VTT 字幕和字级时间戳。
- **「整理成能读的稿子」** → 带摘要、章节、要点、引言和原文对照的精读页。
- **「生成能边看边对字幕的页面」** → 点字幕跳视频、拖进度条高亮字幕；音频显示可点击定位的波形。
- **「把新视频也加进来」** → 自动配对字幕、逐字稿和精读页，全部汇进同一个播放页。

## 隐私

- **音视频文件不上传**：转写、字幕对齐和播放页生成都在本机完成。
- **首次准备模型需要联网**：默认从 ModelScope 下载公开模型权重（Qwen3-ASR / Qwen3-ForcedAligner），之后可离线运行。
- **精读大纲由 Agent 生成**：是否联网取决于你使用的 Agent 配置；本仓库不内置、也不调用任何 LLM 接口。

## 快速开始

### 1. 准备环境

- **Python 3.11 或更高版本**
- **FFmpeg / FFprobe** 已安装并在 `PATH` 中
- 首次运行需要联网下载模型，建议预留足够磁盘空间

### 2. 检查并准备模型

在仓库根目录执行：

```bash
python skills/media-model-setup/scripts/setup_models.py check --only all --json
```

退出码 `0` 表示模型和依赖已就绪；返回 `4` 表示缺少依赖、权重或设备不可用。缺项时执行准备命令，准备完再检查一次：

```bash
python skills/media-model-setup/scripts/setup_models.py prepare --only all --source modelscope
```

中国大陆网络优先使用 ModelScope。已有完整模型时，可用 `--models-dir` 指向模型目录，或设置 `MEDIA_WORKSPACE_MODELS_DIR`。已有 Python 推理环境时，用 `LOCAL_AV_PYTHON` 指定解释器。

### 3. 建工作台，加入第一个视频

```bash
python skills/media-workspace/scripts/pipeline.py init --home "./个人音视频工作台"
python skills/media-workspace/scripts/pipeline.py add \
  --home "./个人音视频工作台" \
  --video "<你的视频路径>"
```

`add` 会完成转写、字幕对齐、规则版阅读预览，登记素材并重建播放页。打开 `个人音视频工作台/index.html` 即可。

批量加入多条素材：

```bash
python skills/media-workspace/scripts/pipeline.py batch \
  --home "./个人音视频工作台" \
  --videos "<视频1>" "<视频2>"
```

长视频建议先用 `batch --dry-run` 保存执行计划，再用 `--from-plan` 执行；计划会给出路线、内存预算和预计耗时。

### 4. 高质量语义精读

默认的规则版阅读页只做占位。要让逐字稿变成真正的精读页，让 Agent 按 [`skills/media-reading/SKILL.md`](skills/media-reading/SKILL.md#语义精读流程) 通读逐字稿并写出大纲，然后发布：

```bash
python skills/media-workspace/scripts/pipeline.py read \
  --home "./个人音视频工作台" --id "<asset_id>" --outline "<语义大纲.json>"
```

## 30 秒看播放页效果（不需要模型）

仓库自带 78 秒默认演示素材。在仓库根目录执行：

```bash
python skills/media-align/scripts/make_player.py \
  --video "skills/media-align/assets/demo/默认演示.mp4" \
  --subtitle "skills/media-align/assets/demo/默认演示.srt" \
  --output "./demo-player.html"
```

用浏览器打开 `demo-player.html`。生成的 `demo/` 文件夹要和它放在一起，不要单独移动 HTML。

## 五个环节

```text
本地视频 / 音频
   │
   ├─ ① media-transcribe   本机转写 → 逐字稿 / SRT / VTT / 分块时间
   ├─ ② media-reading      语义精读 → 摘要 / 章节 / 要点 / 阅读页
   ├─ ③ media-align        对齐回放 → 字幕跳转 / 同步高亮 / 唯一播放页
   └─ ④ media-workspace    编排中枢 → 目录 / 清单 / 补跑 / 发布
            ⑤ media-model-setup  首次检查并准备本地模型
```

四个处理 Skill 和 `media-model-setup` 在 `skills/` 下保持同级，通过公共父目录互相查找。数据流和产物契约见 [`docs/skill-contracts.md`](docs/skill-contracts.md)。

## 目录结构

```text
personal-media-workspace/
├── skills/
│   ├── media-transcribe/    # ① 转写
│   ├── media-reading/       # ② 精读
│   ├── media-align/         # ③ 对齐 + 播放页
│   ├── media-workspace/     # ④ 编排
│   └── media-model-setup/   # ⑤ 模型准备
├── docs/
│   ├── architecture.md      # 源码与宿主边界
│   └── skill-contracts.md   # 四环节输入输出契约
├── tests/
│   ├── test_route_matrix.py
│   └── 路线验收.md
├── README.md
├── LICENSE
└── .gitignore
```

工作台数据默认在 `~/个人音视频工作台/`（Windows 为 `%USERPROFILE%\个人音视频工作台`），可以通过 `--home` 或 `MEDIA_WORKSPACE_HOME` 指定。音视频、逐字稿、清单和播放页都在这个目录里，便于整体搬运。

## 平台与已知限制

- **Windows**：已完成短有声、纯静音、分块和 330 秒离线验证；单路批处理与播放页发布已实际跑通。
- **macOS / Linux / CUDA**：代码路径已覆盖，但尚未在对应系统实机验证。
- **首次模型准备**：需要联网下载公开权重，体积较大；之后再运行可离线。
- **语义精读质量**：取决于你使用的 Agent 和模型。没有 Agent 参与时，默认只能得到规则版阅读页。
- **长视频**：处理时间和内存取决于素材时长与本机资源，先用 `doctor` / `batch --dry-run` 评估。
- **安全边界**：工作台会读取你指定的本地音视频；来源记录可能包含本机路径，仅用于本机核对，不写入播放页。

## 和 oneopcai-douyin 的关系

抖音下载、对标账号和账号数据管理走 [oneopcai-douyin](https://github.com/oneopcai/oneopcai-douyin)（[Gitee 镜像](https://gitee.com/oneopcai/oneopcai-douyin)）。本仓库负责下载之后的**本机转写、精读和同步回放**；两者可以单独使用，也可以串成一条从采集到阅读的工作流。

## 文档与测试

- [架构与依赖](docs/architecture.md)
- [四环节输入输出契约](docs/skill-contracts.md)
- [编排工作流](skills/media-workspace/references/workflow.md)
- 各环节完整用法见对应 `skills/*/SKILL.md`
- 自动回归（不需要模型下载）：

```bash
python -B -X utf8 -m unittest discover -s tests -v
```

## 许可

[MIT](LICENSE)。第三方模型和依赖分别遵循其各自许可证；使用前请阅读模型与依赖仓库的许可条款。

## 使用声明

本工具用于个人学习、研究和资料整理。请仅在拥有相应权利、已获得必要授权或法律允许的范围内处理音视频与字幕；作品公开可见不代表可以自由转载或传播。
