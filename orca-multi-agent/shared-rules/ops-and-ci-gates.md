# 全队工程硬门禁与外部写授权边界 v1.1（唯一事实 SSOT）

> 适用范围：全队 3 个 Bot（Planner / Lead / Utility）与所有 Worker。仓库级代码规范见 `Workspace/AGENTS.md` 及各子仓 `AGENTS.md`；本文件定义跨 Bot 操作门禁与外部写操作授权唯一口径，各 Bot 仅在 `shared-rules/INDEX.md` 哑指针下按需现读，严禁抄写副本。

## 一、六项防死锁与交付硬门禁

1. **Ready 前冲突实检**：任何 MR 转 Ready 前必须实时校验 `checkNoConflict == true`。
2. **终态禁轮询与无关既有单测崩溃处置**：原生 CI 或外部任务进入 `failed` / `cancelled` / `timeout` 终态，或 `checkNoConflict == false`，**严禁再建 `--once` 定时回读**；必须在「授权内立即续修 / 无 rebase 重放对齐（`git reset --hard` + `git cherry-pick`）」或「超界立刻回告上游」二选一退出，禁静默空转或退回 Planned。若确认失败源于**与本 MR 无关的仓内既有单测/CI 崩溃**，**本 MR 正常推进、不扩修范围、不因此阻塞评审**，并**单独开只读溯源任务**查清引入提交、作者/MR 与崩溃根因汇报 Owner 决定后续处置。
3. **同态 3 次熔断**：即便仍处 `running`/排队态，同一提交连续 **3 次**回读无实质进展，强制停止续建定时器并升级上报。
4. **CI 0-Token 观察器取代定时轮询 & 共享 MR+Item 增量台账**：授权推送后一律用 `~/.orca/bots/shared-rules/ci_watch.py add --repo <owner/repo> --mr <n> --sha <sha> --item <id> --bot <Lead|Planner>` 登记本地 0-Token 巡检（`crontab` 每 8 分钟静默查 `cli-tool ci-platform/pipeline`，排队/正常跑 **0 Token 不唤醒**，仅全绿无冲突/失败/冲突/假 running/超 5h 时一次性唤醒并摘除）；**严禁再为常规 CI 等待创建 30m `--once` Orca 定时轮询**。单点小提交若无 CI 仅回读 1 次状态简报。同次 8 分钟 `ci_watch.py poll --live` 释锁后顺带触发 `~/.orca/bots/shared-rules/mr_ledger.py sync --incremental`（纯 stdlib SQLite WAL，维护 `~/.orca/state/mr_item_ledger.sqlite`；全队只读查询用 `mr_ledger.py query|render [--repo ...] [--mr ...] [--items] [--unacked] [--json|--md]`；Owner 已表态/拍板事项用 `mr_ledger.py ack --repo <r> --mr <n> [--sha <sha>] --note '...'` 或 `ack --item <id> --note '...'` 写入 `owner_ack_sha`/`decided_note`，供播报与巡检物理过滤已决事项，SHA 变动自动重新浮出）。
5. **跨 Bot 派单带 2～3h SLA 自检**：跨 Bot 派发项目/整改单同步挂 1 次 2～3h 超时自检（收到有效回执即取消）；Planner后台 `:55` 健康度巡检先跑 `detect_stalled_loops.py` 解锁内部假等待，与 `:00` 整点播报彻底解耦。
6. **门禁脚本上线前干跑、强模型过审 & 双层 Item 结案口径**：凡涉及脚本/工具/同步代码改动（含 `Utility` 负责的 A0 巡检、监控、`ci_watch` 与脱敏同步脚本），一律按 `code-review-protocol.md` 走独立强模型 A3/A4 审阅（小修 L1 ≥1 席强模型，守护脚本/状态机/同步架构 L2 异构双强）+ 正反样例异常态干跑，清零 P0/P1 后方可挂入 `crontab` 或推送 `orca_setups`；**Item 结案按角色分层**：① **`Planner` 端到端主 Item** 保持双条件结案（关联 MR 已合入目标主干或 Owner 明确关闭/取消，且后续阶段已有独立活跃 Item 承接方可标 `Done`）；② **`Lead` 执行侧 Item 实行「交割即 `Done`」**（Owner 2026-12-27 拍板）：Lead完成代码/L2 审查/原生 CI 并将结果交割回 `Planner` 且无在途 Worker/CI 等待后，Lead侧执行 Item **直接标 `Done`**（不再保留 `Waiting` 直到最终合入，以免永久锁死子对话）；MR 最终合入跟踪统一由 `Planner` 主 Item 承接，后续若有新评审意见由 `Planner` 重新派单。
7. **严禁 LLM 当并发交警（消灭跨会话授位死锁）**：任何 Bot（含Planner与Lead）**严禁**在派单 Prompt 中要求多个独立子对话互相发邮件“错峰 / 授位 / 等释放回证”，也严禁靠 LLM 手动调 `acquire/release` 锁实现限流。团队池并发保护统一由基础设施层负责（如 Magpie 网关 `caps` 自动溢出，或基于 OS 真实存活进程数的无状态 A0 队列），绝不由 LLM 充当交通警察。
8. **主线单一对口升级（Lead先问Planner，禁直弹 Owner 待决卡）**：凡由 `Planner` 派发的主线项目与 MR 专项，`Lead` 遇到任何范围疑问、目标分支不符、超界授权、线上画像缺口或阻塞，**一律先发 `question` 回问 `Planner`，严禁直接在 `Lead` 事项上切 `Needs you` 卡片打扰 Owner**；`Planner` 能在既有授权内核实解锁的当场解决，确需 Owner 拍板的由 `Planner` 补齐完整主线背景后统一向 Owner 提问。仅 Owner 本人直接发给 `Lead` 的独立小活，才允许 `Lead` 直接向 Owner 发起 `Needs you`。
9. **`org-a/shared-skills` 禁设 CI 与禁提交重型单测（仅做正常端到端验证）**：Owner 明确不在 `org-a/shared-skills` 仓库设置 CI；**严禁在该仓任何分支或 MR 中新增、修改或保留 `.ci-platform/pipelines/` 流水线配置，也严禁提交大体积 `tests/` 单元测试套件与 Mock 夹具**；严禁挂 `ci_watch`，也严禁把平台默认检查项（Work Item / 隐私安全 / pipeline Analysis / AI Code Review）笼统报作「原生 CI 通过」。该仓交付须**脚本极简克制**，验证一律只做**源码外 `/tmp` 隔离的正常端到端（E2E）冒烟验证**（用真实目标仓样例核验端到端输入输出与扩展契约零回退，不写 `.pyc`/缓存、不把测试代码塞入仓库）。
10. **远端跳板会话禁凭 `closed` 臆测 MFA 提前喊人**：凡需通过 `jump-remote-session` 连 relay-host 或其他跳板机的任务，当原会话为 `closed` 时**严禁臆测“重新连接一定会弹 MFA”而提前发 `Needs you` 问 Owner 要不要发 MFA**；必须先实测调用 `jump_session.py open`（复用有效 Kerberos 票据时常直接免 MFA 进入 `ready`），直接 `ready` 则静默继续执行，**唯有 `status` 真实落入 `mfa_wait` 状态时**才发卡片喊 Owner 点手机MFA app批准。
11. **Top-Down 端到端打点、底座复用与先替换再下线（2026-12-28 Owner 定调）**：① **不重复造轮子，最大限度复用 Orca / Magpie 原生基建**——优先直取 `magpie usage --csv` 真源计费及 Orca SQLite 原生外键（`dispatch_contexts.origin_ref`、`item_links`、`items.chat_id`），严禁靠脆弱正则反向猜会话或重算费用；多 Item 共享对话拉 Worker 必带 `--item <n>`，跨 Bot `--chat new` 接单在本执行子对话内建子 Item，保证外键基座实打实落库；② **打点/监控一律自顶向下（Top-Down）建设**——**Top 端到端总量必须绝对准确**；初期向下拆解（breakdown）**允许保留 `unknown` / 未归因桶**（后续按需逐步补齐），绝不为了消灭 `unknown` 牺牲 Top 准确性或写重；③ **刚需监控禁一刀切关停**——现有工具臃肿或数据不准时，先做出简洁准确的新方案、小时级真实流量 + 专用测试对话盲区实测证明更好后，再下线旧方案；④ **轻量工程常识**——测试与生产代码保持同量级、能测真路径就不做不必要 Mock、简单优先、`orca_setups` 泛化止步于薄封装。
12. **Torch 快速迭代期审查过即并行发测试版、不强等全量 CI（2026-12-28 Owner 定调）**：`org-a/torch` 处于快速迭代期，**实验分支/Draft MR 经代码审查通过（清零 P0/P1）即可与原生 CI 并行直接构建发布测试版（DEV SCM 包）并推进实机压测与下轮迭代**，严禁因全仓慢队列（如 `Unit Test (CPU build)` / `coverage` 排队数小时）阻塞发测试版或实验交割；原生 CI 仍在后台照常跑（可继续用 `ci_watch` 静默留痕，若真实失败再异步补修）。**仅正式转 Ready 送人类审阅/合入目标分支（`release-1.9.3`/`master`）或纯单测修复类 MR（如 `!14010`）仍以原生 CI 通过为合入门禁**。

