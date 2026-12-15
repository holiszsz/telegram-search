# Operations

## PostgreSQL Vector Extension

Telegram Search uses the standard `pgvector/pgvector:pg17` image for Docker Compose deployments. The database initialization script creates the standard `vector` extension:

```sql
CREATE EXTENSION IF NOT EXISTS vector;
```

Do not introduce new runtime or schema dependencies on the legacy `pgvecto-rs` `vectors` extension. Vector columns should use `public.vector(...)`, and vector indexes should use standard pgvector HNSW syntax:

```sql
CREATE INDEX ... USING hnsw (... vector_cosine_ops);
```

## Migrating From `pgvecto-rs`

Before switching an existing deployment from `pgvecto-rs` / `vectors` to standard pgvector:

1. Stop the app container to prevent new writes.
2. Create a fresh `pg_dump -Fc` backup.
3. Restore into a new PostgreSQL volume using `pgvector/pgvector:pg17`.
4. Convert `vectors.vector(...)` column definitions to `public.vector(...)`.
5. Exclude legacy `USING vectors` indexes during restore.
6. Recreate standard HNSW indexes with `vector_cosine_ops`.
7. Start the app and verify message reads, message writes, vector search, and photo reads.

Keep the old Docker volume and the latest dump until the deployment has been validated.

## ViewPulse Read-Only Access

`pg_dump` does not include role passwords. After restoring or migrating the database, recreate or reset the ViewPulse read-only role password:

```bash
VIEWPULSE_RO_PASSWORD=<password> ./scripts/setup-telegram-search-readonly.sh
```

ViewPulse should connect with a read-only connection string like:

```text
postgresql://viewpulse_ro:<password>@127.0.0.1:5435/postgres
```

Validation checklist for ViewPulse:

1. Confirm `viewpulse_ro` can connect with the configured password.
2. Confirm SELECT queries work against the restored tables.
3. Confirm no `password authentication failed for user "viewpulse_ro"` entries appear in PostgreSQL logs.
4. Do not delete the old database volume until ViewPulse and the main app are both stable.

## Mac mini Tailnet Boundary

The production Mac mini keeps Telegram Search on the existing Tailscale Serve root:

```text
https://kamis-mac-mini.<tailnet>.ts.net/ -> http://127.0.0.1:3333
```

The Docker host mappings are deliberately local-only:

- app: `127.0.0.1:3333:3333`
- PostgreSQL: `127.0.0.1:5435:5432`
- MinIO: no host-published ports

Before changing the app mapping, archive `tailscale serve status --json` and confirm
that the existing root `:443` handler still points to `http://127.0.0.1:3333`. Do
not replace the Serve configuration or use a global reset. The access-control rule
for the authorized MacBook must allow root HTTPS `:443` before raw `:3333` is
removed; change only those two ports in that existing rule.

Recreate only the app after changing the mapping:

```bash
cd docker
docker compose up -d --no-deps --force-recreate --wait --wait-timeout 60 app
```

Do not restart pgvector or MinIO for this boundary change. Verify the root HTTPS
page, `/health`, WebSocket traffic, search, media reads, and the ViewPulse read-only
integration. From an authorized peer, direct Tailnet access to `:3333` and `:5435`
must fail while root HTTPS remains available.

If root HTTPS validation fails, stop the rollout before any further change. Restore
the prior app mapping and recreate only the app; restore the exact prior ACL port
pair through the admin console. The Tailscale Serve root itself is unchanged, so
there is no Serve endpoint to remove or recreate for this migration.

## Mac mini embedding 网关告警巡检

`scripts/embedding-gateway-alert.py` 使用 Python 3.11+ 标准库，每次运行做一次只读采样。LaunchAgent 模板设为每 300 秒运行一次，首次加载时也会运行。通知以“Telegram Search”开头，只包含状况、操作建议、计数和固定原因码。巡检依赖已启用文本向量补算的应用日志，须能识别网关拒绝、补算暂停及成功写入事件。原版应用缺少这些事件时无法完整判断，单独安装脚本不会开启补算。

