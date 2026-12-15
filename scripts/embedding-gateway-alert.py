#!/usr/bin/env python3
"""Sample embedding health once and report changes to Telegram."""

import argparse
from bisect import bisect_left, bisect_right
from collections import Counter
import datetime as dt
import fcntl
import http.client
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time


APP = "telegram-search-app-1"
PG = "telegram-search-pgvector-1"
STATE = Path("~/.local/state/telegram-search/alerts/state.json")
BACKUP_CONFIG = Path("~/.local/share/macmini-backup/config.json")
CATCH_UP_SINCE_MS = 1796422142495  # IssueOps #84 production catch-up cutoff.
LOG_WINDOW = 600
BACKLOG_WINDOW = 3600
BACKLOG_THRESHOLD = 100
REMINDER = 24 * 3600
INCIDENT = ("gateway_isolation", "hg5090_unreachable", "catch_up_paused", "backlog_growing")
ISOLATION = "gateway_recovery_state_unknown"
UPSTREAM = "embedding_upstream_unavailable"
UNCLASSIFIED = "unclassified_refusal"
UNREACHABLE_REASONS = ("http_502_unclassified_refusal", UPSTREAM, "connection_error")
PAUSE_REASONS = (ISOLATION, "embedding_model_digest_mismatch", "gateway_auth_refused", "gateway_request_refused")
DELAY_REASONS = {
    "game_active": "游戏保护",
    "gpu_busy": "GPU 繁忙",
    "resource_low": "可用资源不足",
    "stabilizing": "等待节点稳定",
}
STATES = {
    "gateway_isolation": "网关恢复隔离",
    "catch_up_paused": "追赶暂停",
    "hg5090_unreachable": "疑似 HG5090 不可达",
    "backlog_growing": "追赶积压上涨",
    "app_check": "app 日志巡检失败",
    "db_check": "积压数据库巡检失败",
    "tailscale_check": "Tailscale 巡检失败",
}
ANSI = re.compile(r"\x1b\[[0-9;]*m|\x1b\]8;[^\x1b\x07]*(?:\x1b\\|\x07)")
TIMESTAMP = re.compile(r"^(\d{4}-\d\d-\d\dT\S+Z)[ \t]")
PRETTY = re.compile(r"(?:\S+\s+)?\[\w+\] \[([^\]]+)\] (.*)")
REASON = re.compile(r'(?:^|[\s{,])["\']?(?:reason|code)["\']?\s*[:=]\s*["\']?([a-z][a-z0-9_]+)\b')
STATUS = re.compile(r'(?:^|[\s{,])["\']?status["\']?\s*[:=]\s*["\']?([1-5]\d\d)\b')
CONNECTION = re.compile(r"\b(?:ECONNREFUSED|ECONNRESET|ETIMEDOUT|EHOSTUNREACH|ENETUNREACH|"
                        r"EAI_AGAIN|UND_ERR_CONNECT_TIMEOUT|fetch failed|connection refused|connection reset)\b", re.I)
REFUSED = "Embedding gateway refused a request"
PAUSED = "Embedding catch-up paused until restart"
BACKED_OFF = "Embedding catch-up backed off"
COMPLETED = "Embedding catch-up round completed"
WRITTEN = re.compile(r"""\bwritten["']?\s*[:=]\s*[1-9]\d*\b""")
FAILED = "Failed to process messages"
FAILURE_DETAIL = "Failed to embed messages"

