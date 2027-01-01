# 全队代码审查协议 v1.8（唯一事实 SSOT）

<!-- review:common:start -->
> 适用所有纳管仓（`project-a`、`torch`、`shared-skills`、`orca_setups` 等）及**全队自研运维/监控/同步脚本**，全队 Bot 零豁免。优先级：明确用户要求 > 仓内 `AGENTS.md` > 本协议。
>
> 公共红线：
> - 同一协调 Bot 在 Worker 层隔离编排，**严禁跨 Bot 转包**；审查 Worker **禁调内置 `code-review`/`enhance` 或隐式扇出 Skill**，**严禁 `fast-model` 承担 A3/A4 审查、裁决或精简**。
> - **断奶条款**：消费 `review-pack.md` 的审阅 Worker 直接读包开工，**禁止**无条件全量 Read `INDEX.md`、`model-tier-table.md`、`ops-and-ci-gates.md`。
<!-- review:common:end -->

<!-- review:subjects:start -->
## 一、三个正交审查对象（Subjects，同权直改免请示）

完整审查必覆 3 维，**严禁按 Role 切块丢维度；精简性与正确性、性能完全同权，审查即直接下整改，免请示 Owner**：

1. **正确性**：逻辑、状态机/边界/并发安全、设计预期与 `AGENTS.md`（报规范违背必引条款与代码行）。
2. **性能**：区分两类边界——在线服务热路径（每请求/每 batch 主链路）的**语法级确定性开销**（可避免的堆分配、格式化、拷贝、锁/缓存行争用等）直定 P1（只指机制与频次，禁编造耗时数字）；冷路径/离线工具或语法上无法确定的推测性性能担忧严禁定 P1。
3. **精简性（直接整改免请示）**：强制两层——
   - **架构精简与模块归属（反过度工程 + 反抽象不足，双向对称）**：
     - *反过度工程（前置到 Spec 定稿前，Spec 不豁免质疑）*：规划派编码前与代码审查阶段均须对照 `production-reality-profile.md` 真实定位退后一步做整单 3 问：① **定位与威胁模型是否错配**（如轻量 Skill 写重型防篡改沙箱引擎）；② **职责是否越位或重复造轮子**（重复实现 `clang-tidy`/ByteLinter/`clangd`/Ruff/Pyrefly/stdlib 已有能力，或把语义判断硬塞进机械脚本；同时警惕为守零依赖而手搓高复杂度劣质轮子）；③ **对照最小端到端主链路多出哪些非必要层**（删掉是否主功能等价？**自建消费者只证接线，不证必要**）。命中即规划期撤回或 A3/A4 直接定 **P1 退回瘦身**。**契约与实现分离**：仅业务目标、外部接口语义与明确禁止项受契约保护（砍这些才问 Owner）；Spec/设计稿中的内部实现手段一律不豁免精简与热路径审查。
     - *反抽象不足与三级收敛硬底线（Owner 不可退让，只看职责不看调用方数）*：① **一级 `common/`**——模块无关、零业务依赖的通用基础功能，哪怕仅 1 处调用也必进 `common/`（严禁写成业务模块原地函数，严禁反向导入业务）；② **二级 `<模块>/utils.py`**——带领域语义、可独立复用且无状态持有的工具收敛至所属模块 `utils.py`（不建空 `utils`；混有中立基础与业务规则时拆开归位）；③ **三级业务实现本体**——状态所有者、完整流程、生命周期留业务模块，**严禁以“调用方 `<2`/仅 1 处”判清晰函数为过度封装或强迫内联**；④ **散落守卫（Shotgun Guard）**——同一业务不变量在 ≥2–3 处平行分支重复手写 `if` 时必须报警收口。
     - *结构四坏味道与邻域 3 问*：评估精炼度禁唯行数论，同步查①过度封装（无语义增值的透传空壳或单实现冗余框架）②对象责任不清③过度派生④模块职责与目录不匹配；新增/移动/改名必核：放对目录、名实相符、无循环/反向依赖。
     - *观测打点 Top-Down*：先保顶层总账与北极星准确再逐层下钻（未覆盖段可显式标 `unknown`），禁自底向上堆砌孤立散碎打点。
   - **实现精简与防单测膨胀**：消重复、空壳与死代码；单测守 4 原则：① 原地替换弱用例不叠数量；② 等价类表驱动、只测公共契约/状态机/并发/资源清理；③ 减法优先、禁假 Mock 凑数，测不到标「未验证边界」；④ 快慢分层。
   - **阶段边界**：正确性可补必要回归测；精简阶段**只删不增**。
