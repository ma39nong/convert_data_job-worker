# 三路 RGB → 四路 ROI

本仓库 `roi-four-view` 分支统一维护 `convest.roi`：定位、稳定裁剪、可选轻度清晰化和四路LeRobot增量发布。迁移来源为 tomato-openpi 的 `5b5c350`，文件SHA见 `configs/roi_four_view_migration.json`，移植代码沿用包内 Apache-2.0 LICENSE。不再导入openpi或训练仓库的scripts。

## 范围和依赖

当前支持 `{normal,speedup}/full-block-more/{A,B}/<dataset>/` 中的Sharpa番茄LeRobot v2.1包。原三路 `observation.images.cam0/cam1/cam2` 和state/action不变，新增 `observation.images.interaction`。使用640×400当前cam0图像，180～300像素局部窗口，输出224×224，不使用深度。前后帧仅帮助离线坐标插值和平滑，输出始终裁剪当前帧；不代表在线因果定位验收或复现FoveaVLA自动注意力性能。

```bash
python -m pip install -e '.[roi]'
python -m convest.roi --help
# 等价安装入口：roi-four-view --help
```

Torch/Torchvision应使用适合目标CUDA/CPU的匹配构建。权重不进Git、不自动下载。`--model`为修复模型目录，包含model.pt与receipt.json；基础模型默认从收据parent_model_root读取，相对路径相对修复模型目录解析，亦可用 `--primary-model` 指定。基础权重SHA必须匹配parent_model_sha256，原有类别、模型结构及完成收据门槛保持。移植不改变识别、框选和平滑算法。

## 处理命令

路径、组和包名需要按实际环境替换；用精确dataset名固定成员。

```bash
# 对完整原始包只读冻结（包括三路及Parquet）
roi-four-view freeze --source /data/tomato_sharpa --output /work/batch/raw_source_freeze.json \
  --datasets EXAMPLE_normal EXAMPLE_speedup

# 主相机+meta缓存可用于process，不可用于freeze或publish
roi-four-view process --source /cache/tomato_sharpa --output /work/batch \
  --model /models/repair --primary-model /models/primary --device cuda \
  --image-profile lanczos4_unsharp065_sigma085_crf14_v1 \
  --datasets EXAMPLE_normal EXAMPLE_speedup
```

同一分支的两个图像配置：

| image-profile | 处理 |
|---|---|
| baseline（默认） | 双三次缩放、H.264 CRF18 |
| lanczos4_unsharp065_sigma085_crf14_v1 | Lanczos4一次缩放、Gaussian sigma0.85、锐化amount0.65、CRF14 |

两种配置都从当前原图直接裁剪，图像profile写入运行配置、逐帧侧录和视频收据；不同profile不能误复用同名输出。轻度锐化不能恢复原图没有记录的细节。

局部结果写入 `/work/batch/{normal,speedup}/full-block-more/subtask-roi/{A,B}/<dataset>/`，包含crop视频、逐帧jsonl.gz、视频收据、QA联系图；此时还不是完整四路包。

## 复核和发布

导出逐帧核对帧数、时间戳、224图像、黑帧、取框包含性及连续性。发布前仍需核验源三路视频和Parquet完整性，逐条查看采摘/右手调整/首尾与长定位间隔。错手、支架误检和遮挡不能仅靠平滑或覆盖率通过；历史录制的手工例外不复用于新包。

每个派生包须有visual_review.json，episodes精确覆盖本包录制，output_sha256绑定最终crop视频。例如以下仅说明格式，不可当真实验收：

```json
{"reviewer":"reviewer_id","review_scope":"actual reviewed frames and intervals","all_frames_semantically_verified":false,"episodes":[{"episode":0,"output_sha256":"final_video_sha256","sampled_frame_indices":[30,90,150]}]}
```

改框或编码后须重查并更新绑定。保留原检测、人工修正及其依据，不能为了100%通过放宽门槛、补黑图或切回全局图。默认不自动签发visual_review。

先将本批crop与复核材料传到服务器对应相对路径，再在有完整原包的服务器执行：

```bash
roi-four-view publish --source /data/tomato_sharpa --output /data/tomato_sharpa \
  --freeze /work/batch/raw_source_freeze.json --shared-group ai_researchers \
  --datasets EXAMPLE_normal EXAMPLE_speedup
```

publish只向subtask-roi写入，前后校验原始SHA，复制原三路和Parquet为独立文件、更新四路元数据并合并保留旧包清单；冲突内容拒绝覆盖。`--shared-group`仅设置本批输出与新总清单的组/权限，不改原始目录和旧包。源包由只读缓存或不完整目录替代时应拒绝发布。完成后回读全量哈希及权限，归档配置/来源/修正记录，再按既有授权清本机缓存。

迁移不自动生成Subtask、加入训练、接管GUI或处理任何新批次。使用服务所在checkout切分支前，需正常收尾并保留未提交工作；本次迁移分支通过Git对象创建，运行中的标注checkout保持不变。
