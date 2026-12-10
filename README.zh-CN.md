# Codex-Agent-Relay

[English](./README.md) | 简体中文

在一个 Codex 聊天里给 Claude Code（`claude`）和 Gemini（`agy`）分派任务，直接看进度、收回执，不用来回切终端。Agent Relay 是运行在本机的 MCP 服务和 Codex 插件。

## 在 Antigravity Desktop 里让 Codex 干活

打开项目，直接说 **“让 Codex 修一下这个问题，跑完测试告诉我。”** `relay-codex` 技能会带上当前项目和必要背景派单，并收回答复。想看进度就问「Codex 做到哪了？」；日常使用不需要终端或工单号。

首次安装：先登录本机 Codex CLI，确认终端能启动 `agy`，然后在此仓库运行：

```sh
uv run --locked python install_antigravity_codex.py --sandbox workspace-write
```

找不到 Codex 时，加 `--codex` 指定原生程序的绝对路径。安装后刷新 MCP 连接。去掉 `--sandbox workspace-write` 可把整个服务设为只读；即使允许写入，也只有明确派为修改的工单才会获得项目写权限。项目来自宿主报告的目录或本次聊天明确传入的路径，不再固定为安装目录。

两个方向共用房间、并行工单、反馈、交接单、实录和进度面板，但账本分开。`codex_wait` 一次等原单，不让模型反复查。若希望后台任务在需要接手时自动叫回当前 Antigravity 聊天，可先打开右侧「代理进展」侧栏（`open_progress_panel(room_id)`），派单时传 `wake_on_attention=true`，并在结束本轮前最后调用 `codex_park(run_id)`；侧栏保持打开且可见时，会自动认领一次事件并通过 `ui/message` 唤醒所属聊天（收到后用 `codex_status(run_id, wake_event=N)` 确认回执）。重连后仍能查已交付的结果；运行中若被服务重启打断，会标明中断，不会偷偷重派。侧栏关闭或切后台时会暂停唤醒投递。

## 在当前任务右侧看进展

重新连接 MCP 后，在当前聊天的右侧内容面板打开「代理进展」（Antigravity 侧同时提供左侧栏全局入口）。创建房间或调用 `open_progress_panel(room_id)` 时会默认停在对应房间；若手动再次点开未绑定面板，会自动展示「全部房间（全局总览）」，并可通过顶部下拉框自由切换任意任务室。面板可见时约每两秒读取本机账本，无需打开浏览器、启动网页服务或派模型刷新。查看全部或其他任务室均为只读浏览，不会抢占其他对话的自动唤醒。这是任务侧栏标签，不是内置子智能体列表。

## 可选：让 Relay 在需要接手时叫回原聊天（实验性）

派单时传 `dispatch(..., wake_on_attention=true)` 只绑定当前聊天，**前台不会收到额外消息**。准备结束这一轮时，最后调用 `park_run(run_id)`：返回 `ready` 就当场读结果；返回 `parked` 就结束这一轮，不轮询。下一次交卷、失败、阻塞、中断或请求后端支援时，Relay 才尝试叫回该聊天一次。普通进展仍看右侧面板。

同一聊天的多单共用一次提醒：原聊天主动读已绑定的单也算接管；根据 `also_check` 检查其他单，需要继续等的重新交棒。提前回来可用 `park_run(run_id, parked=false)` 接管；已经开始投递的消息不能撤回。后端工作交回、原单重新排队后，要再次休息就重新交棒。收到回调后，用 `read_run(run_id, compact=true, wake_event=N)` 确认收信，再独立验收。入队不等于桌面已醒；若没有自动续跑，直接在原聊天查原单即可，不用重派。此功能仅用于真实聊天，非 demo。

已在 Windows 版 Codex 桌面端实测：父聊天结束本轮后，真实 Gemini 工单完成，原聊天自动开始下一轮并确认收到对应事件。期间没有轮询，也不需要用户再发消息。

## 快速体验（离线两棒 Demo）

内置演示模式（`agent-relay-demo`）运行 [`relay/demo_cli.py`](relay/demo_cli.py) 中的确定性模拟脚本。首次注册会通过 `uv sync --locked` 安装锁定 Python 依赖（未缓存时需联网）；依赖同步完成后，Demo 运行本身完全离线，不调用模型、无需登录，也不会读写项目文件。

### 1. 准备环境

- **Windows**（支持 Windows PowerShell 与 PowerShell 7）
- **Codex CLI**（`codex` 已在 `PATH` 中，或使用 Codex 桌面端自带 CLI）
- **`uv`** 与 **Python 3.11+**

### 2. 克隆仓库并注册 Demo 服务

```powershell
git clone https://github.com/SJTU-Zhangxiwen/Codex-Agent-Relay.git
cd Codex-Agent-Relay
.\Register-Codex.ps1 -Demo
```

注册后请保留该目录位置——MCP 配置直接指向其中的 [`server.py`](server.py)。运行环境与 SQLite 账本默认位于 `%LOCALAPPDATA%\AgentRelay`（可用 `-DataDir` 指定）。

### 3. 在新的 Codex 聊天中跑通两棒接力

打开一个**新的** Codex 聊天，复制下面这段提示（把路径替换为你当前仓库的本机绝对路径）：