<!-- review:subjects:end -->

## 二、四个执行动作（Actions）与低成本接入

- **A0/A1 · 客观采集与按需切片（脚本 + `fast-model:max`）**：固定 `BASE..HEAD` 只读快照、diff 与静态卡（Python 用 `python-static-review`；exit `2` 拒收、`1` 禁下负面结论）。原则三分类：① `[auto:A0]` 机械项不进 A3 提示词；② `[always:arch]`（≤40 行必附）含仓根/改动目录 `AGENTS.md` 与短目录职责图；③ `[on-demand]` 按 Diff 命中摘原文；④ **邻域拓扑（~1–2KB）**：`repomap.py` + callers/callees + 目录/`common/` 邻域摘要；A1 只摘原文，**禁意译与主观结论**。
<!-- review:a3:start -->
- **A3 · 同 Subject 独立发现（`frontier-model`/`reasoning-model`）**：消费 A1 切片并行 `Read` 外层函数；必做：① **旧契约等价性与守卫收紧审计**（查并行/切分/缓存/收紧校验后是否误拒原合法输入、fallback 是否真恢复原语义，并反查同模块 Error 负例单测是否被提前截胡成「假绿」）；② 跨文件调用链追踪；③ **性能与双层精简/归属核验**。
<!-- review:a3:end -->
<!-- review:a4:start -->
- **A4 · 三态验证、定级矩阵与裁决（异构强模型）**：
  - 逐条核源码落三态：**`CONFIRMED`**（合法输入→错输出+源码行）、**`PLAUSIBLE`**（机制已证、依赖线上特征，必写缺何信息）、**`REFUTED`**（必引反证行）。
  - **统一概率与定级过滤**：`PLAUSIBLE` 查 `production-reality-profile.md`（缺维禁抹除，标「待补线上画像」）；`CONFIRMED` 同样强制过第四节定级矩阵，非法/自相矛盾上游输入 ≠ 有效问题。L2/L3 同步做 **Gap Sweep**（提函数掉 guard、锁收缩、默认翻转、替身漏并发）。
  - **远端线程前置清查**：放行前须将远端全部未关闭评审线程（含机器低危项）喂入 A4 逐条源码反证定级。
  - **穷尽同类扫描**：任何死分支/重复守卫/冗余兜底 P1，必须本轮对全部改动函数和同控制流穷尽扫一次并列齐全部同类实例，禁止局部一处导致多轮挤牙膏。
<!-- review:a4:end -->
- **A5 · 汇总同步（`fast-model:max`/协调者）**：输出自然工程中文可定位短表、归属与必填「**未验证边界**」，不改写 A4 裁决。

<!-- review:tiers:start -->
## 三、客观分级配法（L1 / L2 / L3）

### 3.1 派单标签、唯一审查入口与烟测门禁（由 `pre_bash_guard.py` / `review_launch.py` 硬固化）

- **开发派单（输入）**：发往 `Lead`/`Utility` 的代码/脚本 `handoff` 必带 `[scope:small|medium|large]`（只读调研标 `[review:none]`，纯方案标 `[review:design]`）；禁手写 `[review:auto|L0-L3]`。
- **代码审查（唯一入口）**：一律经 `shared-rules/review_launch.py run --stage find|verify|slim-final|local-light`（兼容 `start|verify` 别名）自动直查 `work_ledger.sqlite` 并调用 `prep_review_pack.py` 算档、选模型、贴 `[review:L?]`，严禁手写审查 `worker-start`。
- **`--level L1|L2|L3` 纪律**：显式手工定档（`local-env` 真机 E2E 通过后可按 2027-01-01 Owner 拍板手工 `--level L1` 单席轻审）仅限本机分层授权；非 L3 高危单严禁手动升 L3，业务仓默认仍从严强审（`--min-level` 兼容保留）。
- **先本地测试过关再提审（R1 烟测硬阻断 & 台账交付件契约）**：立项时须在台账交付件（`acceptances`，`kind=test_deliverable`）写清**测试输入输出范围**（测试代码可由执行方自写），提审前须经 `work_ledger.py acceptance record-test` 落同 HEAD SHA 测试记录（`failed=0`、`rounds>=min_rounds`，`review_launch.py` 自动 `acceptance check-test` 硬阻断）实跑对应层级的真实测试（禁 `py_compile`/`--help` 浅检）：
  - **本机 `local-env` 基建/脚本/Hooks/桥接/台账**：提审前烟测必跑 **`bot:测试员` 真机多轮端到端**（禁 fake stub 冒充真机，禁把真机端到端拖到过审后才测；禁直接派测试任务给 `bot:测试员`）。
  - **正式业务仓（`torch`/`erdos`/`project-a` 等）**：提审前跑 **UT + 局部端到端**，直接复用既有编译环境（DevBox `devbox_smoke.py`），需 GPU/加速卡实机编译测试直接用 **L20 / MLU 机器**；唯一豁免（`--no-smoke-gate`）仅限他人无本地环境的只读远端 MR、纯文档单，或确无可测环境的目标（须声明「未验证边界」并由同 SHA 原生 CI 闭环）。

