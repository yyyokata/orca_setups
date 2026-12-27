# orca-session-relay

跨人 Orca Chat Session 双向互通工具（Phase 1 MVP）。目标是在**双方各自保留本机 Orca 与本地 Magpie** 的前提下，让双方显式白名单内的 `kind == "chat"` Orca Session 经由 relay-host 服务器双向互通。

- **relay-host 中继端 `relay_hub.py`**：只做极轻量的纯消息中继与 SQLite 持久化；不跑 Bot、不调模型、不配 Magpie、不碰各自宿主机终端。
- **本机桥接端 `orca_relay.py`**：每人本机运行一个 Bridge 进程，只操作本地配置中显式绑定的 `orca_session_id`。
- **零第三方依赖**：纯 Python 3 标准库实现（`ThreadingHTTPServer`、`sqlite3` WAL、`urllib.request`、`subprocess`、`threading` 等），relay-host 与本机都无需 `pip install`。

```
本机 A（Orca + Magpie）                       relay-host（仅中继）                      本机 B（Orca + Magpie）
┌──────────────────────┐    SSH -L      ┌────────────────────────┐    SSH -L    ┌──────────────────────┐
│ 本机 Orca Chat        │  127.0.0.1:    │ relay_hub.py           │  127.0.0.1:  │ 本机 Orca Chat        │
│  Session (kind=chat) │◄───18765─────►│  127.0.0.1:18765       │◄───18765────►│  Session (kind=chat) │
│        ▲  │           │                │  SQLite WAL 持久化     │              │        ▲  │           │
│  orca_relay.py up    │                │  Bearer Token 鉴权     │              │  orca_relay.py up    │
└──────────────────────┘                └────────────────────────┘              └──────────────────────┘
```

## 文件清单

| 文件 | 作用 |
| --- | --- |
| `relay_hub.py` | relay-host 中继端（HTTP API + SQLite WAL + Token 鉴权 + 长轮询 + `init-tokens`） |
| `orca_relay.py` | 本机桥接 CLI（`init` / `bind` / `unbind` / `list` / `pause` / `resume` / `status` / `wait-outbound` / `up` / `stop` / `tunnel`） |
| `relay_runtime.py`、`relay_tunnel.py` | 可中断退避、实例进程租约与 SSH child supervisor；与 `orca_relay.py` 同目录部署 |
| `tests/test_hardening.py` | 瞬断/重启恢复、消费游标边界、双向交叉、旧 schema、peer 在线与 fake SSH 回归 |
| `tests/mock_orca.py`、`tests/orca_mock_lib.py` | 测试用 mock `orca` CLI 与状态存储（不触碰真实 Orca） |
| `tests/test_hub.py` | Hub 单元测试（鉴权、幂等、长轮询唤醒、pause/resume、关闭唤醒、`init-tokens` 等） |
| `tests/test_bridge_unit.py` | Bridge 纯函数、状态原子写入与 CLI 参数/退出码测试 |
| `tests/test_e2e.py` | 双 Peer 端到端 7 场景（真实 hub 子进程 + 两个 bridge 子进程 + 真实 Orca 契约形状的 mock orca） |

## 1. relay-host 部署中继端

把 `relay_hub.py` 拷到中继主机的工具目录（下文以占位路径 `/srv/orca-relay/` 为例），Python 3 直接运行。以下命令中的 `peer-a`、`peer-b` 换成双方实际 peer 名称（只允许字母、数字、下划线、点、连字符）。

### 1.1 生成双人 Token（仅需一次）

```bash
mkdir -p /srv/orca-relay
chmod 700 /srv/orca-relay

python3 /srv/orca-relay/relay_hub.py init-tokens \
  --out /srv/orca-relay/tokens.json \
  --peer peer-a \
  --peer peer-b
```

- 输出类似 `peer-a: <随机token>`、`peer-b: <随机token>`，每个 token 独立且不可互推；文件权限强制 `0600`。
- 把各自 token 通过私密渠道分别发给本人，**不要写入仓库、群聊或截图**。
- 重新生成会立即让旧 token 失效（需 `--force`，并重启 hub 生效）。

### 1.2 启动 hub（仅监听 127.0.0.1）

```bash
nohup python3 /srv/orca-relay/relay_hub.py serve \
  --host 127.0.0.1 \
  --port 18765 \
  --db /srv/orca-relay/relay.db \
  --tokens-file /srv/orca-relay/tokens.json \
  > /srv/orca-relay/hub.log 2>&1 &
printf '%s\n' "$!" > /srv/orca-relay/hub.pid

curl -s http://127.0.0.1:18765/health
# {"ok": true, "status": "ok", "service": "orca-session-relay-hub", ...}
```

- SQLite 使用 WAL 模式，落盘 `/srv/orca-relay/relay.db`（及 `-wal` / `-shm` 文件）。
- 默认只绑定 `127.0.0.1`；跨机访问一律通过各自本机的 SSH 端口转发，不要直接暴露公网端口。
- 如需重启：在启动终端用 `Ctrl-C`，或核对记录的 hub PID 与该进程的启动命令后向**确定是本次启动的 hub** 发送 `SIGTERM`；不使用宽泛 `pkill -f`，也不把陈旧 PID 文件当身份认证。退出完成后再执行上面启动命令，可选 `-v` 查看调试日志；维护重启会短暂中断连接，由新版 bridge 自动恢复。
- 可选：若需要查看/维护，示例：

```bash
# 查看频道状态（需带 token）
TOKEN='<你的 token>'
curl -s -H "Authorization: Bearer $TOKEN" \
  http://127.0.0.1:18765/channels/team-sync/status
```

## 2. 双方本机准备

前提：本机 Orca 正在运行，且目标 Chat Session 已存在（`orca agent list --json` 中 `kind == "chat"`）。需要 Python **3.9+** 与本机 `orca` CLI；实现仅用 Linux/WSL2 与 macOS 共有的标准库/POSIX API，不依赖 `/proc`、autossh、systemd 或第三方服务。本次加固验收在 WSL2 运行，**没有声称 macOS 实机验收**。

