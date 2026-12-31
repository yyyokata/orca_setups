# 全队代码审查协议 v1.7（唯一事实 SSOT）

<!-- review:common:start -->
> 适用所有纳管仓（`project-a`、`torch`/`project-b`、`shared-skills`、`orca_setups` 等）及**全队自研脚本/工具代码（含 `Utility` 负责的 A0 运维、巡检、监控与脱敏同步脚本）**，标准完全客观统一，**核心 3 业务/运维 Bot（Planner / Lead / Utility）+ 惊舟（IM前厅）+ 测试员（Orca/env 可破坏真机靶子）全队零豁免**。优先级：明确用户要求 > 仓内 `AGENTS.md` > 本协议。
>
> 公共审查执行红线（所有 Action/Worker 适用）：
> - 按 Action 分工，同一协调 Bot 在 Worker 层隔离编排，**严禁跨 Bot 转包**；审查 Worker **禁调内置 `code-review`/`enhance` 或隐式扇出 Skill**，**严禁 `fast-model` 承担 A3/A4 审查、裁决或精简**。
> - **审阅 Worker 断奶条款**：消费 `review-pack.md` 的审阅 Worker 直接读包开工，**禁止**无条件全量 Read `INDEX.md`、`model-tier-table.md`、`ops-and-ci-gates.md`。
<!-- review:common:end -->

<!-- review:subjects:start -->
## 一、三个正交审查对象（Subjects，同权直改免请示）

完整审查必覆 3 维，**严禁按 Role 切块丢维度；精简性与正确性、性能完全同权，审查即直接下整改，无需额外请示 Owner**：

1. **正确性**：逻辑、状态机/边界/并发安全、设计预期与 `AGENTS.md`（报规范违背必引条款与代码行，禁泛谈风格）。
2. **性能**：热点复杂度、锁/资源争用、内存/显存与拷贝、吞吐与 P99（对照线上画像评估，禁编造耗时）。
3. **精简性（直接整改免请示）**：强制两层——
   - **架构精简与模块归属（双向对称：反过度工程 + 反抽象不足）**：
     - *反过度工程（架构审查前置到 Spec 定稿前，Spec 不豁免质疑）*：**规划定稿派编码前**必须先对照 `production-reality-profile.md` 中的仓库真实画像（如 `shared-skills` 就是轻量 Skill 仓）与团队既有工具生态做架构审，**定位错配的 Spec 一开始就撤回重写，绝不等写完再靠代码审查返工**。代码审查阶段（尤其新工具/新模块/大重构及多段增量收口前）同样**严禁只核“实现是否符合 Spec”或只看局部增量 Diff**，必须退后一步对端到端整单做 3 问核查：① **定位与威胁模型是否错配**（如轻量离线 Skill 却按不可信线上安全沙箱去写全仓防篡改扫描、封包哈希与手写多层校验引擎）；② **职责是否越位或重复造轮子**（是否重复实现底层/团队既有工具如 `clang-tidy`/ByteLinter/`clangd`/Blade `compdb`/Ruff/Pyrefly/标准库 `ast` 已有能力，或把本该交由下游强模型判断的复杂语义硬塞进前置机械脚本）；③ **对照最小端到端核心链路多出了哪些非必要层**（删掉它端到端主功能是否等价？**自建消费者只证接线，不证必要**）。凡命中上述架构错配、冗余抽象、重复造轮子或 0-caller 死符号，一律在规划期撤回或 A3/A4 直接定级 **P1 退回重构瘦身**（仅当会砍掉 Owner 明确点名的核心需求或破坏对外公共契约时才问 Owner）。
     - *反抽象不足（散落守卫 / Shotgun Guard）*：凡同一业务不变量（准入、隔离、权限、状态回写策略）被迫在 **≥2–3 处平行分支**里重复手写 `if` 校验时，**哪怕单次 MR 改动很小也必须报警**，质疑校验模块在流程里的抽象边界是否缺失，优先在统一入口/边界收口，杜绝后续新分支天然漏防。
     - *邻域 3 问*：新增/移动/改名文件或抽象必核：① 放对目录了吗（通用逻辑下沉 `utils/`/公共底座、不污染 `utils/`、不与邻域重叠）？② 名实相符吗？③ 无循环/反向依赖？
   - **实现精简与防单测膨胀**：消重复、薄封装与死代码；单测守 4 原则：① 优先原地替换弱用例不叠数量；② 等价类表驱动、只测公共契约/状态机/并发与资源清理，禁一 Bug 一重型用例；③ 减法优先、禁假 Mock 凑数，测不到标「未验证边界」；④ 快慢分层（毫秒快测进 Unit CI，秒级重测分层）。
   - **阶段边界**：正确性可补必要回归测；精简阶段**只删不增**。
