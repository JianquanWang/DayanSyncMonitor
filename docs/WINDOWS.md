# Windows 运行

## 便携包

适用于 Windows 10 1903 及以上、Windows 11 的 x64 电脑。将整个 ZIP 解压到本地目录，然后双击 **DayanSyncMonitor.exe**。不要在压缩包预览窗口中直接运行，也不要单独复制这个 EXE。

包内包含独立的 Python、Qt、JPEG 插件、离线 OCR 引擎与模型，无需安装 Python、ffplay、FFmpeg 或连接网络。视频播放、时间戳、多设备时间轴、缩放及一键验时均在同一程序中。

“一键验时”选择本机录制文件夹；原 Ubuntu 路径需换成本机实际的盘符和文件夹。手套同步包请保留 `.sync.json`、左右 CSV 和时钟 JSONL 的相对位置。得一新版 `.timing.jsonl` 和旧 `sync.json` 均支持，证据等级分别显示。

应用日志保存在 `%LOCALAPPDATA%\Dayan\DayanSyncMonitor\logs`。启动失败时可双击 `diagnose.bat` 查看错误信息；它仍使用包内运行时。该应用没有数字签名，运行包的身份可以用同名 `.sha256` 文件核对。

## Windows 本机验收

PowerShell 在解压目录运行：

```powershell
.\runtime\python.exe .\app\portable_smoke.py --output "$env:TEMP\DayanSyncMonitor-smoke.json" --require-ocr --native-platform
```

输出文件请选择不存在的名称。该检查使用合成数据验证 Qt JPEG 解码、视频时间戳与缩放、轨道拖动排序与原始帧定位、手心固定色阶与灵敏度、关闭文件句柄、正反验时示例、报告导出和 OCR；退出码 0 且 JSON 的 `success=true` 表示通过。它不代表相机或手套实物同步精度已验收。

也可用原生 EXE 运行相同检查（GUI 子进程会等待完成）：

```powershell
$report = Join-Path $env:TEMP 'DayanSyncMonitor-smoke-exe.json'
$p = Start-Process .\DayanSyncMonitor.exe -ArgumentList '--smoke-test', ('"' + $report + '"'), '--smoke-ocr', '--smoke-native' -Wait -PassThru
$p.ExitCode
```

## 源码运行及构建

需要 Python 3.12 x64。先运行 `setup.bat --ocr`，再运行 `launch.bat`。安装依赖需要网络，之后使用离线。

原生 PyInstaller 构建：

```powershell
py -3.12 bootstrap.py setup --build --ocr
.\.venv\Scripts\python.exe build.py
```

生成的 `dist\DayanSyncMonitor` 目录需整体交付。GitHub Actions 工作流还包含 Windows 原生构建、打包后合成验收及 artifact 上传步骤；当前本地目录没有远程 Git 仓库，只有提交并执行该工作流后才能产生 CI 验收结果。

本次便携包采用官方 CPython 3.12.10 x64 嵌入式运行时与 Windows wheel 组装；`build_windows_portable.py` 校验固定运行时 SHA-256 和 `requirements-windows-lock.txt` 中的每个 wheel 哈希。包内 `bundle_manifest.json` 和 `SHA256SUMS.txt` 记录组件与源文件身份。第三方许可证随各包的 `.dist-info` / Qt / Python 目录保留，应用和启动器源代码一并提供。

运行时方案参见 [Python 官方嵌入式发行版说明](https://docs.python.org/3.12/using/windows.html#the-embeddable-package)，平台范围参见 [Qt 6.10 支持平台](https://doc.qt.io/qt-6.10/supported-platforms.html)。