BACKLOG_SQL = """BEGIN READ ONLY;
SET LOCAL statement_timeout = '7s';
SET LOCAL lock_timeout = '1s';
WITH accounts AS MATERIALIZED (
    SELECT id FROM public.accounts WHERE platform = 'telegram' LIMIT 2
), acl AS MATERIALIZED (
    SELECT j.chat_id, j.chat_type, a.id AS account_id FROM accounts a
    JOIN public.account_joined_chats aj ON aj.account_id = a.id
    JOIN public.joined_chats j ON j.id = aj.joined_chat_id WHERE j.platform = 'telegram'
)
SELECT json_build_object('account_count', (SELECT count(*) FROM accounts), 'catchup_pending',
    count(*) FILTER (WHERE m.content_vector_768 IS NULL OR m.content_vector_model <> 'nomic-embed-text:latest'),
    'latest_ready', coalesce(max(m.created_at) FILTER (WHERE m.content_vector_768 IS NOT NULL
        AND m.content_vector_model = 'nomic-embed-text:latest' AND m.created_at <= extract(epoch FROM now())*1000), 0))
FROM public.chat_messages m
WHERE (SELECT count(*) FROM accounts) = 1
  AND m.platform = 'telegram' AND m.deleted_at = 0 AND m.content <> ''
  AND m.created_at >= :'cutoff'::bigint
  AND (m.content_vector_768 IS NULL OR m.content_vector_model <> 'nomic-embed-text:latest'
       OR m.created_at >= (extract(epoch FROM now())::bigint - 600)*1000)
  AND EXISTS (SELECT 1 FROM acl WHERE acl.chat_id = m.in_chat_id
      AND (acl.chat_type <> 'user' OR m.owner_account_id = acl.account_id OR m.owner_account_id IS NULL));
ROLLBACK;
"""


class AlertError(Exception):
    """An error with a fixed code safe for output."""


def iso(epoch):
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).isoformat(timespec="microseconds")


def epoch(value):
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def check_command(*args, failure, payload=None, timeout=15, allow_no_reply=False):
    try:
        result = subprocess.run(args, input=payload, text=True, encoding="utf-8", errors="replace",
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout, check=False)
    except OSError:
        raise AlertError(f"{args[0]}_unavailable") from None
    except subprocess.TimeoutExpired:
        raise AlertError(f"{failure}_timeout") from None
    if result.returncode:
        if allow_no_reply and re.search(r'^ping "[^"\n]+" timed out$', result.stdout, re.M):
            return "tailscale_no_reply"
        raise AlertError(failure)
    return result.stdout


def log_events(text):
    for raw in text.splitlines():
        stamp = TIMESTAMP.match(raw)
        if not stamp:
            continue
        body = raw[stamp.end():]
        if not any(marker in body for marker in (REFUSED, PAUSED, BACKED_OFF, FAILED, COMPLETED)):
            continue
        at = epoch(stamp[1])
        if body.startswith("{"):
            try:
                row = json.loads(body)
                context, message, fields = row["context"], row["message"], row["fields"]
                yield at, context, message, json.dumps(fields)
            except (ValueError, TypeError, KeyError):
                continue
        elif match := PRETTY.fullmatch(ANSI.sub("", body)):
            message, _, fields = match[2].partition(" {")
            yield at, match[1], message.rstrip(), fields


def reason_fields(fields):
    reasons, statuses = set(REASON.findall(fields)), set(STATUS.findall(fields))
    reason = reasons.pop() if len(reasons) == 1 else None
    status = statuses.pop() if len(statuses) == 1 else None
    return reason, status


def failure_reason(reason, status):
    if reason == UNCLASSIFIED and status == "502":
        return "http_502_unclassified_refusal"
    if reason == UPSTREAM:
        return UPSTREAM
    if status in ("429", "503") and reason in DELAY_REASONS:
        return reason
    return "other_refusal"