<!-- review:subjects:end -->

## 二、四个执行动作（Actions）与低成本接入

- **A0/A1 · 客观采集与按需切片（脚本 + `fast-model:max`）**：
  - 固定 `BASE..HEAD` 只读快照、diff 与静态卡（Python/project-a 用 `Workspace/.agents/skills/python-static-review` + `/tmp/static-review-env/bin/python -I -B`；exit `2` 拒收、`1` 禁下负面结论；仅证机械结构）。
  - **原则三分类与邻域拓扑**：① `[auto:A0]` 机械项在原则文档指 A0 规则 ID，**不进 A3 提示词**；② `[always:arch]`（≤40 行必附）含仓根+改动目录 `AGENTS.md`（动测挂 `tests/AGENTS.md`）+ 极短目录职责图与不变量；③ `[on-demand]` 厚文档按 Diff 命中摘原文，未命中只给 1 行 `标题+行号`；④ **邻域拓扑（~1–2KB）**：`repomap.py` + `修改函数→callers/callees file:line` + 新增/改名时附改动目录与 `utils/`/`common/` 邻域摘要；⑤ A1 只摘原文，**禁意译、禁主观结论**。
<!-- review:a3:start -->
- **A3 · 同 Subject 独立发现（`frontier-model`/`reasoning-model`）**：消费 A1 切片并行 `Read` 外层函数；必做：① **旧契约等价性与守卫收紧审计**（先列旧路径不变量与合法契约单测，再查并行化/切分/缓存/收紧前置校验后哪些原本合法的输入会被误拒、fallback 是否真能恢复原语义；凡新增/收紧前置校验，必反查同模块断言 Error 的负例单测是否被提前截胡成「假绿」）；② 跨文件调用链追踪；③ **性能与双层精简/归属核验**（双向查过度工程与散落守卫抽象不足）。
<!-- review:a3:end -->
<!-- review:a4:start -->
- **A4 · 三态验证、定级矩阵与裁决（异构强模型）**：
  - 逐条核源码落三态：**`CONFIRMED`**（合法输入→错输出+源码行）、**`PLAUSIBLE`**（机制已证、依赖线上特征，必写缺何信息）、**`REFUTED`**（必引反证行）。
  - **统一概率与定级过滤**：`PLAUSIBLE` 查 `production-reality-profile.md`（缺维禁抹除，标「待补线上画像」）；`CONFIRMED` **同样强制过第四节定级矩阵**，语法反例或需上游发送非法/矛盾输入 ≠ 有效问题。L2/L3 同步做 **Gap Sweep**（提函数掉 guard、锁收缩、默认翻转、替身漏并发）。
  - **远端线程前置清查**：放行前须将远端全部未关闭评审线程（**含机器评论标“低危”项**）喂入 A4 逐条源码反证定级，不得因机器标低危而跳过。
<!-- review:a4:end -->
- **A5 · 汇总同步（`fast-model:max`/协调者）**：输出可定位短表、归属（`important`/`pre_existing`/`nit`）与必填「**未验证边界**」，不改写 A4 裁决。

<!-- review:tiers:start -->
## 三、客观分级配法（L1 / L2 / L3）

### 3.1 强制派单标签与唯一审查入口（输入与结果拆分，代码物理硬闸）

