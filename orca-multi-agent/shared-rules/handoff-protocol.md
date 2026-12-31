# 结构化交接单协议（Handoff Protocol · 全队共享 SSOT）

> 适用全队 4 Bot 与所有 Worker。严禁把本文全文复制到各 Bot 的 `SOUL.md` / `MEMORY.md`，仅保留单行指针。

## 1. 适用三类场景与触发阈值

| 场景 | 触发条件 | 交接动作 |
|---|---|---|
| **长会话换新（Rollover）** | 任一命中即触发（与 `context-noise-rules.md` 唯一对齐）：触发 **1 次**自动压缩；或会话文件 `≥ 4 MB`（Home 换新阈值 `≥ 4 MB` 或 `≥ 1` 次压缩）；或 Home 连续运行 `24–48h`；或上下文 `>100k` 且静默 `>30 min` | 先跑提取脚本生成草稿 → 补全「禁止回退点 / 下一步」 → 确认无活跃 Worker/在途回执后子对话转 `--chat new` 或新 Worker；**Home 换新统一由 `cron_cleanup_chats.py` 在空闲 `≥ 15 min` 自动安全执行**（落盘 `last-home-tail.md` → `orca bot new-chat` → 回显最后 3 句），**严禁 Bot 在回复真人对话的同一轮内自执行 `orca bot new-chat`** |
| **跨 Bot 交割（Cross-Bot）** | Planner ↔ Lead / Utility 移交专题、验收或治理单（已废除 `Lead↔Coder` 内部转包） | 交割消息正文直接附标准交接单（`≤40` 行），禁止转发大段聊天记录或全文日志 |
| **Worker 停滞接力（Worker Relay）** | Worker 命中停滞门控 / `detect_stalled_loops.py` 告警 / 需换模型或新 Worktree 接力 | 从原 Worker `.jsonl` 提取交接单并写入新 Worker `--spec`，明确已验证基线与禁止重复试错点 |

## 2. 标准交接单格式（硬上限 `≤40` 行）

```markdown
## Handoff Card (<rollover|cross-bot|worker-relay>)
- **目标**：<一句话目标 · 关联 Item / MR / Branch>
- **会话概况**：`<session_id>` · `cwd=<dir>` · 压缩次数=`<N>`
- **已改文件 / Commit**：
  - `<path1>`, `<path2>` ...（超过 8 个仅列核心文件 + 计数）
  - Commit/Branch：`<branch>` @ `<sha>`（无则写 `uncommitted`）
- **验证状态**：
  - 已通过：`<cmd/用例> -> <关键指标>`
  - 失败/阻塞：`<cmd/用例> -> <精确错误摘要>`（无则写 `无`）
- **关键决策 / 禁止回退点**：
  - <已定案约束、已排除的错误路径、Owner 明确要求>
- **精确下一步动作**：
  1. <可直接执行的下一步，含目标文件或命令>
- **原始上下文指针**：`<abs_path_to_session.jsonl>`（缺细节时用 `rg -n '<关键词>' <jsonl>` 定点查，禁整读）
```

## 3. 零 Token 自动提取脚本

换新或接力前，先运行纯本地零 Token 提取脚本生成 `≤40` 行交接草稿（不消耗模型上下文）：

```bash
python3 ~/.orca/bots/shared-rules/extract_handoff_card.py \
  --jsonl ~/.claude/projects/<proj>/<session>.jsonl \
  [--scene rollover|cross-bot|worker-relay] \
  [--goal '一句话任务目标']
```

### 使用纪律
1. 脚本输出严格 `≤40` 行，可直接粘贴至 `--chat new` 或 `orca orchestration send --body-file`。
2. 人工/Bot 仅需校对 **「关键决策 / 禁止回退点」** 与 **「精确下一步动作」** 两栏即可交割，不重读历史全文。
3. 接棒方若需核查具体报错、参数或行号，一律按「原始上下文指针」用 `rg -n` 定点检索，禁止 `Read` 整读 `.jsonl`。

## 4. 单次终态回信纪律

1. **终态回信单次销账**：一律使用 `orca orchestration reply --id <msg_id>` 单次终态回信；不重复发送同一终态，确有新增事实或回答明确追问时按第 3 条据实回复。
2. **禁止接单回执与阶段进展逐段 reply**：接单、编码中、CI 排队等中间进度只写 `orca bot item comment <n>` 或执行 Item 评论，不另发 `handoff` 或 `reply`。
3. **真实阻塞与明确问答保留出口**：真正阻塞需拍板、终态交割、或回答明确问题（`question`）时，仍必须及时 `reply --id` 或按原场景 `handoff`，不得只写 Item comment 造成静默卡死；不按自然语言关键词猜测终态。

## 5. 验收两级分层与 Fail 路由

1. **Level 1（`fast-model:max` 可直接标 `Done`）**：仅限纯配置、语法、活体检查等二元验收的执行子 Item；通过后 `fast-model:max` 写台账并关闭对应 `Lead`/`Utility` 执行子 Item，不得自动关闭 `Planner` 端到端主 Item。
2. **Level 2（`fast-model:max` 仅做 A1 取证并标 `待复核`）**：凡涉及三维度 A/B、`SHADOW → ENFORCE`、Hook/路由/状态机、审查协议/模型路由、定时播报格式改版及 `Planner` 端到端主 Item，均属此级；`fast-model:max` 只把成对 A vs B 客观指标与证据写入 Item comment / 台账并标 `待复核`（Item 保持 `Waiting`），不单独唤醒强模，搭次日 `09:30` 晨报或 `Planner` 既有审核强模签收；不得自动关闭主 Item，不得以单边 B 数据或调用次数冒充成对三维度 A/B 门禁。
3. **Fail 路由**：未通过时先写客观报错/未达标证据到 Item comment（保持 `Waiting`）；确定性代码/测试/部署缺陷单跳打回 `Lead` 对应 `--item <n>` 子对话，方案/口径/A/B 回归问题单跳 `handoff` 唤醒 `Planner` `--chat new` 子对话。
## 6. Owner Needs you 人话优先
- Owner Needs you 卡片先用 1–2 句业务人话讲清核心矛盾、取舍与选项；行号/SHA/路径/内部术语仅放备注/评论，不另建平行文档。