def app_log_signals(text, now, started, pause):
    isolation, failures, refusals = 0, [], []
    written_at = 0
    for at, context, message, fields in log_events(text):
        if not started <= at < now:
            continue
        recent = at >= now - LOG_WINDOW
        reason, status = reason_fields(fields)
        if context == "core:embedding-catch-up" and message == COMPLETED and WRITTEN.search(fields):
            written_at = max(written_at, at)
        elif context == "core:embedding-catch-up" and message in (PAUSED, BACKED_OFF):
            if message == PAUSED:
                pause = reason if reason in PAUSE_REASONS else "pause_reason_unknown"
            isolation += recent and reason == ISOLATION
        elif recent and context == "core:resolver:embedding" and message == REFUSED:
            isolation += reason == ISOLATION
            refusals.append((at, failure_reason(reason, status)))
        elif recent and context == "core:message-resolver:service" and message == FAILED and FAILURE_DETAIL in fields:
            isolation += reason == ISOLATION
            direct = failure_reason(reason, status) if reason else None
            if direct is None and CONNECTION.search(fields):
                direct = "connection_error"
            failures.append((at, direct))

    refusals.sort()
    times = [at for at, _ in refusals]
    used = set()
    counts = Counter()
    halves = set()
    for at, direct in sorted(failures, key=lambda item: item[0]):
        # Refusal and generic resolver failure are separate records with no request ID.
        left, right = bisect_left(times, at - 1), bisect_right(times, at + 1)
        candidates = [(abs(times[i] - at), i) for i in range(left, right) if i not in used]
        matched = "unknown_failure"
        if candidates:
            distance, index = min(candidates)
            nearest = [i for delta, i in candidates if abs(delta - distance) < 1e-6]
            if len({refusals[i][1] for i in nearest}) == 1:
                matched = refusals[index][1]
                used.add(index)
        code = direct or matched
        counts[code] += 1
        if code in UNREACHABLE_REASONS:
            halves.add(at >= now - LOG_WINDOW / 2)

    return isolation, pause, counts, len(halves) == 2, written_at


def app_conditions(state, now):
    identity = check_command("docker", "inspect", "--format", "{{.State.Status}} {{.State.StartedAt}}",
                             APP, failure="app_inspect_failed").split()
    if len(identity) != 2 or identity[0] != "running":
        raise AlertError("app_not_running")
    started = epoch(identity[1])
    if not 0 < started < now:
        raise AlertError("app_start_time_invalid")
    same_process = state.get("app_started") == identity[1]
    pause = state.get("pause") if same_process else None
    # First sample of a process scans retained logs for a pause older than ten minutes.
    cursor = state.get("logs_checked_at", started) if same_process else started
    since = max(started, min(cursor, now - LOG_WINDOW))
    text = check_command("docker", "logs", "--timestamps", "--since", iso(since), "--until", iso(now), APP,
                         failure="app_logs_failed", timeout=30)
    isolation, pause, failures, both_halves, written_at = app_log_signals(text, now, started, pause)
    state["written_at"] = max(written_at, state.get("written_at", 0) if same_process else 0)
    state.update(app_started=identity[1], logs_checked_at=now, pause=pause)
    total = failures.total()
    unavailable = sum(failures[code] for code in UNREACHABLE_REASONS)
    unreachable = {}
    if unavailable >= 3 and both_halves and unavailable * 2 > total:
        unreachable = {"failures_10m": total, **{code: failures[code] for code in UNREACHABLE_REASONS if failures[code]}}
    return {
        "gateway_isolation": {ISOLATION: isolation} if isolation else {},
        "catch_up_paused": {"count": 1, "reason": pause} if pause else {},
        "hg5090_unreachable": unreachable,
    }, failures


def backlog(cutoff):
    result = check_command("docker", "exec", "-i", PG, "psql", "-qXAt", "--no-password", "-U", "postgres",
                           "-d", "postgres", "-v", "ON_ERROR_STOP=1", "-v", f"cutoff={cutoff}",
                           failure="psql_query_failed", payload=BACKLOG_SQL)
    try:
        row = json.loads(result)
        count, accounts = row["catchup_pending"], row["account_count"]
        latest = row.get("latest_ready", 0)
        if type(latest) is not int or latest < 0:
            raise ValueError
        if type(count) is not int or count < 0 or type(accounts) is not int:
            raise ValueError
    except (ValueError, KeyError, TypeError):
        raise AlertError("psql_result_invalid") from None
    if accounts != 1:
        raise AlertError("catchup_account_count_not_one")
    return count, latest / 1000


def backlog_condition(samples, total, threshold):
    if total is None:
        return None
    if not total:
        return {}
    if samples[-1][0] - samples[0][0] < 3000:
        return None
    steps = [(second[0] - first[0], second[1] - first[1]) for first, second in zip(samples, samples[1:])]
    if any(gap > 600 for gap, _ in steps):
        return None
    delta = samples[-1][1] - samples[0][1]
    if delta > threshold and all(growth >= 0 for _, growth in steps) and sum(growth > 0 for _, growth in steps) >= 2:
        return {"catchup_pending": samples[-1][1], "growth": delta, "samples": len(samples), "failures_10m": total}
    return {}


