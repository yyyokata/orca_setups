# 全队文档防膨胀（Anti-Slop）与单一事实源（SSOT）规范 v1.1

> 更新日期：2026-12-27（Owner 拍板确立：3 Bot 编队、无版本号哑指针 + Pull 按需现读，废除「一改四动」规则同步群发）
> 适用范围：全队 3 个 Bot（Planner / Lead / Utility）。

## 一、三层事实源边界（禁止混放与跨层复制）

1. **项目仓库 `AGENTS.md`（代码工程层）**
   - **只写**代码仓库规范、编译/CI 门禁、Git 分支与目录约定——即所有编码 Worker 必须遵守的工程契约。
   - **禁止**把 Bot 团队调度、Magpie 模型路由、Orca 会话/复盘/清理等个人运维策略写进项目 `AGENTS.md`（既污染编码 Worker 上下文，又混入代码库）。
2. **`~/.orca/bots/shared-rules/`（全队共享运维 SSOT 层）**
   - 存放跨 Bot 共享的唯一权威规范，完整目录唯一维护在 `shared-rules/INDEX.md`。
   - **去版本号、去摘要的「1 行哑指针」红线**：各 Bot 仅在自身 `SOUL.md` / `MEMORY.md`（及定时任务提示词）保留 1 行无版本号路径指针（指向 `~/.orca/bots/shared-rules/INDEX.md`），**严禁写入 `v1.x` 版本号、条款数量或规则摘要副本**，从根源消除版本漂移与前缀缓存击穿。
   - **Pull 按需现读取代 Push 群发同步**：原地修改 `shared-rules/*.md` 即对全队生效，**严禁再向其他 Bot 群发「规则同步」handoff 邮件**；唯一允许定向通知的例外是本次变更**直接影响在途任务、新增必须调用的 CLI 工具，或需修改对方私有定时任务/脚本**。
3. **各 Bot 私有 `SOUL.md` / `MEMORY.md` / `memory/`（角色专属层）**
   - 只保留该 Bot 独有的角色职责、私有项目上下文、联系人与专属操作细节。

## 二、硬天花板与「原地改写」原则

| 维度 | 红线阈值 | 越线动作 |
|---|---:|---|
| 常驻 `SOUL.md` | **≤ 8 KB** | 索引化下沉至 `memory/`，主文件只留高频硬红线与指针 |
| 常驻 `MEMORY.md` | **≤ 8 KB** | 旧条目走 `orca bot memory remove` 清理，专题下沉 `memory/` |
| `memory/` 专题文件数（不含 `archive/`、`journal/`） | **≤ 10 个** | 合并重叠/单点补丁文件，禁止「一条补丁新建一个 `.md`」 |
| `memory/` 单专题文件体积 | **≤ 8 KB** | 精炼去重或拆出过时流水至 `archive/` |
| `memory/` 专题总体积（不含 `archive/`、`journal/`） | **≤ 50 KB** | 触发全量去重整理（每日复盘自动标红点名） |

- **原地改写取代 Append-Only**：每次规则更新必须**先定位对应章节原地覆盖/合并**，顺手删掉被替代的旧条款，严禁只往文件末尾追加导致膨胀和前后矛盾。

## 三、流水文件物理隔离（`memory/archive/`）

- 按天/按阶段生成的流水与归档文件（如 `daily-facts-YYYY-MM-DD.md`、`rollover-milestone-archive-*.md`）一律放入 `memory/archive/`，**禁止堆在 `memory/` 根目录**污染日常检索。
- `daily-facts-*.md` 保留最近 **14 天**，超期由采集脚本自动清理。