### 2.1 建立 SSH 端口转发

在**每个人自己的机器**上保持一个终端运行；以下 SSH host、跳板与路径均为占位值，先用自己的登录方式核验 host key 与凭据：

```bash
python3 /path/to/orca-session-relay/orca_relay.py tunnel run \
  --ssh-host '<ssh-user>@<relay-ssh-host>' \
  --local-port 18765 --remote-host 127.0.0.1 --remote-port 18765
# 如需跳板/指定密钥，另加 --jump-host '<jump-host>' / --identity-file '/path/to/key'
```

- 默认 SSH argv：`-N -T`、`BatchMode=yes`、`ServerAliveInterval=30`、`ServerAliveCountMax=3`、`ExitOnForwardFailure=yes`、`ConnectTimeout=15`。所有参数通过 argv list 执行，不经过 shell；本地只允许 loopback，不关闭 host key 校验、不复制凭据、不写 SSH config。首次 host key/交互认证请人工预先完成；`BatchMode` 不会代填密码。
- SSH child 退出后按 **1→2→4→8→16→30 秒封顶**重拉，无忙循环；连续运行 60 秒后重置退避并只记录一次恢复。连续存活不是 hub 健康证明，真正连接恢复以 bridge 成功收发为准。认证失败、端口占用与 SSH 原始错误进入日志，可修正后再重拉；找不到 executable 等本机启动错误直接失败退出。
- 默认租约/PID 文件是配置目录下 `tunnel.pid`，记录 `supervisor_pid`、`child_pid`、阶段和日志路径；SSH stderr 默认追加到 `tunnel.log`（`0600`），supervisor INFO/限频失败日志到 stderr。可用 `--pid-file`、`--log-file` 显式隔离；不同端口的多个 supervisor 必须用不同 pid 文件。
- `tunnel status` 以跨平台 `flock` 判断活跃，不依赖 `/proc`。重复启动拒绝；stale PID 只有展示含义，stop 不 kill 该 PID。`tunnel stop` 提交实例身份匹配的停止请求，`Ctrl-C`/SIGTERM 同样终止并回收本 wrapper 创建的 SSH child。`.lock`/`.request.lock` 是可复用普通锁文件，不代表仍有进程。
- 隧道把本机 `127.0.0.1:18765` 转发到中继主机回环地址。确认转发成功：`curl -s http://127.0.0.1:18765/health`；这个请求不能证明对端在线。
- 本机部署时将 **`orca_relay.py`、`relay_runtime.py`、`relay_tunnel.py` 放在同一目录**（例如 `~/orca-session-relay/`）；下文用 `python3 orca_relay.py` 表示。
- 若暂时不用 wrapper，手动隧道仍兼容：`ssh -N -o ServerAliveInterval=30 -o ServerAliveCountMax=3 -o ExitOnForwardFailure=yes -L 127.0.0.1:18765:127.0.0.1:18765 '<ssh-user>@<relay-ssh-host>'`，但它没有退出重拉能力。

### 2.2 初始化本机配置（不落明文 Token）

```bash
export ORCA_RELAY_TOKEN='<hub 分配给你的 token>'   # 变量名与下面 --token-env 一致即可

python3 orca_relay.py init \
  --hub-url http://127.0.0.1:18765 \
  --peer peer-a \
  --token-env ORCA_RELAY_TOKEN
```

- 配置默认落 `~/.orca-relay/config.json`（权限 `0600`），只记录环境变量名 `token_env`，**不保存明文 token**。也可以参考仓库内的脱敏模板 `config.example.json` 与 `.env.example` 手工编写配置：`hub_url` 指向本机回环转发地址，`token_env` 只保存环境变量名，`channels.<name>` 记录 `session`、`mode`、`prefix` 与 `max_hops`。
- 状态游标默认落配置文件同目录的 `state.json`；可用 `--config`、`--state` 或环境变量 `ORCA_RELAY_CONFIG` 覆盖（例如隔离测试目录）。**若同机运行两个 Bridge 且共用同一配置目录**（例如隔离自测的 `peer-a.json` / `peer-b.json` 放在同一目录），必须分别为两者指定不同的 `--state`（如 `state-a.json` / `state-b.json`），否则会共用并互相覆盖同一个 `state.json`。
- `--peer` 必须与 relay-host `init-tokens` 生成的名称一致。

### 2.3 查找要暴露的本机 Chat Session

```bash
orca agent list --json
```

从返回的 `result.agents` 中挑选 `kind == "chat"` 的 `orcaSessionId`（UUID）。例如：

```bash
python3 orca_relay.py bind team-sync orca_session_id:aaaaaaaa-1111-4111-8111-111111111111
```

- 命令同时支持 `orca_session_id:<uuid>` 与裸 `<uuid>`，大小写不敏感，内部统一归一化为小写 `orca_session_id:<uuid>`。
- `bind` 会用本机 `orca agent list --json` 校验：Session 不存在或 `kind != "chat"`（例如 `terminal`）会**直接拒绝**并非零退出。
- 真实 Orca 中，新建但尚未产生首轮对话的 `chat` Session 不会出现在 `orca agent list --json` 里（仅能通过 `orca agent read` 读到）。此时 `bind` 会回退调用 `orca agent read <session> --limit 100 --json` 校验 `kind == "chat"` 并识别是否为 `working` 状态；`read` 也查不到时才报“未在本机 orca agent list 中找到”。当前仍在 `working` 生成中的 Session 会被拒绝绑定（避免快照到半截回复）。
- 绑定成功时快照本机 `(last_updated_at, last_assistant_hash)`，避免把绑定前的历史回复广播出去；同时从 hub 当前 `last_seq` 初始化入站游标（若当时未连上 hub，则首次连上时从当时最新 `seq` 开始，避免回放历史）。
- 可选参数：
  - `--mode auto`（默认）：本机人类触发的新助手回复直接转发。
  - `--mode prefix --prefix '>>sync'`（默认前缀 `>>sync`）：仅当最新 `user` 消息或最新 `assistant` 消息以该 prefix 开头时才转发，并剥离 assistant 文本开头的 prefix。
  - `--max-hops N`（默认 `0` 不限跳数）：可选安全阀，收到 `hop >= N` 的消息时不再注入，仅记录日志并推进游标。

