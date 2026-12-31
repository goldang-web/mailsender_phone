"""임시 DB와 모의 SMTP로 재시도 한계 및 순환 제외를 검증합니다."""
import sqlite3
import tempfile
from contextlib import ExitStack, closing
from datetime import datetime, timezone
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from test_anchor_dispatch import client_main as main


class PendingRetryTests(TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        data = root / "data"
        logs = root / "logs"
        logs.mkdir()
        for domain in main.DOMAINS:
            (data / domain).mkdir(parents=True)
        for name, value in (("DATA_DIR", data), ("LOG_DIR", logs),
                            ("CONFIG_PATH", root / "settings.json")):
            self.stack.enter_context(patch.object(main, name, value))
        self.stack.enter_context(patch.object(main, "save_config"))
        self.stack.enter_context(patch.object(main.MailClient, "refresh_public_ip", return_value=None))
        self.stack.enter_context(patch.object(main.MailClient, "send_job_report"))
        self.stack.enter_context(patch.object(main.MailClient, "heartbeat", return_value={}))
        self.client = main.MailClient({"device_id": "qc", "interval": 1, "imap_settings": {}})
        self.addCleanup(self.client._shutdown_imap_executor)
        self.addCleanup(self.client._shutdown_offline_probe_executor)
        self.db = self.client.domain_paths["naver"]
        main.MailClient._build_sqlite_from_emails(self.db, ["retry@example.invalid"], "qc.txt")

    def row(self):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.row_factory = sqlite3.Row
            return dict(conn.execute("SELECT * FROM emails").fetchone())

    def run_batch(self, once=True, success_on=None, response="550 blocked", bcc=0, nouser=False, **config):
        calls = []

        def smtp(**kwargs):
            calls.append(kwargs)
            if len(calls) > 8:
                self.fail("재시도 한계를 넘어 발송했습니다")
            success = success_on is not None and len(calls) >= success_on
            details = ([{"address": kwargs["rcpt_to"], "code": "550",
                         "message": "550 5.1.1 No such user"}] if nouser else [])
            return (success, "250 2.0.0 OK" if success else response, datetime.now(timezone.utc), details,
                    {"code": "250" if success else "550", "message": "250 2.0.0 OK" if success else response})

        with patch.object(main, "send_via_telnet", side_effect=smtp):
            result = self.client.handle_batch_send("naver", {"config": {
                "batch_once": once, "session_count": 1, "bcc_count": bcc,
                "helo": "localhost", "mail_from": "qc@example.invalid", **config,
            }}, "qc-job")
        return result, calls

    def test_sent_limit_with_parallel_bcc_leaves_remainder_pending(self):
        main.MailClient._build_sqlite_from_emails(
            self.db, [f"{i}@example.invalid" for i in range(20)], "qc.txt")
        result, _ = self.run_batch(success_on=1, bcc=3, session_count=4,
                                   sent_stop_count=7, sent_stop_enabled=True,
                                   stop_schedule_disconnect=True)
        self.assertEqual(result.status, "cancelled")
        self.assertIn("Sent 7건 도달", result.message)
        self.assertTrue(self.client._remote_disconnect_requested)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            counts = dict(conn.execute("SELECT status, COUNT(*) FROM emails GROUP BY status"))
        self.assertEqual(counts, {"sent": 7, "pending": 13})

    def test_sent_restart_replays_full_batch_until_queue_drained(self):
        # Sent 도달 시 자동 재시작이 켜져 있으면 한계마다 정지하고 전체발송을 다시 시작해
        # 대기 큐가 빌 때까지 남은 행을 계속 발송한다.
        main.MailClient._build_sqlite_from_emails(
            self.db, [f"{i}@example.invalid" for i in range(4)], "qc.txt")
        result, calls = self.run_batch(once=True, success_on=1, bcc=0, session_count=1,
                                       sent_stop_count=2, sent_stop_enabled=True,
                                       sent_restart_enabled=True)
        self.assertEqual(result.status, "success")
        self.assertEqual(len(calls), 4)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            counts = dict(conn.execute("SELECT status, COUNT(*) FROM emails GROUP BY status"))
        self.assertEqual(counts, {"sent": 4})

    def test_sent_restart_disabled_stops_at_limit_without_replay(self):
        # 자동 재시작이 꺼져 있으면 Sent 도달 시 정지하고 다시 시작하지 않는다(기존 동작).
        main.MailClient._build_sqlite_from_emails(
            self.db, [f"{i}@example.invalid" for i in range(4)], "qc.txt")
        result, calls = self.run_batch(once=True, success_on=1, bcc=0, session_count=1,
                                       sent_stop_count=2, sent_stop_enabled=True)
        self.assertEqual(result.status, "cancelled")
        self.assertIn("Sent 2건 도달", result.message)
        self.assertEqual(len(calls), 2)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            counts = dict(conn.execute("SELECT status, COUNT(*) FROM emails GROUP BY status"))
        self.assertEqual(counts, {"sent": 2, "pending": 2})

    def test_sent_restart_rerolls_header_random_substitution(self):
        # 자동 재시작할 때 헤더 랜덤 치환자가 전체발송을 새로 누른 것처럼 다시 치환되는지 검증한다.
        # 세션마다(및 재시작 회차마다) X-Random 값이 달라야 한다.
        main.MailClient._build_sqlite_from_emails(
            self.db, [f"{i}@example.invalid" for i in range(4)], "qc.txt")
        random_header = "X-Random: ${랜덤:영숫자:10}"
        substitution_payload = {
            "template": {
                "helo": "localhost",
                "mail_from": "qc@example.invalid",
                "header": random_header,
            },
            # rules가 비면 apply_substitutions_to_config가 치환을 건너뛰므로 최소 1개 포함
            "rules": [{"key": "rid", "source": "rnd-${랜덤:영숫자:6}", "encoding": "none", "value": ""}],
        }
        headers = []

        def smtp(**kwargs):
            headers.append(kwargs.get("header_text"))
            return (True, "250 2.0.0 OK", datetime.now(timezone.utc), [],
                    {"code": "250", "message": "250 2.0.0 OK"})

        with patch.object(main, "send_via_telnet", side_effect=smtp):
            result = self.client.handle_batch_send("naver", {"config": {
                "batch_once": True, "session_count": 1, "bcc_count": 0,
                "all_headers_unique": True,
                "helo": "localhost", "mail_from": "qc@example.invalid",
                "header": random_header,
                "sent_stop_count": 2, "sent_stop_enabled": True,
                "sent_restart_enabled": True,
            }, "substitution": substitution_payload}, "qc-job")

        self.assertEqual(result.status, "success")
        self.assertGreaterEqual(len(headers), 4)
        # 치환된 랜덤 값이 남아 있으면 안 되고, 세션마다 서로 달라야 한다.
        for header in headers:
            self.assertNotIn("${", header or "")
        self.assertGreater(len(set(headers)), 1, "재시작/세션 간 헤더 치환이 동일합니다")

    def test_sent_restart_rerolls_headers_when_unique_disabled(self):
        # "모든 헤더 개별화"가 꺼진 상태(사용자 기본 설정)에서도 자동 재시작하면
        # 전체발송을 새로 누른 것처럼 새 치환자가 적용되어 헤더가 바뀌어야 한다.
        main.MailClient._build_sqlite_from_emails(
            self.db, [f"{i}@example.invalid" for i in range(4)], "qc.txt")
        random_header = "X-Random: ${랜덤:영소:1-2}"
        substitution_payload = {
            "template": {
                "helo": "localhost",
                "mail_from": "qc@example.invalid",
                "header": random_header,
            },
            "rules": [{"key": "rid", "source": "rnd-${랜덤:영소:1-2}", "encoding": "none", "value": ""}],
        }
        headers = []

        def smtp(**kwargs):
            headers.append(kwargs.get("header_text"))
            return (True, "250 2.0.0 OK", datetime.now(timezone.utc), [],
                    {"code": "250", "message": "250 2.0.0 OK"})

        with patch.object(main, "send_via_telnet", side_effect=smtp):
            result = self.client.handle_batch_send("naver", {"config": {
                "batch_once": True, "session_count": 1, "bcc_count": 0,
                "all_headers_unique": False,
                "helo": "localhost", "mail_from": "qc@example.invalid",
                "header": random_header,
                "sent_stop_count": 2, "sent_stop_enabled": True,
                "sent_restart_enabled": True,
            }, "substitution": substitution_payload}, "qc-job")

        self.assertEqual(result.status, "success")
        # 재시작 회차之间 헤더가 달라야 한다(새 치환자 적용). 개별화가 꺼져 있어도
        # 재시작 시 새 치환이 되므로 1회차와 2회차 헤더가 동일하면 안 된다.
        self.assertGreaterEqual(len(headers), 4)
        self.assertGreater(len(set(headers)), 1, "개별화 꺼짐 상태에서도 재시작 간 헤더가 동일합니다")

    def test_sent_restart_rerolls_realistic_html_header(self):
        # 사용자 실제 설정(HML 헤더 + 여러 랜덤 토큰)에서 재시작 전후 헤더가
        # 실제로 재치환되는지 값으로 확인한다.
        main.MailClient._build_sqlite_from_emails(
            self.db, [f"{i}@example.invalid" for i in range(6)], "qc.txt")
        header_template = (
            "From: ${랜덤:영소:1-2}비${랜덤:영소:1-2}야/ "
            "<${랜덤:영소:6}@${랜덤:영소:6}.sbs>\n"
            "Subject: ${랜덤:영소:4}\n"
            "To: ${랜덤:영소:6}.${랜덤:숫자:4}@naver.com\n"
        )
        substitution_payload = {
            "template": {
                "mail_from": "${랜덤:영소:6}@hera119.com",
                "helo": "${랜덤:영소:6}.com",
                "header": header_template,
            },
            "rules": [{"key": "k", "source": "v-${랜덤:영소:6}", "encoding": "none", "value": ""}],
        }
        headers = []

        def smtp(**kwargs):
            headers.append(kwargs.get("header_text"))
            return (True, "250 2.0.0 OK", datetime.now(timezone.utc), [],
                    {"code": "250", "message": "250 2.0.0 OK"})

        # 서버가 치환한 것처럼 resolved_config(치환된 헤더)를 작업 config로 전달한다.
        resolved_config, _ = main.substitution_lib.resolve_config(
            substitution_payload["template"], substitution_payload["rules"],
            random_generator=__import__("random").SystemRandom(),
        )
        with patch.object(main, "send_via_telnet", side_effect=smtp):
            result = self.client.handle_batch_send("naver", {"config": {
                "batch_once": True, "session_count": 1, "bcc_count": 0,
                "all_headers_unique": False,
                "mail_from": resolved_config.get("mail_from"),
                "helo": resolved_config.get("helo"),
                "header": resolved_config.get("header"),
                "sent_stop_count": 2, "sent_stop_enabled": True,
                "sent_restart_enabled": True,
            }, "substitution": substitution_payload}, "qc-job")

        self.assertEqual(result.status, "success")
        print("\n=== 재시작 간 헤더 (치환 확인) ===")
        for i, header in enumerate(headers):
            first_line = (header or "").splitlines()[0] if header else ""
            print(f"session {i + 1}: {first_line}")
        # 치환 후 남아 있는 토큰이 없어야 하고, 세션(=재시작 회차)마다 헤더가 달라야 한다.
        for header in headers:
            self.assertNotIn("${", header or "", "치환되지 않은 토큰이 남아 있습니다")
        self.assertGreater(len(set(headers)), 1, "재시작 간 헤더가 동일합니다")

    def test_three_blocks_stop_in_once_and_infinite_modes(self):
        for once in (True, False):
            with self.subTest(once=once):
                self.client.handle_reset_domain_status("naver", {}, "reset")
                result, calls = self.run_batch(once)
                row = self.row()
                self.assertEqual(len(calls), 3)
                self.assertEqual(row["status"], "failed")
                self.assertEqual(row["pending_retry_count"], 3)
                self.assertIn("3회", row["last_error"])
                self.assertEqual(result.status, "failed")
                self.assertEqual(result.result["failed"], 1)
                _, calls = self.run_batch(once)
                self.assertEqual(calls, [])

    def test_success_before_limit_resets_retry_count(self):
        result, calls = self.run_batch(success_on=3)
        self.assertEqual(len(calls), 3)
        self.assertEqual(self.row()["status"], "sent")
        self.assertEqual(self.row()["pending_retry_count"], 0)

    def test_bcc_records_each_reach_limit(self):
        main.MailClient._build_sqlite_from_emails(
            self.db, ["a@example.invalid", "b@example.invalid"], "qc.txt")
        _, calls = self.run_batch(bcc=1)
        self.assertEqual(len(calls), 3)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            self.assertEqual(conn.execute(
                "SELECT status,pending_retry_count FROM emails").fetchall(),
                [("failed", 3), ("failed", 3)])

    def test_retry_count_survives_schema_check_and_reset_clears_it(self):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE emails SET pending_retry_count=2")
        self.client._upgrade_domain_schemas()
        self.assertEqual(self.row()["pending_retry_count"], 2)
        _, calls = self.run_batch()
        self.assertEqual(len(calls), 1)
        self.client.handle_reset_domain_status("naver", {}, "reset")
        self.assertEqual(self.row()["pending_retry_count"], 0)
        self.assertEqual(self.row()["status"], "pending")

    def test_existing_db_migrates_without_losing_rows(self):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("ALTER TABLE emails DROP COLUMN pending_retry_count")
        self.client._upgrade_domain_schemas()
        self.assertEqual(self.row()["email"], "retry@example.invalid")
        self.assertEqual(self.row()["pending_retry_count"], 0)

    def test_nouser_is_excluded_without_consuming_retries(self):
        _, calls = self.run_batch(nouser=True)
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.row()["status"], "nouser")
        self.assertEqual(self.row()["pending_retry_count"], 0)

    def test_exhausted_record_stays_excluded_while_other_rows_cycle(self):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE emails SET status='failed', pending_retry_count=3")
            conn.execute("INSERT INTO emails (email,created_at,updated_at) VALUES (?, ?, ?)",
                         ("active@example.invalid", main.now_iso(), main.now_iso()))
        calls = []

        def smtp(**kwargs):
            calls.append(kwargs["rcpt_to"])
            return True, "250 2.0.0 OK", datetime.now(timezone.utc), [], {
                "code": "250", "message": "250 2.0.0 OK"}

        with patch.object(main, "send_via_telnet", side_effect=smtp), patch.object(
                self.client, "_is_cancel_requested", side_effect=lambda _: len(calls) >= 3):
            self.client.handle_batch_send("naver", {"config": {"batch_once": False}}, "qc")
        self.assertEqual(calls, ["active@example.invalid"] * 3)
        self.assertEqual(self.row()["status"], "failed")
        self.assertEqual(self.row()["pending_retry_count"], 3)

    def test_queue_return_does_not_consume_retries(self):
        with patch.object(self.client, "_is_cancel_requested", return_value=True):
            _, calls = self.run_batch()
        self.assertEqual(calls, [])
        self.assertEqual(self.row()["status"], "pending")
        self.assertEqual(self.row()["pending_retry_count"], 0)

    def test_known_throttle_responses_also_stop_at_three(self):
        for response in ("550 5.7.2 rejected", "452 4.7.1 Sent too many messages"):
            with self.subTest(response=response):
                self.client.handle_reset_domain_status("naver", {}, "reset")
                with patch.object(self.client, "_perform_ip_change", return_value=(True, "QC IP", None)):
                    _, calls = self.run_batch(response=response)
                self.assertEqual(len(calls), 3)
                self.assertEqual(self.row()["status"], "failed")
                self.assertEqual(self.row()["pending_retry_count"], 3)
