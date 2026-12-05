# 个人音视频工作台的源码与宿主边界

四个处理 Skill 和 `media-model-setup` 保持同级，供不同 Agent 调用。本仓库包含通用 Skills、编排契约和测试；宿主专用专家包不在本仓库发布。数据、模型权重、虚拟环境和宿主缓存留在本机运行态。

`skills/` 是本仓库放置五个同级 Skill 的目录。脚本通过 `__file__` 定位公共父目录，因此从仓库根目录或 `skills/` 目录运行均可；跨 Skill 调用不需要设置额外路径。

## 路径与宿主适配

| 位置 | 当前规则 |
| --- | --- |
| `media-workspace/scripts/config.py` | 默认工作台为 `~/个人音视频工作台`。命令参数 `--home` 和 `MEDIA_WORKSPACE_HOME` 优先；当前目录已有工作台配置时沿用该目录。 |
| `media-transcribe/scripts/resources.py` | 使用通用工作台路径。编排进程按实际 `--home` 向转写子进程传递 `MEDIA_WORKSPACE_HOME`。 |
| `media-workspace/scripts/locks.py` | 准入锁在 `~/.personal-media-workspace/locks/`。同一用户下不同 Agent、不同工作台共用同一把锁。 |
| `media-workspace/SKILL.md`、`references/workflow.md` | 命令示例以五个 Skill 的公共父目录为起点；跨 Skill 调用按实际源码目录找同级 Skill。 |
| 宿主专家包 | 不在本仓库发布。宿主调用时显式传入同一个 `--home`；用户指定路径优先，其次 `MEDIA_WORKSPACE_HOME`。 |

## 推理与工作台

`pipeline.py` 调度 `media-transcribe/scripts/transcribe.py`。Agent 按设备、启动成本、资源和真实吞吐选择转写路线。Transformers 支持 CPU 或兼容 CUDA 的设备，OpenVINO 由 `ov_asr_engine.py` 加载 IR 并可使用受支持的 Intel GPU。工作台核显对齐使用 OpenVINO GenAI FP16，PyTorch CPU 对齐默认 FP32。各路线共用时间轴生成和发布流程。参见 [OpenVINO GenAI 核显对齐实测](../skills/media-transcribe/references/benchmark-notes.md#genai-核显对齐)，两部分按各自实测估时和估算内存。

模型和解释器沿用 `~/.openvino/` 的技术目录，以复用现有权重。编排层用同一处解释器解析供单件、批量、重对齐和 `doctor` 调用。`LOCAL_AV_PYTHON` 优先。Windows 默认检测 `Scripts/python.exe`，POSIX 默认检测 `bin/python`。

不同宿主与其他 Agent 使用同一套 Skill。`media-model-setup` 统一解析路径并按所需阶段检查。`doctor` 只读检查完整流程，需要推理且缺项时由 Agent 调用 `prepare`，完整权重直接复用。最终计划绑定当前路线，切换后重新规划。语义大纲通过现有 `--outline` 接口发布，无需重新加载推理模型。

## 验收范围

- Transformers CPU 已在 Windows 完成短有声、纯静音、双分块和 330 秒录播片段的离线验证。330 秒片段走严格预检，产生 82 条字幕，批内峰值 RSS 为 8.34 GiB。短有声与 OpenVINO Intel GPU 生成的逐字稿字节一致。macOS、Linux 和 CUDA 路径待实机验证。
- 现有真实短视频在隔离用户目录中转写并生成 2 条字幕，逐字稿与同样本原实测结果一致。
- Windows 上实际跑通单路批处理。两条有声素材和一条静音素材共三条，模型复用一次，清单与播放页发布成功。另一条约 82.8 秒的视频验证了两个音频分块与字幕生成。
- Windows 实机已跑通四个 Skill 的完整链路。宿主新会话和其他操作系统需各自实测。