> 使用 `agent-relay-demo`，以 `C:\path\to\Codex-Agent-Relay` 作为工作目录调用 `open_room`，第一棒派给 `claude`（“给出任务排序规则建议”），第二棒派给 `antigravity` 并用 `after` 等待第一棒（“复核并列顺序边界”），持续调用 `read_run` 查到两棒都变为 `done`。

### 4. 第二棒实测输出节选

[`relay/demo_cli.py`](relay/demo_cli.py) 为中文模拟 fixture，第二棒到达 `done` 时 `read_run` 返回的核心字段如下：

```json
{
  "id": "run_<second_id>",
  "agent": "antigravity",
  "state": "done",
  "parents": ["run_<first_id>"],
  "handoff": {
    "summary": "已收到上游交接，建议补充同一时间入队的测试样例。",
    "evidence": ["run_<first_id> · 建议把任务排序与页面展示分开；先约定排序，再讨论界面。"]
  },
  "transcript_path": "<DataDir>\\demo\\transcripts\\run_<second_id>.md"
}
```

两棒均变为 `done`、第二棒 `evidence` 引用了第一棒 ID 与摘要、且 `<DataDir>\demo\transcripts\` 下生成实录文件，即说明跑通。

### Antigravity Manager 与 CLI

Relay 直接调用 `agy`，不经过 Manager 图形界面或终端的 shell hook。在服务支持地区，如本机网络需要已有的 HTTP(S) 代理，可在 MCP 服务环境中把 `RELAY_AGY_PROXY` 设为获准使用的代理地址，再重启 Relay。仅真实 `agy` 子进程的 HTTP(S) 代理变量会被覆盖；无需代理就不设置。`unsupported_location` 表示服务端拒绝了本次请求，不表示 CLI 没装；安装 Manager 不改变服务可用地区。

## macOS 安装

```sh
uv run --no-project --python 3.11 python install_relay.py
```

需要 `uv`，以及支持 `plugin marketplace add` 和 `plugin add` 的 Codex CLI。在仓库根目录运行，安装后保留仓库位置。独立 Python 环境、插件目录和工单账本默认放在 `~/Library/Application Support/AgentRelay`。开一个 Codex 聊天调用 `check_agents` 即可检查；实际派单前再登录相应的 CLI。[macOS 15 / Apple Silicon 安装验收](https://github.com/SJTU-Zhangxiwen/Codex-Agent-Relay/actions/runs/47762259793)已通过：Codex CLI 0.174.0 可全新安装、启动 MCP，重装后仍能读回原房间。未验证 Intel Mac、桌面唤醒或第三方账号登录。

## 正式安装与登录（Windows）

1. 在本地终端完成对应 CLI 登录：`claude auth login`（Claude Code）与 `agy`（Antigravity / Gemini CLI）。
2. 在仓库根目录安装 Codex 插件（包含 MCP 服务与内置技能）：
   ```powershell
   .\Install-Relay.ps1
   ```
   （若只需注册 `agent-relay` MCP 服务，可改用 `.\Register-Codex.ps1`，支持 `-ClaudeBin` / `-AgyBin`。）
3. 在不调用模型、不触发登录流程的前提下检查本机 CLI 就绪状态：
   ```powershell
   & "$env:LOCALAPPDATA\AgentRelay\runtime\Scripts\python.exe" -B server.py --doctor
   ```
   `--doctor` 只输出各 CLI 状态（`installed`、版本及 Claude 的 `auth: "logged_in"`），不含 `mode` 字段；如需同时确认 `"mode": "live"`，请在**新的** Codex 聊天中调用 `check_agents`。正式模式不会静默回退到 Demo。

## 常见运行场景

- **并行派单与串联**：Relay 默认不限制 Antigravity（`agy`）和 Claude（`claude`）的并发数量，每轮默认不限时；仅在强依赖上游成功回执时使用 `after`。
- **本地实录与状态查询**：每张工单都在 `transcript_path`（`<DataDir>\<live|demo>\transcripts\<run_id>.md`）生成可重建的 Markdown 实录，可在 Codex 中直接打开，也可用精简模式跟进状态。
- **定向反馈与任务室留言**：可为工单下一轮排队追加定向反馈（不强行打断在途进程），任务室留言会在启动时注入共同背景。
- **后端协作挂起与续跑**：Antigravity 遇到范围外后端依赖时会暂停在 `waiting_backend`，由父 Codex 完成并独立验收后继续原 `run_id`（Demo 中可用 `[demo:backend]` 离线体验）。
- **明确边界**：默认直接派单，原生侧栏跟踪为按需开启（见 [`examples/gemini_liaison.toml`](examples/gemini_liaison.toml)）；取消工单只终止 CLI 进程树，不会回滚工作区文件。

## 参考、测试与许可

- **全部 MCP 工具与启动参数**：参见 [`server.py`](server.py)（`--demo`、`--doctor`、`--gemini-workers`、`--claude-workers`、`--timeout`、`--data-dir`）。两个 workers 参数可分别指定并发上限，`0` 表示不限。
- **离线单元测试**：详见 [`tests/`](tests/)，不调用模型；宿主集成测试需要对应的本机工具：
  ```powershell
  & "$env:LOCALAPPDATA\AgentRelay\runtime\Scripts\python.exe" -B -m unittest discover -s tests -v
  ```
- **反馈与许可**：问题请提交至 [GitHub Issues](https://github.com/SJTU-Zhangxiwen/Codex-Agent-Relay/issues)（请勿粘贴本地实录或个人路径）。许可证：[MIT](LICENSE) · [English](./README.md)
