# Codex-Agent-Relay

[English](./README.md) | 简体中文

在一个 Codex 聊天里给 Claude Code（`claude`）和 Gemini（`agy`）分派任务，直接看进度、收回执，不用来回切终端。Agent Relay 是运行在本机的 MCP 服务和 Codex 插件。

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

## 正式安装与登录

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

- **并行派单与串联**：同一账本支持最多 4 个 Antigravity（`agy`）+ 1 个 Claude（`claude`）并发，每轮默认不限时；仅在强依赖上游成功回执时使用 `after`。
- **本地实录与状态查询**：每张工单都在 `transcript_path`（`<DataDir>\<live|demo>\transcripts\<run_id>.md`）生成可重建的 Markdown 实录，可在 Codex 中直接打开，也可用精简模式跟进状态。
- **定向反馈与任务室留言**：可为工单下一轮排队追加定向反馈（不强行打断在途进程），任务室留言会在启动时注入共同背景。
- **后端协作挂起与续跑**：Antigravity 遇到范围外后端依赖时会暂停在 `waiting_backend`，由父 Codex 完成并独立验收后继续原 `run_id`（Demo 中可用 `[demo:backend]` 离线体验）。
- **明确边界**：默认直接派单，原生侧栏跟踪为按需开启（见 [`examples/gemini_liaison.toml`](examples/gemini_liaison.toml)）；取消工单只终止 CLI 进程树，不会回滚工作区文件。

## 参考、测试与许可

- **全部 MCP 工具与启动参数**：参见 [`server.py`](server.py)（`--demo`、`--doctor`、`--gemini-workers`、`--timeout`、`--data-dir`）。
- **离线单元测试**：详见 [`tests/`](tests/)，不调用模型；宿主集成测试需要对应的本机工具：
  ```powershell
  & "$env:LOCALAPPDATA\AgentRelay\runtime\Scripts\python.exe" -B -m unittest discover -s tests -v
  ```
- **反馈与许可**：问题请提交至 [GitHub Issues](https://github.com/SJTU-Zhangxiwen/Codex-Agent-Relay/issues)（请勿粘贴本地实录或个人路径）。许可证：[MIT](LICENSE) · [English](./README.md)