### 2.4 启动守护同步

```bash
python3 orca_relay.py up --poll-interval 2.0
```

- 默认每 2 秒轮询一次：每 channel 的轻量本机采集线程检查 Session 的 `(state, updatedAt)`，与网络线程共用原状态存储；即使 HTTP 请求尚未返回也能继续将新回复入队。入站对 hub 做最长 `poll-interval`（上限 25 秒）的长轮询，不增设高频 HTTP 心跳或第二套收发权威。
- 同一 Session 上的出站检查与入站注入共用一把严格串行锁；Bridge 在释放锁前会读取注入轮次的最新 assistant 回复并更新本地游标，因此注入触发的回复不会被出站轮询当成人类消息重复发送。注入持锁时本机采集等待/跳过该节拍，不能以网络独立采集承诺任意快速多轮历史完整捕获。
- 建议在 tmux / screen / nohup 中常驻；`Ctrl-C` 或 SIGTERM 可优雅退出。
- 运行期间可随时执行 `bind` / `unbind` / `pause` / `resume`，`up` 会重新加载配置（约 0.5 秒内生效）。连接身份或绑定变化会先停止/回收对应旧 worker，再创建新 worker；损坏配置明确失败退出，不把它当网络瞬断。
- **瞬断恢复**：`RemoteDisconnected`、网络 reason 的 `URLError`、reset/timeout、HTTP 5xx/429 在 channel worker 内无限重试，默认 1→2→4…→30 秒封顶，持续失败日志最多每 10 秒一条；stop/SIGINT/SIGTERM 可中断退避。断线期间按原采集节拍继续将本机新回复写入 `pending_outbox`，恢复按原身份/顺序补发并从已确认 `after_seq` 拉取，只有成功收发/观测后输出一条恢复 INFO。
- **永久失败**：HTTP 401/403/其它配置或协议/本地读写错误停止该 channel，`status` 留原原因，健康 channel 继续工作；全部已绑定 channel 失败时 `up` 退出 1，不悄悄空守护。没有绑定则维持原来的“等待 bind”契约；`--once` 网络失败返回 1，不做长期重试。
- 默认 up 租约为 `STATE.up.pid`（可 `--pid-file` 覆盖），同 state 的重复启动会拒绝。`python3 orca_relay.py stop` 使用该租约请求停机而不是 kill 不可信 PID；停止时回收自身 Orca CLI child 和 worker，长轮询 socket 被主动中断。

### 2.5 WSL2 / macOS 一键启动（已有配置与绑定）

先完成 2.2/2.3 并在当前 shell 导出自己的 token；以下命令只拉起两个本机 wrapper，不自动初始化/覆盖配置，也不连接其它用户 session：

```bash
TOOL_DIR='/path/to/orca-session-relay'
RELAY_SSH_HOST='<ssh-user>@<relay-ssh-host>'
mkdir -p "$HOME/.orca-relay"
nohup python3 "$TOOL_DIR/orca_relay.py" tunnel run --ssh-host "$RELAY_SSH_HOST" \
  > "$HOME/.orca-relay/tunnel-supervisor.log" 2>&1 &
nohup python3 "$TOOL_DIR/orca_relay.py" up --poll-interval 2.0 \
  > "$HOME/.orca-relay/bridge.log" 2>&1 &
# 不要求隧道此刻已经连上；bridge 瞬断可恢复，但首次 bind 的历史跳过规则仍适用。
python3 "$TOOL_DIR/orca_relay.py" tunnel status
python3 "$TOOL_DIR/orca_relay.py" status
```

停止两个自己创建的 wrapper：`python3 "$TOOL_DIR/orca_relay.py" stop`，然后 `python3 "$TOOL_DIR/orca_relay.py" tunnel stop`；前台运行可各自 `Ctrl-C`。若使用非默认 `--config`/`--state`/`--pid-file`，启动、status、stop 必须始终使用同一组路径。旧版本或手动 SSH 没有新租约，需在原终端退出或核准进程身份后人工停止，不能用新 stop 误以为已停旧 daemon。

## 3. 互通行为（关键约定）

1. **人类发起（出站）**：本机 Session 在 `orca agent list --json` 中变为 `state == "done"` 且 `updatedAt` 推进时，Bridge 通过 `orca agent read <session> --limit 100 --json` 取最新 `assistant` 消息；若 100 条窗口内全是 `tool` entry 或被工具调用顶出，回退到 `lastAssistantMessage`。内容为空或 `NO_REPLY`（去首尾空白、大小写不敏感）时忽略。若 `orca agent read` 返回 `state == "working"`，本轮直接跳过且**不推进游标**，避免把生成中的半截回复或仅有 user/tool entry 的状态当成新回复抢跑；等状态稳定后再中继。
2. **对端注入（入站）**：Bridge 长轮询拉取 `author_peer != 自己` 且 `seq > last_applied_seq` 的消息，获取该 Session 串行锁后以如下轻量文本注入：
   ```text
   [Peer Session · from=<author_peer> · channel=<channel>]
   （你可以自由处理、追问或回复；若已达成共识且无需对方继续响应，仅回复 NO_REPLY 即可结束本轮互通。）

   <原消息正文>
   ```
   真实 Orca CLI 契约（2026-12-25 真机实测）：
   - 首次发送调用 `orca agent send <session> <payload> --json`，**不带** `--retry-request`；真实 CLI 的 `--retry-request <uuid>` 是**只重放（replay-only）**，对从未提交过的 UUID 会报 `retry_not_replayable` 且不会发送。
   - 发送成功回执形如 `result.receipt.requestId`（另有 `result.mutation.requestId`），**没有** `result.requestId`；`result.receipt.delivery` 为 `admitted_submitted` 或 `admitted_queued`（对端正忙时 CLI 自动排队，`wait` 会等排队轮次）。
   - Bridge 在 `wait` 之前把 `requestId` 与 payload 哈希持久化到本地状态 `inject_requests[seq]`；后续重试（包括进程重启）只对同一 `requestId` 调用 `wait`，**不再重复 `send`**。
   - 仅当 `send` 返回不确定错误（`runtime_timeout` / `runtime_unavailable` / `operation_unknown`，且错误信息携带 `Orchestration mutation request ID: <uuid>` 或 `--retry-request <uuid>` 提示）时，才用该回执 UUID 重放一次 `--retry-request <uuid>`。
   - 等待调用 `orca agent wait <requestId> --timeout 600 --json`：结果字段为 `status` / `outcome` / `turn` / `stage`。退出码 `0` 对应 `status=done`（**即使 `outcome != success` 也退出 0**），`2` 对应 `status=timed_out`（继续轮询直到结束或总超时，不丢游标），`1` 对应其他终止态（`unproven` / `fenced` / `refused` 等，记录并推进游标）。**只有 `status=done` 且 `outcome=success` 才表示真正得到回答并回传**；`done` 但 `outcome` 非 `success` 时跳过回传并推进游标，避免把旧回复当成本轮回答。
   - `status=done` 后读取回复前还会轮询确认 `orca agent read` 的 `state` 不再是 `working`（带短超时）；若仍为 `working` 则保留游标稍后重试，绝不读取半截回复。
