"""Offline fixtures for the embedding gateway alert."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import runpy
import shlex
import subprocess
import tempfile
import unittest
from unittest import mock


ALERT = runpy.run_path(str(Path(__file__).with_name("embedding-gateway-alert.py")))
NOW = ALERT["epoch"]("2026-12-09T12:00:00Z")
STARTED = NOW - 7200
FIXTURE_TOKEN = "123456:synthetic_fixture_only"
FIXTURE_CHAT = 987654321123
FIXTURE_URI = "op://synthetic-test/synthetic-bot/token"
FIXTURE_USERNAME = "synthetic_fixture_alert_bot"
RUN_SUBPROCESS = subprocess.run
READY = '{"account_count":1,"catchup_pending":130,"latest_ready":0}'
RESOLVER = "core:resolver:embedding"
SERVICE = "core:message-resolver:service"
CATCH_UP = "core:embedding-catch-up"


def line(at, context, message, fields=""):
    stamp = ALERT["iso"](at).replace("+00:00", "Z")
    suffix = " { " + fields + " }" if fields else ""
    return f"{stamp} {stamp} \x1b[33m[warn]\x1b[0m [{context}] {message}{suffix}"


def failure(at, extra=""):
    return line(at, SERVICE, ALERT["FAILED"], f"error=Failed to embed messages {extra}")


def refusal(at, status, reason):
    return line(at, RESOLVER, ALERT["REFUSED"], f"status={status} reason={reason}")


def dry_observation(logs=(), query=READY, started=STARTED):
    def run(cmd, **kwargs):
        data = {"inspect": f"running {ALERT['iso'](started)}", "logs": "\n".join(logs), "exec": query}
        return subprocess.CompletedProcess(cmd, 0, data[cmd[1]])

    return mock.patch.object(subprocess, "run", side_effect=run)


class AppSignalsTest(unittest.TestCase):
    def check(self, logs, state=None, started=STARTED, now=NOW):
        with dry_observation(logs, started=started):
            return ALERT["app_conditions"]({} if state is None else state, now)

    def test_isolation_uses_relevant_records_in_last_ten_minutes(self):
        recent = refusal(NOW - 600, 503, ALERT["ISOLATION"])
        old = refusal(NOW - 601, 503, ALERT["ISOLATION"])
        noise = line(NOW - 2, "core:other", ALERT["REFUSED"], f"reason={ALERT['ISOLATION']}")
        future = refusal(NOW, 503, ALERT["ISOLATION"])
        self.assertEqual(self.check([old, noise, future])[0]["gateway_isolation"], {})
        self.assertEqual(self.check([old, recent, noise, future])[0]["gateway_isolation"], {ALERT["ISOLATION"]: 1})

    def test_pause_persists_beyond_log_window_and_clears_on_container_restart(self):
        state = {}
        pause = line(NOW - 3600, CATCH_UP, ALERT["PAUSED"], f"reason={ALERT['ISOLATION']}")
        backoff = line(NOW - 20, CATCH_UP, ALERT["BACKED_OFF"], "reason=gateway_server_error")
        conditions, _ = self.check([pause, backoff], state)
        self.assertEqual(conditions["catch_up_paused"], {"count": 1, "reason": ALERT["ISOLATION"]})
        self.assertEqual(conditions["gateway_isolation"], {})
        self.assertEqual(self.check([], state, now=NOW + 300)[0]["catch_up_paused"], conditions["catch_up_paused"])
        self.assertEqual(self.check([pause, backoff], state, NOW + 10, NOW + 600)[0]["catch_up_paused"], {})
        self.assertEqual(self.check([backoff])[0]["catch_up_paused"], {})

    def test_json_catchup_pause_and_pretty_hyperlink(self):
        stamp = ALERT["iso"](NOW - 1).replace("+00:00", "Z")
        pause = json.dumps({"context": CATCH_UP, "message": ALERT["PAUSED"], "fields": {"reason": ALERT["ISOLATION"]}})
        hyperlink = "\x1b]8;;file:///source\x1b\\" + RESOLVER + "\x1b]8;;\x1b\\"
        pretty = line(NOW - 1, hyperlink, ALERT["REFUSED"], "status=502 reason=unclassified_refusal")
        conditions, failures = self.check([stamp + " " + pause, pretty, failure(NOW - 0.8)])
        self.assertEqual(conditions["gateway_isolation"], {ALERT["ISOLATION"]: 1})
        self.assertEqual(conditions["catch_up_paused"]["reason"], ALERT["ISOLATION"])
        self.assertEqual(failures, {"http_502_unclassified_refusal": 1})

    def test_unreachable_counts_502_upstream_and_explicit_connection_errors(self):
        logs = [refusal(NOW - 590, 502, ALERT["UNCLASSIFIED"]), failure(NOW - 589.9),
                refusal(NOW - 360, 503, ALERT["UPSTREAM"]), failure(NOW - 359.9),
                failure(NOW - 4, "cause=ECONNREFUSED"), failure(NOW - 2)]
        self.assertEqual(self.check(logs)[0]["hg5090_unreachable"], {
            "failures_10m": 4, "http_502_unclassified_refusal": 1, ALERT["UPSTREAM"]: 1, "connection_error": 1,
        })

    def test_unreachable_requires_three_qualifying_failures_a_majority_and_both_halves(self):
        candidates = [failure(NOW - offset, "cause=ETIMEDOUT") for offset in (590, 20, 10)]
        unknown = [failure(NOW - offset) for offset in (550, 18, 4)]
        cluster = [failure(NOW - offset, "cause=ETIMEDOUT") for offset in (30, 20, 10)]
        wrong_http_code = [refusal(NOW - 11, 503, ALERT["UNCLASSIFIED"]), failure(NOW - 11)]
        for logs in (candidates[:2], candidates + unknown, cluster, candidates[:2] + wrong_http_code, unknown):
            with self.subTest(count=len(logs)):
                self.assertEqual(self.check(logs)[0]["hg5090_unreachable"], {})

    def test_nearby_refusal_can_only_explain_one_generic_failure(self):
        logs = [refusal(NOW - 590, 502, ALERT["UNCLASSIFIED"]), failure(NOW - 589.8), failure(NOW - 589.6),
                failure(NOW - 20, "cause=ECONNRESET")]
        self.assertEqual(self.check(logs)[0]["hg5090_unreachable"], {})


class BacklogTest(unittest.TestCase):
    def test_query_is_read_only_time_bounded_and_extracts_only_count(self):
        with dry_observation() as run:
            self.assertEqual(ALERT["backlog"](42), (130, 0))
        cmd = run.call_args.args[0]
        sql = run.call_args.kwargs["input"]
        self.assertIn("cutoff=42", cmd)
        self.assertIn("ON_ERROR_STOP=1", cmd)
        self.assertTrue(sql.startswith("BEGIN READ ONLY;\nSET LOCAL statement_timeout = '7s';"))
        self.assertTrue(sql.endswith("ROLLBACK;\n"))

    def test_invalid_counts_and_ambiguous_account_report_check_failure(self):
        for query, code in (("sensitive garbage", "psql_result_invalid"),
                            ('{"account_count":2,"catchup_pending":0}', "catchup_account_count_not_one")):
            with self.subTest(code=code), dry_observation(query=query):
                with self.assertRaisesRegex(ALERT["AlertError"], code):
                    ALERT["backlog"](42)

    def test_sustained_growth_with_failure_and_configurable_threshold(self):
        samples = [[NOW - 3600 + i * 300, i * 10] for i in range(13)]
        trend = ALERT["backlog_condition"]
        self.assertEqual(trend(samples, 1, 100), {"catchup_pending": 120, "growth": 120, "samples": 13, "failures_10m": 1})
        self.assertEqual(trend(samples, 1, 120), {})
        self.assertEqual(trend(samples, 0, 100), {})
        self.assertIsNone(trend(samples, None, 100))
        self.assertIsNone(trend(samples[-2:], 1, 0))
        self.assertIsNone(trend(samples[:2] + samples[4:], 1, 100))
        self.assertEqual(trend(samples[:1] + [[samples[1][0], 40]] + samples[2:], 1, 100), {})
        self.assertEqual(trend([[at, 0] for at, _ in samples[:-1]] + [[NOW, 130]], 1, 100), {})


class AlertRunTest(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.state = self.folder / "state.json"
        self.config = self.folder / "config.json"
        self.wrapper = self.folder / "fake-op-agent"
        self.calls = self.folder / "op-agent-calls"
        self.settings = {"op_agent": str(self.wrapper), "telegram": {
            "chat_id": FIXTURE_CHAT, "token_uri": FIXTURE_URI, "expected_username": FIXTURE_USERNAME,
        }}
        self.config.touch(mode=0o600)
        self.config.write_text(json.dumps(self.settings))
        self.write_agent()
        self.stdout, self.stderr = io.StringIO(), io.StringIO()
        self.enterContext(redirect_stdout(self.stdout))
        self.enterContext(redirect_stderr(self.stderr))
        # autospec keeps the real class surface: HTTPSConnection has no context manager protocol.
        self.http = self.enterContext(mock.patch.object(ALERT["http"].client, "HTTPSConnection", autospec=True))
        self.send = self.http.return_value
        self.replies = {"getMe": {"ok": True, "result": {"username": FIXTURE_USERNAME}},
                        "sendMessage": {"ok": True, "result": {"chat": {"id": FIXTURE_CHAT}}}}
        self.send.getresponse.side_effect = self.bot_reply

    def write_agent(self, token=FIXTURE_TOKEN, exit_code=0):
        self.wrapper.write_text(
            "#!/bin/sh\n"
            f"printf '%s\\n' called >> {shlex.quote(str(self.calls))}\n"
            f"printf '%s\\n' {shlex.quote(FIXTURE_TOKEN)} >&2\n"
            f'[ "$#" -eq 2 ] && [ "$1" = read ] && [ "$2" = {shlex.quote(FIXTURE_URI)} ] || exit 98\n'
            '[ "$OP_LOAD_DESKTOP_APP_SETTINGS" = false ] && [ "$OP_CACHE" = false ] || exit 99\n'
            f"printf '%s\\n' {shlex.quote(token)}\n"
            f"exit {exit_code}\n")
        self.wrapper.chmod(0o700)

    def bot_reply(self):
        method = self.send.request.call_args.args[1].rsplit("/", 1)[-1]
        reply = self.replies[method]
        if isinstance(reply, Exception):
            raise reply
        response = mock.Mock(status=200)
        response.read.return_value = json.dumps(reply).encode()
        return response

    def request_methods(self):
        return [call.args[1].rsplit("/", 1)[-1] for call in self.send.request.call_args_list]

    def sent_payloads(self):
        return [json.loads(call.args[2]) for call in self.send.request.call_args_list
                if call.args[1].endswith("/sendMessage")]

    def run_at(self, at, *args):
        mock_probe = subprocess.run

        def run(cmd, **kwargs):
            if cmd[0] == str(self.wrapper):
                return RUN_SUBPROCESS(cmd, **kwargs)
            return mock_probe(cmd, **kwargs)

        with mock.patch.object(ALERT["time"], "time", return_value=at), mock.patch.object(subprocess, "run", side_effect=run):
            return ALERT["main"](["--state-file", str(self.state), "--backup-config", str(self.config), *args])

    def assert_secret_absent(self):
        output = self.stdout.getvalue() + self.stderr.getvalue()
        if self.state.exists():
            output += self.state.read_text()
        for value in (FIXTURE_TOKEN, str(FIXTURE_CHAT), FIXTURE_URI, FIXTURE_USERNAME):
            self.assertFalse(value in output)

    def test_send_test_sends_one_message_without_probes_or_creating_state(self):
        self.replies["sendMessage"]["result"].update(message_id=12345, text=FIXTURE_TOKEN)
        with mock.patch.object(subprocess, "run") as probe:
            self.assertEqual(self.run_at(NOW, "--send-test", "--tailscale-host", "hg5090"), 0)
            probe.assert_not_called()
        self.assertEqual(self.calls.read_text().splitlines(), ["called"])
        self.assertEqual(self.request_methods(), ["getMe", "sendMessage"])
        payload, = self.sent_payloads()
        stamp = ALERT["iso"](NOW)
        self.assertTrue(payload == {"chat_id": FIXTURE_CHAT, "text": f"{stamp} embedding 网关巡检测试消息"})
        self.assertEqual(self.stdout.getvalue(), f"{stamp} 已送达\n")
        self.assertEqual(self.stderr.getvalue(), "")
        self.assertFalse(self.state.exists())
        self.assertFalse(self.state.with_suffix(".json.lock").exists())
        self.assert_secret_absent()

    def test_send_test_ignores_and_preserves_existing_state(self):
        original = b"unreadable as JSON"
        self.state.write_bytes(original)
        with mock.patch.object(Path, "read_text", side_effect=AssertionError("unexpected state read")):
            self.assertEqual(self.run_at(NOW, "--send-test"), 0)
        self.assertEqual(self.state.read_bytes(), original)
        self.assertFalse(self.state.with_suffix(".json.lock").exists())

    def test_send_test_wrong_bot_does_not_send(self):
        self.replies["getMe"]["result"]["username"] = "wrong_" + FIXTURE_USERNAME
        self.assertEqual(self.run_at(NOW, "--send-test"), 1)
        self.assertEqual(self.request_methods(), ["getMe"])
        self.assertEqual(self.stdout.getvalue(), "")
        self.assertEqual(self.stderr.getvalue(), "telegram_bot_mismatch\n")
        self.assert_secret_absent()

    def test_send_test_wrong_recipient_fails_without_a_second_send(self):
        self.replies["sendMessage"]["result"]["chat"]["id"] = FIXTURE_CHAT + 1
        self.assertEqual(self.run_at(NOW, "--send-test"), 1)
        self.assertEqual(self.request_methods(), ["getMe", "sendMessage"])
        self.assertEqual(self.stdout.getvalue(), "")
        self.assertEqual(self.stderr.getvalue(), "telegram_target_mismatch\n")
        self.assert_secret_absent()

    def test_send_test_credential_error_prints_only_existing_code(self):
        self.write_agent(exit_code=77)
        self.assertEqual(self.run_at(NOW, "--send-test"), 1)
        self.assertEqual(self.stdout.getvalue(), "")
        self.assertEqual(self.stderr.getvalue(), "credential_read_failed\n")
        self.http.assert_not_called()
        self.assert_secret_absent()

    def test_send_test_and_dry_run_are_mutually_exclusive(self):
        with self.assertRaises(SystemExit) as rejected:
            self.run_at(NOW, "--send-test", "--dry-run")
        self.assertEqual(rejected.exception.code, 2)
        self.assertIn("--send-test", self.stderr.getvalue())
        self.assertIn("--dry-run", self.stderr.getvalue())
        self.assertIn("not allowed with argument", self.stderr.getvalue())
        self.assertFalse(self.calls.exists())
        self.http.assert_not_called()

    def test_dry_run_prints_notices_without_creating_state_or_contacting_telegram(self):
        with dry_observation([refusal(NOW - 1, 503, ALERT["ISOLATION"])]):
            self.assertEqual(self.run_at(NOW, "--dry-run"), 0)
        self.assertIn("Telegram Search｜异常 · 网关处于恢复隔离", self.stdout.getvalue())
        self.assertFalse(self.state.exists())
        self.assertFalse(self.state.with_suffix(".json.lock").exists())
        self.assertFalse(self.calls.exists())
        self.http.assert_not_called()

    def test_quiet_run_does_not_read_token(self):
        with dry_observation():
            self.assertEqual(self.run_at(NOW), 0)
        self.assertTrue(self.state.exists())
        self.assertFalse(self.calls.exists())
        self.http.assert_not_called()

    def test_backup_config_permissions_owner_and_file_type(self):
        self.config.chmod(0o640)
        with mock.patch.object(subprocess, "run") as run:
            self.assertEqual(self.run_at(NOW, "--dry-run"), 1)
            run.assert_not_called()
        self.assertIn("backup_config_unsafe", self.stderr.getvalue())
        self.config.chmod(0o400)
        self.assertTrue(ALERT["load_backup_config"](self.config)["chat_id"] == FIXTURE_CHAT)
        with mock.patch.object(os, "getuid", return_value=os.getuid() + 1):
            with self.assertRaisesRegex(ALERT["AlertError"], "backup_config_unsafe"):
                ALERT["load_backup_config"](self.config)
        with self.assertRaisesRegex(ALERT["AlertError"], "backup_config_unsafe"):
            ALERT["load_backup_config"](self.folder)
        self.assert_secret_absent()
        self.http.assert_not_called()

    def test_backup_config_rejects_missing_and_invalid_fields(self):
        telegram = self.settings["telegram"]
        variants = (
            ({}, "telegram"), ({**self.settings, "telegram": []}, "telegram"),
            ({"telegram": telegram}, "op_agent"),
            ({**self.settings, "op_agent": "relative"}, "op_agent"),
            ({**self.settings, "op_agent": str(self.config)}, "op_agent"),
            ({**self.settings, "telegram": {}}, "chat_id"),
            ({**self.settings, "telegram": {**telegram, "chat_id": str(FIXTURE_CHAT)}}, "chat_id"),
            ({**self.settings, "telegram": {**telegram, "chat_id": True}}, "chat_id"),
            ({**self.settings, "telegram": {**telegram, "chat_id": -1}}, "chat_id"),
            ({**self.settings, "telegram": {**telegram, "token_uri": "secret-without-prefix"}}, "token_uri"),
            ({**self.settings, "telegram": {**telegram, "expected_username": "  "}}, "username"),
        )
        for settings, field in variants:
            with self.subTest(field=field):
                self.config.write_text(json.dumps(settings))
                with self.assertRaisesRegex(ALERT["AlertError"], f"backup_config_{field}_invalid"):
                    ALERT["load_backup_config"](self.config)
        self.config.write_text(FIXTURE_TOKEN)
        self.assertEqual(self.run_at(NOW, "--dry-run"), 1)
        self.assertIn("backup_config_invalid", self.stderr.getvalue())
        self.assertFalse(self.calls.exists())
        self.assert_secret_absent()
        self.http.assert_not_called()

    def test_partial_delivery_failure_does_not_lose_previous_receipt(self):
        pause = line(NOW - 1, CATCH_UP, ALERT["PAUSED"], f"reason={ALERT['ISOLATION']}")
        with dry_observation([pause]):
            self.assertEqual(self.run_at(NOW), 0)
        sent = json.loads(self.state.read_text())["sent"]
        self.assertEqual(set(sent), {"gateway_isolation", "catch_up_paused"})
        reply = self.replies["sendMessage"]
        self.replies["sendMessage"] = {"ok": False}
        fresh = json.dumps({"account_count": 1, "catchup_pending": 130, "latest_ready": int((NOW + 800)*1000)})
        with dry_observation(query=fresh):
            self.assertEqual(self.run_at(NOW + 900), 1)
            self.assertEqual(json.loads(self.state.read_text())["sent"], sent)
            self.replies["sendMessage"] = reply
            self.assertEqual(self.run_at(NOW + 1200), 0)
        self.assertEqual(json.loads(self.state.read_text())["sent"], {"catch_up_paused": NOW + 1200})

    def test_legacy_pause_requires_proof_after_restart(self):
        self.state.write_text(json.dumps({"sent": {"catch_up_paused": NOW - 7200},
                                          "app_started": ALERT["iso"](STARTED), "pause": ALERT["ISOLATION"]}))
        with dry_observation():
            self.assertEqual(self.run_at(NOW), 0)
        started = NOW + 1
        with dry_observation(started=started):
            self.assertEqual(self.run_at(NOW + 300), 0)
        self.assertEqual(self.sent_payloads(), [])
        written = line(NOW + 350, CATCH_UP, "Embedding catch-up round completed", "pending=140 written=10")
        with dry_observation([written], started=started):
            self.assertEqual(self.run_at(NOW + 600), 0)
            self.assertEqual(self.run_at(NOW + 900), 0)
        message, = self.sent_payloads()
        self.assertIn("补算已恢复", message["text"])
        self.assertIn("130", message["text"])
        self.assertEqual(json.loads(self.state.read_text())["sent"], {})

    def test_same_incident_growth_and_partial_recovery(self):
        self.state.write_text(json.dumps({"samples": [[NOW - 3600 + i*300, i*5] for i in range(12)],
                                          "cutoff": ALERT["CATCH_UP_SINCE_MS"]}))
        pause = line(NOW - 1, CATCH_UP, ALERT["PAUSED"], f"reason={ALERT['ISOLATION']}")
        with dry_observation([pause, failure(NOW - 1)]):
            self.assertEqual(self.run_at(NOW), 0)
        with dry_observation([refusal(NOW + 7199, 503, ALERT["ISOLATION"])]):
            self.assertEqual(self.run_at(NOW + 7200), 0)
        self.assertEqual(len(self.sent_payloads()), 1)
        with dry_observation():
            self.assertEqual(self.run_at(NOW + 8100), 0)
        self.assertEqual(len(self.sent_payloads()), 1)
        fresh = json.dumps({"account_count": 1, "catchup_pending": 130, "latest_ready": int((NOW + 8300)*1000)})
        with dry_observation(query=fresh):
            self.assertEqual(self.run_at(NOW + 8400), 0)
        with dry_observation([refusal(NOW + 8699, 503, ALERT["ISOLATION"])]):
            self.assertEqual(self.run_at(NOW + 8700), 0)
        with dry_observation():
            self.assertEqual(self.run_at(NOW + 9600), 0)
        first, todo = self.sent_payloads()
        self.assertIn("网关", first["text"])
        self.assertIn("补算", first["text"])
        self.assertIn("仍暂停", todo["text"])
        self.assertIn("重启", todo["text"])

    def test_new_pause_reason_requires_a_new_action(self):
        for i, code in enumerate((ALERT["ISOLATION"], "gateway_auth_refused", "gateway_auth_refused")):
            at = NOW + i * 1800
            with dry_observation([line(at - 700, CATCH_UP, ALERT["PAUSED"], f"reason={code}")], started=at-800):
                self.assertEqual(self.run_at(at), 0)
        self.assertEqual(len(self.sent_payloads()), 2)
        self.assertIn("gateway_auth_refused", self.sent_payloads()[-1]["text"])

    def test_a_later_refusal_invalidates_earlier_write(self):
        with dry_observation([refusal(NOW-1, 503, ALERT["ISOLATION"])]):
            self.assertEqual(self.run_at(NOW), 0)
        with dry_observation([line(NOW+30, CATCH_UP, "Embedding catch-up round completed", "written=10"),
                              refusal(NOW+200, 503, ALERT["ISOLATION"])]):
            self.assertEqual(self.run_at(NOW + 300), 0)
        with dry_observation():
            self.assertEqual(self.run_at(NOW + 1200), 0)
        self.assertEqual(len(self.sent_payloads()), 1)

    def test_enter_remind_recover_once_and_use_backup_recipient(self):
        for elapsed, bad, calls in ((0, True, 1), (7200, True, 1), (86399, True, 1),
                                    (86400, True, 2), (87100, False, 2), (87400, False, 3), (87700, False, 3)):
            at = NOW + elapsed
            logs = [refusal(at - 1, 503, ALERT["ISOLATION"])] if bad else []
            query = json.dumps({"account_count": 1, "catchup_pending": 0,
                                "latest_ready": int((at - 20)*1000) if elapsed >= 87400 else 0})
            with dry_observation(logs, query=query):
                self.assertEqual(self.run_at(at), 0)
            self.assertEqual(len(self.sent_payloads()), calls)
        self.assertEqual(self.request_methods(), ["getMe", "sendMessage"] * 3)
        self.assertEqual(self.calls.read_text().splitlines(), ["called"] * 3)
        messages = self.sent_payloads()
        for msg, action in zip(messages, ("异常", "持续", "恢复")):
            self.assertIn("Telegram Search", msg["text"])
            self.assertIn(action, msg["text"])
        self.assertTrue(all(msg["chat_id"] == FIXTURE_CHAT and set(msg) == {"chat_id", "text"} for msg in messages))
        self.assert_secret_absent()

    def test_single_notice_for_isolation_and_pause(self):
        pause = line(NOW - 1, CATCH_UP, ALERT["PAUSED"], f"reason={ALERT['ISOLATION']}")
        with dry_observation([pause]):
            self.assertEqual(self.run_at(NOW), 0)
        self.assertEqual(self.request_methods(), ["getMe", "sendMessage"])
        self.assertEqual(self.calls.read_text().splitlines(), ["called"])
        self.assert_secret_absent()

    def test_wrong_bot_never_sends_or_records_delivery(self):
        self.replies["getMe"]["result"]["username"] = "wrong_" + FIXTURE_USERNAME
        with dry_observation([refusal(NOW - 1, 503, ALERT["ISOLATION"])]):
            self.assertEqual(self.run_at(NOW), 1)
        self.assertEqual(self.request_methods(), ["getMe"])
        self.assertEqual(json.loads(self.state.read_text())["sent"], {})
        self.assertIn("telegram_bot_mismatch", self.stderr.getvalue())
        self.assert_secret_absent()

    def test_wrong_recipient_leaves_notice_eligible_for_retry(self):
        self.replies["sendMessage"]["result"]["chat"]["id"] = FIXTURE_CHAT + 1
        with dry_observation([refusal(NOW - 1, 503, ALERT["ISOLATION"])]):
            self.assertEqual(self.run_at(NOW), 1)
            self.assertEqual(json.loads(self.state.read_text())["sent"], {})
            self.replies["sendMessage"]["result"]["chat"]["id"] = FIXTURE_CHAT
            self.assertEqual(self.run_at(NOW + 300), 0)
        self.assertIn("telegram_target_mismatch", self.stderr.getvalue())
        self.assertFalse(str(FIXTURE_CHAT + 1) in self.stderr.getvalue())
        self.assertEqual(self.request_methods(), ["getMe", "sendMessage"] * 2)
        self.assert_secret_absent()

    def test_bad_token_and_wrapper_failure_do_not_reach_telegram(self):
        for token, exit_code, code in ((FIXTURE_TOKEN + "\nextra", 0, "credential_shape"),
                                       (FIXTURE_TOKEN, 77, "credential_read_failed")):
            with self.subTest(code=code):
                self.write_agent(token, exit_code)
                with dry_observation([refusal(NOW - 1, 503, ALERT["ISOLATION"])]):
                    self.assertEqual(self.run_at(NOW), 1)
                self.assertIn(code, self.stderr.getvalue())
                self.assertEqual(json.loads(self.state.read_text())["sent"], {})
        self.http.assert_not_called()
        self.assert_secret_absent()

    def test_checks_fail_independently_and_unknown_does_not_recover_active_alert(self):
        with dry_observation([refusal(NOW - 1, 503, ALERT["ISOLATION"])]):
            self.assertEqual(self.run_at(NOW), 0)

        def failed(cmd, **kwargs):
            if cmd[0] == "tailscale":
                raise FileNotFoundError(FIXTURE_TOKEN)
            return subprocess.CompletedProcess(cmd, 1, FIXTURE_TOKEN)

        with mock.patch.object(subprocess, "run", side_effect=failed):
            self.assertEqual(self.run_at(NOW + 300, "--dry-run", "--tailscale-host", "hg5090"), 1)
        output = self.stdout.getvalue()
        for code in ("app_inspect_failed", "psql_query_failed", "tailscale_unavailable"):
            self.assertIn(f"reason={code}", output)
        self.assertNotIn("已恢复", output)
        self.assertEqual(self.request_methods(), ["getMe", "sendMessage"])
        self.assert_secret_absent()

    def test_log_timeout_reports_failure_and_healthy_check_sends_recovery_once(self):
        with dry_observation() as run:
            docker = run.side_effect

            def timeout(cmd, **kwargs):
                if cmd[1] == "logs":
                    raise subprocess.TimeoutExpired(cmd, 30, output=FIXTURE_TOKEN)
                return docker(cmd, **kwargs)

            run.side_effect = timeout
            self.assertEqual(self.run_at(NOW), 1)
            self.assertEqual([call.args[0][1] for call in run.call_args_list], ["inspect", "logs", "exec"])
        with dry_observation():
            self.assertEqual(self.run_at(NOW + 300), 0)
            self.assertEqual(self.run_at(NOW + 600), 0)
        messages = [payload["text"] for payload in self.sent_payloads()]
        self.assertEqual(len(messages), 2)
        self.assertIn("进入 app 日志巡检失败 reason=app_logs_failed_timeout", messages[0])
        self.assertIn("恢复 app 日志巡检失败", messages[1])
        self.assert_secret_absent()

    def test_tailscale_no_reply_is_evidence_not_check_failure(self):
        logs = [failure(NOW - offset, "cause=ETIMEDOUT") for offset in (590, 20, 10)]
        with dry_observation(logs) as run:
            docker = run.side_effect
            run.side_effect = lambda cmd, **kw: (subprocess.CompletedProcess(cmd, 1, 'ping "100.1.2.3" timed out\nno reply')
                                                if cmd[0] == "tailscale" else docker(cmd, **kw))
            self.assertEqual(self.run_at(NOW, "--dry-run", "--tailscale-host", "hg5090"), 0)
        self.assertIn("疑似 HG5090 不可达", self.stdout.getvalue())
        self.assertIn("reason=tailscale_no_reply", self.stdout.getvalue())
        self.assertNotIn("巡检失败", self.stdout.getvalue())

    def backlog_notice(self, logs, sent=None):
        self.state.write_text(json.dumps({"samples": [[NOW - 3600 + i * 300, i * 5] for i in range(12)],
                                          "cutoff": ALERT["CATCH_UP_SINCE_MS"], "sent": sent or {}}))
        with dry_observation(logs), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(self.run_at(NOW, "--dry-run"), 0)
        return output.getvalue()

    def test_backlog_explains_the_majority_of_recent_realtime_failures(self):
        for code, label in (("game_active", "游戏保护"), ("gpu_busy", "GPU 繁忙"),
                            ("resource_low", "可用资源不足"), ("stabilizing", "等待节点稳定")):
            with self.subTest(code=code):
                logs = [refusal(NOW - 30, 503, code), failure(NOW - 30),
                        refusal(NOW - 20, 429, code), failure(NOW - 20),
                        refusal(NOW - 10, 502, ALERT["UNCLASSIFIED"]), failure(NOW - 10)]
                message = self.backlog_notice(logs)
                self.assertIn(f"实时向量生成失败主要与{label}有关", message)
                self.assertIn("待补算 130 条", message)
                self.assertNotIn("重试", message)

    def test_backlog_keeps_generic_advice_without_a_clear_realtime_majority(self):
        game = refusal(NOW - 2, 503, "game_active")
        for logs in ([game, failure(NOW - 2), failure(NOW - 1)],
                     [game, refusal(NOW - 2, 503, "gpu_busy"), failure(NOW - 2)],
                     [refusal(NOW - 2, 502, "game_active"), failure(NOW - 2)],
                     [refusal(NOW - 601, 503, "game_active"), failure(NOW - 2)],
                     [line(NOW - 2, CATCH_UP, ALERT["BACKED_OFF"], "reason=game_active"), failure(NOW - 2)]):
            self.assertIn("补算积压上涨，请检查向量生成", self.backlog_notice(logs))

    def test_backlog_context_does_not_override_faults_or_repeat_notices(self):
        logs = [refusal(NOW - 2, 503, "resource_low"), failure(NOW - 2)]
        self.assertEqual(self.backlog_notice(logs, {"backlog_growing": NOW - 300}), "")
        message = self.backlog_notice(logs + [refusal(NOW - 1, 503, ALERT["ISOLATION"])])
        self.assertIn("网关处于恢复隔离", message)
        self.assertNotIn("可用资源不足", message)

    def test_dry_run_reads_backlog_history_and_never_updates_it(self):
        self.state.write_text(json.dumps({"samples": [[NOW - 3600 + i * 300, i * 5] for i in range(12)],
                                          "cutoff": ALERT["CATCH_UP_SINCE_MS"]}))
        original = self.state.read_bytes()
        with dry_observation([failure(NOW - 1)]):
            self.assertEqual(self.run_at(NOW, "--dry-run"), 0)
        self.assertIn("积压上涨", self.stdout.getvalue())
        self.assertIn("130", self.stdout.getvalue())
        self.assertTrue(self.state.read_bytes() == original)
        self.http.assert_not_called()

    def test_send_rejection_and_transport_failure_do_not_record_delivery(self):
        for reply, code, elapsed in (({"ok": False, "description": FIXTURE_TOKEN}, "telegram_api_failed", 0),
                                     (OSError(FIXTURE_TOKEN), "telegram_transport_failed", 300)):
            self.replies["sendMessage"] = reply
            at = NOW + elapsed
            with dry_observation([refusal(at - 1, 503, ALERT["ISOLATION"])]):
                self.assertEqual(self.run_at(at), 1)
            self.assertEqual(json.loads(self.state.read_text())["sent"], {})
            self.assertIn(code, self.stderr.getvalue())
        self.assertEqual(self.request_methods(), ["getMe", "sendMessage"] * 2)
        self.assert_secret_absent()

    def test_unexpected_errors_exit_nonzero_without_exception_payload(self):
        with mock.patch.object(subprocess, "run", side_effect=RuntimeError(FIXTURE_TOKEN)):
            self.assertEqual(self.run_at(NOW, "--dry-run"), 1)
        self.assertIn("alert_execution_failed", self.stderr.getvalue())
        self.assert_secret_absent()
        self.http.assert_not_called()


if __name__ == "__main__":
    unittest.main()