def observe(state, args, now):
    conditions = dict.fromkeys(STATES)
    total = None
    try:
        app, failures = app_conditions(state, now)
        total = failures.total()
        conditions.update(app, app_check={})
    except AlertError as error:
        conditions["app_check"] = {"reason": str(error)}
    except ValueError:
        conditions["app_check"] = {"reason": "app_timestamp_invalid"}

    samples = state.get("samples", []) if state.get("cutoff") == args.catch_up_since_ms else []
    samples = [sample for sample in samples if now - BACKLOG_WINDOW <= sample[0] < now]
    try:
        count, state["latest_ready"] = backlog(args.catch_up_since_ms)
        samples.append([now, count])
        conditions["db_check"] = {}
        conditions["backlog_growing"] = backlog_condition(samples, total, args.backlog_threshold)
        if conditions["backlog_growing"]:
            # Count failures, not retries. Unmatched failures still count against a majority.
            code, hits = failures.most_common(1)[0]
            if code in DELAY_REASONS and hits * 2 > total:
                conditions["backlog_growing"]["delay"] = DELAY_REASONS[code]
    except AlertError as error:
        conditions["db_check"] = {"reason": str(error)}
    state.update(samples=samples, cutoff=args.catch_up_since_ms)

    if args.tailscale_host:
        try:
            reply = check_command("tailscale", "ping", "--c=1", "--timeout=3s", "--until-direct=false", "--",
                                  args.tailscale_host, failure="tailscale_ping_failed", timeout=8, allow_no_reply=True)
            conditions["tailscale_check"] = {}
            if conditions["hg5090_unreachable"]:
                conditions["hg5090_unreachable"]["reason"] = (
                    "tailscale_no_reply" if reply == "tailscale_no_reply" else "tailscale_reply")
        except AlertError as error:
            conditions["tailscale_check"] = {"reason": str(error)}
    if total or conditions["gateway_isolation"] or conditions["hg5090_unreachable"]:
        state["last_fault"] = now
    return conditions


def load_backup_config(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise AlertError("backup_config_unreadable") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise AlertError("backup_config_unsafe")
        with os.fdopen(fd, encoding="utf-8", closefd=False) as handle:
            config = json.load(handle)
    except OSError:
        raise AlertError("backup_config_unreadable") from None
    except ValueError:
        raise AlertError("backup_config_invalid") from None
    finally:
        os.close(fd)

    if not isinstance(config, dict) or not isinstance(config.get("telegram"), dict):
        raise AlertError("backup_config_telegram_invalid")
    telegram = config["telegram"]
    chat_id = telegram.get("chat_id")
    token_uri = telegram.get("token_uri")
    username = telegram.get("expected_username")
    wrapper = config.get("op_agent")
    if type(chat_id) is not int or chat_id <= 0:
        raise AlertError("backup_config_chat_id_invalid")
    if not isinstance(token_uri, str) or not token_uri.startswith("op://") or not token_uri[5:].strip():
        raise AlertError("backup_config_token_uri_invalid")
    if not isinstance(username, str) or not username.strip():
        raise AlertError("backup_config_username_invalid")
    if not isinstance(wrapper, str) or not Path(wrapper).is_absolute():
        raise AlertError("backup_config_op_agent_invalid")
    try:
        executable = Path(wrapper).is_file() and os.access(wrapper, os.X_OK)
    except (OSError, ValueError):
        executable = False
    if not executable:
        raise AlertError("backup_config_op_agent_invalid")
    return {"chat_id": chat_id, "token_uri": token_uri, "expected_username": username, "op_agent": wrapper}


def read_bot_token(config):
    env = {**os.environ, "OP_LOAD_DESKTOP_APP_SETTINGS": "false", "OP_CACHE": "false"}
    try:
        result = subprocess.run([config["op_agent"], "read", config["token_uri"]], env=env, timeout=45,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True)
    except subprocess.TimeoutExpired:
        raise AlertError("credential_read_timeout") from None
    except (OSError, ValueError, subprocess.CalledProcessError):
        raise AlertError("credential_read_failed") from None
    try:
        token = result.stdout.decode().rstrip("\n")
    except UnicodeError:
        raise AlertError("credential_shape") from None
    if len(token) >= 4096 or re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token) is None:
        raise AlertError("credential_shape")
    return token