3. **自由处理与自然收敛**：对端 Agent 完全自由决定是否追问或回答；只要回复非空且不是 `NO_REPLY`，Bridge 就把它以 `hop = 入站 hop + 1` 推回 hub，由另一端继续自由处理。默认不限跳数（`--max-hops 0`）。若某轮回复恰好是 `NO_REPLY`（去首尾空白比较），则静默结束本轮，不再回传。
4. **防回声去重**：每个 Channel 维护 `last_updated_at`、`last_assistant_hash` 与近期 `sent_hashes`；同内容哈希不会重复发送，`client_msg_id` 为确定性值，网络重试对 hub 幂等。此外，若出站时发现最新 `user` 消息是 Bridge 注入的 `[Peer Session · from=...]` 文本，会直接判定为注入触发回复并跳过（兜底防回声）。长轮询返回后、注入前再次检查本机回复，避免双向交叉时错过新出站；若 wait/read 期间已出现普通本机轮次，只在 read 窗口可定位该注入回复时按 hop+1 回传，不把新本机回复冒充入站回答。无法定位时保留 receipt/游标，不能以“无异常”称已交付。
5. **暂停/急停**：`pause` 会同时设置本地暂停并调用 hub 暂停该频道；暂停期间 hub 对写入返回 `409 channel_paused`，Bridge 不崩溃、把待发消息留在本地 `pending_outbox` 并在恢复后自动重试；`resume` 同时恢复 hub 与本地。

## 4. 常用命令与急停

```bash
# 查看绑定与游标
python3 orca_relay.py list
python3 orca_relay.py status team-sync
python3 orca_relay.py status team-sync --json
# 发送前自检（本机→relay-host 不通或心跳超时退出非零，只读无需 token）
python3 orca_relay.py status --check-ready
# 等待出站确认落 Hub 且待发队列清空（输出三跳回执）
python3 orca_relay.py wait-outbound team-sync --after-seq 86 --timeout 12

# 急停（本地 + hub；对方也会停止投递/写入）
python3 orca_relay.py pause team-sync
# 恢复
python3 orca_relay.py resume team-sync

# 解绑（移除配置与本地状态；不影响 relay-host 已存历史消息）
python3 orca_relay.py unbind team-sync

# 只跑一轮同步调试
python3 orca_relay.py up --once -v

# 调整轮询/等待参数
python3 orca_relay.py up --poll-interval 2.0 --wait-timeout 600 --total-wait 3600 -v
```

- 所有命令支持 `--json` 输出（便于脚本化）；`--config` / `--state` 可放在子命令前后任意位置。
- 本机 stop 是停守护而不是 pause：`python3 orca_relay.py stop`，隧道状态/停止用 `tunnel status` / `tunnel stop`；紧急情况在各自启动终端 `Ctrl-C`。不使用 `pkill -f` 扫杀其它 relay/SSH。需要在中继主机暂停频道时可人工执行：
  ```bash
  TOKEN='<你的 token>'
  curl -s -X POST -H "Authorization: Bearer $TOKEN" \
    http://127.0.0.1:18765/channels/team-sync/pause
  ```
  恢复把 `pause` 改成 `resume`。注意直接调 hub API 只暂停 hub 侧；双方本地若已收到的待注入消息会在各自下次轮询时看到 `paused=true` 而暂停投递，恢复后继续。

### 状态观察：待发、已写入未获拉取报告、双向交叉

`status <channel>` / `status --json` 保留原本的本地游标、暂停、消息数和 `hub.last_seq`，新增以下兼容字段。没有新 hub 字段时显示 **unknown**，不是 `0`、offline 或“双方已收到”。

| 证据 | 输出/字段 | 可以说明什么，不能说明什么 |
| --- | --- | --- |
| 本机队列 | `pending_outbox` 数量、`pending_confirmation` 的首尾 `client_msg_id` / 回复来源 seq / `known_identities` | 本机**待确认发送**；服务可能已经写入、响应丢失，不能直接称“服务未收到” |
| 本机发送回执 | `last_confirmed_outbound` 的 seq 与身份 | 客户端曾收到并持久化 hub 回执；不是对端 session 确认 |
| 活跃性 | `hub.peer_observation.peers[]` 的 `state` / `last_seen_at` / `last_poll_at` / `active_polls` / `offline_for_seconds` | 最近 60 秒成功活动或当前长轮询 >0 为 online；并发 polls 用计数；状态查询自身也可能延续活动，不能当 bridge 健康证明 |
| hub 完整写出拉取响应 | `last_returned_seq` / `last_returned_at` / `last_poll_completed_at` | hub 将消息写到 HTTP 响应；并不证明客户端收完整，更不证明 session 完成 |
| 对端报告的进度 | `reported_after_seq` / `reported_after_seq_at` / `seq_gap` | 已鉴权 poll 真正提供的 after_seq；客户端可能按策略跳过自身、max_hops、非成功终态或绑定前历史，不能等同 session 已成功处理 |
| 双向写入与未获报告覆盖 | `last_authored_seq` / `authored_message_count`、`hub.directions[]` 的 `unreported_message_count` / `awaiting_cursor_report` | 以现有 DB 的 channel+author 和对端可证实 cursor 比较；精确计数为该方向尚未被**游标报告覆盖**的历史条目，不能称丢失条数 |