- **开发/整改派单（输入标签）**：发往 `Lead`/`Utility` 的代码或脚本 `handoff` **必须**携带 `[scope:small|medium|large]`（非改代码的纯只读调研/诊断标 `[review:none]`，纯方案/架构/RFC 标 `[review:design]`）。**已废弃 `[review:auto]`，严禁在开发派单手写 `[review:L0|L1|L2|L3]`**（由 `pre_bash_guard.py` 物理拦截）。
- **代码审查派单（结果标签与唯一入口）**：`[review:L0|L1|L2|L3]` 仅作审查结果标签，**严禁协调 Bot 手写 `orca orchestration worker-start` 派 A3/A4 代码审查或手挑模型**；一律通过单一入口 `~/.orca/bots/shared-rules/review_launch.py start|verify` 自动调用 `prep_review_pack.py` 算档、静态选模型/effort、自动贴 `[review:L?]` 并登记 `dispatch_id`（手写审查 `worker-start` 由 `pre_bash_guard.py` 直接 `deny`）。
- **A2 提审前烟测门禁（R1 默认硬阻断）**：本地 A2 编码提审 R1 默认必须通过 `review_launch.py start --smoke-cmd '<端到端实跑烟测命令>'`（或提前落盘同 HEAD SHA 且 `exit_code=0` 的 `<out>/smoke_evidence.json`）验证 `exit=0` 后方可进入强模型审阅；缺失、SHA 过期或非 0 一律 `[smoke-gate][BLOCK]` 退出 2。**烟测质量底线**：必须按真实默认参数与目标运行环境端到端跑通并核对结果（如不加特例开关的默认调用、`--json` 输出解析、cron 最小 `PATH`、门禁正反拦截实测），严禁拿 `py_compile`/`--help` 或绕过默认路径的浅检查过关。
- **灰度新功能测试同审与 `bot:测试员` 高速真机靶子实测（2026-12-29/30 Owner 拍板）**：谁灰度新功能或改核心 Orca/env 脚本，提交里必须自带精简、直击真实核心场景的对应测试（不写假绿、不堆重型框架；`shared-skills` 仓继续免 `tests/`）并**随代码一起过 review** 核查场景覆盖；凡涉及 Orca 真实对话/状态交互的功能（关闭子对话、僵尸解锁、Home 换新、跨 Bot 通信、告警/播报投递等），上线前由 `Lead`/A2 测试 Worker **直接拿 `bot:测试员` 当可破坏真实靶子做「时间/阈值压缩的高速真机测试」**——脚本开放极简阈值覆写（如把 6h/2h/24h 闲置压成 `1m`/`30s`、把 4MB 换新压成 `20KB`），在 `bot:测试员` 上真实构造各类对话与僵尸现场并跑真 `--live` 1–2 分钟内闭环验真 Orca 服务端状态；**严禁把写测试或跑测试派给 `bot:测试员`，也严禁用 fake stub 冒充真机实测**。
- **烟测门禁唯一豁免**：仅以下三类场景可显式加 `--no-smoke-gate` 豁免，其余场景禁止绕过：① 审查他人无本地运行环境的只读远端 MR；② 纯文档单；③ C++ 仓的 `org-a/torch`、`org-a/erdos` 纯 CPU / 无 GPU 可编译目标在提审 R1 前优先走 `devbox_smoke.py` 固定单槽位增量编译/CPU 单测，直接经 `review_launch.py start --smoke-cmd` 接入（仅作提审前快速反馈，绝不替代原生 CI）；仅 GPU/CUDA-only、超重依赖（如全量 archon/telemetry）或需 GPU 运行时而无法在无 GPU 机器编测的目标才可 `--no-smoke-gate`，并在「未验证边界」声明、推送后以同 SHA 原生 CI 闭环。

### 3.2 行数统计口径硬规定

矩阵行数一律指 **非测非文档生产代码新增/修改行（`prod_added_modified`）**：单测文件、纯文档与纯删除行（`deleted_lines`）均不计入升档额度；**单测改动仍纳入审查范围**。文件三分类（`doc_files` / `test_files` / `prod_files`）与口径以 `prep_review_pack.py` 的 `prod_files_count` / `prod_added` / `prod_deleted` 为准。

### 3.3 自上而下硬配对矩阵

按 L3 → L2 → L1 顺序自上而下匹配，命中即停（高危维度优先于行数）：

