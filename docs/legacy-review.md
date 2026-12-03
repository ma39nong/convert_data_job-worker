# 旧样本字段补全 GUI

在 `subtasks-data-convert` 分支独立启动。用于原始 Sharpa MCAP 样本的接管原因和整段评价补全，也可修改已有新样本标注。选择目录、选择样本和三路视频回看的交互沿用现有子任务 GUI。

## 安装与启动

在仓库根目录执行：

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[legacy-review]'
./scripts/start_legacy_review.sh
```

默认打开 `http://127.0.0.1:8772`。也可预先指定一个或多个目录：

```bash
./scripts/start_legacy_review.sh --root /data/dagger-data-early
# 指定缓存位置、端口，或在后台服务中关闭自动打开浏览器
./scripts/start_legacy_review.sh --root /data/dagger-data-early --cache /data-cache/legacy-review --port 8772 --no-browser
```

可选择单个样本、A/B/C/D 分类目录或包含新旧样本的父目录。程序会递归寻找同时具有 `episode.json` 和 MCAP 的目录，忽略共享资产和隐藏目录，搜索深度为八层。目录选择会记在缓存目录中。样本可按等级、已补全/待补全或路径筛选。

SFTP 数据先在系统文件管理器中连接服务器，再在 GUI 中填写挂载后的本地路径，或 `sftp://user@192.168.10.202/data/...`。工具读取已有 GNOME GVFS 挂载，不保存密码、不依赖固定训练服务器。其他系统可使用 SSHFS 或本机可访问的数据目录。

## 202 服务器运行，本地浏览器操作

工程目录为 `/home/user/LTT/convert_data_job-worker`。服务器直接使用 `/data/...` 路径读取 MCAP、生成预览并保存评价，本地通过 SSH 转发获取网页和视频，无需挂载 SFTP。目录选择器显示的是服务器文件系统。服务只监听服务器 `127.0.0.1:8772`。

首次安装（在服务器执行；要求 Python 3.11+ 或可用的 uv）：

```bash
cd /home/user/LTT/convert_data_job-worker
./scripts/setup_legacy_review.sh
```

在本地终端登录并启动（保持该终端打开，Ctrl+C 停止）：

```bash
ssh -t user@192.168.10.202 'cd /home/user/LTT/convert_data_job-worker && ./scripts/start_legacy_review_202.sh'
```

在另一个本地终端建立转发，并保持打开：

```bash
ssh -N -T -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -o ServerAliveCountMax=3 \
  -L 127.0.0.1:8772:127.0.0.1:8772 user@192.168.10.202
```

本地浏览器打开 `http://127.0.0.1:8772`。两端使用相同端口，以匹配请求校验。如果端口已占用，先退出原来的本地 GUI/隧道；需要更换端口时，服务启动添加 `--port 8773`，并将转发命令中的两个 `8772` 都改为 `8773`。

也可用同一条命令启动或回到服务器的 tmux 会话，断开终端后服务继续运行：

```bash
ssh -t user@192.168.10.202 'tmux new-session -A -s legacy-review -c /home/user/LTT/convert_data_job-worker ./scripts/start_legacy_review_202.sh'
```

按 Ctrl+B 再按 D 离开会话；返回后 Ctrl+C 停止程序。预览缓存默认保存在工程的 `runtime/legacy-review-cache`，重启可复用；首次打开未缓存样本仍需读取原始文件。设置 `LEGACY_REVIEW_DATA_ROOT`、`LEGACY_REVIEW_CACHE` 可替换服务器启动脚本的默认目录。

本次部署已经安装运行环境，并在服务器 `runtime/wheels` 保存了 Python 3.11 / Linux x86_64 的依赖安装包。需要在现有环境重新安装时，可在服务器工程目录离线执行：

```bash
runtime/bin/uv pip install --offline --no-index --find-links runtime/wheels \
  --python .venv/bin/python -e '.[legacy-review,test]'
```

## 回看与标注