- hub 的 `seq` 全库递增，同一 channel 也包含双方自身消息，所以 `latest_seq - after_seq` **只是序号跨度，不是消息条数或对端漏收条数**。`reported_after_seq` 是最后开始的已鉴权 poll 真正报告的值，不捏造高水位；若比前次低会带 `cursor_regressed`，例如旧状态/并发客户端，不能继续声称已同步。`last_authored_seq` 是旧 DB 只读聚合；`last_post_seq` 是本次 hub 内存观察到的成功写入请求，不另建收发权威。
- 两端同时发送/拉取时，分别看 `peer-a → peer-b` 与 `peer-b → peer-a`；两方向可同时有待确认项，本机 pending 和对端未获报告覆盖也可并存。这是可观察的双向交叉，不仅凭 online/时间相近说“双方已收”，也不把它当重复/回声。
- `peer_observation` 只在 hub 内存；`started_at`/`observed_at` 给出观测窗口，热重启后 last_seen/cursor/returned 重置为 unknown，历史消息仍在原 DB。从未出现的 peer 不凭空在线；旧客户端无需加参数，照常使用 after_seq。
- worker 正常每 60 秒复用原同步节拍查询一次诊断（不增加高频 poll）；断线与恢复摘要带本机队列身份范围、确认游标、缓存 latest/双向进度和观察时间。缓存可能已旧，故障时以显式 `status` 查询与本机状态为准；日志不输出 token/消息正文。
- 排查顺序：①看本机待确认队列及 `runtime` 原因 → ②看 `tunnel status`、SSH 日志与 hub 可达性 → ③核 channel/latest、对端 after_seq 与观察时间、两方向未获报告覆盖 → ④核本机 `last_applied_seq`/`inject_requests`/`last_delivery_error` 及 Orca 轮次。缺 cursor 的旧 hub 明确 unknown，不能凭空补 0。

### 三跳健康快照 health.json 与 wait-outbound

- `up` 默认在 `state.json` 同目录原子维护 `health.json`（可用 `--health` 覆盖；权限 `0600`，不含 token/正文）。顶层：`version` / `updated_at` / `updated_at_ts` / `peer` / `hub_url` / `bridge{pid,phase,heartbeat_at,heartbeat_at_ts,poll_interval}` / `tunnel{state,pid,alive,local_port}`（复用 `tunnel.pid` 租约检查）/ `channels.<channel>`。
- 每通道：`local_to_hub{status: ok|degraded|down, hub_reachable, last_ok_at, last_error, consecutive_failures, pending_outbox_count, last_confirmed_seq, last_confirmed_at}`、`hub_to_peer{status: online|stale|unknown, peer_name, peer_reported_cursor, peer_reported_at, unacked_count}`（取自既有 sync 诊断观测，不额外请求；`unacked_count` 为 hub `unreported_by_author[local_peer]` 的精确条数，旧 hub/无精确观测时为 `null`，不用跨频道全局 seq 差值推算）、`local_session{session, last_updated_at, last_applied_seq}`。错误文本对 token/Bearer 做脱敏。
- `status [channel]` 只读 health.json 并实时校验 `bridge.pid` 存活与心跳（默认 30s 超时即覆盖为 down 并标注 `heartbeat_stale`），无需 `ORCA_RELAY_TOKEN`；人类输出带单行三跳摘要，`--json` 附带评估后的 `health`/`health_live`。
- `status --check-ready` 在任一通道本机→relay-host 非 ok、不可达或心跳超时时退出 1 并给出 reason；`wait-outbound <channel> [--after-seq N] [--timeout 12]` 轮询到 `last_confirmed_seq > N` 且 `pending_outbox_count == 0` 才成功；断链（bridge 死亡/心跳过期/phase 非 running/`status == down`/`hub_reachable == false`）判定优先于历史确认成功返回，一律非零并打印卡住跳点与 `last_error`。

## 5. 常用排障

