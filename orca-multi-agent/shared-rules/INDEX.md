# 全队共享规范 SSOT 索引（唯一目录入口）

> 适用范围：全队 **核心 3 业务/运维 Bot（Planner / Lead / Utility，历史别名 `Utility` 兼容保留）+ 惊舟（IM前厅）+ 测试员（Orca/env 可破坏真机靶子）** 及所有 Worker。
> **更新机制（Pull 按需现读）**：本目录下文件原地改写即全队生效；各 Bot 仅在 `SOUL.md` / `MEMORY.md` 留 1 行无版本号哑指针，**禁止抄写版本号或规则摘要，禁止因改规则群发同步邮件**。

| 文件 | 适用场景（按需现读） |
|---|---|
| `engineering-principles.md` | **全队母本**：顶层 3 原则（第一性原理、剃刀原则、Top-Down）与编码/结构/测试核心实践（规划/编码/审查三方共用，审查包全文直注） |
| `owner-collaboration.md` | **直面 Owner 规范**：表达汇报顺序、自然业务中文、展示类改动先出预览、催问即答与清卡（仅 `Planner`/`Utility`/`惊舟` 共用） |
| `code-review-protocol.md` | 审查调度与门禁协议（`review_launch.py`、`[scope:*]`、L1–L3 矩阵、3 轮封顶与 `test_rejected` 豁免；配套 `review-charter.md` 与 `profiles/*.md`） |
| `production-reality-profile.md` | 线上实际情况画像入口（按场景分拆至 `profiles/*.md`，供审查概率过滤与共建） |
| `model-tier-table.md` | 模型定位与池子职责、合法 `effort` 唯一表、Action（A0–A5）、全队 5 Bot 边界与 T0–T4 分级 |
| `ops-and-ci-gates.md` | 防死锁/CI/`ci_watch`/DevBox 单槽位门禁、Issue 驱动与 `coding`/`deploy` 锁区分、外部写授权边界表、三维度 A/B 验收门禁 |
| `session-and-handoff.md` | 上下文降噪、Rollover 阈值与 Home 自动换新、标准 `≤40` 行交接卡（`extract_handoff_card.py`）、子对话即完即关与验收分层 |
| `doc-hygiene-and-ssot.md` | 四层文档正交定义（`AGENTS`/`shared-rules`/`SOUL`/`MEMORY`）与每日 SSOT 语义精炼机制 |
