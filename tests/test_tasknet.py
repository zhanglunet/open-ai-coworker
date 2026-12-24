"""领单客户端测试：全 mock/本地模拟服务端，不连任何真实服务。"""
from __future__ import annotations

import importlib.util
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from open_ai_coworker.audit import AuditLog
from open_ai_coworker.drafts import DraftQueue
from open_ai_coworker.onboarding import ACTIVE, DRAFT, Onboarding
from open_ai_coworker.profile import CoworkerProfile
from open_ai_coworker.tasknet import (
    DeploymentConfig,
    DirectTransport,
    OutboundPollTransport,
    Task,
    TasknetClient,
    TasknetConfigError,
    TasknetError,
    TaskStateStore,
    TaskValidationError,
    transport_from_config,
)

ROOT = Path(__file__).resolve().parents[1]


def load_mock_server():
    spec = importlib.util.spec_from_file_location(
        "mock_tasknet_server", ROOT / "scripts" / "mock_tasknet_server.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def make_task(**overrides) -> Task:
    data = {
        "task_id": "task-1",
        "title": "汇总公开周报要点",
        "goal": "三条要点",
        "inputs": {"week": "示例周"},
        "acceptance": "注明出处",
        "risk_level": "L1",
        "data_classification": "public",
        "idempotency_key": "idem-1",
    }
    data.update(overrides)
    return Task.from_dict(data)


class FakeTransport:
    channel = "outbound-poll"

    def __init__(self, tasks=None):
        self.queue = list(tasks or [])
        self.cards = []
        self.progress_notes = []
        self.receipts = []
        self.heartbeats = 0
        self.poll_failures = 0

    def register(self, card):
        self.cards.append(card)
        return {"ok": True}

    def heartbeat(self):
        self.heartbeats += 1
        return {"ok": True}

    def poll(self, capabilities):
        if self.poll_failures:
            self.poll_failures -= 1
            raise TasknetError("任务网网关不可达（/v1/tasks/poll）")
        return self.queue.pop(0) if self.queue else None

    def progress(self, task_id, note, idempotency_key=""):
        self.progress_notes.append((task_id, note))
        return {"ok": True}

    def receipt(self, task_id, result):
        self.receipts.append((task_id, result))
        return {"ok": True}


class ClientCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.audit = AuditLog(self.dir / "audit.jsonl")
        self.drafts = DraftQueue(self.dir / "drafts.json", audit=self.audit)
        self.state = TaskStateStore(self.dir / "tasknet.json")
        self.sleeps = []

    def client(self, transport, *, status=ACTIVE, config=None, executor=None):
        profile = CoworkerProfile(
            name="小同", department="产品部", supervisor="王经理",
            scopes=["read:group", "draft:reply"], group_allowlist=["mock-group"],
        )
        onboarding = Onboarding(profile, audit=self.audit, status=status)
        return TasknetClient(
            onboarding, transport, config or DeploymentConfig(),
            self.drafts, self.audit, self.state,
            executor=executor, sleep=self.sleeps.append, backoff_base=0.5,
        )

    def actions(self):
        return [e["action"] for e in self.audit.all()]


class TaskValidationTest(unittest.TestCase):
    def test_from_dict_defaults_idempotency_to_task_id(self):
        task = Task.from_dict({"task_id": "t-9", "title": "示例"})
        self.assertEqual(task.idempotency_key, "t-9")
        self.assertEqual(task.risk_level, "L1")

    def test_missing_and_invalid_fields_raise(self):
        for data in (
            {"title": "缺 ID"},
            {"task_id": "t-1"},
            {"task_id": "t-1", "title": "x", "risk_level": "L3"},
            {"task_id": "t-1", "title": "x", "data_classification": "secret"},
            {"task_id": "t-1", "title": "x", "inputs": ["不是对象"]},
            "不是对象",
        ):
            with self.assertRaises(TaskValidationError, msg=str(data)):
                Task.from_dict(data)


class DeploymentConfigTest(unittest.TestCase):
    def test_public_defaults_and_fail_close_combinations(self):
        config = DeploymentConfig.from_env(
            {"COWORKER_TASK_GATEWAY_URL": "https://gateway.example.com"})
        self.assertEqual((config.mode, config.channel, config.data_class_max),
                         ("public", "outbound-poll", "public"))
        for env in (
            {"COWORKER_DATA_CLASS_MAX": "internal"},
            {"COWORKER_TASK_CHANNEL": "direct"},
            {"COWORKER_IDENTITY_SOURCE": "sso"},
        ):
            with self.assertRaises(TasknetConfigError, msg=str(env)):
                DeploymentConfig.from_env(
                    {"COWORKER_TASK_GATEWAY_URL": "https://gateway.example.com", **env})

    def test_intranet_defaults_and_missing_gateway(self):
        config = DeploymentConfig.from_env({
            "COWORKER_DEPLOYMENT_MODE": "intranet",
            "COWORKER_TASK_GATEWAY_URL": "https://tasks.example.com",
        })
        self.assertEqual((config.channel, config.data_class_max),
                         ("direct", "internal"))
        self.assertTrue(config.allows("internal"))
        with self.assertRaises(TasknetConfigError) as ctx:
            DeploymentConfig.from_env({})
        self.assertIn("COWORKER_TASK_GATEWAY_URL", str(ctx.exception))

    def test_gateway_url_rules_and_token_not_in_summary(self):
        with self.assertRaises(TasknetConfigError):
            DeploymentConfig(gateway_url="http://gateway.example.com")
        config = DeploymentConfig(
            gateway_url="http://127.0.0.1:8766/", token="example-token")
        self.assertEqual(config.gateway_url, "http://127.0.0.1:8766")
        self.assertNotIn("example-token", str(config.summary()))
        self.assertNotIn("example-token", repr(config))

    def test_transport_factory_by_channel(self):
        public = DeploymentConfig(gateway_url="https://gateway.example.com")
        self.assertIsInstance(transport_from_config(public), OutboundPollTransport)
        intranet = DeploymentConfig.from_env({
            "COWORKER_DEPLOYMENT_MODE": "intranet",
            "COWORKER_TASK_GATEWAY_URL": "https://tasks.example.com",
        })
        self.assertIsInstance(transport_from_config(intranet), DirectTransport)
        with self.assertRaises(TasknetConfigError):
            DirectTransport(public)


class RunOnceTest(ClientCase):
    def test_l1_claim_progress_receipt_and_audit(self):
        transport = FakeTransport([make_task()])
        result = self.client(transport).run_once()
        self.assertEqual(result["outcome"], "completed")
        self.assertEqual(len(transport.receipts), 1)
        task_id, receipt = transport.receipts[0]
        self.assertEqual(task_id, "task-1")
        self.assertEqual(receipt["status"], "completed")
        self.assertEqual(receipt["idempotency_key"], "idem-1")
        self.assertIn("草稿，未外发", receipt["summary"])
        self.assertTrue(transport.progress_notes)
        draft = self.drafts.get(result["draft_id"])
        self.assertEqual(draft["status"], "pending")  # 只起草，不外发
        for action in ("task.claim", "task.progress", "task.draft", "task.receipt"):
            self.assertIn(action, self.actions())

    def test_idle_when_no_task(self):
        result = self.client(FakeTransport()).run_once()
        self.assertEqual(result["outcome"], "idle")

    def test_l2_waits_for_approval_then_receipts(self):
        task = make_task(risk_level="L2", target_group="mock-group")
        transport = FakeTransport([task])
        client = self.client(transport)
        result = client.run_once()
        self.assertEqual(result["outcome"], "pending_approval")
        self.assertEqual(transport.receipts, [])  # 未批准零回执
        with self.assertRaises(TasknetError):
            client.submit_approved(result["draft_id"], "王经理")
        self.drafts.approve(result["draft_id"], "王经理")
        submitted = client.submit_approved(result["draft_id"], "王经理")
        self.assertEqual(submitted["outcome"], "completed")
        self.assertEqual(transport.receipts[0][1]["status"], "completed")
        self.assertIn("task.approve", self.actions())
        with self.assertRaises(TasknetError):  # 不能重复交回执
            client.submit_approved(result["draft_id"], "王经理")

    def test_l2_rejected_draft_receipts_rejected(self):
        task = make_task(risk_level="L2", target_group="mock-group")
        transport = FakeTransport([task])
        client = self.client(transport)
        result = client.run_once()
        self.drafts.reject(result["draft_id"], "王经理")
        submitted = client.submit_approved(result["draft_id"], "王经理")
        self.assertEqual(submitted["outcome"], "rejected")
        self.assertEqual(transport.receipts[0][1]["status"], "rejected")

    def test_public_rejects_over_classification_with_receipt_and_audit(self):
        task = make_task(data_classification="internal")
        transport = FakeTransport([task])
        result = self.client(transport).run_once()
        self.assertEqual(result["outcome"], "rejected")
        self.assertEqual(transport.receipts[0][1]["status"], "rejected")
        self.assertIn("超过本实例上限", transport.receipts[0][1]["reason"])
        self.assertEqual(self.drafts.list(), [])
        self.assertIn("task.reject", self.actions())

    def test_intranet_accepts_internal(self):
        config = DeploymentConfig.from_env({
            "COWORKER_DEPLOYMENT_MODE": "intranet",
            "COWORKER_TASK_GATEWAY_URL": "https://tasks.example.com",
        })
        transport = FakeTransport([make_task(data_classification="internal")])
        result = self.client(transport, config=config).run_once()
        self.assertEqual(result["outcome"], "completed")

    def test_not_active_does_not_poll(self):
        transport = FakeTransport([make_task()])
        result = self.client(transport, status=DRAFT).run_once()
        self.assertEqual(result["outcome"], "rejected_not_active")
        self.assertEqual(len(transport.queue), 1)  # 没领单
        self.assertIn("task.reject", self.actions())
        with self.assertRaises(TasknetError):
            self.client(transport, status=DRAFT).register()

    def test_duplicate_delivery_executes_once(self):
        calls = []

        def executor(task):
            calls.append(task.task_id)
            return "处理结果"

        transport = FakeTransport([make_task(), make_task()])
        client = self.client(transport, executor=executor)
        self.assertEqual(client.run_once()["outcome"], "completed")
        self.assertEqual(client.run_once()["outcome"], "duplicate")
        self.assertEqual(calls, ["task-1"])  # 只执行一次
        self.assertEqual(len(self.drafts.list()), 1)
        self.assertEqual(len(transport.receipts), 2)  # 同幂等键重发回执

    def test_poll_retry_with_backoff_then_success(self):
        transport = FakeTransport([make_task()])
        transport.poll_failures = 2
        result = self.client(transport).run_once()
        self.assertEqual(result["outcome"], "completed")
        self.assertEqual(self.sleeps, [0.5, 1.0])

    def test_poll_retry_exhausted_raises(self):
        transport = FakeTransport([make_task()])
        transport.poll_failures = 9
        with self.assertRaises(TasknetError):
            self.client(transport).run_once()

    def test_executor_failure_retries_then_failed_receipt(self):
        calls = []

        def executor(task):
            calls.append(1)
            raise RuntimeError("示例执行失败")

        transport = FakeTransport([make_task()])
        result = self.client(transport, executor=executor).run_once()
        self.assertEqual(result["outcome"], "failed")
        self.assertEqual(len(calls), 3)
        receipt = transport.receipts[0][1]
        self.assertEqual(receipt["status"], "failed")
        self.assertIn("示例执行失败", receipt["reason"])

    def test_register_card_and_heartbeat(self):
        transport = FakeTransport()
        client = self.client(transport)
        client.register()
        client.heartbeat()
        card = transport.cards[0]
        self.assertEqual(card["name"], "小同")
        self.assertEqual(card["risk_levels"], ["L1", "L2"])
        self.assertEqual(card["task_intake"], {"mode": "outbound-poll"})
        self.assertIn("task.register", self.actions())


class MockServerEndToEndTest(ClientCase):
    def test_full_round_against_mock_server(self):
        mock = load_mock_server()
        server = mock.make_server("127.0.0.1", 0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = server.server_address[1]
        config = DeploymentConfig.from_env(
            {"COWORKER_TASK_GATEWAY_URL": f"http://127.0.0.1:{port}"})
        client = self.client(transport_from_config(config), config=config)

        client.register()
        client.heartbeat()
        outcomes = [client.run_once()["outcome"] for _ in range(5)]
        # 预置队列：L1 完成、L2 待批准、internal 超分级拒绝、重复投递执行一次
        self.assertEqual(outcomes, ["completed", "pending_approval", "rejected",
                                    "completed", "duplicate"])
        self.assertEqual(client.run_once()["outcome"], "idle")

        pending = [d for d in self.drafts.list() if d["group_id"] == "mock-group"]
        self.assertEqual(len(pending), 1)
        self.drafts.approve(pending[0]["id"], "王经理")
        self.assertEqual(
            client.submit_approved(pending[0]["id"], "王经理")["outcome"],
            "completed")

        snapshot = server.mock_state.snapshot()
        self.assertEqual(len(snapshot["cards"]), 1)
        self.assertEqual(snapshot["heartbeats"], 1)
        statuses = [r["result"]["status"] for r in snapshot["receipts"]]
        self.assertEqual(statuses.count("completed"), 3)
        self.assertEqual(statuses.count("rejected"), 1)
        self.assertTrue(snapshot["progress"])


if __name__ == "__main__":
    unittest.main()
