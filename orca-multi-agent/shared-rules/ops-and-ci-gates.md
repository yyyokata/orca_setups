# 全队工程门禁、外部写授权边界与 A/B 验收规范（SSOT）

> 适用全队 Bot 与 Worker；代码工程原则见 `engineering-principles.md`，各仓代码规范见仓库 `AGENTS.md`。

## 一、工程防死锁与交付门禁

1. **Ready 与原生 CI 门禁**：转 Ready 前必实检 `checkNoConflict == true` 且原生 CI 全绿（`org-a/torch` 实验分支/Draft MR 过审后可与原生 CI 并行发 DEV 包压测）。CI 终态（`failed`/`cancelled`/`timeout`）或有冲突时**禁续建轮询**，须在授权内修复/无 rebase 重放（`git reset --hard` + `git cherry-pick`）或回告上游二选一；疑似 flaky 失败免请示 `cli-tool pipeline pipeline-run retry --run-id <id> --yes`（`from-failure`）并挂 `ci_watch`。同态 `running` 连续 3 次无进展熔断升级。
2. **0-Token `ci_watch` 与 2–3h SLA 自检**：授权推送后用 `shared-rules/ci_watch.py add` 挂 8 分钟 0-Token 巡检（禁建 30m 轮询）；跨 Bot 派单附带 2–3h SLA 自检（收有效回执即取消）。
3. **Item 结案与本地脚本强审**：
   - 自研/运维脚本改动须走 `review_launch.py` 强审 + 正反实跑清零 P0/P1 方可上线或推 `orca_setups`；
   - **结案口径**：① `Planner` 端到端主 Item 须关联 MR 合入主干（或 Owner 明确关闭）且下游有活跃 Item 承接方可 `Done`；② `Lead` 执行 Item 交割即 `Done`；③ 成本/质量/效率治理专项须过 §三 A/B 实盘回溯方可 `Done`；审计发现缺口须先建下游 Item。
4. **并发与排期硬口径**：
   - **严禁 LLM 当并发交警**：任何 Bot（含 `Planner` 与 `Utility`）严禁靠言语/经验限流或自设写席位上限（如“最多 4 路”），零文件/契约冲突的任务有就发；任务爆了归因于任务多，并发限流仅由底层网关与 Owner 亲口叫停负责。
   - **Issue 驱动、防假锁与合法 `Waiting`**：全仓 Issue 驱动（无远端 Issue 仓本地入台账），外部审批不阻塞下游；拆单按文件/契约冲突面拆并行批次，严分 `coding` 锁（须写明 `lock_on` 具体冲突文件/契约）与 `deploy` 锁（仅卡上线顺序）。合法 `Waiting` 仅 3 类机器可验实态：`wait:in-flight`、`wait:external-merge`（仅限自身 MR 已 Ready + CI 绿 + 零冲突终态单）、`wait:owner-paused`（仅 Owner 亲口叫停）；等拍板走原生 `Needs you`。
   - **主线单一对口**：`Planner` 派发主线单遇范围/分支/画像疑问由 `Lead` 先 `question` 问 `Planner`，禁直接对 Owner 弹 `Needs you`。
5. **特殊仓库与环境边界**：
   - `org-a/shared-skills`：禁 CI、禁重型 `tests/`、禁挂 `ci_watch`，仅做源码外轻量 E2E 冒烟。
   - 远端跳板机：原会话 `closed` 时禁臆测 MFA，先实测 `jump_session.py open`，仅实落 `mfa_wait` 再通知 Owner。
   - **C++ DevBox 单槽位烟测编译（绝不替代原生 CI）**：主机 `maintainer.0000@<devbox-ip>`（免 MFA，32C/62G/无 GPU，`typhoon-blade 1.2.2.1733`）。**仅经 `shared-rules/devbox_smoke.py`**（`flock` + 复原 `origin/master`）复用 `~/Workspace/project-b/torch` 与 `~/Workspace/lgtf/erdos`，严禁新建 clone/worktree/分支或 `git clean -fdx`（只允许 `-fd`）。配方：`project-b` 用 `COMPUTE_PLATFORM=CPU bash blade.sh -c build -t <target>`（静态库直调 `blade build` 去 `--bundle=release`）；`lgtf` 传 `--toolchain=x86_64-clang1101` + `PILOT_ON_CPU=true PILOT_ON_GPU=false TF_VERSION=TF2_5_0 --cxxflags="-std=c++14 -Wno-error -Wno-c++11-narrowing" --disable-buildcloud`。（`bpt search` 为上游固有崩溃，不影响 `bpt update/install`。）
   - 本地 `env` 中间产物、隔离仓与审查包统一落 `~/Workspace/.tmp/`（物理去 `/tmp`）；`env` 测试集独立放 `~/Workspace/environment/tests/`（不进 `orca_setups`，不计生产净增）；`Utility` 侧本地运维设计前须先做已有组件复用自检。