| 现象 | 可能原因 | 处理 |
| --- | --- | --- |
| `错误: 环境变量 XXX 未设置` | 本机未导出 token 环境变量 | `export XXX='<token>'` 后重试；token 变量名来自 `config.json` 的 `token_env` |
| `Remote end closed connection without response` / reset / timeout / HTTP 502 / 429 | 网络或 hub 瞬态失败 | 新版 channel 指数重试，不需重 bind；待确认队列保留，检查 `tunnel status` 与限频失败/恢复日志 |
| 一个 channel `runtime.phase=failed` | 401/403、协议、配置或本地读写等永久错误 | 健康 channel 继续；先修原原因，再重启 up 或修改对应绑定配置，原游标/队列不删；全部失败 up 退出 1 |
| `tunnel` 快速退出/重拉 | 端口占用、认证、host key 或网络问题 | `tunnel status` 核 supervisor/child PID/阶段；看 `tunnel.log` 原始 stderr，不关闭 host key 校验；修好后按退避重拉 |
| `status` 对端 unknown | 旧 hub、hub 刚重启或 peer 未被观察到 | 不是 offline；等待已鉴权 poll/成功活动，不清 DB，不假造 cursor=0 |
| 两方向都有发送但游标暂未覆盖 | 双向交叉、仍在处理或断线待恢复 | 两方向独立核 after_seq 与返回/报告时间，seq 跨度非漏收条数，不据此称回声或已经处理 |
| hub 返回 `HTTP 401 unauthorized` | token 与 relay-host `tokens.json` 不匹配或未重启 hub | 核对 relay-host `tokens.json`（`0600`），改 token 后重启 hub；401/403 不作为瞬断无限重试 |
| `无法连接 hub http://127.0.0.1:18765` | SSH `-L` 隧道未建立/断开，或 hub 未启动 | 看 `tunnel status`/日志和 `curl http://127.0.0.1:18765/health`；channel 将自动重连，健康响应不代表对端 session 处理 |
| 日志出现 `409 channel_paused` / `hub 频道处于暂停状态` | 任一方执行过 `pause` 或直接调了 hub pause | 确认安全后执行 `python3 orca_relay.py resume <channel>`；待发消息会自动重试 |
| `bind` 报 `kind=...'terminal'` | 只能绑定 `kind == "chat"` 的 Session | 用 `orca agent list --json` 换成 chat Session |
| `bind` 报 `未在本机 orca agent list 中找到` | Session UUID 写错、Orca 未启动或不在本机（新建尚未首轮对话的 chat 会回退用 `orca agent read` 校验，仍查不到才报此错） | 核对 `orca agent list --json` 与 `orca agent read <session> --json`；注意 `ORCA_CLI_COMMAND` 是否被测试脚本覆盖 |
| `bind` 报 `仍在 working 生成中` | Session 正被 Agent 处理，快照不稳定 | 等该轮结束（`orca agent read` 返回 `state=done`）后再 `bind` |
| 日志出现 `orca agent read 显示 Session 仍在 working` / `注入后 orca agent read 仍为 working` | 真实 CLI 在生成中返回 `state=working` | 正常保护：Bridge 不推进游标、不中继半截回复，下一轮自动重试；若长时间卡在 working，人工检查该 Session |
| 日志出现 `retry_not_replayable` 或 `Mutation request ... has no receipt to replay` | 向真实 CLI 的首次 `send` 误带了 `--retry-request`（真实 CLI 为只重放语义） | 升级/使用当前版本：首次 `send` 不带 `--retry-request`，仅对回执 `requestId` 做 `wait`；只有不确定错误才按提示重放 |
| 日志出现 `outcome=...（非 success），不回传对端` | `orca agent wait` 返回 `status=done` 但 `outcome != success`（CLI 仍退出 0） | 正常保护：跳过该轮回传并推进游标，不会把旧回复当新回答；查看 `up -v` 与 `orca agent wait` 原始输出定位 Agent 侧原因 |
| 两个 Bridge 互相覆盖状态/游标异常 | 两个配置放在同一目录且未分别指定 `--state`，共用默认 `state.json` | 为两个 Bridge 分别传 `--state state-a.json` / `--state state-b.json`（`bind`/`up`/`status`/`pause`/`resume` 全程一致） |
| 本机普通对话不外发（prefix 模式） | 最新 user/assistant 消息未以 prefix 开头 | 用 `>>sync` 开头，或改用 `--mode auto` 重新 `bind` |
| 对端消息未出现在本机 Session | `up` 未运行、绑定已解绑、`max_hops` 拦截或 hub paused | 看 `status` 的 `last_applied_seq`、`pending_outbox`、`hub.paused`；`up -v` 看详细日志 |
| 注入后重复回传/回声 | 检查日志中“内容哈希与游标一致/已发送”是否出现 | 正常会自动去重；若 `state.json` 被手工改坏，先保全 state/receipt/队列并定位原原因，不通过 unbind/rebind 或换 client_msg_id 绕过去重 |
| 注入后回复像是旧内容 | `orca agent read --limit 100` 被 >100 条工具调用顶出 | 已自动回退 `lastAssistantMessage`；仍异常时看 `up -v` 日志与 `orca agent read` 原始输出 |

日志提示：`up` 默认把 INFO 日志打到 stderr（终端/重定向文件）；`-v` 打开 DEBUG。常见关键日志包括“检测到本机新回复”“注入对端消息”“已推送消息到 hub”“达到 max_hops 安全阀”“对端 Session 回复为空或 NO_REPLY”。

## 6. 安全与数据边界

- relay-host 只监听 `127.0.0.1:18765`，通过每人各自的 SSH `-L` 隧道访问；**不要**直接对公网暴露端口（`--host` 虽可改，但默认与非回环警告均为提醒，不替代防火墙）。
- 每个 Peer 独立 Bearer Token；服务端总是用 Token 映射出的 peer 覆盖 `author_peer`，客户端无法冒充。
- Token 只存在于 relay-host 的 `tokens.json`（`0600`）与各人本机环境变量；本机 `config.json` / `state.json` 权限 `0600` 且不保存明文 token。
- relay-host 的 SQLite 消息正文为明文存储，仅用于中转与持久化；消息内容请遵守团队数据边界，不要把敏感凭据发进互通频道。
- Bridge 只操作本地配置显式绑定的 `kind == "chat"` Session，不会碰 `terminal` Session，不执行对端下发的 shell/命令，也不在 relay-host 跑任何 Agent 或模型。

## 7. 运行测试

在工具目录执行。所有测试仅使用标准库 `unittest`、临时 HOME/config/state/DB、fake Orca、fake SSH 与临时 loopback hub；不访问真实 `~/.orca-relay/`、relay-host、真实 SSH 或绑定 session。推荐从工作区外运行并显式隔离外层 HOME，避免路径默认值混入真实运行态：

```bash
TEST_HOME=$(mktemp -d)
HOME="$TEST_HOME" XDG_CONFIG_HOME="$TEST_HOME/.config" XDG_STATE_HOME="$TEST_HOME/.state" \
  ORCA_RELAY_CONFIG="$TEST_HOME/config.json" PYTHONDONTWRITEBYTECODE=1 \
  python3 -I -B -m unittest discover -s '/path/to/orca-session-relay/tests' -v
TEST_RC=$?
# 确认只删除本命令 mktemp 创建的测试目录；命令输出/回执先保存到指定交付位置。
rm -rf "$TEST_HOME"
exit "$TEST_RC"
```

本仓库只对独立标准库工具本身做本地测试；不延伸为其它项目的编译/测试授权。