### 3.2 行数与测试隔离口径

矩阵行数与膨胀熔断（`REJECT_BLOAT`）仅计 **非测非文档生产代码新增/修改行（`prod_added_modified`）**（以 `prep_review_pack.py` 统计为准）；单测、文档、纯删除行，以及本机 `env` 工作目录下的独立测试集合目录（`~/Workspace/environment/tests/`，与 `orca_setups` 平级、不进 `orca_setups` 同步上传）与一次性回放/验证脚手架（`tools/replay_*.py`）**均不计入生产净增与升档/膨胀熔断**。

### 3.3 本机脚本与线上业务仓分层（自上而下硬配对矩阵：L3 → L2 → L1 命中即停）

- **本机 `local-env` 内部脚本分层原则**：重心放在**提审前真机多轮端到端实测**；在端到端已实测通过的前提下，审查收轻并重点聚焦**封装薄、结构简单、无外围脏绕道**（避免对非安全/非外发的内部工具反复跑重型双强多轮与重复 `slim-final`）；**线上业务/核心推理仓（`torch`/`project-a`/`erdos`）继续严格按下方矩阵从严强审**。

| 档位 | 判定条件（命中任一条） | Action 与强模型配法 |
|---|---|---|
| **L3（高危深审）** | ① 并发/锁/原子/显存/句柄/生命周期/CUDA Stream&Graph/多进程共享状态与恢复状态机；② 线上推理主链路（Scheduler/Batch/Pool/ReadyPool/Feature/RPC）、跨模块公共接口或 ABI 破坏性变更、核心路由/切流大改；③ 脱敏规则、凭据鉴权、自动外发写门禁；④ `prod_added_modified > 800` 或跨 `> 15` 生产文件；⑤ 触及 ①–③ 的串栈链顶 Ready 累计终审。 | `A0/A1（fast-model:max）→ 双强（frontier-model+reasoning-model）平行 Find → 强模型（frontier-model:max/reasoning-model:xhigh）Verify + Gap Sweep → A5` |
| **L2（异构双强标准审）** | 未命中 L3 且满足任一条：① 生产业务逻辑、常规功能/Bugfix、指标口径、Parser/状态流转、非机械重构（未落入 L1 ④ 白名单）；② 模块间接口/配置 Schema 变更、跨 `≥ 2` 生产文件联动；③ `crontab`/Hooks/`ci_watch`/`prep_review_pack`/静态审查核心规则；④ `prod_added_modified > 80` 或含控制流重写的重构。 | `A0/A1（fast-model:max）→ 强模型 A（reasoning-model:high）全 3 Subject Find → 异构强模型 B（frontier-model:high）Verify + Gap Sweep → A5` |
| **L1（单席强模型轻审）** | 未命中 L3/L2，落入白名单（即使独立合主干亦直走 L1）：① 纯文档/注释/非安全静态配置；② 纯单测/Fixture（0 生产改动，仍查假绿/膨胀）；③ 纯机械删 0-caller 死代码或废弃字段（不改保留分支）；④ 孤立单生产文件局部改（`≤ 80` 行、不改公共接口/Schema、不触并发/生命周期/写入/脱敏，或独立只读小工具）；⑤ 串栈中间 Draft MR，及符合条件的 R2+ 增量复核（增量 `≤ 200` 行且未涉接口/并发/状态机/安全）。 | `A0/A1（轻采或跳过）→ 1 席强模型`（首审 `reasoning-model:high` 或 `frontier-model:high`；R2+ 直走单席异构 `frontier-model:high` A4 Verify + Gap Sweep） |

### 3.4 两条硬防漏阀

- **串栈中间 MR 临时独立合入重评**：原属 L2/L3 的中间 Draft 改独立合主干时，合前须按矩阵补回 L2/L3；
<!-- review:tiers:end -->
<!-- review:l1:start -->
- **`ESCALATE_TO_L2` 红线**：L1 若发现跨文件契约破坏、并发/生命周期隐患或静默收紧旧合法输入，严禁放行，必输出 `ESCALATE_TO_L2` 补异构 A4 Verify + Gap Sweep；
<!-- review:l1:end -->

