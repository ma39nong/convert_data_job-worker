# 报告格式

`run_checks.py check` 在输出目录生成 `report.json`（机器可读，登记以此为准）与 `report.md`（人类摘要）。

## 结论规则

1. 只统计 `counts_toward_verdict=true` 的结果（必需场景中的阻断级检查）。可选场景（默认 `S2/S3/S4`）与建议级检查（如 `DP-002`）照常列出，但不影响结论。
2. 存在任一计入结论的 `fail` → `rejected`（退出码 `1`）。
3. 否则，存在必需场景缺失、必需运行未执行阻断检查、移除默认必需场景（`S1`）未填豁免理由、任一计入结论的 `indeterminate` 或 `--only` 部分运行 → `incomplete`（退出码 `2`）。
4. 否则 → `certified`（退出码 `0`）。

## 登记记录（由人工审批填写）

```yaml
recorder: {name, version, commit}
config_files: [{path, sha256}]
spec_version: "2.0"
report_sha256: "..."
approved_by: "..."
approved_at_utc: "..."
waivers: []
```
