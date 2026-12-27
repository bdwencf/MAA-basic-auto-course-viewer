# MAA-custom

基于 MaaFramework 的 Windows 桌面工具。支持扫描 MuMu 和雷电的 ADB 设备，可更换任务资源包。MuMu 已实测，雷电尚未实机验证。

## 下载与运行

从 [Releases](https://github.com/bdwencf/MAA-basic-auto-course-viewer/releases) 下载文件。

| 文件 | 用途 |
| --- | --- |
| `v0.4.zip` | Windows 完整程序，默认使用连续钓鱼任务 |
| `v0.4-course.zip` | 知到军事理论刷课资源 |
| `v0.4-fishing.zip` | 三国杀连续钓鱼资源，可用于恢复默认任务 |

1. 完整解压主程序，保留同目录的 `config` 和 `resource`，双击 `maa牛逼.exe`。
2. 启动模拟器，点击“重新扫描”。多台设备在线时选择目标地址再连接。
3. 加载资源，勾选任务并执行。连接问题见 [使用说明](使用说明.txt)。

**切换任务**时先退出程序。备份原有的 `resource` 和 `config/tasks.json`，用资源包里的同名目录和文件替换它们。保留自己的 `config/settings.json`。两个独立资源包都需要 v0.4 主程序。

## 任务

- **连续钓鱼**从钓鱼主界面开始，自动领饵、选点、抛竿、提竿、控张力、摆竿、爆发及终结一击。结算后再钓一次，缺饵时选最上方的“使用”，确认无可用鱼饵后结束。建议用 16∶9 横屏。四键、五键有实图验证，六键和七键使用模拟画面验证。
- **弹窗守卫**打开知到和军事理论课程，处理常见提醒，播放完成后查找下一节。验证码和答题需要手动处理。

## 从源码构建

在 Windows 上使用带 Tkinter 的 Python 3.13。进入仓库根目录并执行以下命令。

```powershell
python -m pip install -r requirements.txt
python -m unittest discover -s tests
python build_windows.py
```

输出位于 `dist/MAA-custom`。首次构建会复制默认配置和钓鱼资源，再次构建会保留已有配置和资源。可用 `python -m app.main` 从源码启动。

钓鱼任务位于 `resource/pipeline/fishing.json`，控制逻辑位于 `app/fishing_actions.py`。运行 `python scripts/build_fishing.py` 会用已提交的模板重新生成钓鱼任务文件，覆盖手动修改。刷课任务保存在 `packs/course`，使用 `app/guard_actions.py`。