<!-- review:matrix:start -->
## 四、严重度定级（触发难易度 × 严重程度 × 影响面，三 Subject 同权）

禁拿生产/CTF 标尺硬套离线工具：

| 级别 | 生产在线服务（Torch / project-a 核心） | 离线工具 / 静态检查 / 内部脚本 | 精简性（全仓适用，直接整改免请示） | 门禁与自动修 |
|---|---|---|---|---|
| **P0** | 崩溃、静默算错、死锁、显存/句柄泄漏、凭据/鉴权泄露 | **常规高频用法**崩溃、损仓/损数据或泄凭据 | 生产公共头塞测试 Hook、循环/反向依赖 | **必修，阻断合入** |
| **P1** | 真实流量/常规配置可触发的逻辑错，或热路径上语法级确定的可避免开销（非推测性） | **常见真实代码**高频误报/漏报或功能回归 | **违背记录源唯一（同一份状态分散在多个文件/库或双写漂移）、过度工程/结构冗余、重复造轮子、无 CI 仓塞重型 `tests/`、死代码/无语义壳、假绿单测（原地改测真路径或删）、假 Mock/单测膨胀（见 `testing-playbook.md`）、违背三级收敛放错目录**（按结构形态判定，不按绝对行数定级） | **本次 `introduced` 必修；`pre_existing` 登记或顺手清，不卡单** |
| **P2** | 极端配置/低概率异常瑕疵（非法/矛盾上游输入及语法无法确定的性能猜测直接忽略） | 罕见语法、极低概率竞态/TOCTOU | 极零星局部可读性微调（非结构重复/冗余） | **不阻断；禁多轮自动修** |
| **P3** | 轻微风格/可读性建议 | 同左 | 轻微命名/注释洁癖 | **绝不卡审、不派修** |
<!-- review:matrix:end -->

<!-- review:discipline:start -->
## 五、波次、作用域与防“垃圾补丁”纪律

- **R1 全量，R2+ 增量（三项防漏兜底）**：R2+ 默认只审本轮 Diff、已裁决项与直接回归，净改 >30 行或动测须刷静态卡；首行标 `本次验证范围` 与 `语义基准 SHA`。三类情形禁纯局部增量放行：① **合入/重放上游核心 MR**（涉状态机/调度/权限/生命周期）须补 1 轮语义交集复审；② **精简专项或 >1,000 行大单 R2 放行前**须对整 MR 文件跑 A0 全量盘点（`unused` 复跑至 0 新增不动点穿透级联死代码，兼查同名漂移与重复 fixture）；③ **运维/A0 脚本上线前**须用真实 CLI/数据样本干跑异常态并过强审。
- **合入前整单纯精简终审**：凡 `L2/L3` 或经历 `≥2` 轮返修/冲突对齐的提交，在决定转 Ready/合入主干前，须对最终完整 `BASE..HEAD` 独立过 1 轮单席纯精简终审（专审整单结构精简、测试精简与热路径语法级确定性开销，不受历史 P2 锁死限制；单轮一次过的 `scope:small`/`L1` 免跑）。
- **收敛与 P2/P3 物理锁死**：自动修补覆盖本次 `introduced` 全部 P0/P1（三 Subject 同权）；`scope:small` 直筛全量 P2/P3，`scope:medium|large` 最多留 ≤5 条单行 P2/P3 供过目；A4 终裁经 `work_ledger.py review-submit` 直写 `work_ledger.sqlite`，`p0==0 && p1==0 && !blocking` 或 `round>=3` 由代码物理锁死续审（`ORCA_OWNER_OVERRIDE=1` 例外）。原则 ≤2 波、封顶 3 波。
- **反垃圾补丁与概率过滤**：禁为低概率 P2/P3 叠防御补丁或特化单测，前轮膨胀优先回退；极低概率边缘问题直筛不扰 Owner；机器评审线程（`review-bot`/`ai-reviewer`）自主闭环（见 `ops-and-ci-gates.md` §二）；仅缺线上画像（实质影响 P1/P2）或拟砍核心需求/契约时直接在对话/Needs you 题干问 Owner。放行前清零远端 open 评审线程。
- **Owner Needs you 人话优先**：Owner 卡先 1–2 句业务人话讲清核心矛盾、取舍与选项；行号/SHA/路径/内部术语仅放备注或评论，不另建平行文档。
<!-- review:discipline:end -->
