# 对话噪音治理与低开销运行纪律 v1.1

> 更新日期：2026-12-29（统一 Home 换新阈值为 `≥ 4 MB` 或 `≥ 1 次` 自动压缩，换新执行权唯一收敛至 `cron_cleanup_chats.py`；严禁 Bot 在回复 Owner 真人对话的同一轮内自执行 `orca bot new-chat`）
> 适用范围：全队核心 3 业务/运维 Bot（Planner / Lead / Utility）+ 惊舟（IM前厅）+ 测试员（Orca/env 可破坏真机靶子）及所有 Worker / 定时自动化。
> 原则：**零额外模型开销优先**；`SOUL.md` 与 `MEMORY.md` 均严控 `≤ 8 KB`，本规范通过一句话索引引用，不撑大常驻 System Prompt。

## 一、5 条动态上下文降噪纪律

1. **大文件与中间产物防污染（零开销双产物 + 切片优先）**
   - 脚本或 Worker 产出的大 JSON / 证据包 / 长报告（`> 15 KB`），生成时优先顺手落一份 `≤ 2 KB` 的 `.summary.md`（关键字段表 + 异常项 + 原文行号锚点）。
   - 读取大文件（`> 15 KB` 的 artifact、报告、patch、长日志）**禁止不带 `offset/limit` 整文件 `Read`**：结构化文件先用 `jq` / `rg -n` 切片；非结构化长文本确需提炼时，可用 `fast-model` 抽取**纯客观事实 + `error/warning` 原文 + `file:line` 锚点**（禁止下主观定性结论），强模型看索引后按需定点 `Read` 核验。
   - 高危源码与终裁评审遵循两步定点读：先 `diff --stat` / 符号定位，再 `Read(offset, limit)`。

2. **高水位 × 跨 TTL 主动 Rollover 与 Home 换新（唯一阈值，按角色分工执行）**
   - **唯一触发阈值**（任一命中即触发）：① 已触发 **1 次**自动压缩；② 会话文件 `≥ 4 MB`；③ Home 连续运行 `24–48h`；④ 上下文 `> 100k` 且静默超过缓存 TTL（`> 30 min`）。
   - **执行动作**：先将未完结事项交割至独立 `--chat new` 并用 `extract_handoff_card.py` 浓缩标准交接单（`≤40` 行，详见 `handoff-protocol.md`）；子对话/Worker 换新继续按交接卡切 `--chat new` 或新 Worker。**Home 换新执行权唯一收敛至 `cron_cleanup_chats.py`**：在空闲 `≥ 15 min` 且无活跃 Worker/未闭环回执/未回复用户消息时，自动执行 `extract_handoff_card.py --jsonl <path> --scene rollover` 落盘 `memory/last-home-tail.md` → `orca bot new-chat` → 自动唤醒展示最后 3 句（新 Home 首轮由 `post_compact_pointer.py` 一次性消费并对 Owner 可见，全队 3 Bot 通用，保持文件 `<= 8KB`）。
   - **硬禁止**：**严禁 Bot 在回复 Owner 真人对话的同一轮内自执行 `orca bot new-chat`**（会当场 SIGKILL 吞掉本轮回复并留下空窗口）；Home 超限时本轮只须完整回复 Owner，由 cron 在空闲窗口安全换新。

3. **只读探测合批 / 并行（消减碎步串行 Bash）**
   - 信息探测、多状态查询（`orca` / `cli-tool` / `git` / `grep` / `sed`）尽量在**单轮并行发多个 tool_use**，或合并为一次只读复合脚本输出，避免把 1~2 轮能拿齐的事实拆成 6~10 轮单发 `Bash`（每多一轮都重复支付整段历史上下文 `cache_read` + TTFT）。

4. **跨 Bot 邮件与 Worker 结案「指针化契约」**
   - 跨 Bot Handoff / Question 回复、Worker 结案报告正文**严控 `≤ 20` 行**：只放结论、关键指标、风险点与文件路径/Artifact 指针；完整 diff、全量日志与明细表格落盘文件，不直接灌进上游对话历史。
   - 简单巡检/查询若出现高推理占比（`reas% > 80%`）且产出极短，按分级规范下调 `effort` 或切 `fast-model`。

