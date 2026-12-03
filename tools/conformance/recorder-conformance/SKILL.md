---
name: recorder-conformance
description: 采集录制器（ROS 2 MCAP 录制程序）上线认证测试。新录制器上线，或录制器版本、编码策略、设备配置任一发生变化时，按最新《数据格式要求》引导执行默认必测场景 S1（保留 S2/S3/S4 为可选场景），运行只读检查脚本，产出认证报告。用户提到采集程序认证、录制器验收、新采集程序上线检查、recorder conformance 时使用。不用于日常逐条数据核验，也不检查 LeRobot 发布包。
---

# 录制器认证测试

## 这个 skill 做什么

认证的对象是**录制程序**，不是某一条数据。新录制器上线或关键配置变更前完整跑一次：

1. 按场景清单录制测试 episode，**默认仅必测正常录制（S1）**；跨分片（S2）、异常中断恢复（S3）、断连续录（S4）保留为可选检验场景，按需启用。
2. 对这些 episode 运行只读检查脚本，按最新《数据格式要求》逐项核对（支持三级共享归档与自包含交付、零自定义 ROS 消息、Foxglove 原生 `foxglove_msgs/msg/CompressedVideo`、MCAP 原生双时间，无 `SampleTiming` / `sample_index.parquet`）。
3. 产出认证报告。结论为 `certified` 的组合登记进“已认证录制器”清单。

## 认证对象（三元组）

| 项 | 内容 |
| --- | --- |
| 录制器 | `name`、`version`、`commit`（写入 `episode.json`） |
| 编码配置 | 码流客观属性（`libx264` 8-bit `yuv420p`、原生宽高、角色 CRF、闭合 GOP 30、无 B 帧、VUI 色彩四项非 `unspecified`、保留 x264 SEI；不锁死系统 FFmpeg 发行版构建后缀或 x264 内部算法指纹） |
| 设备配置 | `_shared/`（或包内 `configs/`）中登记的 `devices.yaml` 等配置文件及其 SHA-256 |

## 前置条件

- 规范原文：见 `references/spec.md`（与飞书《数据格式要求》同步）。
- 运行环境：先执行 `python scripts/preflight.py`，缺依赖时安装 `scripts/requirements.txt` 并准备 `ffprobe`。
- 测试设备：一套按生产配置启用的采集硬件。

## 流程

### 1. 确定认证目标

复制 `templates/certification_target.yaml`，填写录制器身份、配置文件 SHA-256、编码策略、事件词表和场景门限。计算文件哈希：

```bash
python scripts/run_checks.py hash <配置文件...>
```

### 2. 预检

```bash
python scripts/preflight.py
```

### 3. 逐场景执行

按 `references/scenarios.md` 完成默认必需场景 **S1**（若录制器启用了超长录分片、中断抢救或热插拔续录，可按需追加 **S2 / S3 / S4**），把 episode 目录和（可选的）人工操作时刻写入 `runs.yaml`（模板见 `templates/runs.yaml`）。

### 4. 运行检查

```bash
python scripts/run_checks.py check \
  --target certification_target.yaml \
  --runs runs.yaml \
  --out <报告输出目录>
```

输出目录须位于 episode 目录外，产物为 `report.json` 与 `report.md`。退出码：`0`（certified）、`1`（rejected）、`2`（incomplete）、`3`（输入错误）。

### 5. 解读报告与登记

- **结论只来自脚本**；必需场景有阻断级 `fail` → `rejected`；否则存在阻断级 `indeterminate` / 缺必需场景 / 未豁免场景 / `--only` 部分运行 → `incomplete`；其余 → `certified`。
- **只读**：绝不修改 episode 目录内任何文件。
- **自洽不等于准确**：时间检查只证明单调与 `stamp == publish_time` 自洽，不证明绝对时间准确。
- 只有 `certified` 才可由人工审批登记。

## 文件结构

```
recorder-conformance/
├── SKILL.md
├── references/
│   ├── spec.md               最新《数据格式要求》
│   ├── scenarios.md          场景操作步骤（默认必测 S1，保留可选 S2/S3/S4）
│   ├── checks.md             检查项清单与格式假设
│   └── report-format.md      报告结构
├── templates/
│   ├── certification_target.yaml   认证目标模板
│   └── runs.yaml                   运行登记模板
└── scripts/
    ├── requirements.txt      mcap、mcap-ros2-support、numpy、pyyaml
    ├── preflight.py
    ├── run_checks.py
    └── conformance/          MCAP 扫描、H.264/RVL/标准触觉消息解析与各组检查
```

MCAP 转换为 LeRobot v2.1 后，使用 `lerobot-conformance` 在发布包上核对母版与 MP4。