覆盖：
- Hub 单测：鉴权拦截、`author_peer` 强制、`client_msg_id` 幂等、长轮询实时唤醒、`pause`/`resume`、关闭唤醒等待者、`init-tokens` 权限与格式、`serve` 子进程；
- Bridge 单测：Session ID 归一化、注入文本、`entries` 提取、确定性 ID、配置/状态隔离与原子写入、CLI `init/bind/list/status/unbind` 参数校验与退出码；真实 Orca 契约回归（`result.receipt.requestId` 解析、`--retry-request` 仅重放/`retry_not_replayable`、`wait` 的 `status/outcome` 判定、`read state=working` 不抢跑、注入 requestId 持久化后重试只 `wait` 不重复 `send`、新建 chat 不在 `agent list` 时的 `bind` 回退与拒绝 `working`）；
- 端到端（真实本地 `relay_hub.py` + 两个独立 `orca_relay.py up` + 真实契约形状的 mock `orca` CLI）：自由多轮往返自然收敛（含 `wait` 超时继续）、防回声去重、`prefix` 模式、>100 工具调用兜底（出站+入站）、`terminal` 绑定拒绝与 `pause`/`resume` 急停恢复、`--max-hops` 安全阀、`wait` 共享轮次与 `done+outcome!=success` 不回传旧回复。

- 断线加固：确定性 clock/wait 验证 transient 包装/继承、1→30 秒封顶/限频/唯一恢复、401/403 不重试、单 channel 隔离/全部失败退出、stop 打断退避与回收进程；fake SSH 验证默认保活 argv、重拉/稳定重置、stale PID/重复启动/日志/停机；真实 loopback HTTP hub+两个 relay 子进程做断线、旧 DB 重启、响应丢失幂等补发与双向交叉，不把单函数 mock 当端到端。
- 兼容与观测：成功发送/轮询、活跃及并发长轮询/异常释放、60 秒阈值/离线时长、重启 unknown、旧 hub 无 cursor、旧 SQLite schema 完全相等并保留历史正文/seq；pending 与已写入未获 cursor 报告并存，双方向准确比较但不伪称 session 成功处理。
- 三跳健康：`health.json` 原子写入/0600/脱敏/tunnel 租约观测、transient 降级→连续 3 次 down→恢复、401/403 永久 down、成功推送立即可见、`status` 无 token 只读与心跳/死 PID 覆盖、`--check-ready`、`wait-outbound` 成功/轮询/超时/断链快速失败，以及真实 hub+up 子进程端到端。

## 8. 已知限制与 relay-host 上线联调注意事项

- **未做 TLS/应用层加密**：依赖 SSH 隧道保护传输；relay-host 上 SQLite 为明文。
- **单进程 hub**：`ThreadingHTTPServer` + SQLite WAL 适合双人/小团队轻量使用；不要对公网直接暴露，也不要让多个 hub 进程共用同一 DB 文件。
- **本机 orca CLI 契约（已按 2026-12-25 真机 Orca 实测校准）**：
  - `orca agent read --limit 100 --json` 的 `entries` 按时间正序且混排 tool/message；返回 `state` 为 `working` / `done` / `absent`。生成中（`working`）可能只看到 user 与 tool entry，不会暴露半截 assistant 文本；Bridge 仍以 `state == "working"` 直接跳过本轮且不推进游标，作为双重保护。`--limit` 超过 100 会被 CLI 截断，Bridge 已按 100 请求并回退 `lastAssistantMessage`。
  - `orca agent send` 不提供客户端幂等键；Bridge 以“首次发送不带 `--retry-request` → 解析 `result.receipt.requestId` → 持久化 `inject_requests[seq]` → 重试只 `wait`”实现幂等。**仍存在一个极小的固有权衡窗口**：若进程恰好在 CLI 已接受 send 之后、持久化 requestId 之前崩溃，重启后会再发一次（真实 CLI 无通用客户端去重键可消除此窗口）；正常重试/重启不会重复发送。
  - `orca agent send --retry-request <uuid>` 只重放已有回执，未知 UUID 报 `retry_not_replayable` 且不发送，不能预先生成 uuid5 作为幂等键（旧版实现已修正）。
  - `orca agent wait` 对 `status=done` 且 `outcome != success` 也退出 0；Bridge 必须同时检查 `status == "done"` 与 `outcome == "success"` 才回传回复，否则跳过并推进游标。
  - 新建但尚未产生首轮对话的 chat 不在 `orca agent list` 中，`bind` 已回退 `orca agent read` 校验；仍处于 `working` 的 Session 拒绝绑定。