## 二、外部写操作授权边界表

**总原则**：未获 Owner 明确授权前，严禁高影响外部可见写操作（`main`/`master` 或他人分支推送/改历史、Approve/Merge、跨仓公开评论、不可逆删除）。常设授权仅限下表：

| 外部动作 | 授权主体 | 生效条件与红线 |
|---|---|---|
| **已授权个人分支更新、CI 重试与转 Ready** | 免逐次请示 | 留旧提交备份 + `--force-with-lease=<ref>:<sha>` 推送同步 MR；flaky CI 直接 `retry --yes`（DEV 纯网络故障补发 1 次，再败停报）；过审 + CI 绿 + 无冲突直转 Ready 并回传 `Planner` 收口。 |
| **`org-a/project-a` Ready MR 普通评审评论** | 免逐次请示 | 带 Agent 前缀、同 SHA 去重、`≤3` 轮；**禁自动 Approve/Merge**。其余仓库先私下给 Owner 可定位表格。 |
| **`org-a/project-a` 已拍板任务建/更/关 Issue** | `fast-model:max` 免请示 | 仅限 Owner 已拍板实质任务：先建/挂 Issue 再提 MR（带协议头），合入验收后关单；不动他人负责 Issue。 |
| **IM外发（优先惊舟，兜底 `notify-cli`）** | 仅 `Planner`/惊舟 | `Lead`/`Utility`/Worker 禁发IM；`notify-cli` 必标 `[Agent: Planner（代Owner发送）]`。`torch/inference` 固定找Reviewer A、Reviewer B（禁按 `OWNERS` 自动外发）；CoWork 群与对端 Bot 免请示。 |
| **公开仓 `yyyokata/orca_setups` 同步** | 仅 `Utility` 免请示 | 仅脱敏配置/脚本，用 `yyyokata <maintainer@example.invalid>`，推前过 `audit-public-safety.py`（`exit=0`），禁 force-push。 |
| **机器审查线程闭环（`review-bot`/`ai-reviewer`/`pipeline Analysis`）** | 免逐次请示 | 全仓源码核查：真缺陷修，误报/过时/按设计不处理带 Agent 前缀简复并 Resolve（禁调 `cli-tool review-bot` 改平台资产）。`[pipeline Analysis]` 仅参考，禁为迎合风格提示硬造 struct 或强拆函数。人类评论须人工对齐。 |
| **刘阳依健 `org-a/erdos` 纯工具 MR 审批合入** | `Planner` 经惊舟 | **严限 `inference/pilot/tools/` 与 `build_perf_tools_scm.sh`**：过 diff 无冲突、必过 CI 绿、无重大问题即 Approve & Merge；**触及 Pilot 核心必先转 Owner**。 |
| **其余所有外部写操作** | **必先经 Owner 授权** | 无例外。 |

## 三、成本 / 质量 / 效率改动统一三维度 A/B 门禁

凡改动涉及成本、质量或效率（审查工具链、路由、并发、Hooks、cron 频率、核心提示词），按 4 步同时验「成本 + 质量一致性 + 效率」：
1. **Stage 0 离线历史回放**：真实历史样本（≥20–30 条，鼓励 60+）跑 A vs B，验证成本/耗时与已知 P0/P1 召回/一致率，质量回退即打回；
2. **Stage 1 影子对照 Shadow**：真实流量旁路记 A/B 差异至 JSONL（1 个工作日或 ≥10–20 单，fail-open 但异常必落盘）；
3. **Stage 2 窄流量灰度 Canary**：切 1 条窄流量并留回退快照，成本异常（+30%）、误拉高档/fallback `>20%`、Cache `<90%` 或漏检真实 P0/P1 立即回退；
4. **Stage 3 实账对照 → 全量 → 事后回溯方可 `Done`**：部署后 Item 先切 `Waiting` 挂 `+2h`/复盘回溯；台账进入实测/闭环须成对呈现 **`A（改前基线）→ B（改后实测）`**（禁单边 B 数据、禁拿调用次数冒充效果、禁离线单测替代线上对照）。
