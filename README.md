# 番茄采摘粗细阶段标注 UI

本分支 `subtasks-data-convert` 用于 **LeRobot 视频预标注、人工审核和阶段 JSON 交付**。使用者可以在同步视频中调整粗阶段边界，把采摘阶段细分为逐颗摘取周期，并将审核后的 normal 标注映射到同源 speedup。

```text
已有 LeRobot 数据 → 校验并导入 → 生成粗草稿 → 人工审核粗阶段
                                         ↓
              生成逐颗细草稿 → 人工审核细阶段 → 导出 JSON
                                         ↓
                         同源 normal → speedup 映射与导出
```

**模型生成完成不等于人工审核完成；本地校准也不等于自动审核通过。**

## 1. 选对分支和工具

| 要做的事 | 分支与入口 |
| --- | --- |
| 视频分段、逐颗标注、人工审核、标注导出 | 本分支 `subtasks-data-convert`，`scripts/start_subtasks.sh`，默认端口 **8766** |
| 旧 MCAP 接管原因与整段评价补全 | 本分支 `subtasks-data-convert`，`scripts/start_legacy_review.sh`，默认端口 **8772**，[使用说明](docs/legacy-review.md) |
| 原三路 RGB 增加主视角局部 ROI，生成四路数据包 | [`roi-four-view`](https://github.com/ma39nong/convert_data_job-worker/tree/roi-four-view)，[ROI 生成说明](https://github.com/ma39nong/convert_data_job-worker/blob/roi-four-view/docs/roi-four-view.md) |
| 采集数据清洗、LeRobot 转换、服务器上传控制台 | `auto-convert-transfer-ui`，[工作站 GUI 说明](docs/gui.md) |
| 原始清洗和转换命令行流程 | [`main`](https://github.com/ma39nong/convert_data_job-worker/tree/main) |

四路数据中的 `interaction` 是从主视频裁出的局部放大画面，与主视频属于同一时刻、同一视角。**导入标注 UI 不会自动把三路生成四路**；需要先在 ROI 流程中完成生成、复核和发布。

同一个工程正在运行服务时，不要直接切换分支或覆盖运行源码。先停止对应任务并等待收尾，保留未提交修改后再操作。下面的克隆命令供新部署使用，不要求已有工作站重新克隆或新建工作副本。

## 2. 安装和启动

### 环境要求

- Linux、Python **3.11 或更新版本**，支持播放 MP4 的浏览器。
- 本地已有 LeRobot v2.1 数据，或者能通过 SSH 读取数据服务器。
- 服务器导入和导出需要本机 `ssh`、`rsync`，远端需要 Python 3、rsync 和相应目录权限。
- 模型预标注需要对应 API 凭据；已有标注的人工查看和编辑不依赖模型 API。

### 首次安装

```bash
git clone --branch subtasks-data-convert https://github.com/ma39nong/convert_data_job-worker.git
cd convert_data_job-worker
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[annotation]'
```

### 从本地数据启动

将下面的 `/absolute/path/to/lerobot` 替换为实际数据集或其父目录：

```bash
./scripts/start_subtasks.sh \
  --root /absolute/path/to/lerobot \
  --output outputs/subtasks/review \
  --port 8766 \
  --no-browser
```

浏览器打开 **http://127.0.0.1:8766/**。`--no-browser` 只是不自动打开浏览器，不影响服务。

- `--root` 可以重复传入，用来登记多个本地数据根。
- `--output` 保存审核工作区、队列、历史和模型证据，必须与输入根分离，不能互相包含。
- 同一个输出目录只能由一个服务进程占用。重启时沿用原来的 `--root` 和 `--output`，不要随意更换已登记缓存的绝对路径。
- 启动网页不会自动开始模型处理、导出或训练。终端按 `Ctrl+C` 正常关闭服务；有任务时先通过页面停止处理并等待当前请求结束。

### 仅从服务器导入的新工作区

没有本地数据时，可以先登记一个空的输入目录，再在 UI 中导入：

```bash
mkdir -p outputs/subtasks/input
./scripts/start_subtasks.sh \
  --root outputs/subtasks/input \
  --output outputs/subtasks/review \
  --no-browser
```

已有团队审核工作区请使用维护者提供的启动命令，不要用空工作区替代它；页面中看不到旧结果通常意味着启动到了另一份输出目录。

## 3. 配置服务器与模型

### 数据服务器：SSH 别名 `28`

当前网页导入器使用本机 SSH 别名 **`28`**，可浏览范围为 `/mnt/data/train_platform/datasets`。这里的 `28` 是 SSH 别名，不是要求所有服务器使用端口 28。

在实际运行 UI 的账号下配置已有的 SSH 密钥和 `~/.ssh/config`，例如：

```sshconfig
Host 28
    HostName <实际服务器地址>
    User <实际登录账号>
    Port <实际SSH端口>
    IdentityFile ~/.ssh/<实际私钥文件名>
```

先核实服务器主机指纹，再验证非交互连接：

```bash
ssh -o BatchMode=yes 28 'python3 --version'
ssh -o BatchMode=yes 28 'rsync --version'
```

账号需能读取源 metadata、Parquet 和视频；导出时还需对目标标注目录有写权限。多人共享目录由数据生产端保持正确共享组和目录继承权限。不要把私钥或 API key 放进仓库。

### 豆包

服务从环境变量 `ARK_API_KEY` 读取密钥。在启动 UI 的终端中输入后，再运行启动命令：

```bash
read -r -s -p 'ARK API Key: ' ARK_API_KEY
printf '\n'
export ARK_API_KEY
```

也支持 `--doubao-key-source /absolute/path/to/existing_config.py`，只读取指定文件中的 `DEFAULT_ARK_API_KEY` 字面量，不执行该文件。新用户优先使用环境变量。

### Qwen

新用户可直接点击页面右上角 **“Qwen API 配置”**，粘贴 API Key，再点 **“保存配置”**。配置立即生效，无需重启，也不必手动创建文件。已有密钥不回显，输入框会在保存或关闭窗口后清空，不写入浏览器存储、日志、标注结果或 Git。保存仅检查输入格式，不发送模型请求，不验证额度或产生推理费用；实际接口鉴权错误会在标注时提示。

密钥保存到运行服务的电脑当前系统用户的私有文件（权限 `600`）。同一电脑、同一系统用户下重启 UI 后仍可用；换电脑或系统用户需要重新配置。处理队列进行时不能更换密钥。

当前 Qwen 实现读取本机文件：

```text
~/.config/qwen-recognition-test/token-plan.key
```

可用以下方式输入并保存密钥，避免将密钥明文写进命令历史：

```bash
install -d -m 700 ~/.config/qwen-recognition-test
read -r -s -p 'Qwen API Key: ' TASK_QWEN_KEY
printf '\n'
(umask 077; printf '%s\n' "$TASK_QWEN_KEY" > ~/.config/qwen-recognition-test/token-plan.key)
unset TASK_QWEN_KEY
```

当前模型为 `qwen3.8-flash`，接口地址固定在 [qwen.py](src/convest/subtasks/qwen.py) 中，使用该实现指定的 Token Plan 兼容接口。它不是可任意填写供应商地址的通用配置页；其他服务的 API key 不一定能直接使用。Qwen 当前用于“无放回摘一串”的粗标注和逐颗细标注。

模型请求可能收费。新模型批次会在首轮结束后持续重试失败项；成功项和已人工保存项跳过。凭据或来源错误会提示处理。点击“停止处理”后不再发起新请求，已经发送的请求仍需收尾。

## 4. 导入数据，核对当前处理范围

1. 点击右上角 **“＋ 导入28目录”**，浏览至实际 LeRobot 包，选择需要的片段或包。
2. normal 与 speedup 都需要映射时，分别导入对应版本。工具校验来源文件 SHA，并按录制 ID、起止时间寻找唯一同源配对，不按相同 episode 编号猜配对。
3. 选择任务分栏，再选择 `normal 标注` 或 `speedup 映射结果`。
4. 点击一个目录卡片，只查看本包；点击“全部 normal 目录”查看本栏全部包。

典型四路数据位置：

```text
/mnt/data/train_platform/datasets/tomato_sharpa/
├── normal/full-block-more/subtask-roi/{A,B}/<数据包>/
└── speedup/full-block-more/subtask-roi/{A,B}/<数据包>/
```

四个视频面板是主视频、腕部视频 1、腕部视频 2、主视频局部放大。四路需与源帧同步，不能用补黑帧或拉伸时长掩盖缺帧。

同源旧三路和新四路版本不会重复算作两条新录制：完整四路版本导入后，旧三路默认隐藏，历史审核结果仍保留。**页面条数表示当前工作区、分栏和版本中已导入的有效数据，不是整个服务器的总数。** 原目录新上传了三路包，不代表它已出现在四路 ROI 目录或标注 UI。

## 5. 先完成粗阶段审核

### 两种任务分栏

- **有放回摘一串**：拿起 → 采摘 → 中途放回 → 盘面调整 → 再拿起 → 继续采摘 → 最终放回，通常七段。
- **无放回摘一串**：拿起 → 采摘 → 右手持串调整 → 继续采摘 → 最终放回，通常五段。

粗动作类别只有四种，重复阶段复用同一标签：

| 类别编号 | 标签 | 含义 |
| --- | --- | --- |
| 1 | `pickup` | 右手拿起番茄串并送到中间 |
| 2 | `harvest` | 左手采摘并向左侧果盘投放 |
| 3 | `adjust` | 右手调整番茄串的位置和朝向 |
| 4 | `return` | 右手将持有的对象放回右侧盘 |

因此无放回五段的类别序列是 **1 → 2 → 3 → 2 → 4**。类别编号不是第几段，也不要求最终放回的一定是空杆。

### 操作顺序

1. 在“标注模型”选择豆包或 Qwen，在“处理方式”选择粗阶段。
2. 可先对当前条生成草稿，检查合适后再用“本包粗阶段处理”或“本栏粗阶段排队”。本栏范围覆盖当前任务分栏的全部 normal，不限当前目录卡。
3. 结合视频播放、逐帧按钮和帧号定位，调整边界、标签；必要时拆分或合并。
4. 看完本条全部粗阶段后，点击 **“审核通过并保存导出粗阶段”**。

无放回任务的四处交界重点：右手持串静止后，左手开始靠拢进入采摘；一轮最后一颗投放完成、左手静止后，右手开始调整进入调整段；右手调整后静止、左手从果盘开始回程进入第二轮采摘；第二轮投放完成后，右手开始向右盘回程进入放回段。静止等待归入运动开始前的阶段。

粗边界修改可能联动页面中的细阶段范围；粗、细仍分别保存。如果已有细阶段，应再次核对受影响的细范围。

## 6. 再生成和审核逐颗细阶段

**先人工审核并保存五阶段粗标注，再处理无放回任务的逐颗细标注。**

拿起、调整、最终放回沿用粗范围；只细分两个 `harvest` 段：

- 每轮首个周期从人工粗阶段起点开始，最后一个周期结束于人工粗阶段终点。
- 中间以一次投放完成为分界。允许少量偏右，不能仍持果或尚在下落时提前切到下一颗。
- 一个周期可包含多次靠近、抓取失败、打滑和同颗掉落后重抓，不按每次尝试拆段。
- 碗边掉出等明确投放过程仍可保留为一个采摘周期；“周期完成”不等于“成功入盘”。
- 不按预期颗数强拆，也不能把两次独立投放合成一段。

每颗使用相同 prompt，不把“第几颗”写进策略指令；周期顺序由分段序号表示：

> Left hand picks one tomato and places it in the left tray while right hand holds the truss steady

### 三种细阶段操作怎样选

| 操作 | 用途 | 是否调用模型 API |
| --- | --- | --- |
| Qwen 细阶段生成／重新生成当前细阶段草稿 | 读取完整主视频，提出逐颗周期草稿；粗范围受已审核结果约束 | 是；缓存可复用，失败重试可能再次收费 |
| “细阶段本地校验” | 检查左臂与手指运动候选，提供定位提示；不自动改边界 | 否 |
| “细阶段学习校准当前条”／“本包细阶段本地学习校准”／“本栏细阶段本地学习校准” | 使用人工参考学习的关节和左腕画面模型，生成或替换未保存细草稿 | 否 |

### 先做参考样本，再处理后续数据

细阶段上方的 **“细标注用途”** 提供两个明确入口，仅在无放回 normal 的 Qwen 细标注模式显示：

| 用途 | 什么时候用 | 是否需要已有本地校准模型 |
| --- | --- | --- |
| 普通 Qwen · 制作参考样本 | 新任务适配后，或同任务尚无可用校准模型时，先试做少量细草稿 | 不需要；仍要求先人工审核保存粗阶段 |
| Qwen＋本地校准 · 处理后续数据 | 已有匹配的本地模型，用于后续数据，默认选择 | 需要；缺失或不兼容会在收费请求前报错 |

推荐顺序：**Qwen 生成少量粗/细草稿 → 人工逐段修正并审核保存 → 选取人工参考及独立验证样本 → 训练、验证本地校准模型 → 使用匹配模型处理后续数据 → 人工审核。** 粗阶段仍须先审核保存，随后才生成细草稿。Qwen 输出不能未经人工修正就当作正确样本训练，否则会将漏颗、早切等错误学入模型。

“普通 Qwen”不加载、不自动套用本地学习模型，只生成待审核细草稿；仍使用现行番茄提示词与分界校验，不代表已支持其他任务。**点击审核保存只是积累参考样本，不会自动训练或更新模型。** 本地模型的训练、独立验证和版本发布需另行执行；目前 UI 没有“保存后自动学习”或通用训练按钮。

“Qwen＋本地校准”使用“已审核粗范围 → Qwen 草稿 → 本地学习校准 → 人工审核”流程。已有同源、同粗范围的有效 Qwen 草稿可直接校准；重复点击不会再次请求 Qwen。只想校准已有草稿时，也可使用独立的“细阶段学习校准”按钮，不调用 API。已人工保存的粗细结果始终保留；改选用途不会把已校准草稿降级成原始稿。用途只作用于下一次启动的批次，会随队列持久保存，浏览器刷新或后台恢复不会更换已运行批次的用途。

### 在新电脑安装本地校准模型

模型权重通过 [GitHub Releases：番茄细阶段校准模型 v1](https://github.com/ma39nong/convert_data_job-worker/releases/tag/tomato-fine-calibration-v1) 分发，不进入源码 Git 历史。

- [下载模型包 tomato-fine-calibration-v1.zip](https://github.com/ma39nong/convert_data_job-worker/releases/download/tomato-fine-calibration-v1/tomato-fine-calibration-v1.zip)
- [下载 SHA256SUMS 校验清单](https://github.com/ma39nong/convert_data_job-worker/releases/download/tomato-fine-calibration-v1/SHA256SUMS)
- [查看模型说明及适用范围](https://github.com/ma39nong/convert_data_job-worker/releases/download/tomato-fine-calibration-v1/MODEL_CARD.txt)

在同一目录保存压缩包、`MODEL_CARD.txt` 和 `SHA256SUMS`，执行 `sha256sum -c SHA256SUMS` 检查下载完整性。解压后应有 `current.json`、6个 `.npz` 和模型说明；不要把整个 ZIP 当作模型目录，也不要只复制 JSON。只克隆仓库不足以启用校准。使用本模型请检出 `subtasks-data-convert` 分支，`main` 分支的转换工具不等同于标注 UI。

将模型包放入 `<output>/fine-learned-models/`，或在启动服务前指定独立位置：

```bash
export SUBTASKS_FINE_MODEL_DIR=/absolute/path/to/fine-release-model
./scripts/start_subtasks.sh --root /absolute/path/to/lerobot --output outputs/subtasks/review --no-browser
```

新版清单以模型包目录为基准引用权重，搬到另一台电脑不需要手改路径或 SHA。加载时校验每个权重的 SHA，且不执行模型文件内的 Python 代码。旧版绝对路径清单可通过以下命令导出为可迁移包：

```bash
.venv/bin/python -m convest.subtasks.fine_learned \
  --output /absolute/path/to/existing-review \
  --reference /absolute/path/to/matching-lerobot \
  --destination /absolute/path/to/new-fine-release-model
```

`--reference` 必须使用与原模型匹配的无放回采摘参考包；目标目录应尚不存在。导出仅包含数值模型、参数、版本、结构约定和 SHA 清单，不包含视频、人工标注或 API 凭据。不要用不匹配的参考包重新定义模型适用范围。

新包和新电脑按 LeRobot 版本、机器人类型、30fps、关节名称及顺序、相机名称/尺寸/帧率及无放回任务类型检查，不再逐个登记本机缓存目录。界面显示不兼容原因或“结构兼容”。**结构兼容不能证明相机安装位置和场景相同，也不保证标注精度**；更换机器人设备、相机位置或左右腕视角后，应先试标并人工复核，再批量处理。原有人工保存结果始终保留。

### 更换采摘对象或其他任务时怎么办

**本仓库当前这套标注流程专用于番茄，尚未实现通用任务切换。** 上述 Release 是番茄逐颗投放分界的校准模型，不是通用视频模型。不能把其他任务放进番茄目录、修改清单或只替换任务名称来套用它。相同机器人和相机规格也不能证明不同任务适用。

新任务应单独建立任务定义和模型版本：

1. 定义粗/细标签、各段英文 prompt、动作完成条件及分界规则。例如番茄的“投放入盘后切段”不能直接用于拧螺丝或搬箱子。
2. 适配任务对应的提示词、标签词表、解析/校验和 UI 文案。当前 Qwen 粗细提示词与五阶段约束均为番茄规则，不能仅上传新视频。
3. 新任务提示词、词表和校验适配完成后，先用“普通 Qwen · 制作参考样本”生成少量草稿，不套用番茄校准；人工逐段修正、审核保存，再选取参考与独立验证样本。这一入口解决无本地模型时的试标起步，不是通用任务切换功能。
4. 若仍需要本地自动校准，按新任务的动作/视频特征训练并验证独立模型，再发布新的模型包与适用范围。不能仅换参考包重新导出旧番茄权重来代替训练。
5. 新任务使用独立审核工作区、模型目录与 Release，保留番茄任务现有标注和模型。先小批审核确认边界质量，再扩大处理范围。

可复用本工程的视频显示、来源校验、审核保存和导出框架；任务标签、边界判据、模型输入特征和后处理逻辑需要逐项核对。更换电脑主要是部署问题，更换任务则需要任务适配和重新验证。

本地学习会保留被替换草稿的历史；模型分歧仍需结合视频判断。看完全部细段后，点击 **“审核通过并保存导出细阶段”**。不要为了消除提示而直接确认没看过的片段。

“清除当前 Qwen 细草稿”只归档当前未保存细草稿，保留粗阶段和已保存人工细阶段；它不会自动重新生成。需要重做时，清除后再显式选择生成方式。

## 7. 保存、导出和 speedup 同步

### 保存导出按钮实际做什么

“审核通过并保存导出粗阶段／细阶段”会确认当前这一层全部分段，先保存本机审核版本，再导出到 28 原数据包。**只有已完整看过当前层后才点击。** 一层操作不会替另一层自动确认。

服务器 JSON 使用固定文件名：

```text
<dataset>/annotations/subtasks/coarse/episode_000000.json
<dataset>/annotations/subtasks/fine/episode_000000.json
```

同一条、同一层修改后再次导出，会更新同名 JSON；不会靠改文件名产生第二份当前结果。本机审核版本和草稿历史另行保留。若“保存成功、导出失败”，本机审核结果仍在，应修复连接或权限后补导出，不能把保存提示当成上传成功。直接加载的本地数据不适用上传28的一键按钮：完整审核后可用 `Ctrl/Cmd+S` 保存当前层，再通过单独导出入口选择本机目录或浏览器下载。快捷保存同样会确认当前层全部分段，不要把它当成未审核草稿的暂存。

### normal → speedup

normal 审核保存成功后，可在对应面板映射粗／细层；映射依据实际源帧关系，不按视频时长比例缩放。

**“本栏一键同步并确认 speedup”作用于当前任务分栏全部已审核 normal**：先确保 normal 导出成功，再为尚未映射的层做同源映射并导出。它不会确认未审核 normal，也不调用识别模型。已有映射或 speedup 保存结果会跳过，包括已过期的映射；需要替换时到对应条目使用单层映射操作并核对更新来源，旧结果保留历史。

同步在后台执行，可以继续审核其他视频；查看顶部完成数、跳过数和失败明细。粗、细分层判断，不应把跳过条数直接当作缺数据。

### JSON 和训练副本的区别

- **阶段标注 JSON**：记录帧区间、动作标签、英文 prompt、审核状态及来源哈希，不复制视频或动作数据。
- **带阶段任务文本的 LeRobot 训练副本**：在独立目录生成单 episode 的 LeRobot 数据及所选任务文本，不修改原包；多条汇总、训练配置和部署仍需另行处理。

把 JSON 放到服务器不会让普通训练加载器自动读取阶段；训练端必须明确接入阶段区间和 prompt 选择逻辑。使用整串总指令与按阶段切换指令是不同训练方案，不能仅凭成功导出就认为阶段 Agent 或机器人策略已经训练完成。

## 8. 异常数据与常见问题

| 现象 | 处理 |
| --- | --- |
| 显示“已有草稿可直接审核”，开始处理按钮灰色 | 先查看草稿。表示已有自动结果，不表示你已审核保存；不要为重新排队而删除人工结果。 |
| 切换粗／细后按钮看着相似 | 整理本包是共用功能；排队按钮会明确显示粗／细阶段。专属校准、细草稿清除和说明随模式切换。旧页面先保存编辑再刷新。 |
| 处理方式选了细阶段但不能生成 | 检查五阶段粗标注是否已人工保存、当前是否 normal、模型是否可用、是否已有细保存或有效草稿。 |
| 粗阶段修改后细草稿过期 | 先保存粗阶段，再核查受影响细范围；按需重生成未保存细稿，不能把旧绑定结果直接当作新结果。 |
| 细阶段漏颗、提前分界或模型意见不一致 | 在主视频和腕部查看完整抓取—投放过程，再看候选附近连续原帧；运动峰值和模型置信度不能证明投放完成。 |
| JSON 读取 `Permission denied` | 核对实际 SSH 账号、目录进入权限、文件所属组及组读写权限，由所有者或管理员修复。不要改标注内容绕过权限问题。 |
| 加载器拒绝 `reviewed` 或 `inherited` | 用正式审核保存和导出流程生成结果，并核对加载器契约；不要手填审核字段把机器草稿伪装成人工审核。 |
| 刷新后审核结果不见了 | 核对启动的 `--output`、数据绝对路径和当前分栏／目录／normal 或 speedup 视图。 |
| 端口占用或输出目录已锁定 | 找到原服务，复用或正常关闭它，不同时启动第二个进程写同一审核工作区。 |

“剔除到 C”针对整条录制及其同源版本，不是删除一个小阶段。登记剔除后，“整理本包 · 连续编号”才会执行实体归档和配对重编号；先检查预览范围，整理会操作服务器数据包并保留备份。它不会自动将未审核标注改为审核通过。

常用快捷键：空格播放／暂停，左右方向键逐帧，`M` 拆分，`Ctrl/Cmd+S` 审核并保存当前层，`Ctrl/Cmd+Z` 撤销，`Ctrl/Cmd+Shift+Z` 重做。切换片段或刷新会清空当前页面撤销历史；未保存编辑不会因页面关闭而自动保存。

## 9. 交接工作区与继续维护

```text
<output>/
├── annotations/                     # 原标注及来源记录
├── workspace/stages/<episode-id>/   # 已保存 coarse.json / fine.json
├── workspace/history/              # 已保存版本历史
├── workspace/coarse-proposals/     # 未保存粗草稿
├── workspace/fine-proposals/       # 未保存细草稿
├── workspace/fine-proposal-history/# 被替换或清除的细草稿
├── workspace/queue.json            # 持久队列状态
├── fine-learned-models/             # 可迁移本地学习模型及结构约定
└── fine-learned-features/           # 可重建的本地特征缓存
```

从服务器导入的数据缓存位于输出目录旁的 `<output-name>-imports/`。API 请求与响应、源视频证据及批次记录也保存在输出树中。交接机器时需要一起保留审核工作区、对应数据／缓存、外置模型和启动参数；Git 仓库本身不包含这些实际审核产物。模型包可按上述方法迁移；原审核工作区和数据缓存的迁移仍须通过来源核验，不能直接改标注 JSON 的来源或哈希字段。

详细实现、历史约定和接口见 [阶段标注说明](docs/subtasks.md)；该文档包含历史变更记录，日常使用优先按本 README 的操作流程执行。当前 UI、标签和后端规则分别位于：

- [前端界面与按钮](src/convest/subtasks/static/app.js)
- [服务启动与 HTTP 接口](src/convest/subtasks/server.py)
- [动作标签与英文 prompt](src/convest/subtasks/vocabulary.py)
- [Qwen 粗阶段提示词](src/convest/subtasks/qwen_prompt.txt)
- [Qwen 单颗细阶段提示词](src/convest/subtasks/qwen_fine_prompt.txt)
- [本地学习细阶段校准](src/convest/subtasks/fine_learned.py)

修改服务代码前先等任务收尾；不要在运行中的 checkout 直接切分支、覆盖源码或把输出数据、模型权重和凭据提交到 Git。