1. 选择文件夹，再打开左侧样本。首次读取会校验原包哈希、提取三路 H264 预览并逐帧验证解码和时间戳；多 GB 样本需要等待。进度显示在页面中。
2. 预览使用原采集时间，不将 20 Hz 主相机和 30 Hz 腕部相机强制当成同一帧率。三路使用同一时间轴，并校正超过 0.1 秒的播放漂移。
3. 时间轴显示完整接管区间，包括接管内保持与恢复等待。点击区间或“跳到该段”定位，下方每次接管各有一个原因下拉框。接管次数以真实 `human_start` 为准。
4. 选择整段任务结果。失败、安全停止或超时会显示整段失败原因；其他结果保存时清除过时的整段失败编码。结果与原因选项沿用采集器 `operator_review.py`；新样本优先使用其归档原因登记表。
5. 点击“保存到原样本”。切换样本时如有修改，可保存、放弃或取消切换。重新打开会回显已保存内容。

快捷键：

| 操作 | 按键 |
| --- | --- |
| 播放 / 暂停 | 空格 |
| 按主相机真实时间戳逐帧 | 左 / 右方向键 |
| 快退 / 快进 5 秒 | Shift + 左 / 右方向键 |
| 保存 | Ctrl + S / ⌘ + S |

也可使用按钮、0.5/1/2 倍速和进度条拖动。填写下拉框时方向键正常选择选项。

## 保存范围

“保存到原样本”直接替换 `episode.json`、`manifest.json`、`checksums.sha256`。原包另有独立 `data_quality.json` 时会同步。保存评价不生成备份或另一个样本包，原始 MCAP、相机/关节流、话题清单和流统计保持原样。

同步内容包括顶层标注、`quality.annotation`、`quality.operator_review`、修订号与历史、真实接管索引及原因登记表引用。旧 D 按用户确认统一为新版“无效”，保存为 `unknown / invalid`；A/B/C 等级保留。原执行停止原因保留在 `execution_stop_reason`，原执行错误、采集器提交、UID、模型来源和备注保留。

轮次、场景和操作员不提供编辑入口。已有值保留，未知值保持 null 或空值；缺少任务背景时沿用采集器的 `NEEDS_TASK_SETUP` 状态。补完人工评价不代表通过完整训练转换验收。

优先复用原包已归档原因登记表。旧包没有引用时，在父目录的 `_shared/task-cards` 寻找相同的登记表；若不存在，保存时只新增一个共享、按内容哈希寻址的原因登记表，以保证标注可独立读取。这不是新样本包。视频预览与缓存锁文件位于 `--cache` 指定目录，不写进原样本；修改评价后可继续复用视频缓存。加载已有预览缓存时不重新读取原始 MCAP；本 GUI 不检测、跳过或裁剪静止段。

保存前会核对加载版本和原始 MCAP 的文件签名，防止覆盖其他窗口刚保存的评价。保存后验证元数据、manifest 和校验和；发生可捕获的写入错误时，从内存恢复已替换的元数据。多个文件无法在断电时组成单个文件系统原子事务；此时重新打开的校验会报告不一致，不会悄悄当成有效包。

最后一段缺少 `human_end` 时显示“未闭合”，视觉延伸到样本末尾，保存不伪造结束事件，也不允许标为“任务完成”。重复编号、嵌套、错配或已保存索引与原事件冲突会阻止保存并显示诊断。旧资产相对路径失效、模型来源迁移及其他转换功能不在本工具内修改。

移动样本时，参见 [样本移动说明](样本移动说明.md)，按新位置修正资源引用并同步 manifest 和校验和。

## 验证

```bash
.venv/bin/python -m pip install -e '.[legacy-review,test]'
.venv/bin/python -m pytest tests/test_legacy_review.py -q
```

测试生成可解码的三路异频 H264 MCAP，验证原始时间轴、接管配对、各任务结果、原位保存回读、原始数据不变、校验和、版本冲突和写入失败恢复。可选安装 `playwright` 后，测试会使用 `/usr/bin/google-chrome` 实测三路播放、键盘、下拉框、未保存切换和保存重开；可通过 `LEGACY_REVIEW_TEST_CHROME` 指定其他 Chromium 可执行文件。