| 状况 | 默认判定 |
| --- | --- |
| 网关恢复隔离 | 最近 10 分钟实时 resolver 的拒绝或追赶日志出现 `gateway_recovery_state_unknown`，一条即触发。 |
| 追赶暂停 | 当前 app 进程出现 `Embedding catch-up paused until restart`。首次运行扫描当前进程仍保留的日志，之后将暂停记录在状态文件里。看到新进程且没有再次暂停时清除进程暂停标志，另行确认恢复。首次运行前已轮转掉的日志无法补判。 |
| 疑似 HG5090 不可达 | 过去 10 分钟至少 3 次可归因的 resolver 失败，前后两个 5 分钟各至少 1 次，且可归因失败占全部 embedding resolver 失败的严格多数。接受 `502 unclassified_refusal`、`embedding_upstream_unavailable` 和显式连接错误。无原因的 resolver 失败仅在附近 1 秒有可匹配的网关拒绝时归因。两段窗口和最低次数用于滤除短暂抖动。 |
| 追赶积压上涨 | 过去 60 分钟内的 `catchup_pending` 样本跨度至少 50 分钟，相邻样本间隔最多 10 分钟，期间无下降且至少两次上升，首尾净增严格大于 100 条，同时最近 10 分钟有 embedding resolver 失败。`--backlog-threshold` 可覆盖。100 条用于滤除小批次波动和少量偶发失败，约为当前追赶每 5 分钟最多 10 条的十批。 |
| 巡检失败 | app 状态或日志无法读取、Docker 或 psql 命令失败、积压结果无效，以及启用后的 Tailscale 命令异常，均独立告警并以非零状态退出。检查缺少数据时不判依赖它的状况已恢复。 |

积压 SQL 在 `telegram-search-pgvector-1` 通过 `psql` 执行 `BEGIN READ ONLY`，语句超时 7 秒，锁等待超时 1 秒。计数沿用线上追赶的唯一 Telegram 账号、可检索文本 ACL、768 维向量和 `nomic-embed-text:latest` 模型范围。默认下限 `1796422142495` 来自 IssueOps #84 的上线取样。如 app 的 `TG_SEARCH_EMBEDDING_CATCH_UP_SINCE` 调整，安装者也应使用 `--catch-up-since-ms` 更新巡检下限。

网关隔离和疑似不可达在有效日志窗口不再符合条件时清除。现有 resolver 日志可能省略底层连接根因，也没有可用于关联的请求 ID。相邻日志归因和窗口内无失败分别是故障线索与清除信号。可加 `--tailscale-host hg5090`，使用本机可解析的 Tailnet 设备名和已配置的 CLI。收到或未收到 ping 回应只用于辅助判断，网关告警仍按 app 日志触发。启用失败有独立提示。

### 通知策略

- 将网关隔离、疑似不可达、补算暂停和积压上涨合成一条。首次异常、需改变处理方式时立即通知。单纯计数变化不重发，同一状态自上次确认发送后满 24 小时才提醒。巡检自身的故障独立通知。
- 单独提示积压上涨时，若近 10 分钟超过半数实时向量生成失败都能关联到同一类 HTTP 429 或 503 拒绝，提示游戏保护、GPU 繁忙、可用资源不足或等待节点稳定。按失败次数统计，包含原因不明的失败，不重复计算重试。没有明确主因时保留通用提示。该说明只反映实时请求，不能据此推断后台补算的状态。
- 补算暂停时，网关拒绝日志暂时消失不会触发恢复。已有网关告警且最近 10 分钟出现新的合格向量后，若补算仍暂停，提示核实网关后重启应用。认证或模型问题需先检查配置。脚本本身不做重启。
- 相关异常解除、数据库和应用采样有效后，须有晚于上次通知和最近一次故障观测的写入证据。补算暂停或积压上涨后仍有待处理记录时，必须看到当前进程的补算完成日志且写入数大于零。新文本带有正确向量也可证明实时处理恢复，但不能单独证明非空积压在消化。恢复通知显示剩余数量。
- 升级时保留已有状态文件，沿用送达时间。无业务流量时可能延迟确认恢复，排查时结合应用日志与积压采样判断。

状态默认保存在 `~/.local/state/telegram-search/alerts/state.json`，可用 `--state-file` 覆盖。巡检和备份共用一个机器人和接收人。巡检读取现有 `~/.local/share/macmini-backup/config.json`，可用 `--backup-config` 指向另一份符合要求的备份配置。配置须为当前登录用户所有的普通文件，且组和其他用户均无权限。

有待发通知时，巡检通过备份配置中的 `op_agent` 从 1Password 读取机器人 token，用 `getMe` 核对用户名，再向配置的私聊发送。返回的 `chat.id` 匹配后才记录送达。失败只输出固定错误码，下次巡检仍符合通知条件时重试。如果 Telegram 已接收而响应在途中丢失，重试可能产生重复通知。

### 隔离解除后的补算

定时补算默认关闭。设置带时区的 ISO 8601 时间 `TG_SEARCH_EMBEDDING_CATCH_UP_SINCE` 后，工作进程只处理该时间起创建、单个 Telegram 账号有权搜索的文本。向量配置须包含 HTTPS 地址、密钥、`nomic-embed-text:latest` 和 768 维。