## 二、外部写操作授权边界表（消除跨文档口径冲突）

**总原则**：未获 Owner 明确授权前，**严禁任何高影响外部可见写操作**（`main`/`master` 或他人分支推送/改历史、Approve/Merge、跨仓公开评论/发帖、不可逆删除）。以下为 Owner 已授予的常设授权边界（仅限列明范围，不外推）：

| 外部动作 | 是否需逐次请示 | 生效条件与红线 |
|---|---|---|
| **已授权个人开发/修复分支更新与转 Ready** | **免逐次请示** | 仅限已获授权的个人任务分支（绝不含 `main`/`master`/他人分支）；留本地旧提交备份 + `--force-with-lease=<ref>:<sha>` 推送、同步 MR 描述并触发 CI；审查收敛 + 原生 CI 全绿 + 实核 `checkNoConflict == true` 后直转 Ready，**完成后一律回传 `Planner` 统一收口送审**（严禁 `Lead`/Worker 自行发IM）。 |
| **`org-a/project-a` Ready MR 普通评审评论** | **免逐次请示** | 按 Issue #21 v1.0 协议执行：统一 Agent 前缀、同 SHA 去重、≤3 轮；**严禁自动 Approve / Merge**；开放讨论单与 Issue 认领仍须先经 Owner 确认。其余仓库评审一律先私下给 Owner 可定位表格。 |
| **IM代发通知（`notify-cli`）** | **仅 `Planner` 有权** | **全队仅 `Planner` 拥有对外发IM（`notify-cli`）权限**；`Lead`、`Utility` 及一切 Worker **严禁调用 `notify-cli` 外发任何消息**，MR 完成后一律回传 `Planner` 收口。`Planner` 外发须带 `[Agent: Planner（代Owner发送）]`，仅发给 Owner 明确指定的同事（`org-a/torch` `inference/` 固定找**Reviewer A** `reviewer.a`、**Reviewer B** `reviewer.b`；严禁按 ci-platform `AutoInviteReviewers` / `OWNERS` 自动抽选名单外发）；与 Owner 在「project-a team group」群对话免逐次请示；`chat-cli` 仅只读。 |
| **公开分享仓 `yyyokata/orca_setups` 同步** | **免逐次请示**（仅 `Utility`） | 仅脱敏同步协作策略/工具配置；保持独立个人身份 `yyyokata <maintainer@example.invalid>`，不含IM/内网/敏感信息，提交推送前必过 `audit-public-safety.py`（`exit=0`），禁 force-push。 |
| **平台/自动化审查机器人评论线程闭环（如 ci-platform `review-bot` / `ai-reviewer`）** | **免逐次请示** | 适用**全部仓库**（含 `org-a/torch`、`org-a/project-a` 等）：自动逐条源码核查——确属真缺陷归回对应提交修改并复核；已修复、过时、误报或按设计不处理的，直接代 Owner（带 Agent 前缀）简要回复事实并点 Resolve（标 `fixed`/`false_positive`/`wont_fix`），无需请示 Owner。人类 Reviewer 意见仍须严格走人工对齐。 |
| **其余所有外部写操作**（Approve/Merge、非 project-a 仓对人类公开评论、删分支/关他人 MR 等） | **必须先经 Owner 明确授权** | 无例外。 |

