# 烽火剪辑 Windows 桌面版

## 打开工作台

完整解压 `FenghuoClip-0.6.0-windows-x64.zip`，保留同一目录里的 `FenghuoClip.exe` 和 `_internal`，双击 EXE 即可打开时间线工作台。程序自带 Python、FFmpeg 与 ffprobe。独立窗口使用 Windows WebView2，电脑上缺少 WebView2 时会打开默认浏览器。

从素材库导入视频和配乐，再在时间线上编辑。导出完成后点击“打开文件夹”可找到成片。桌面版可以关闭窗口，或在“应用设置”中点击“退出应用”。导出和预览任务运行期间，先等待完成或取消任务。

## 工程和成片存放位置

桌面版默认把可写文件保存在 `%LOCALAPPDATA%\FenghuoClip`。可在启动前设置环境变量 `VIDEOCUT_DATA_DIR` 指向其他数据目录。同一个数据目录同时只能打开一个桌面实例。

| 位置 | 内容 |
| --- | --- |
| `data/montage` | 时间线工程、导入的素材副本与缩略图 |
| `outputs` | 导出的 MP4 |
| `work` | 临时预览和诊断日志 |
| `updates` | 更新下载记录 |

备份时先退出应用，再复制 `data/montage` 和需要保留的 `outputs`。另一个数据目录可在两边程序都退出时恢复这两项。

## 安装去人声模型

在“应用设置”的“去人声模型”中点击下载，应用会从 Ultimate Vocal Remover 的模型发布仓库下载约 64 MiB 的 `Kim_Vocal_2.onnx`，校验后保存在用户数据目录下的 `models` 文件夹。之后处理音频只使用本机 CPU。

离线电脑可以手动安装。在能上网的设备下载原始模型，复制到 `%LOCALAPPDATA%\FenghuoClip\models\Kim_Vocal_2.onnx`，按需新建文件夹。如果设置了 `VIDEOCUT_DATA_DIR`，请将模型放入该目录下的 `models` 文件夹，再打开应用设置查看状态。[上游模型下载](https://github.com/TRvlvr/model_repo/releases/download/all_public_uvr_models/Kim_Vocal_2.onnx)

源码版先运行 `.\.venv\Scripts\python.exe -m pip install -r requirements-audio.txt`，再回到应用设置下载模型。源码版使用默认数据目录时也能识别 `.tools/audio/Kim_Vocal_2.onnx`。

## 版本更新

打开“应用设置”，点击“检查更新”。桌面版从 `shelleyaeel-rgb/video-cut` 的最新正式 GitHub Release 读取版本信息。有新版时可以下载，校验完成后点“安装并重启”。程序独立存放，安装目录里只放 EXE 和 `_internal`。遇到更新故障，可以从“应用设置”下载诊断日志。

私有仓库需要在运行程序的 Windows 账户下配置环境变量 `VIDEOCUT_GITHUB_TOKEN` 并重启应用。令牌只需对应仓库的 Contents 只读权限。

## 本地构建

使用 64 位 Windows 和 Python 3.12，在仓库根目录运行以下命令。

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-build.txt
.\.venv\Scripts\python.exe scripts\build_windows.py --output-dir dist\0.6.0
```

构建脚本校验固定的 FFmpeg 和 ffprobe，收集第三方许可，并从冻结版程序启动本地服务自检。自检生成短视频和测试音乐，在时间线上裁剪两段视频，按默认方案加速、叠化并混入音乐，导出 MP4 后完整解码，检查片尾是否渐黑。指定的输出目录包含可运行目录、ZIP、`update-windows.json` 和 `self-test.json`。

`.github/workflows/release.yml` 支持手动构建或按 `v<版本号>` 标签准备草稿 Release。标签版本应与 `videocut/__init__.py` 一致。正式发布时，将 ZIP 和同次构建的 `update-windows.json` 一起发布到对应标签。分发 FFmpeg 时按 `scripts/THIRD-PARTY-NOTICES.txt` 中的条款提供许可证和对应源码。
