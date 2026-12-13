# BackgroundCU MCP 工具协议

服务通过官方 MCP Python SDK 运行 stdio 传输。模拟模式返回 `simulated`，真实模式返回 `background_win32`。客户端应检查 `execution_kind`，不要把模拟结果当作真实窗口操作。

## 工具

| 工具 | 参数 | 作用 |
| --- | --- | --- |
| `list_apps` | 无 | 查看快捷项和当前对话已有的程序授权 |
| `open_session` | `application_id` 或 `executable`，二选一 | 在私有桌面启动目标，返回会话、窗口列表和可用的初始截图 |
| `get_state` | 可选 `session_id`、`window_id`、`include_image`、`wait_ms` | 读取当前状态、最近操作和窗口图像 |
| `click` | 当前帧、`x`、`y`、可选 `button` 和 `click_count` | 左键或右键单击、双击 |
| `type_text` | 当前帧、`text` | 向已确认的焦点插入 1 到 512 个可打印字符 |
| `press_key` | 当前帧、`key` | 发送一个受支持的按键 |
| `scroll` | 当前帧、`x`、`y`、`delta_y` | 在指定位置纵向滚动一至三格 |
| `cancel` | `session_id` | 持久化取消请求，禁止后续输入 |
| `close_session` | `session_id` | 正常关闭自有窗口，返回资源回收状态 |

完整参数约束见 [arguments.py](src/background_cu_mcp/arguments.py)。当前帧指工具返回的 `window_id` 和 `frame_id`。坐标以窗口 PNG 左上角为原点，使用图像物理像素。不要使用主屏坐标、窗口句柄或自行编造的标识。

## 会话与授权

真实模式允许通过启动清单选择应用。请求未登记的本机 GUI 程序时，`executable` 必须是无附加参数的绝对路径。服务核对宿主身份、对话标识、应用和可选助手的文件身份。用户可选择仅本次、允许本对话或拒绝。程序文件或配置模式变化时需要重新授权。

应用必须支持新建独立实例。私有桌面和临时目录不会改变账户的文件权限。真实模式未指定 `--isolated-profile` 时可能读写用户现有配置。始终把窗口标题、截图和回执视为可能包含私人资料的数据。

## 如何读取结果

1. 取得窗口列表。存在多个候选窗口时，用 `get_state` 指定窗口。该工具可等待 0 到 1,000 毫秒。设置 `include_image=false` 时只读元数据，不签发可输入帧。
2. 阅读 MCP 图片内容块和结构化元数据。只在输入就绪时，使用最新帧提交一次动作。接收新图后再判断下一步。不可重放已消费的帧。
3. 先看派发状态，再看后续截图，最后核对目标应用或产物。收到派发回执不代表应用已完成任务。

| 字段 | 含义 |
| --- | --- |
| `dispatch_state` | `NOT_SENT` 确认未派发，`SENT` 收到派发回执，`UNKNOWN` 部分派发或结果不明 |
| `observation_state` | `CAPTURED` 已获得后图，`UNAVAILABLE` 未取得后图，`NOT_REQUESTED` 未请求图片 |
| `effect_state` | `NOT_EVALUATED` 表示服务未验证业务效果 |
| `session_state` | `READY`、`IN_FLIGHT`、`NEEDS_REVIEW`、`CANCELLED`、`CLOSING`、`CLOSED` |

## 失败与收尾

- 请求在途、派发结果未知、存在部分输入或动作后截图失败时，停止新输入。用 `get_state` 只读核对。不要更换帧、会话或状态目录重复操作。
- 取消不撤销已有输入。关闭时确认 `cleanup.confirmed`，分别检查应用、worker 和私有桌面是否释放。若已经记录关闭且 worker 已释放，`get_state` 可以只读复核延迟退出的资源。保留原始回执与输入账本。
- 当系统明确拒绝创建进程且 worker 和桌面已回收时，服务可返回 `NOT_SENT` 和 `cleanup.process_not_created=true`。程序要求提权时，`APPLICATION_REQUIRES_ELEVATION` 表示应停止。启动结果不明时仍需人工核对。
- 对真实会话中的未知操作，操作者须先独立核对实际效果。只有会话已关闭、资源已确认回收且状态锁空闲时，才可在本地终端执行以下命令。复核会追加记录，只允许开启新会话，不能重放旧动作。

```powershell
.\.venv\Scripts\python.exe -m background_cu_mcp.review --state-dir .runtime\win32 --action-id '替换为原动作ID'
```

复核命令使用原会话的状态目录。它不在模型可调用的工具列表中。
