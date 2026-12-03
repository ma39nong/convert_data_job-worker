# Native 格式核验兼容修复

用户提供的两个 ZIP 及 `recorder-conformance/`、`lerobot-conformance/` 原文和脚本
保持原样；来源 SHA 见 `provenance.json`。本工程不把兼容修复结果标为
“未修改上游核验器通过”。

`convest.dagger.native_audit` 从上游脚本生成临时副本，只作以下两处修复：

1. 相机身份读取支持原始 `devices.yaml` 已记录的 `serial_number` / `serial`。
   已有 `sensor_id` / `camera_id` 仍优先使用，序列号比较也读取同一别名。
   不从角色或目录名猜 ID，不回写原包；身份、序列号、角色不匹配仍失败。
2. 子段时间范围约束参考行，最近邻帧在同一原包、相机、媒体段的完整原生
   帧表内查找。保留等距取早、半周期容差、来源身份、真实 PTS、前置 IDR、
   最大偏差等原检查。没有扩大容差，也不额外剔除有效边界行。

相机身份解析位于 `src/convest/dagger/native_identity.py`，导出器和修复版核验器
共用。每次兼容核验在报告旁保存 `.provenance.json`，包括上游/修复后脚本 SHA、
逐行 diff、规范 SHA、输入 manifest SHA、原包 manifest 与快照、运行环境，
并明确 `unmodified_upstream=false`。

编码配置状态不是人工审批。若独立完整核验已实测全部视频的编码、色彩、
原包媒体对应和覆盖均通过，`native_codec_evidence.record` 可将该**限定范围**的
结果绑定到当前未变化的 manifest 和视频 SHA，保存 `processing/codec_compliance.json`
后重新封装 manifest。整体报告其他项不通过不被隐藏；该证据明确不代表发布认证
或人工批准。未完成或不匹配的证据不能标为配置通过。

对一份新的本地试包，先使用原版 `check_lerobot.py --phase staging` 完整核验并
保存输入 manifest 的 SHA 绑定，再执行：

```bash
PYTHONPATH=src python -m convest.dagger.native_audit /path/to/local/dataset \
  --archive /path/to/raw/episode \
  --codec-report /path/to/upstream-report.json \
  --codec-binding /path/to/input-binding.json \
  --report /path/to/compat-report.json
```

多条原包重复 `--archive`。输入绑定 JSON 包含 `package`（绝对路径）、
`manifest_sha256`（原版核验前的 `meta/platform_manifest.json` SHA256）。
报告使用新的、位于数据包外的路径。沿用上一轮已验证的 PyAV 17 隔离核验环境；
不更改工作机运行服务的 Python 环境。

这是本地 staging 核验流程，不上传、不删除原包、不生成 `_SUCCESS`，也不自动
替换普通 GUI 的转换或训练流程。原版报告和兼容修复版报告必须分别保留。
