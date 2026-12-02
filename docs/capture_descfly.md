# descfly 工作机独立后处理

本机配置 `configs/capture.descfly.yaml`；使用 Auto-convert-transfer-data 分支。
遥操源码无修改。遥操 GUI 的原包自动上传、自动删除关闭，功能保留；设置变更前的备份为 `outputs/capture-service/teleop-transfer-before-descfly.json`。请勿同时启用两套原包上传/删除。

- 输入：`/home/descfly/franka_teleop_data/bags/gello_sharpa_tactile/{A,B}/episode数字`。
- 原始服务器目标：`/home/descfly/company-remote-2/real/harvest-tomato/data/origin-rosbag/sharpa/{A,B}`。
- LeRobot服务器目标：`/home/descfly/company-remote-2/real/harvest-tomato/data/data-lerobot/sharpa/{A,B}`。
- 本地LeRobot批次：工程内 `outputs/capture-descfly/batches/sharpa/{A,B}`。
- 状态/台账：`outputs/capture-descfly/state/recordings.csv`、`recordings.json`、`queue.sqlite3`。

2026-10-21 按操作员要求重新接入全部现有A/B：保留队列和配置指纹，只将已持久化的历史跳过名单清空；从此现有及以后补入的所有A/B目录都会扫描，不以episode编号大小或递增顺序筛选。原始跳过名单和SQLite备份保存在 `outputs/manual-reclassification-20261021/`。纸张复选的84段已从D移动到A 68段/B 16段，原始状态、分类列表及逐段移动日志同样备份在该目录；仅撤销人工放弃状态，真实连续性失败记录不清除。A/B先完成稳定观察、输入体检、清洗、转换、来源及输出校验，安全加入本地批次后上传原包。远端逐文件SHA-256回读、完成凭据与本地台账落盘后才自动删除对应本地原包。C/D不处理、不删除。LeRobot按类别各自累积24小时，校验封存后上传；本地LeRobot批次保留。

服务独立于遥操、GUI和录制生命周期；开机自动启动、退出登录仍运行。未挂载SSHFS或上传失败时原包保留并等待恢复。Nice=15、idle I/O、CPU总配额200%，BLAS线程数1；资源限制不代表硬件满负载已验收。

```bash
cd /home/descfly/LTT/convert_data_job-worker
./scripts/capture_descfly_status.sh
journalctl --user -u capture-convert-transfer.service -f
systemctl --user stop capture-convert-transfer.service
systemctl --user start capture-convert-transfer.service
```

停止服务会等待当前工作收尾。服务已运行时不要再手动启动第二份；重复实例会被队列锁拒绝。若不使用常驻服务，可先停止它，再执行 `./scripts/capture_descfly_run.sh`，Ctrl-C正常收尾。`capture_descfly_service.sh`用于安装/启用常驻服务。不要在服务运行时切换分支或更换队列身份配置。

本配置固定监听上述输入路径；以后在GUI中更改保存父目录时，需另行调整后处理配置并按新队列部署，不会自动跟随GUI。正式远端目录可能由服务器另一个接收器监听；本服务不修改服务器服务。如果服务器也会自动转换同一原包，需要由服务器维护者关闭重叠路由或分开输入目标，以免重复转换。

## 2026-10-22 旧上传凭据迁移

24段原包远端仅多出旧GUI上传生成的 `.upload-receipt.json`。已核对其recording_id和哈希清单与当前队列一致，将旧凭据移至远端原包根目录 `.capture-legacy-receipts/legacy-receipt-recovery-20261022/`，本机副本和操作记录为 `outputs/legacy-receipt-recovery-20261022/`。原始数据文件未修改。保留队列/批次，将这24个上传冲突改回pending，由原有严格清单及逐文件SHA-256回读重新验证；不因旧凭据存在或旧凭据中的声明直接确认成功。GUI自动上传和自动删除均关闭；后续请保持关闭。
