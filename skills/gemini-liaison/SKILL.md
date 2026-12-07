---
name: gemini-liaison
description: 用户明确要求派给 Gemini（Antigravity CLI），或查阅、接管已有 Gemini 工单时使用。默认直派并查本地实录；只在明确要求在原生「子智能体」栏跟踪时用原生联络员。
---

# Gemini 工单调度

按用户指定的任务、模型与推理档位委派。用户未指定模型时使用 CLI 的已配置默认值。

1. **先定位工单。** 用原聊天或 `room_status` 核对项目和任务。已有 `run_id` 就按原单 `read_run`，不另派；新任务复用项目房间或用 `open_room` 新建。
2. **默认父聊天直派。** 新任务由父聊天 `dispatch(room_id, agent="antigravity", task=…)` 一次。只要看 Gemini 的对话、进展或模型，也由父聊天查单；这些请求不是开原生联络员的理由。
   多个独立目标可各派一张 Gemini 单（默认不设并发上限），分别记下单号和实录；共同修改的文件指定唯一负责人。按实际需要拆分。
3. **可选同栏联络员。** 只有用户明确要求原生侧栏跟踪时才复用或创建宿主子代理；不要重复派已有工单。只传任务、验收条件、项目目录与单号。角色示例见 `examples/gemini_liaison.toml`，选择本机支持的模型。
4. **首条回执给本地入口。** 回 `room_id`、`run_id`、实际状态，用 Relay 返回的绝对 `transcript_path` 给出「打开实录」本地文件链接；要查看时调用 `open_in_codex` 打开这个文件。直派标注「无原生联络员」；同栏时照录宿主实际昵称（未返回则说明），并由父聊天用 `bind_liaison(run_id, native_id, nickname?, model?)` 登记。`model` 只填宿主实际选给联络员的模型；Gemini 模型以 Relay 的 `reported_model` 为准，只有 `requested_model` 就标注「请求值，未确认」，不要用联络员模型顶替。
5. **回执后父聊天接手。** 按需 `read_run(run_id, compact=true)`（若当前工具支持 `compact`），不定时轮询，也不反复唤醒联络员。只在有实际进展、待决事项或完成时更新；`done` 是 Gemini 交卷，父聊天独立验收后才说通过。进入 `waiting_backend` 时，父聊天按原单 `backend_requests` → `claim_backend`；只有新领到的请求才启动后端并 `attach_backend`，核验后 `complete_backend` 交回同一请求，再查原 `run_id`。联络员不派后端。

6. **按可用产物接棒。** 核心改动落盘即交简短 `changed_files / checks / remaining`，父聊天接手约定的浏览器验收。若 CLI 超时但文件已写好，父聊天读回具体版本、做独立检查，再 `record_artifact` 记下已验和未验项（文件仍在改时传已验字节的 `expected_sha256`）。只依赖文件，就把 `refs`、哈希、检查结果和下一棒验收标准写进续单，不设 `after`。确实依赖成功回执才设 `after`。源单的超时仍保留。
7. **中途改需求时跟踪实际交付。** `post_feedback(run_id, body)` 记下原话，向用户说「已记下」，不是「Gemini 已收到」。用 `read_run` 看发送单号、轮次及回执原话；写入 CLI 才说「已发出」，回执逐 ID 回应才说「已回应」。原单无下一轮时在新 `dispatch` 的 `feedback_ids` 传原反馈 ID，与建单一起转交。`post_note` 只用来给房间留共同背景。

恢复时先查原单和宿主记录，已派但未绑定就补记，不因回执丢失而再派。宿主不支持要求的原生模型或推理档位时，说明无法按要求同栏；工具未返回实录路径或不支持绑定时如实说，不猜路径或造 ID。用户明确要取消才调用 `cancel_run`，按返回的 `workers_to_stop` 在宿主停止对应子代理；已写文件不回滚。

**可选单次回调。** 若本环境公开 `park_run`，且需要结束本轮等待，派单时用 `wake_on_attention=true` 绑定原聊天。前台不发消息；离开前最后调用 `park_run(run_id)`：`ready` 当场取结果，`parked` 结束本轮不轮询。同一聊天的多单共用一次提醒：原聊天主动读已绑定的单也算接管；根据 `also_check` 检查其他单，需要继续等的重新交棒。提前接管传 `parked=false`；`complete_backend` 后还要等待则重新交棒。只在处理原回调时用 `read_run(..., compact=true, wake_event=N)` 确认收信，再独立验收。已入队不等于桌面已醒。