启用前确认实时入库会保存模型标签，且不带向量的更新会保留原向量和标签。缺少这些条件会让已处理消息重复进入补算。公开分支尚缺这两项入库修复，请保持补算关闭，生产部署需保留已有补丁。

网关返回 HTTP 503 且 `error.code` 为 `gateway_recovery_state_unknown` 时，该批次在转发前已被拒绝。定时补算记录原因，沿用已有的退避规则。基础间隔依次为 5、10、20、30 分钟，附加不足 5 分钟的随机延迟，本地等待上限为 30 分钟。有效的 `Retry-After` 要求更长等待时，以较晚的时间为准。认证失败和模型校验失败仍暂停。

到期后工作进程重新读取账号、向量开关和待处理记录，每轮最多 10 条。关闭向量处理时不提交，重新开启后下一轮继续。每次请求仍由网关判断是否放行，写入前检查内容和版本。无需清除网关状态或重放执行结果未知的请求。

排查时先看 `Embedding catch-up backed off` 的原因和下次尝试时间。隔离解除后，确认同一进程出现 `Embedding catch-up round completed` 且 `written` 大于零，再对比数据库待处理数量。旧版本已暂停的进程需通过正常部署切换到新版本。

### 演练

在仓库根目录执行离线测试及 plist 语法检查。测试使用固定的日志和查询结果、模拟的备份配置和 `op-agent`，以及模拟的 Telegram 响应。

```bash
python3 -B -m unittest discover -s scripts -p 'test_embedding*.py'
plutil -lint scripts/launchd/com.kami.telegram-search-embedding-alert.plist.example
```

在 Mac mini 的运行用户下执行只读演练。演练校验备份配置结构、执行只读采样并读取已有状态。stdout 只显示本次原本会发送的通知，空白表示没有待发通知。stderr 显示检查错误。首次空状态只能检查日志状况及当次查询，积压趋势需要已有采样数据。dry-run 和日常无待发通知的采样均不会调用 `op-agent` 或 Bot API。

```bash
/opt/homebrew/bin/python3 -B scripts/embedding-gateway-alert.py --dry-run
```

### 安装和卸载（主人执行）

1. 使用运行现有备份的 Mac mini 图形登录会话。该账号须能访问 Docker、读取备份配置并执行配置中的 `op-agent`（通常为 `~/.local/bin/op-agent`）。`LimitLoadToSessionType=Aqua` 使巡检在图形登录会话内运行，以便 `op-agent` 访问登录钥匙串。创建状态目录及 LaunchAgents 目录。

   ```bash
   mkdir -p -m 700 ~/.local/state/telegram-search/alerts
   mkdir -p ~/Library/LaunchAgents
   ```

2. 使用现有备份配置执行上面的 dry-run，确认退出码为 `0`。
3. 经授权测试投递后，在同一图形登录会话中，从仓库根目录执行一次测试发送。该命令会真实向备份私聊发送一条带 UTC 时间的测试消息，不执行巡检或读写巡检状态。看到终端输出「已送达」并在备份私聊中确认收到消息后，再加载 LaunchAgent。

   ```bash
   /opt/homebrew/bin/python3 -B scripts/embedding-gateway-alert.py --send-test
   ```

4. 获准安装后，从仓库根目录复制模板。先把副本中的 `__HOME__` 替换为运行用户的绝对主目录，再核对 Python 和脚本绝对路径、`PATH` 以及状态目录中的输出路径。plist 中的路径须写为绝对路径。需要覆盖巡检参数时，将每个参数及其值分别加到 `ProgramArguments`。加载时会立即运行巡检，有待发通知时会发到备份使用的私聊。

   ```bash
   plist="$HOME/Library/LaunchAgents/com.kami.telegram-search-embedding-alert.plist"
   cp scripts/launchd/com.kami.telegram-search-embedding-alert.plist.example "$plist"
   # 在这里核对或编辑副本中的路径和参数。
   plutil -lint "$plist"
   launchctl bootstrap "gui/$(id -u)" "$plist"
   launchctl print "gui/$(id -u)/com.kami.telegram-search-embedding-alert"
   ```

5. 卸载时先停止独立的用户代理，再移走其 plist。保留 `~/.local/state/telegram-search/alerts/` 可供排查，也可在重新安装时沿用去重状态。

   ```bash
   plist="$HOME/Library/LaunchAgents/com.kami.telegram-search-embedding-alert.plist"
   launchctl bootout "gui/$(id -u)" "$plist"
   mv -n "$plist" "$HOME/.local/state/telegram-search/alerts/"
   ```
