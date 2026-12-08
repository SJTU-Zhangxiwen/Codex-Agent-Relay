---
name: relay-codex
description: 用户说「让 Codex 做」「派给 Codex」「看看 Codex 进度」或要求与 Codex 协作时，在当前 Antigravity 项目调用真实 Codex CLI。仅咨询 Codex 产品时不要派单。
---

# 让 Codex 做

1. 你是父代理。自己从当前对话取实际项目路径，按项目和本次目标建 `codex_open_room` 或复用本聊天已知的房间。用户不用提供工具名、房间号、工单号。若有多个项目而任务无法定位，只问要在哪个项目做。不要用安装目录冒充当前项目。
2. `codex_dispatch` 传目标、文件范围、必要背景和验收条件。一般工程任务使用 high；用户指定模型或档位就照做。检查、脑暴只读；用户明确要实现或修复时传 `sandbox_mode=workspace-write`。独立任务可并行，文件各有负责人；只在确实需要上游回执时设 after。若只依赖磁盘文件，带上 refs 和已核验版本。不要另起终端派同一单。
3. 用 `open_progress_panel(room_id)` 展示这次任务的「代理进展」；无图形界面用 `codex_room_status`。用户要结果时，一次 `codex_wait` 等原单，不循环让模型查进度。用户要求后台工作并希望跑完自动叫回时，先确保「代理进展」侧栏已打开，派单传 `wake_on_attention=true`，并在结束本轮前最后调用 `codex_park(run_id)`（收到 `[Agent Relay 自动事件 #N]` 回调后调用 `codex_status(run_id, wake_event=N)` 确认并检查 `also_check`；若侧栏关闭则不承诺自动唤醒）。用户稍后问进度或连接中断，用原单号查。找回旧单用 `codex_rooms` 按项目和目标定位。
4. 新要求用 `codex_feedback` 记录；已开始的 CLI 不会被实时打断。需要续单时传 feedback_ids。区分已记录、已送达、已回应。仅用户要求停止时取消。对可用文件可用 `codex_record_artifact` 登记独立验收。
5. 回答用户时讲改了什么、怎么验证、还差什么，不让用户自己读协议或复制 ID。区分请求模型和 CLI 实际报告的模型。完成不等于验收；要你复核时读文件或实际运行检查。对前端、设计、文档你主导，Codex 负责用户交给它的部分。

遇到 `waiting_backend` 不是完成：Codex 在请 Gemini 帮忙。先核对是否符合用户目标，`codex_claim_help` 用本聊天稳定标识领取；新领取才开展工作。用真实的处理者标识 `codex_attach_help`（亲自处理就记父聊天自己，不虚构子代理），`codex_complete_help` 交回 summary、changed_files、checks、remaining 与核验结果。然后继续等待原来的 Codex 单，不再另派一单。