- **`orca agent send` 仅 chat / 忙时排队**：真实 CLI 对正在处理中的 chat 会将消息排队（`delivery=admitted_queued`），`wait` 会等到对应轮次完成；若 `send` 连续失败 3 次，停止该 channel 并保留未确认 seq/游标/队列与原原因，不再越过失败项。批量拉取遇到 pending 本地投递立即停止处理后续条目，恢复从原 after_seq 重新拉取。
- **本地投递确认边界**：`send` 有回执且 requestId 持久化，随后 `wait` 明确成功且读取稳定，或明确按既有策略消费终态，才推进本地游标；损坏/缺失 wait 终态、状态写入失败不视为成功。显式 `done+outcome!=success`/refused 等仍按既有契约消费，但 `last_delivery_error` 说明非成功处理；其它 peer 的 after_seq 只能说明该客户端报告的策略进度，不能当端到端 session 回执。
- **`wait --timeout` 单次上限 600s**：Bridge 默认用 600s 轮询，总等待 `--total-wait` 默认 3600s；`timed_out`（退出码 2）或单次超时后会保留 `inject_requests[seq]` 游标，下轮用同一 `requestId` 继续 `wait`（不再重复 `send`），不丢状态。
- **同机多 Bridge 的 `--state` 隔离**：两个配置若位于同一目录，默认都写 `dirname(config)/state.json`；必须分别显式传 `--state`，否则会状态串写。
- **一个 Session 绑定多个 Channel**：每 Session 有串行锁，但游标按 Channel 独立保存；建议一个 Session 只绑定一个 Channel，避免同一回复被多个 Channel 分别判定为新回复。
- **同内容哈希去重**：最近 100 条已发送内容哈希不会重复外发；若业务需要连续发送完全相同的短回复（如多次“好的”），属于当前设计的预期去重行为，可在 Phase 2 调整为按轮次/时间窗去重。
- **绑定时的 hub 可达性**：若 `bind` 时隧道未开且未设置 token 环境变量，入站游标会在 `up` 首次连上 hub 时从当时最新 `seq` 初始化（避免回放历史）；因此建议先建好 SSH 隧道并导出 token，再执行 `bind` 和 `up`。
- **上线联调建议顺序**：先在 relay-host 起 hub 并 `curl /health` → 本机建 `-L` 隧道并 `curl /health` → 双方 `init` + `bind`（先 `--mode auto --max-hops 0` 验证自由往返，再按需改 `prefix`/`max-hops`）→ 双方 `up -v` → 先发一条普通消息确认日志与对端注入，再用 `pause`/`resume` 验证急停，最后跑一轮真实多轮并确认 `NO_REPLY` 自然收敛无重复。
- **Phase 2 可考虑**：SSE/WebSocket 推送、消息加密、按 Channel 的访问控制（当前任一有效 Peer Token 可读写任一频道名）、日志轮转与大规模服务化；当前轻量 tunnel/status 不依赖 systemd。

### 8.1 已有 relay-host 与双方本机升级（维护者执行，本实现任务不部署）

1. 保全已有工具代码、hub token/config、`relay.db`（包含其 WAL/SHM 一致性，优先停 hub 后备份）、双方 config/state 与原待发队列。**不要迁库、删库、清历史或重新生成 token，也不要 unbind/rebind 重置游标**。
2. 由 hub 维护者在维护窗口停止并回收确定的旧 hub 进程；只替换 `relay_hub.py`，使用原 host/port/db/tokens 参数重启一个 hub。新版只新增内存观测，旧客户端原 messages/status/pause/resume 仍可用，SQLite schema 不变。核原历史 last_seq/message_count，不能以重启观测为理由清空 DB。
3. 双方各自停止自己原先的 relay/tunnel：旧版本无实例租约，回原终端退出或核实 PID 与命令后人工 stop；新版本用 `stop` / `tunnel stop`。**确认旧进程已退出**再用 `orca_relay.py` + `relay_runtime.py` + `relay_tunnel.py` 同目录代码起新 wrapper；保持原 peer/channel/session/token-env/config/state 路径，不复制对方凭据。旧版已持久化的注入回执按原 payload 哈希继续只 wait（包括旧首尾空白归一化），不因新版原文保留而重新 send。
4. 按 2.5 起 tunnel 和 up；新 stop/重复启动保护不认识仍在运行的旧 daemon，不能直接叠加启动。确认 `tunnel status` 的 supervisor/child PID、SSH 日志以及 bridge runtime；核 pending 身份、last_applied_seq、inject_requests、历史 seq 和两方向 cursor 的真实观察时间。
5. 双方做一条授权测试消息与可控短断线恢复验收：原 client_msg_id 补发不重复、遗漏入站自动拉回、两方向 progress 更新/NO_REPLY 无回声。hub 刚重启 peer/cursor 为 unknown，待真正新 poll 后才观察 online/进度；旧 hub 无字段则继续显示 unknown。
6. 此流程**不是零中断热升级**：hub 重启/换包装可能短暂中断，已运行新版 worker 由重连恢复；旧 worker 需按维护窗口停旧起新。若升级失败，停新版后回原工具代码并沿用同一 DB/config/state，保全排障证据；本地状态新增可选字段不要求旧版 migration。

## 9. 真机自测记录（2026-12-25，本机双窗口真 Orca）

**以下为工具已有的历史自测记录，不是本次断线加固 Worker 的生产复现或新增真机/macOS 结果；本次仅做获授权的本地隔离 fake Orca/SSH 与 loopback 回归，完整命令和历轮失败/成功回执见交付报告。**

在隔离目录 `/tmp/orca-relay-selftest/`（独立 `tokens.json` `0600`、SQLite `relay.db`、空闲回环端口、两个独立 Bridge 配置/状态）中，用真实 `orca` CLI 新建两个轻量模型临时 chat 窗口（重命名 `[relay-selftest-A]` / `[relay-selftest-B]`，`kind=chat` 且空闲后 `bind`），实测通过：

- **S1 契约核验**：`bind` 拒绝不存在 Session / 非 chat / `working`；新建 chat 未进 `agent list` 时经 `agent read` 回退校验成功；`bind` 后静置无历史回放（hub `message_count=0`）；`orca agent list/read/send/wait` 的真实字段路径、状态枚举与退出码已按上文校准。
- **S2 自由互通与收敛**：seq1 A→Hub（A 人类提问），seq2 B→A（B 回答），A 收到后输出 `NO_REPLY` 被抑制不写新消息；A/B `last_applied_seq=2`、`pending_outbox=[]`、`inject_requests={}`；静置 15 秒 hub `message_count=2` / `last_seq=2` 不再增长，无回声、无死循环、无新增日志。
- **S3 pause/resume**：`pause` 后 hub `paused=true`、B 停止投递；期间 A 产生新回复被本地 `pending_outbox` 暂存（1 条），hub `message_count` 保持 2、B entries 未变化；`resume` 后自动补发 seq3 A→B（`PAUSE-OK` 请求），B 回复 seq4 `PAUSE-OK。`，A 再输出 `NO_REPLY` 收敛；A/B `last_applied_seq=4`、`pending_outbox=[]`，静置 15 秒 `message_count=4` / `last_seq=4` 稳定，无回声。

说明：真实 Claude Code chat 轮次会调用工具（每轮约 8~45 秒），不在 Bridge 侧做任何模型/超时假设；Bridge 的 `wait` 默认单次 600s + 总等待 3600s 覆盖该耗时。
