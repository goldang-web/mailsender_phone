"""운영 DB와 외부 네트워크를 사용하지 않는 서버 장애 회귀 테스트."""
import json
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from server import main as server


class ServerReliabilityTests(TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mailsender-server-qc-")
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        for name, value in (("DB_PATH", root / "control.db"), ("STORAGE_ROOT", root / "storage")):
            patcher = patch.object(server, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        server.ensure_storage_root()
        server._init_db()
        server.register_device(server.RegisterRequest(device_name="QC", device_id="qc"))
        with server.get_conn() as conn:
            self.job = server.create_job(conn, "qc", "naver", "batch_send", {})["id"]
            conn.commit()
        # Windows에서는 열린 SQLite 연결이 파일 잠금을 hold하므로 임시 디렉터리 정리 전에 닫는다.
        self.addCleanup(self._close_sqlite_connections)

    @staticmethod
    def _close_sqlite_connections():
        import gc
        import sqlite3

        gc.collect()
        for obj in gc.get_objects():
            if isinstance(obj, sqlite3.Connection):
                try:
                    obj.close()
                except Exception:  # pylint: disable=broad-except
                    pass

    def heartbeat(self, **kwargs):
        return server.heartbeat("qc", server.HeartbeatRequest(device_name="QC", **kwargs))

    def count(self, table):
        with server.get_conn() as conn:
            return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

    def report(self, report_id="r1", status="running", logs=True):
        result = {"logs": [{"log": "Sent|QC", "email": "qc@example.invalid", "delivery_status": "sent"}]} if logs else None
        return server.JobReportPayload(job_id=self.job, report_id=report_id, status=status, result=result)

    def test_global_batch_always_includes_substitution_payload(self):
        # 치환 방식과 무관하게 전체발송 작업에 substitution이 실리는지 확인한다.
        # 클라이언트가 Sent 도달 자동 재시작 때 새 치환자를 적용할 수 있어야 하기 때문이다.
        with server.get_conn() as conn:
            conn.execute("UPDATE devices SET status='connected' WHERE id='qc'")
            conn.commit()
        result = server.enqueue_global_batch(
            server.GlobalBatchRequest(domain="active", header_mode="same")
        )
        self.assertTrue(result["jobs"], "전체발송 작업이 생성되지 않았습니다")
        with server.get_conn() as conn:
            for job_id in result["jobs"]:
                row = conn.execute("SELECT payload FROM jobs WHERE id=?", (job_id,)).fetchone()
                payload = json.loads(row["payload"])
                self.assertIn("substitution", payload, "전체발송 작업에 substitution이 없습니다")
                substitution = payload["substitution"]
                self.assertIn("template", substitution)
                self.assertIn("rules", substitution)

    def test_lost_dispatch_is_replayed_until_client_acknowledges(self):
        first = self.heartbeat(received_job_ids=[])
        second = self.heartbeat(received_job_ids=[])
        self.assertEqual([job.job_id for job in first.jobs], [self.job])
        self.assertEqual([job.job_id for job in second.jobs], [self.job])
        self.assertEqual(self.heartbeat(received_job_ids=[self.job]).jobs, [])
        # 재시작한 클라이언트는 이전 메모리 큐를 잃었으므로 다시 받아야 합니다.
        self.assertEqual(len(self.heartbeat(received_job_ids=[]).jobs), 1)

    def test_sent_limited_batch_requires_client_support(self):
        with server.get_conn() as conn:
            job = server.create_job(conn, "qc", "naver", "batch_send", {"config": {"sent_stop_enabled": True}})
            conn.commit()
        self.assertNotIn(job["id"], [j.job_id for j in self.heartbeat().jobs])
        with server.get_conn() as conn:
            row = conn.execute("SELECT status, error FROM jobs WHERE id=?", (job["id"],)).fetchone()
            self.assertEqual(row["status"], "failed")
            self.assertIn("Sent 자동 중지", row["error"])

    def test_sent_restart_setting_is_saved_and_serialized(self):
        # Sent 도달 후 자동 재시작 설정이 저장되고 직렬화 응답에 포함되는지 검증합니다.
        payload = server.DeviceScheduleUpdateRequest(
            sent_stop_enabled=True, sent_stop_count=3000, sent_restart_enabled=True)
        result = server.update_device_schedule("qc", "naver", payload)
        config = result["config"]
        self.assertTrue(config["sent_stop_enabled"])
        self.assertEqual(config["sent_stop_count"], 3000)
        self.assertTrue(config["sent_restart_enabled"])
        # 재시작 플래그만 꺼도 Sent 중지 설정은 유지되어야 합니다.
        result = server.update_device_schedule("qc", "naver", server.DeviceScheduleUpdateRequest(
            sent_stop_enabled=True, sent_stop_count=3000, sent_restart_enabled=False))
        self.assertTrue(result["config"]["sent_stop_enabled"])
        self.assertFalse(result["config"]["sent_restart_enabled"])

    def test_running_job_is_not_replayed(self):
        self.heartbeat(received_job_ids=[])
        self.heartbeat(received_job_ids=[], job_reports=[self.report(logs=False)])
        self.assertEqual(self.heartbeat(received_job_ids=[]).jobs, [])

    def test_legacy_clients_keep_original_dispatch_behavior(self):
        self.assertEqual(len(self.heartbeat().jobs), 1)
        self.assertEqual(self.heartbeat().jobs, [])

    def test_progress_retry_is_idempotent_but_new_report_is_saved(self):
        report = self.report()
        self.heartbeat(job_reports=[report])
        server._init_db()  # 서버 재기동 후에도 수신 기록을 유지합니다.
        self.heartbeat(job_reports=[report])
        self.assertEqual(self.count("send_logs"), 1)
        self.assertEqual(self.count("job_progress_logs"), 1)
        self.heartbeat(job_reports=[self.report(report_id="r2")])
        self.assertEqual(self.count("send_logs"), 2)

    def test_terminal_retry_does_not_duplicate_completion_log(self):
        report = self.report(status="success", logs=False)
        self.heartbeat(job_reports=[report])
        self.heartbeat(job_reports=[report])
        self.assertEqual(self.count("send_logs"), 1)
        self.assertEqual(self.count("job_progress_logs"), 1)

    def test_legacy_terminal_retry_does_not_duplicate_completion(self):
        report = self.report(report_id=None, status="success", logs=False)
        self.heartbeat(job_reports=[report])
        self.heartbeat(job_reports=[report])
        self.assertEqual(self.count("send_logs"), 1)

    def test_stale_failure_can_be_replaced_by_real_result(self):
        with server.get_conn() as conn:
            server.update_job_status(conn, "qc", self.job, "failed", "stale", None, "stale")
            conn.commit()
        self.heartbeat(job_reports=[self.report(status="success", logs=False)])
        with server.get_conn() as conn:
            self.assertEqual(conn.execute("SELECT status FROM jobs WHERE id=?", (self.job,)).fetchone()[0], "success")

    def test_receipts_are_deleted_with_job(self):
        self.heartbeat(job_reports=[self.report()])
        self.assertEqual(self.count("job_report_receipts"), 1)
        with server.get_conn() as conn:
            conn.execute("DELETE FROM jobs WHERE id=?", (self.job,))
            conn.commit()
        self.assertEqual(self.count("job_report_receipts"), 0)

    def test_snapshot_timestamps_do_not_get_fabricated(self):
        self.assertNotIn("generated_at", server.sanitize_substitution_snapshot({"fields": {"helo": "qc"}}))
        for value in (None, "", "invalid", 123):
            self.assertIsNone(server.sanitize_iso_timestamp(value))
        value = datetime(2026, 11, 29, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(server.sanitize_iso_timestamp(value), value.isoformat())
        self.assertTrue(server.sanitize_batch_stop_timestamp(None))

    def test_http_contract_replays_dispatch_and_deduplicates_reports(self):
        import asyncio
        import json

        async def request(body):
            messages = []
            sent_body = False

            async def receive():
                nonlocal sent_body
                if sent_body:
                    return {"type": "http.disconnect"}
                sent_body = True
                return {"type": "http.request", "body": json.dumps(body).encode(), "more_body": False}

            async def send(message):
                messages.append(message)

            path = "/api/devices/qc/heartbeat"
            await server.app({
                "type": "http", "http_version": "1.1", "method": "POST",
                "scheme": "http", "path": path, "raw_path": path.encode(),
                "query_string": b"", "root_path": "",
                "headers": [(b"content-type", b"application/json")],
                "client": ("127.0.0.1", 12345), "server": ("localhost", 80),
            }, receive, send)
            status = next(item["status"] for item in messages if item["type"] == "http.response.start")
            self.assertEqual(status, 200)
            data = b"".join(item.get("body", b"") for item in messages if item["type"] == "http.response.body")
            return json.loads(data)

        payload = {"device_name": "QC", "received_job_ids": []}
        self.assertEqual(len(asyncio.run(request(payload))["jobs"]), 1)
        self.assertEqual(len(asyncio.run(request(payload))["jobs"]), 1)
        payload["received_job_ids"] = [self.job]
        self.assertEqual(asyncio.run(request(payload))["jobs"], [])
        payload["job_reports"] = [self.report(status="success", logs=False).model_dump()]
        asyncio.run(request(payload))
        asyncio.run(request(payload))
        self.assertEqual(self.count("send_logs"), 1)

    def test_other_device_cannot_consume_report_receipt(self):
        server.register_device(server.RegisterRequest(device_name="Other", device_id="other"))
        report = self.report()
        server.heartbeat("other", server.HeartbeatRequest(device_name="Other", job_reports=[report]))
        self.assertEqual(self.count("job_report_receipts"), 0)
        self.heartbeat(job_reports=[report])
        self.assertEqual(self.count("job_report_receipts"), 1)

    def test_late_reports_do_not_regress_completed_job(self):
        self.heartbeat(job_reports=[self.report(status="success", logs=False)])
        self.heartbeat(job_reports=[self.report(report_id="late-running")])
        self.heartbeat(job_reports=[self.report(report_id="late-failed", status="failed", logs=False)])
        with server.get_conn() as conn:
            self.assertEqual(conn.execute("SELECT status FROM jobs WHERE id=?", (self.job,)).fetchone()[0], "success")
        self.assertEqual(self.count("send_logs"), 1)
