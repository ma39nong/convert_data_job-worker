---
name: lerobot-conformance
description: 按最新飞书《数据格式要求》只读核验 LeRobot v2.1 训练发布包（支持 legacy 存量与 native_indexed_v2 精简新包）。检查实际 Parquet、MP4、来源帧映射、原生流、母 MCAP（含三级共享资产与 Foxglove CompressedVideo）和发布清单，产出可定位的 JSON 核验报告。
---

# LeRobot 训练包核验

将一个含 `meta/info.json` 的数据包作为入口。若任务给出原始 ROS 2 录制目录并要求认证录制器，使用配套的 `recorder-conformance`。若同时给出发布包和母 MCAP，本 skill 执行跨层数据核对。发布规则与最新飞书[《数据格式要求》](https://ecn2d8pjl9gu.feishu.cn/wiki/Xdcuw5B3ciwNKKkFTLKcROtlnSf)同步，包内保留[完整条款与协议示例](references/published-contract.md)。

## 运行

使用 Python 3.10+ 和系统 FFmpeg。在独立 Python 环境中安装依赖后，从 skill 根目录运行：

```bash
python -m pip install -r scripts/requirements.txt
python -B scripts/check_lerobot.py /path/to/package --report /tmp/lerobot-check.json
```

检验新转换器输出时，显式使用 `--profile native_indexed_v2`，并通过 `--archive` 传入每个源 MCAP **episode 目录**（自动支持自包含目录与三级共享目录 `../_shared/devices.yaml` + `assets.devices_ref`，无 `sample_index.parquet`/`SampleTiming` 依赖）：

```bash
python -B scripts/check_lerobot.py /path/to/new-package --profile native_indexed_v2 \
  --archive /path/to/source-episode --report /tmp/new-package-check.json
```

转换完成后，上述命令自动运行 `SC-S7-001`：
- **直接转封装段（`mode=remux`，长边 ≤ 640 px）**：逐帧核对母 MCAP（`foxglove_msgs/msg/CompressedVideo`）的 H.264 VCL 字节、SPS/PPS、解码 YUV 平面、色彩标签（`colr(nclx)` == SPS/VUI == `devices.yaml`）及相对 PTS 偏差 ≤ 1 tick。
- **等比缩小段（`mode=resize_transcode`，长边 > 640 px）**：核对标准滤镜、目标尺寸公式、帧数、时间单调、色彩标签和无损坏帧（不要求单线程逐比特重放）。
- **独立 RGB 复核**：允许 FFmpeg 与 PyAV 之间 ≤ 2 的定点舍入码值容差。
- **发布包与存储友好**：全链路零自定义 ROS 消息；不强制在训练包内塞入 CI 校验报告、构建日志或额外 ROS 消息定义目录，也不强制检查 `0644/0755` POSIX 文件权限。

默认 `--phase published` 核对 `_SUCCESS`；对同挂载点暂存区准备发布的包可用 `--phase staging`。跨包 train/val/test 划分防泄漏校验使用 `--split-plan PLAN.jsonl`，格式见[检查范围与证据](references/evidence.md)。

## 解读结果

先看 `profile`、`phase`、`result` 和 `post_conversion`，再看 `rules` 中的规则、位置、异常数量和示例，以及 `metrics` 中的实际解码帧数、读取行数与母版对照数。退出码：`0` 通过，`1` 发现明确违规，`2` 证据或运行条件不足。报告写入包外文件，全程只读。