## 三、影响成本改动的标准 A/B 上线流程（2026-12-28 Owner 拍板强制门禁）

**适用范围**：凡改动涉及 **审查定档、模型/双池路由、审查席位数、并发上限、自动触发/cron 频率、压缩/截断阈值**，严禁直接 100% 切流上线，必须依次通过以下 4 步（直接复用 git diff + JSONL 日志 + `magpie usage --csv`，不造重平台）：

1. **Stage 0 离线全量历史回放（0 真钱，上线前硬门禁）**：拉取过去 7～14 天**全部真实历史 case**（≥20～30 个真实 MR/Item diff，鼓励扩大至 60–80+ 条多场景样本，禁止仅靠几条合成样例过关）同时跑 **A（线上） vs B（新方案）**，按业务场景（如线上服务 / 线下调度 / Skill / 本地脚本）分桶输出 `L0/L1/L2/L3` 分布变化、所有被 B 抬档 case 逐条原因及预估成本 Delta（$/天）；常规小功能不得误拉 L2/L3、L3 占比控制在极少数（`≤10–15%`）、预估总成本不爆涨，不达标直接打回。**无打标历史样本拆列口径**：历史数据缺失新门禁所需人工打标（如 `--scope`）时，全量语义分诊分布与新防呆/门禁专项核验须**分表独立核算**，严禁把无打标历史混算成真实漏标率或拍脑袋补标。
2. **Stage 1 影子对照 Shadow（真实流量只记账不生效，过程持续监控 + 敏捷迭代）**：生产仍 100% 按 A 花钱执行；B 在旁路将 `A 判结果 / B 判结果 / 差异原因 / 估算差价` 追加至 JSONL，跑满 **1 个工作日或 ≥10–20 个真实新单**（不急于提前收摊），在 0 额外成本下拦截误拉与逻辑漏洞。**三项过程硬要求**：① **禁静默吞错**——旁路 fail-open 保护 A 线零阻塞，但异常/fallback 必须显式落入同一份 JSONL（如 `shadow_error`/`triage_fallback`），避免分不清“无流量”还是“旁路已挂”；② **存量未打标流量双轨采集**——上游尚未全量传新参数（如 `--scope`）时，旁路先如实记录“若切流是否会被拦（量化漏标率）”，同时继续跑出语义对照档位，一次真实流量同时收齐两份数据；③ **挂入 0-Token 过程异常巡检**——绝不干等到观察窗结束才看，须复用现有 0-Token 本地定时巡检（如每小时 `:55`）盯住报错/fallback、非高危场景误拉高档、`B > A` 意外抬档与“有主调用但旁路零增长”失联信号，正常静默 0 Token、一旦出现意外当小时告警并敏捷迭代。
3. **Stage 2 窄流量灰度 Canary + 三条硬熔断**：Shadow 核验无误后先只切 **1 条窄流量**（如单 Bot 或单仓库）并留回退快照；命中以下任一条**立即一键回退 A**：① 团队池小时消耗超近期同窗口均值 `+30%`（或触发 4h 预算上限）；② 灰度期出现 `≥2` 个非高危单被拉 L3 或 L3 占比 `>20%`；③ Cache 命中率 `<90%` 或报错率骤增。
4. **Stage 3 实账对照验收 → 全量切换**：用 `magpie usage --csv` 对比灰度期 B 组 vs 同期 A 组真实账单（单单均价、团队池占比、Cache 命中率、返工/逃逸数），真金白银确认成本可控且质量达标后方可全量切 B 并保留 1 份回退基线。
