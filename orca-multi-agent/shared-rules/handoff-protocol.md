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
