"""QC에서 재현된 작업 처리·전달 장애에 대한 회귀 테스트."""
import copy
from unittest import TestCase
from unittest.mock import patch

import test_pending_retry as retry_fixture

main = retry_fixture.main
_original_heartbeat = main.MailClient.heartbeat


class ClientReliabilityTests(TestCase):
    setUp = retry_fixture.PendingRetryTests.setUp
    run_batch = retry_fixture.PendingRetryTests.run_batch
    row = retry_fixture.PendingRetryTests.row

    def test_worker_exception_reports_failure_and_releases_reservation(self):
        with patch.object(main, "send_via_telnet", side_effect=RuntimeError("QC SMTP error")):
            result = self.client.handle_batch_send("naver", {"config": {"batch_once": True}}, "qc")
        self.assertEqual(result.status, "failed")
        self.assertIn("QC SMTP error", result.error)
        self.assertEqual(self.row()["status"], "failed")
        self.assertIsNone(self.row()["reserved_by"])
        self.assertEqual(self.row()["pending_retry_count"], 0)

    def test_schedule_due_at_batch_start_returns_cancelled(self):
        with patch.object(self.client, "_schedule_due", return_value=True):
            result, calls = self.run_batch()
        self.assertEqual(result.status, "cancelled")
        self.assertEqual(calls, [])
        self.assertEqual(self.row()["status"], "pending")

    def test_duplicate_delivery_is_filtered_and_acknowledged(self):
        delivery = {"jobs": [{"job_id": "j1", "job_type": "single_send"}]}
        payloads = []

        def response(payload, **kwargs):
            payloads.append(copy.deepcopy(payload))
            return copy.deepcopy(delivery)

        with patch.object(self.client, "_post_heartbeat_request", side_effect=response):
            first = self.client._post_heartbeat({}, log_context="QC", critical=True)
            second = self.client._post_heartbeat({}, log_context="QC", critical=True)
        self.assertEqual(len(first["jobs"]), 1)
        self.assertEqual(second["jobs"], [])
        self.assertEqual(payloads[0]["received_job_ids"], [])
        self.assertEqual(payloads[1]["received_job_ids"], ["j1"])

    def test_failed_request_does_not_acknowledge_unreceived_job(self):
        with patch.object(self.client, "_post_heartbeat_request", side_effect=RuntimeError("lost")):
            with self.assertRaises(RuntimeError):
                self.client._post_heartbeat({}, log_context="QC", critical=True)
        self.assertEqual(self.client._received_job_ids, set())

    def test_report_id_stays_stable_across_retries(self):
        report = main.JobResult(job_id="j1", status="running")
        payloads = []

        def response(payload, **kwargs):
            payloads.append(copy.deepcopy(payload))
            if len(payloads) == 1:
                raise RuntimeError("response lost")
            return {}

        heartbeat = _original_heartbeat.__get__(self.client)
        with patch.object(self.client, "_post_heartbeat_request", side_effect=response):
            with self.assertRaises(RuntimeError):
                heartbeat([], [report])
            heartbeat([], [report])
        ids = [payload["job_reports"][0]["report_id"] for payload in payloads]
        self.assertEqual(ids, [report.report_id, report.report_id])
        self.assertNotEqual(report.report_id, main.JobResult(job_id="j1", status="running").report_id)

    def test_simultaneous_heartbeats_only_deliver_job_once(self):
        from concurrent.futures import ThreadPoolExecutor

        def response(payload, **kwargs):
            return {"jobs": [{"job_id": "j1", "job_type": "single_send"}]}

        def heartbeat(_):
            return self.client._post_heartbeat({}, log_context="QC", critical=True)

        with patch.object(self.client, "_post_heartbeat_request", side_effect=response):
            with ThreadPoolExecutor(max_workers=2) as executor:
                results = list(executor.map(heartbeat, range(2)))
        self.assertEqual(sum(len(result["jobs"]) for result in results), 1)