5. **停滞门控 + `checkpoint` 落盘交接（防空转、不误杀强模型、零二次返工）**
   - **不对强模型做死板费用强杀**，硬止损只针对 3 类明确空转：① 连续 3 次撞同一报错签名 / 同一失败用例；② 连续 `≥ 5` 轮只读/轮询无代码变更也无新证据；③ 单会话触发 `≥ 2` 次自动压缩仍无推进。
   - 费用/轮次仅作软检查点（如强模型单会话过 `$5` 或 80 轮时评估是否拆步/Rollover，有效推进不强杀）。
   - **防二次返工硬契约**：触发止损或 Rollover 前，必须先将「已验证事实、已改文件/SHA、已排除假设、当前精确卡点、下一步唯一动作」落盘到 `checkpoint` 文件或 Item 评论，接续会话直接从该 SHA 与 `checkpoint` 起步。

## 二、子对话「即完即关」规范（压低 `other chats 48h` 动态噪音）

- **Bot 自主开启且 Owner 全程未参与的子对话**（如 Bot 间协作、事实征集、规则同步、定时巡检、单点派发）：任务完结、结果回传并落盘/入台账后，**由发起方/接收方立即关闭该子对话**，不等定时兜底清理。
- **销账防僵尸锁死硬纪律（入站 + 外发双锁）**：
  1. **入站先销再关**：由 `--type handoff/question` 触发的收件会话，结案、Rollover 或关闭前，**必须先用 `orca orchestration reply --id <msg>` 回执销账**（禁止未回执就先关收件会话，否则会把仍在活着的发件会话永久锁死成 `open_bot_requests` 僵尸且报 `session_caller_not_live`），并同步结案已完成的关联 Item。
  2. **严禁外发无回复 `handoff` 自锁**：Orca 会锁定**发送方**直到对方 `reply --id`；结案回报、Rollover 接力或通知关闭时，**严禁**从待关闭子对话另起 `--type handoff`/`question` 发往自己、他会话或即将关闭的会话（汇报一律只用原线程 `reply --id`，不要为了“请求关闭子对话”再发新 `handoff`）。
  3. **清掉失败/中止 Worker 留下的 `blocked/ready` 孤儿 task**（Orca 官方 `#83496` 确认）：若子对话内有 Worker 报错或被中途停止，其底层 task 会停在 `blocked`/`ready` 导致后端拒关；结案前先用 `orca orchestration task-list --run <run_id>` 查清，对已作废的孤儿 task 执行 `orca orchestration task-update --id <task_id> --status failed --result cancelled --run <run_id>`，再关闭子对话。
  4. 销账与结案完成后立刻自执行 `orca bot chats close <chat-id>`。
- **Owner 参与边界**：Owner 仅直接参与Planner/Utility子对话，严禁误关在途对话。达换新阈值时 Bot 须当轮自动预拉带 `[rollover-relay:from=<sid8>]` 的 `--to bot:<bot> --chat new --type handoff` 接力新对话，并在回复文末 1 行报出新标题；**严禁自关旧对话、严禁重复拉起第二个接力新对话**。旧对话由 `cron_cleanup_chats.py`（5 分钟级 `--only-phase relay`）在 4 道安全闸门全绿且满 5 分钟宽限期后延迟自动关闭；普通无标记同 Bot handoff 不得误判。
- **`测试员` 一次性靶场豁免**：`bot:测试员` 为一次性可破坏真实靶场，**不受上述常规防误关保护约束**（允许测试脚本/A2 Worker 直接对 `bot:测试员` 执行 `--live` 关闭子对话与 Home 换新；已移出 `cleanup.default_bots`，不参与常态 30m 定时清理；高速压缩阈值测试时须通过显式 `--bots 测试员` + `--only-chats` 精确圈定目标）。
- `30m` 自动清理巡检（`cron_cleanup_chats.py`）按同口径高频兜底扫清遗漏的已完结无 Owner 参与子对话。

## 三、边界确认（明确不做低 ROI 切分）

- **`fast-model` 编码主力保持 `fast-model:max`**：单次调用成本极低（~$0.00165/call），不再内部拆分 `fast-model:high` vs `fast-model:max`，避免为省几分钱引入返工风险。
- **保留全局测试工具 Skill**：`~/.claude/skills` 下的 `tool-cli`、`admin-cli-test` 在 Torch/Serving 测试与 `metrics-guide` / `local-debug-helper` 链路中有实际引用，保留在全局不外移。
- **细化重心放在强模型减负**：零开销双产物切片 + R2+ 增量复核只喂 `git diff <prev_sha>..<new_sha>`。
