# descfly 本机 UI 适配（2026-10-26）

工作副本：`/home/descfly/文档/ChatGPT/数据管线/convert_data_job-worker-ui`，分支 `auto-convert-transfer-ui`，基于 f5df024。

使用本副本独立 `.venv`，安装 conversion/training/test 依赖。执行 `scripts/prepare_descfly_gui.py --apply` 可初始化本机目录；已有设置时拒绝覆盖。实际设置为 outputs/gui/settings.json。只配置本机 Sharpa 的旧采集父目录和对应服务器原生目录；自动生成路径关闭，避免自动重定向。任务默认停用，不会因为打开界面就启动上传或删除；normal/speedup路径仍是上游默认场景，需要在界面确认。

旧服务 capture-convert-transfer.service 已正常停止并禁用开机自启，旧代码、台账和数据保留。旧台账262条原包处理已完成，两个第二批封存的LeRobot包未上传；旧队列不迁移进新UI，不通过更换路径或重置队列冒充接管完成。

GUI 地址 http://127.0.0.1:8765 。当前会话使用临时用户服务 convert-data-workflow-ui.service 运行，未配置开机自启。桌面“数据工作流”及应用菜单使用 scripts/start_gui.sh；重复启动会打开现有界面。

```bash
cd /home/descfly/文档/ChatGPT/数据管线/convert_data_job-worker-ui
./scripts/start_gui.sh
# 仅关闭当前UI服务，不代表停止已从界面启动的独立任务：
systemctl --user stop convert-data-workflow-ui.service
```

正式运行前，在GUI内确认本地输入、场景、四个远端路径和SSH账号，再测试连接、启用任务并保存，然后开始。2026-10-26 本机只读连接测试：两个默认账号都返回 Permission denied (publickey,password)。应在本机配置合适账号的SSH密钥/agent及服务器授权，不能在聊天发送私钥或密码。认证失败时不启动业务任务。

回归：GUI Python测试11项、UI记录展示Node测试2项、本机配置适配测试1项通过。HTTP/api/status返回200，任务stopped，旧服务inactive/disabled。没有迁移、重转或重传历史数据，没有访问机器人。
