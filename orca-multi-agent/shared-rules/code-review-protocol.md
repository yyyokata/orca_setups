# 全队代码审查协议 v1.9（协调 Bot 调度与门禁流程 · 唯一事实 SSOT）

> 本文件仅由协调 Bot 消费，只保留调度与门禁流程；通用工程原则见 `engineering-principles.md`，审查动作/定级/举证口径见 `review-charter.md`，场景画像索引见 `production-reality-profile.md`。
> 适用所有纳管仓（`project-a`、`torch`、`shared-skills`、`orca_setups` 等）及**全队自研运维/监控/同步脚本**，全队 Bot 零豁免。优先级：明确用户要求 > 仓内 `AGENTS.md` > 本协议。
>
> 公共红线：
> - 同一协调 Bot 在 Worker 层隔离编排，**严禁跨 Bot 转包**；审查 Worker **禁调内置 `code-review`/`enhance` 或隐式扇出 Skill**，**严禁 `fast-model` 承担 A3/A4 审查、裁决或精简**。
> - **断奶条款**：消费 `review-pack.md` 的审阅 Worker 直接读包开工，**禁止**无条件全量 Read `INDEX.md`、`model-tier-table.md`、`ops-and-ci-gates.md`。

## 一、派单标签、唯一审查入口与提审前门禁

- **开发派单（输入）**：发往 `Lead`/`Utility` 的代码/脚本 `handoff` 必带 `[scope:small|medium|large]`（只读调研标 `[review:none]`，纯方案标 `[review:design]`）；禁手写 `[review:auto|L0-L3]`。
- **代码审查（唯一入口）**：一律经 `shared-rules/review_launch.py run --stage find|verify|slim-final|local-light`（兼容 `start|verify` 别名）自动直查 `work_ledger.sqlite` 并调用 `prep_review_pack.py` 算档、选模型、贴 `[review:L?]`，严禁手写审查 `worker-start`。
- **`--level L1|L2|L3` 纪律**：显式手工定档（`local-env` 真机 E2E 通过后可按 2027-01-01 Owner 拍板手工 `--level L1` 单席轻审）仅限本机分层授权；非 L3 高危单严禁手动升 L3，业务仓默认仍从严强审（`--min-level` 兼容保留）。
- **先本地测试过关再提审（R1 烟测硬阻断 & 台账交付件契约）**：立项时须在台账交付件（`acceptances`，`kind=test_deliverable`）写清**测试输入输出范围**（测试代码可由执行方自写），提审前须经 `work_ledger.py acceptance record-test` 落同 HEAD SHA 测试记录（`failed=0`、`rounds>=min_rounds`，`review_launch.py` 自动 `acceptance check-test` 硬阻断）实跑对应层级的真实测试（禁 `py_compile`/`--help` 浅检）：
  - **本机 `local-env` 基建/脚本/Hooks/桥接/台账**：提审前烟测必跑 **`bot:测试员` 真机多轮端到端**（禁 fake stub 冒充真机，禁把真机端到端拖到过审后才测；禁直接派测试任务给 `bot:测试员`）。
  - **正式业务仓（`torch`/`erdos`/`project-a` 等）**：提审前跑 **UT + 局部端到端**，直接复用既有编译环境（DevBox `devbox_smoke.py`），需 GPU/加速卡实机编译测试直接用 **L20 / MLU 机器**；唯一豁免（`--no-smoke-gate`）仅限他人无本地环境的只读远端 MR、纯文档单，或确无可测环境的目标（须声明「未验证边界」并由同 SHA 原生 CI 闭环）。
- **测试首检打回（`test_rejected`）**：审查 Worker 按 `review-charter.md` 第 0 步执行；`test_rejected` 为测试轮打回终态，**不计入 3 轮代码审查封顶**，并强制失效同 issue 的 `test_deliverable` 记录，须补测 `record-test` 后才能重新提审。

## 二、客观分级配法（L1 / L2 / L3）与行数口径

### 2.1 行数与测试隔离口径

矩阵行数与膨胀熔断（`REJECT_BLOAT`）仅计 **非测非文档生产代码新增/修改行（`prod_added_modified`）**（以 `prep_review_pack.py` 统计为准）；单测、文档、纯删除行，以及本机 `env` 工作目录下的独立测试集合目录（`~/Workspace/environment/tests/`，与 `orca_setups` 平级、不进 `orca_setups` 同步上传）与一次性回放/验证脚手架（`tools/replay_*.py`）**均不计入生产净增与升档/膨胀熔断**。

### 2.2 本机脚本与线上业务仓分层（自上而下硬配对矩阵：L3 → L2 → L1 命中即停）

- **本机 `local-env` 内部脚本分层原则**：重心放在**提审前真机多轮端到端实测**；在端到端已实测通过的前提下，审查收轻并重点聚焦**封装薄、结构简单、无外围脏绕道**（避免对非安全/非外发的内部工具反复跑重型双强多轮与重复 `slim-final`）；**线上业务/核心推理仓（`torch`/`project-a`/`erdos`）继续严格按下方矩阵从严强审**。