def telegram_result(token, method, payload):
    # HTTPSConnection is not a context manager; close it explicitly.
    conn = http.client.HTTPSConnection("api.telegram.org", timeout=8)
    try:
        conn.request("POST", f"/bot{token}/{method}", json.dumps(payload), {"Content-Type": "application/json"})
        response = conn.getresponse()
        body = json.loads(response.read(65536))
    except (OSError, http.client.HTTPException, ValueError):
        raise AlertError("telegram_transport_failed") from None
    finally:
        conn.close()
    if (response.status != 200 or not isinstance(body, dict) or body.get("ok") is not True
            or not isinstance(body.get("result"), dict)):
        raise AlertError("telegram_api_failed")
    return body["result"]


def verified_bot_token(config):
    token = read_bot_token(config)
    if telegram_result(token, "getMe", {}).get("username") != config["expected_username"]:
        raise AlertError("telegram_bot_mismatch")
    return token


def send_message(token, chat_id, message):
    result = telegram_result(token, "sendMessage", {"chat_id": chat_id, "text": message})
    chat = result.get("chat")
    if not isinstance(chat, dict) or type(chat.get("id")) is not int or chat["id"] != chat_id:
        raise AlertError("telegram_target_mismatch")


def load_state(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def save_state(path, state):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            json.dump(state, handle, allow_nan=False)
            handle.flush()
            os.fsync(handle.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def incident_notice(conditions, state, now):
    # Keep the original per-condition receipt timestamps, including those from older installations.
    sent = state["sent"]
    previous = set(INCIDENT).intersection(sent)
    last = max((sent[key] for key in previous), default=0)
    active = {key for key in INCIDENT if conditions[key]}
    if conditions["app_check"]:
        return
    prefix = "Telegram Search｜"
    after = max(last, state.get("last_fault", 0))
    fresh = not conditions["db_check"] and state["latest_ready"] > max(after, now - LOG_WINDOW)
    if not active:
        if not previous or conditions["db_check"] or after == now:
            return
        count = state["samples"][-1][1]
        # A restart or an empty error window alone cannot prove progress.
        written = state["written_at"] > after
        if not (written or fresh) or (count and not written and previous & {"catch_up_paused", "backlog_growing"}):
            return
        title = "补算已恢复" if written else "新消息向量生成已恢复"
        yield INCIDENT, None, f"{prefix}{title}，待补算 {count} 条。"
        return

    # A growing backlog is context while the gateway or worker is already blocked.
    blockers = {"gateway_isolation", "hg5090_unreachable"}
    paused = "catch_up_paused" in active
    blocked = active & blockers
    if paused:
        # Sparse rejection logs can repeatedly enter and leave the ten-minute window.
        # Send the restart prompt once, after a new indexed message shows real progress.
        reason = conditions["catch_up_paused"]["reason"]
        changed = ("catch_up_paused" not in previous or state.get("sent_pause_reason", reason) != reason
                   or (previous & blockers and not blocked and fresh))
    else:
        changed = bool(blocked and blocked != previous & blockers)
    if previous and not changed and now - last < REMINDER:
        return
    action = "异常" if not previous else "状态变化" if changed else "持续"
    parts = []
    if "gateway_isolation" in active:
        parts.append("网关处于恢复隔离，向量请求被拒")
    if "hg5090_unreachable" in active:
        detail = conditions["hg5090_unreachable"].get("reason")
        parts.append("疑似 HG5090 不可达" + (f" reason={detail}" if detail else ""))
    if paused:
        if reason == ISOLATION:
            parts.append("后台补算已暂停" if blocked else "后台补算仍暂停，请确认网关正常后重启应用")
        else:
            parts.append(f"后台补算暂停，请检查配置后重启应用（{reason}）")
    if "backlog_growing" in active and not (paused or blocked):
        delay = conditions["backlog_growing"].get("delay")
        parts.append(f"补算积压上涨。近 10 分钟，实时向量生成失败主要与{delay}有关" if delay else "补算积压上涨，请检查向量生成")
    if not conditions["db_check"]:
        parts.append(f"待补算 {state['samples'][-1][1]} 条")
    yield active, now, prefix + action + " · " + "。".join(parts) + "。"


def notices(conditions, state, now):
    yield from incident_notice(conditions, state, now)
    for key, details in conditions.items():
        if key in INCIDENT or details is None:
            continue
        last = state["sent"].get(key)
        if details and (last is None or now - last >= REMINDER):
            action = "进入" if last is None else "持续"
        elif not details and last is not None:
            action = "恢复"
        else:
            continue
        reason = f" reason={details['reason']}" if details else ""
        yield (key,), (now if details else None), f"Telegram Search｜{action} {STATES[key]}{reason}"


def sample(args, config):
    state = load_state(args.state_file)
    now = time.time()
    conditions = observe(state, args, now)
    sent = state.setdefault("sent", {})
    pending = list(notices(conditions, state, now))
    if not args.dry_run:
        save_state(args.state_file, state)
    failed = False
    for key in ("app_check", "db_check", "tailscale_check"):
        if conditions[key]:
            print(f"{iso(now)} {STATES[key]} reason={conditions[key]['reason']}", file=sys.stderr)
            failed = True
    if args.dry_run:
        for _, _, message in pending:
            print(message)
        return int(failed)
    if not pending:
        return int(failed)

    token = verified_bot_token(config)
    for keys, timestamp, message in pending:
        try:
            send_message(token, config["chat_id"], message)
        except AlertError as error:
            print(error, file=sys.stderr)
            failed = True
            continue
        # Only acknowledge a transition after Telegram confirms the intended chat.
        if set(keys).intersection(INCIDENT):
            state["sent_pause_reason"] = state["pause"] if timestamp is not None else None
            clear = INCIDENT
        else:
            clear = keys
        for key in clear:
            sent.pop(key, None)
        if timestamp is not None:
            sent.update(dict.fromkeys(keys, timestamp))
        save_state(args.state_file, state)
    return int(failed)


def nonnegative(raw):
    number = int(raw)
    if number < 0:
        raise argparse.ArgumentTypeError("expected a non-negative integer")
    return number


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-file", type=Path, default=STATE)
    parser.add_argument("--backup-config", type=Path, default=BACKUP_CONFIG)
    parser.add_argument("--catch-up-since-ms", type=nonnegative, default=CATCH_UP_SINCE_MS)
    parser.add_argument("--backlog-threshold", type=nonnegative, default=BACKLOG_THRESHOLD)
    parser.add_argument("--tailscale-host", help="optional Tailscale peer to ping for corroboration")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="print pending notices without sending or saving state")
    mode.add_argument("--send-test", action="store_true", help="send one real test message to the backup chat")
    args = parser.parse_args(argv)
    try:
        config = load_backup_config(args.backup_config.expanduser())
        if args.send_test:
            token = verified_bot_token(config)
            timestamp = iso(time.time())
            send_message(token, config["chat_id"], f"{timestamp} embedding 网关巡检测试消息")
            print(f"{timestamp} 已送达")
            return 0
        args.state_file = args.state_file.expanduser()
        if args.dry_run:
            return sample(args, config)
        args.state_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock_path = args.state_file.with_suffix(args.state_file.suffix + ".lock")
        with os.fdopen(os.open(lock_path, os.O_WRONLY | os.O_CREAT, 0o600), "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return sample(args, config)
    except AlertError as error:
        print(error, file=sys.stderr)
    except BlockingIOError:
        print("alert_state_locked", file=sys.stderr)
    except Exception:
        # Never print exception payloads, which may contain log entries, config values or URLs.
        print("alert_execution_failed", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
