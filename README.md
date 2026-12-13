# BackgroundCU MCP

> [!WARNING]
> **后台应用操作（Experimental / 实验性）正在开发中。**
>
> 不同应用对后台输入和截图的支持不一致，前台焦点和鼠标位置的隔离仍在验证中。请先使用自带测试窗口。操作结果不明确时停止输入，核对实际效果，避免重复操作。

独立的 Windows 后台电脑操作 MCP 服务。客户端通过标准输入输出（stdio）发送工具请求。服务在私有 Windows 桌面启动受控的应用实例，返回窗口截图和操作回执。观察图片、选择下一步和判断业务结果由客户端完成。

服务本身不调用大模型，无需 API 密钥或 FlowCraft。它不附着到个人窗口，不发送全局键鼠输入，也不切换前台桌面。

## 安装

在 Windows 10/11 上使用 Python 3.11 或 3.12 和 [uv](https://docs.astral.sh/uv/)。在仓库根目录打开 PowerShell。

```powershell
uv venv --python 3.12
uv pip install -r requirements.lock
uv pip install --no-deps -e .
```

如果使用 Python 3.11，请把第一行改为 `uv venv --python 3.11`。锁文件包含测试依赖。

## 先试模拟会话

```powershell
'{"tool":"list_apps"}' | .\.venv\Scripts\python.exe -X utf8 scripts\client.py --state-dir .runtime\simulated
```

客户端通过 MCP SDK 启动模拟服务，打印工具列表并列出 `simulated-form`。模拟模式不操作真实窗口。要把服务交给其他 stdio 客户端，可直接启动下列命令。标准输出仅用于 MCP 协议。

```powershell
.\.venv\Scripts\python.exe -X utf8 -m background_cu_mcp --simulate --state-dir .runtime\simulated
```

## 使用真实后台窗口

真实模式需要登录的 Windows 图形会话。先用自带测试窗口验证环境。[启动清单](config/applications.json)仅包含这个测试目标。

```powershell
.\.venv\Scripts\python.exe -X utf8 -m background_cu_mcp --win32 --catalog config\applications.json --state-dir .runtime\win32 --execution-lock .runtime\execution.lock --isolated-profile
```

要接入 Codex，请将 [配置示例](config/codex.example.toml) 中的占位路径替换为仓库绝对路径，并按安装方式核对宿主身份。将对应的服务器配置合并到本机配置中，重新加载客户端。示例使用独立应用配置。使用默认用户配置时，程序可能读写已有的设置和登录状态。

未登记的应用需要受信客户端提供对话身份和用户授权。只允许启动符合条件的本机 GUI 程序，不接受命令行参数。私有桌面隔离窗口交互，不能隔离文件权限或网络。截图会返回给客户端，请只处理获准显示的资料。

## 一次操作的生命周期

1. 调用 `list_apps` 和 `open_session`，检查初始窗口与截图。
2. 使用当前窗口和帧标识执行一次点击、输入、按键或滚动。读取返回的新图，再决定下一步。
3. 用 `get_state` 核对结果。结束时调用 `close_session` 并确认资源已回收。

同一部署的真实服务实例应共用固定的状态目录和执行锁。模拟与真实模式使用不同目录。不要把新建状态目录当作重试方式。若动作仍在执行、结果未知或截图失败，先停止输入并核查实际效果。取消不会撤销已派发的操作。参数、错误处理与人工复核见[工具协议](PROTOCOL.md)。

## 测试

```powershell
.\.venv\Scripts\python.exe -X utf8 -m pytest -q
```

以上测试覆盖模拟会话、SDK 通信、帧校验、取消、重复请求与清理。要单独验证真实 Win32 测试窗口，可在交互式 Windows 会话中串行运行 `.\.venv\Scripts\python.exe -X utf8 scripts\accept_win32.py`。运行记录保存在 `.runtime/acceptance`。测试期间请勿切换窗口或移动鼠标。验收程序会监测前台、焦点和鼠标位置，任何变化都将使整体验收失败。测试窗口通过不代表所有应用都兼容。

## 许可

[MIT 许可证](LICENSE)
