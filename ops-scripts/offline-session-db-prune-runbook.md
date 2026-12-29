# Offline Session DB Prune Runbook
面向 Owner 下次人工重启维护窗口的极简 5 步操作卡。默认只读（`--dry-run`）；写库必须三参齐全：
`--execute --confirm-orcad-stopped --backup-dir <dir>`。默认状态目录 `~/.orca`；测试用 `--state-dir <dir>`。
`--bot-chats-json <path>` 对默认目录与自定义目录均可显式传入；自定义目录省略时读 `<state-dir>/bot-chats.json`。
前置约束：备份目录必须**尚不存在**；备份分区与 DB 分区剩余空间需 `>= max(int(db_size*1.5), 3 GiB)`；
脚本不会自动停 `orcad`；检测到 `orcad`/daemon/worker 进程或 DB 文件被占用会以退出码 2 fail-closed。
## 1. 停服前导出 chat 快照
```bash
python3 - <<'PY'
import json, subprocess as sp
def call(*a):
    r=sp.run(["orca",*a],capture_output=True,text=True); d=json.loads(r.stdout) if r.stdout.strip() else {}
    if r.returncode!=0 or d.get("ok") is not True: raise SystemExit(f"orca {a} rc={r.returncode} ok={d.get('ok')} err={d.get('error') or r.stderr.strip()}")
    return d["result"]
bots=[b["name"] for b in call("bot","list","--json")["bots"]]
chats=[c for n in bots for c in call("bot","chats","--bot",n,"--all","--json")["chats"]]
json.dump({"ok":True,"result":{"bots":bots,"chats":chats}},open("/tmp/orca-bot-chats.json","w"),ensure_ascii=False)
print(f"exported bots={len(bots)} chats={len(chats)} home={sum(c.get('home') is True for c in chats)}")
PY
```
- 必须在 `orcad` 正常运行时导出，并保留到步骤 4 完成；快照须为合法 JSON、非空且至少含 1 条 `home` 对话（脚本 fail-closed 校验）。
- 脚本仅接受约定快照结构（`ok=true`/`result.chats`、`chats` 或 bot 名到 chat 列表的映射）；损坏/空/`ok=false` 快照直接报错。
## 2. 停 `orcad` 并核验零进程

- 通过桌面端/服务管理方式正常退出 `orcad`（不要强制杀库相关进程）。
- 检查 `~/.orca/orcad.lock` / `~/.orca/orca-runtime.json` 对应 PID，并用 `ps -eo pid,args` 确认无
  `orcad`、`orcad-server.js`、`daemon-entry.js`、`journal-sql-worker-entry.js`、`journal-sql-reader-entry.js` 存活。
- 确认无进程打开目标库：`lsof ~/.orca/agent-session-domain.db`（或 `/proc/*/fd` 同 inode 检查）为空。
## 3. 只读复核（带快照 dry-run）

```bash
python3 scripts/offline_prune_session_db.py --dry-run --days 3 --json --bot-chats-json /tmp/orca-bot-chats.json
python3 scripts/offline_prune_session_db.py --dry-run --days 7 --json --bot-chats-json /tmp/orca-bot-chats.json
```

复核项：`ok=true`、`errors=[]`；`summary.totalSessions` 与人工基线一致（3d 约 165-169，7d 应为 0）；
`estimatedReclaimBytes` / `estJournalItemsBytes` 与基线接近；`hardChecks` 四项全为 `0`：
`home_chat_hits`、`open_subchat_hits`、`active_item_hits`、`manual_other_hits`；
`excludedOtherNoDispatchOrphans` 仅作统计参考，不属于候选。
## 4. 离线执行（带快照冷备 + 单事务删除 + VACUUM）

```bash
TS=$(date +%Y%m%d-%H%M)
python3 scripts/offline_prune_session_db.py --execute --confirm-orcad-stopped \
  --days 3 --json --bot-chats-json /tmp/orca-bot-chats.json \
  --backup-dir ~/.orca/backups/session-db-$TS
```

- 若 `--days` 省略默认 7.0；未传 `--bot-chats-json` 且 `orcad` 已停服会报错，提示先按本 runbook 在停服前导出快照。
- 执行前再次确认步骤 2 仍为零进程；脚本先校验备份目录不存在、磁盘空间、进程门禁，再复制
  `agent-session-domain.db` 及存在的 `-wal`、`-shm` 并逐文件比对 SHA256。
- 备份后复核 Schema、4 项 0 命中与候选集；候选为空安全退出 0（不 `VACUUM`）。
- 删除在 `BEGIN IMMEDIATE` 单事务内按 `VC` 15 表顺序 + 周边表 + records 级联执行；残留行 >0 则 `ROLLBACK` 并非 0 退出。
## 5. 验收、重启 `orcad` 与回滚

核对 JSON 的 `execute` 字段：`backupFilesSha256` 与备份文件一致；`residualRows` 为空；
`integrityCheck == "ok"`、`integrityCheckAfterVacuum == "ok"`、`foreignKeyCheck == 0`；
`bytesAfter < bytesBefore`、`pageCountAfter < pageCountBefore`（确认 VACUUM 缩盘）。
记录 `rollbackCommand` 后重启 `orcad` 并确认状态目录/RPC 正常。需回滚时：
```bash
# 1) 停 orcad 并按步骤 2 确认零进程/无占用
# 2) 先清目标残留 WAL/SHM，再从冷备还原（与脚本 rollbackCommand 一致）
BK=~/.orca/backups/session-db-<YYYYMMDD-HHMM>
sha256sum "$BK"/agent-session-domain.db*
rm -f ~/.orca/agent-session-domain.db-wal ~/.orca/agent-session-domain.db-shm
cp -a "$BK"/. ~/.orca/
sha256sum ~/.orca/agent-session-domain.db*
# 3) 确认 SHA256 与 execute.backupFilesSha256 一致后重启 orcad 并检查正常
```
回滚后复核：`PRAGMA integrity_check` 为 `ok`，`PRAGMA foreign_key_check` 为 0 行，会话列表/数据库打开正常。
