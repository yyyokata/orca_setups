# 全队共享规范 SSOT 索引（唯一目录入口）

> 适用范围：全队 **核心 3 业务/运维 Bot（Planner / Lead / Utility，历史别名 `Utility` 兼容保留）+ 惊舟（IM前厅）+ 测试员（Orca/env 可破坏真机靶子）** 及所有 Worker。
> **更新机制（Pull 按需现读）**：本目录下文件原地改写即全队生效；各 Bot 仅在 `SOUL.md` / `MEMORY.md` 留 1 行无版本号哑指针，**禁止在各 Bot 文档中抄写版本号或条款摘要，禁止因改规则群发「规则同步」邮件**。

| 文件 | 适用场景（按需现读） |
|---|---|
| `model-tier-table.md` | 模型定位与池子职责、合法 `effort` 红线、Action（A0–A5）、全队 Bot 边界、T0–T4 与灰度打标 |
| `code-review-protocol.md` | 3 正交 Subject × 4 Action、L1–L3、P0–P3 与精简纪律；**唯一审查入口 `review_launch.py run --stage find\|verify\|slim-final\|local-light` + `--level L1\|L2\|L3` + `[scope:small\|medium\|large]`（严禁手写 `[review:L*]`）**；同目录 `prep_review_pack.py` 为 A0 静态证据包；状态与交付件统一落 `work_ledger.sqlite` |
| `production-reality-profile.md` | 线上实际情况画像（A4 概率过滤唯一参照；缺维度时向 Owner 提 1 句问题原地补齐） |
| `ops-and-ci-gates.md` | 防死锁硬门禁、0-Token CI 观察器（`ci_watch.py`）、共享 MR+Item SQLite 增量台账（`mr_ledger.py`，`sync`/`query`/`render`/`ack`，`owner_ack_sha`/`decided_note` 防重复置顶）、严禁 LLM 当并发交警、外部写授权边界表、成本改动标准 A/B 门禁；DevBox 固定单槽位烟测入口（`shared-rules/devbox_smoke.py`）。 |
| `context-noise-rules.md` | 对话降噪纪律、Rollover 阈值、Home 1 次压缩免请示换新、子对话即完即关 |
| `handoff-protocol.md` | 换新 / 跨 Bot / 停滞 `≤40` 行标准交接卡格式（配套 `extract_handoff_card.py`、`repomap.py`） |
| `doc-hygiene-and-ssot.md` | 三层事实源边界、单文件 `≤8KB` 天花板、去版本号哑指针与 Pull-on-read 更新纪律 |