| 档位 | 判定条件（命中任一条） | Action 与强模型配法 |
|---|---|---|
| **L3（高危深审）** | ① 并发/锁/原子/显存/句柄/对象生命周期/CUDA Stream&Graph/多进程共享状态与故障恢复状态机；② 线上推理主链路（Scheduler/Batch/Pool/ReadyPool/Feature 入口/RPC 协议）、跨模块公共接口或 ABI 破坏性变更、核心路由/切流决策引擎大改；③ 公开仓脱敏核心规则、凭据/鉴权逻辑、自动外发写操作门禁（Approve/Merge/线上扩缩容/生产写入）；④ `prod_added_modified > 800` 行或跨 `> 15` 个生产文件；⑤ 触及 ①–③ 的多 MR 串栈线链顶 Ready 累计终审。 | `A0/A1（fast-model:max）→ 双强（frontier-model+reasoning-model）平行 Find → 强模型（frontier-model:max/reasoning-model:xhigh）Verify + Gap Sweep → A5` |
| **L2（异构双强标准审）** | 未命中 L3 且满足任一条：① 生产业务逻辑、常规功能/Bugfix、指标/收益口径、Parser/状态流转、错误恢复、非机械重构（不含已完整落入下方 L1 ④ 白名单的孤立低风险单文件局部改动）；② 新增/修改模块间接口、配置 Schema、跨 `≥ 2` 个生产文件联动变更；③ `crontab` 调度、Hooks 拦截器、CI 监控门禁（`ci_watch.py`）、静态证据准入脚本（`prep_review_pack.py`）、静态审查引擎核心规则；④ `prod_added_modified > 80` 行，或含控制流重写的精简重构（非纯删 0-caller）。 | `A0/A1（fast-model:max）→ 强模型 A（reasoning-model:high）全 3 Subject Find → 异构强模型 B（frontier-model:high）Verify + Gap Sweep → A5` |
| **L1（单席强模型轻审，废除“凡独立合入主干一律 L2”的旧一刀切）** | 未命中 L3 且未命中 L2，落入明确白名单（即使独立合入主干也直接走 L1）：① 纯文档/注释/文案/非路由非安全静态配置微调；② 纯单测/回归用例/Fixture（0 生产改动，仍强制查假绿/假 Mock/膨胀）；③ 纯机械删除瘦身（仅删已确认 0-caller 死代码、Owner 已拍板废弃字段或注释废块，不改保留分支控制流）；④ 孤立低风险单文件局部改动（仅 1 个生产文件、`prod_added_modified ≤ 80` 行、不改公共接口/Schema、不触并发/锁/生命周期/线上写入/脱敏边界，或独立只读小工具/统计报表脚本）；⑤ 多 MR 串栈线中间 Draft/WIP MR（未独立合主干）及满足条件的 R2+ 增量复核（本轮增量 `prod_added_modified ≤ 200` 行且未新增公共接口/新模块、未触并发/锁/状态机/安全边界，直走单席异构 `frontier-model:high` A4 Verify + Gap Sweep）。 | `A0/A1（轻采或跳过）→ 1 席强模型`（首审用 `reasoning-model:high` 或 `frontier-model:high`；中间串栈 MR 聚焦「设计一致性 + 正确性」，不反复抠边缘精简/防御补丁；R2+ 定点复核直走单席异构 `frontier-model:high` A4 Verify + Gap Sweep） |

### 3.4 两条硬防漏阀

- **串栈中间 MR 临时独立合入重评**：原属 L2/L3 的串栈中间 Draft 若中途改为独立合入主干，合入前须按矩阵真实类型补回 L2/L3（原本落入 L1 白名单 ①–④ 的可直接 L1 合入）；
<!-- review:tiers:end -->
<!-- review:l1:start -->
- **`ESCALATE_TO_L2` 红线**：L1 单席审阅若发现改动暗含跨文件契约破坏、并发/生命周期隐患或静默收紧旧合法输入，严禁 L1 放行，必须输出 `ESCALATE_TO_L2` 由协调者补跑异构 A4 Verify + Gap Sweep；
<!-- review:l1:end -->

<!-- review:matrix:start -->
## 四、严重度定级（触发难易度 × 严重程度 × 影响面，三 Subject 同权）

定级本质 = **触发难易度（真实运行概率） × 严重程度 × 影响面**，正确性、性能、**精简性**同等适用，禁拿生产/CTF 标尺硬套离线工具：