| 档位 | 判定条件（命中任一条） | Action 与强模型配法 |
|---|---|---|
| **L3（高危深审）** | ① 并发/锁/原子/显存/句柄/生命周期/CUDA Stream&Graph/多进程共享状态与恢复状态机；② 线上推理主链路（Scheduler/Batch/Pool/ReadyPool/Feature/RPC）、跨模块公共接口或 ABI 破坏性变更、核心路由/切流大改；③ 脱敏规则、凭据鉴权、自动外发写门禁；④ `prod_added_modified > 800` 或跨 `> 15` 生产文件；⑤ 触及 ①–③ 的串栈链顶 Ready 累计终审。 | `A0/A1（fast-model:max）→ 双强（frontier-model+reasoning-model）平行 Find → 强模型（frontier-model:max/reasoning-model:xhigh）Verify + Gap Sweep → A5` |
| **L2（异构双强标准审）** | 未命中 L3 且满足任一条：① 生产业务逻辑、常规功能/Bugfix、指标口径、Parser/状态流转、非机械重构（未落入 L1 ④ 白名单）；② 模块间接口/配置 Schema 变更、跨 `≥ 2` 生产文件联动；③ `crontab`/Hooks/`ci_watch`/`prep_review_pack`/静态审查核心规则；④ `prod_added_modified > 80` 或含控制流重写的重构。 | `A0/A1（fast-model:max）→ 强模型 A（reasoning-model:high）全 3 Subject Find → 异构强模型 B（frontier-model:high）Verify + Gap Sweep → A5` |
| **L1（单席强模型轻审）** | 未命中 L3/L2，落入白名单（即使独立合主干亦直走 L1）：① 纯文档/注释/非安全静态配置；② 纯单测/Fixture（0 生产改动，仍查假绿/膨胀）；③ 纯机械删 0-caller 死代码或废弃字段（不改保留分支）；④ 孤立单生产文件局部改（`≤ 80` 行、不改公共接口/Schema、不触并发/生命周期/写入/脱敏，或独立只读小工具）；⑤ 串栈中间 Draft MR，及符合条件的 R2+ 增量复核（增量 `≤ 200` 行且未涉接口/并发/状态机/安全）。 | `A0/A1（轻采或跳过）→ 1 席强模型`（首审 `reasoning-model:high` 或 `frontier-model:high`；R2+ 直走单席异构 `frontier-model:high` A4 Verify + Gap Sweep） |

### 2.3 硬防漏阀与升档

- **串栈中间 MR 临时独立合入重评**：原属 L2/L3 的中间 Draft 改独立合主干时，合前须按矩阵补回 L2/L3。
- **`ESCALATE_TO_L2` 红线**：L1 若发现跨文件契约破坏、并发/生命周期隐患或静默收紧旧合法输入，严禁放行，必输出 `ESCALATE_TO_L2` 补异构 A4 Verify + Gap Sweep；`local-light` 收窄口径见 `review-charter.md`。

## 三、波次、封顶与收口流程

- **R1 全量，R2+ 增量（三项防漏兜底）**：R2+ 默认只审本轮 Diff、已裁决项与直接回归，净改 >30 行或动测须刷静态卡；首行标 `本次验证范围` 与 `语义基准 SHA`。三类情形禁纯局部增量放行：① **合入/重放上游核心 MR**（涉状态机/调度/权限/生命周期）须补 1 轮语义交集复审；② **精简专项或 >1,000 行大单 R2 放行前**须对整 MR 文件跑 A0 全量盘点（`unused` 复跑至 0 新增不动点穿透级联死代码，兼查同名漂移与重复 fixture）；③ **运维/A0 脚本上线前**须用真实 CLI/数据样本干跑异常态并过强审。
- **合入前整单纯精简终审**：凡 `L2/L3` 或经历 `≥2` 轮返修/冲突对齐的提交，在决定转 Ready/合入主干前，须对最终完整 `BASE..HEAD` 独立过 1 轮单席纯精简终审（专审整单结构精简、测试精简与热路径语法级确定性开销，不受历史 P2 锁死限制；单轮一次过的 `scope:small`/`L1` 免跑）。
- **3 轮代码审查封顶与测试打回**：自动修补覆盖本次 `introduced` 全部 P0/P1（三 Subject 同权）；`scope:small` 直筛全量 P2/P3，`scope:medium|large` 最多留 ≤5 条单行 P2/P3 供过目；A4 终裁经 `work_ledger.py review-submit` 直写 `work_ledger.sqlite`，`p0==0 && p1==0 && !blocking` 或 `round>=3` 由代码物理锁死续审（`ORCA_OWNER_OVERRIDE=1` 例外）。**`test_rejected` 测试打回不计入 3 轮代码审查封顶**；连续 `test_rejected_count >= 3` 时 `review_launch.py` 输出非阻断告警供协调者核对测试范围。原则 ≤2 波、封顶 3 波。
- **远端线程与 Owner 卡片**：放行前清零远端 open 评审线程（机器评审线程 `review-bot`/`ai-reviewer` 自主闭环，见 `ops-and-ci-gates.md` §二）；仅缺线上画像（实质影响 P1/P2）或拟砍核心需求/契约时直接在对话/Needs you 题干问 Owner；Owner 卡先 1–2 句业务人话讲清核心矛盾、取舍与选项，行号/SHA/路径/内部术语仅放备注或评论，不另建平行文档。