| 级别 | 生产在线服务（Torch / project-a 核心） | 离线工具 / 静态检查 / 内部脚本 | 精简性（全仓适用，直接整改免请示） | 门禁与自动修 |
|---|---|---|---|---|
| **P0** | 崩溃、静默算错、死锁、显存/句柄泄漏、真实凭据/鉴权泄露 | **常规高频用法**崩溃、损坏仓库/数据、或泄露凭据 | 生产公共头塞测试 Hook、引入循环/反向依赖 | **必修，阻断合入** |
| **P1** | 真实流量/常规配置可触发的明显逻辑错或显著 P99/吞吐退化 | **常见真实代码**高频误报/漏报，或本次功能回归 | **定位/威胁模型错配导致的过度工程、与底层工具或下游强模型职责越位/重复造轮子、无 CI 仓提交重型 `tests/` 单测套件、大块死代码或 0-caller 旧符号、假绿单测（被前置守卫提前拦截或宽泛断言掩盖导致未测到目标逻辑，须原地改测真实路径或直接删除）、假 Mock/单测膨胀、模块放错目录**（注：只看架构与代码本身是否真多余，不以行数门禁凑数，严禁为凑门禁强拆单或删核心观测） | **本次 `introduced` 必修；`pre_existing` 登记或顺手清理，不卡单** |
| **P2** | 极端配置/低概率异常路径瑕疵（注：需上游发送非法/自相矛盾输入才能触发的边缘情况不算有效问题，直接忽略不报） | 罕见语法、回退 CLI 边缘漏报、极低概率竞态/TOCTOU | 零星局部重复或小段可读性收敛（可单次顺手删） | **不阻断；严禁进多轮自动修** |
| **P3** | 轻微风格或可读性建议 | 同左 | 轻微命名/注释洁癖 | **绝不卡审、不派修** |
<!-- review:matrix:end -->

<!-- review:discipline:start -->
## 五、波次、作用域与防“垃圾补丁”纪律

- **R1 全量，R2+ 增量（含三项防漏硬兜底）**：R2+ 默认只审本轮 Diff、已裁决项与直接回归，净改 >30 行或动测须刷静态卡；首行必标 `本次验证范围` 与 `整 MR 语义基准 SHA`。**以下三类情形严禁只做局部增量审或纯机械 A2 放行**：
  1. **合入/重放上游核心 MR（哪怕零文本冲突）**：凡合入涉及状态机、调度、权限或生命周期的上游 MR，必须追加 1 轮**语义交集 A3/A4 复审**（专查上游新不变量是否漏覆盖本单新增路径，以及是否应抽象收口而非散落补 `if`）；
  2. **精简专项或 >1,000 行大单 R2 放行前**：必须对**整 MR 变更文件**跑一次 A0 全量机械盘点（`unused` 须在删完后复跑至 **0 新增不动点**以穿透 `A→B→C` 级联死代码，并人工/脚本辅查跨文件同名函数漂移与高相似重复、重复单测 fixture），清单直喂 A4 裁决，绝不只看“本轮删了多少行没删坏”就放行；
  3. **运维/A0 脚本上线前**：必须用真实 CLI/数据样本（而非纯理想自写 Mock）做异常态干跑并过强模型审阅。
- **三 Subject 同权收敛与 P2/P3 物理锁死**：自动修补覆盖本次 `introduced` 全部 **P0/P1（正确性 + 性能 + 精简去膨胀同步闭环，严禁只修漏洞不删冗余）**；按 `scope` 强制分流——**`scope:small` 直接筛掉全部 P2/P3**（不输出、不展开、不修），**`scope:medium|large` 最多保留 ≤5 条单行 P2/P3 清单供 Owner 过目**；A4 终裁必须落盘 `<out>/verdict.json`（`{"p0", "p1", "blocking"}`），凡 `p0==0 && p1==0 && !blocking` 或 `round>=3`，由 `review_launch.py` 与 `pre_bash_guard.py` 物理锁死 R2/R3 自动续审（含 `orchestration send --to dispatch:<A4>` 后门），仅 Owner 明确点名修改时可用 `ORCA_OWNER_OVERRIDE=1` 放行。原则 ≤2 波、封顶 3 波，R1 清零 `introduced` P0/P1 且原生 CI 绿即放行。
- **反垃圾补丁**：禁为低概率 P2/P3 叠防御边界补丁和特化边界单测；前轮产生过度防御/膨胀或回归时**优先回退精简**。
- **待问 Owner 与默认概率过滤纪律**：① **生产环境基本不会触发的极低概率边缘问题**（如非标准入口绕过、人为重复同步历史副本、罕见竞态/符号链接环等），一律按第四节默认概率过滤口径直接筛掉不修，**严禁拿来打扰 Owner 裁决**；② 平台/自动化审查机器人评论线程（`review-bot`/`ai-reviewer` 等）一律自主源码核查后修复或标误判直接关闭，禁请示 Owner；③ 仅缺线上画像（实质影响 P1/P2 判定）或拟砍 Owner 点名核心需求/外部契约时问 Owner，且**必须直接发到对话/Needs you 题干里**（先查 `production-reality-profile.md` 防重复追问），严禁只存本地 scratch 不推送。
- 放行/结案前清零远端 open 外部或机器评审线程。
<!-- review:discipline:end -->
