#!/usr/bin/env python3
"""模拟任务网服务端：仅供本地自测，非生产实现。

内存任务队列 + 与领单客户端相同的通用协议端点：
  POST /v1/agents/register    注册能力卡片
  POST /v1/agents/heartbeat   保活
  POST /v1/tasks/poll         领单（按 capabilities 的分级上限过滤，
                              除非预置任务标了 force_deliver）
  POST /v1/tasks/{id}/progress 报进度
  POST /v1/tasks/{id}/receipt  交回执（同幂等键重复回执只记一次）
  GET  /v1/state              查看队列/进度/回执（自测调试用）

预置虚构任务：L1 只读、L2 写操作、internal 分级（公网模式应拒绝）、
同一幂等键重复投递各一例。设环境变量 MOCK_TASKNET_TOKEN 后要求
请求带 Authorization: Bearer <该值>，模拟网关鉴权。

用法：python3 scripts/mock_tasknet_server.py [--host 127.0.0.1] [--port 8766]
"""
from __future__ import annotations

import argparse
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlsplit

_DATA_RANK = {"public": 0, "internal": 1}


def seed_tasks() -> list[dict]:
    """虚构预置任务（示例数据，非真实业务）。"""
    duplicate = {
        "task_id": "mock-task-duplicate",
        "title": "整理公开资料摘要",
        "goal": "把公开资料整理成三条要点",
        "inputs": {"source": "公开示例资料"},
        "acceptance": "要点不超过三条",
        "risk_level": "L1",
        "data_classification": "public",
        "idempotency_key": "mock-idem-duplicate",
    }
    return [
        {
            "task_id": "mock-task-l1",
            "title": "汇总公开周报要点",
            "goal": "汇总本周公开周报的三条要点",
            "inputs": {"week": "示例周"},
            "acceptance": "三条要点，注明出处",
            "risk_level": "L1",
            "data_classification": "public",
            "idempotency_key": "mock-idem-l1",
        },
        {
            "task_id": "mock-task-l2",
            "title": "起草对外回复",
            "goal": "起草一条对外回复，人工批准后才可发送",
            "inputs": {"question": "示例问题"},
            "acceptance": "语气礼貌，不承诺未确认事项",
            "risk_level": "L2",
            "data_classification": "public",
            "idempotency_key": "mock-idem-l2",
            "target_group": "mock-group",
        },
        {
            # force_deliver：模拟网关未按分级过滤，验证客户端 fail-close
            "task_id": "mock-task-internal",
            "title": "整理内部资料",
            "goal": "整理内部资料（示例）",
            "inputs": {},
            "acceptance": "仅内网实例可接",
            "risk_level": "L1",
            "data_classification": "internal",
            "idempotency_key": "mock-idem-internal",
            "force_deliver": True,
        },
        dict(duplicate),
        dict(duplicate),  # 重复投递：同幂等键，客户端只执行一次
    ]


class MockTasknetState:
    """内存状态：任务队列、注册卡片、进度与回执记录。"""

    def __init__(self, tasks: list[dict] | None = None):
        self.lock = threading.Lock()
        self.queue: list[dict] = list(seed_tasks() if tasks is None else tasks)
        self.cards: list[dict] = []
        self.progress: list[dict] = []
        self.receipts: list[dict] = []
        self.heartbeats = 0

    def poll(self, capabilities: dict) -> dict | None:
        max_rank = _DATA_RANK.get(capabilities.get("data_class_max", "public"), 0)
        with self.lock:
            for index, task in enumerate(self.queue):
                rank = _DATA_RANK.get(task.get("data_classification", "public"), 99)
                if rank <= max_rank or task.get("force_deliver"):
                    return self.queue.pop(index)
        return None

    def record_receipt(self, task_id: str, result: dict) -> bool:
        """同幂等键重复回执只记一次；返回是否为首次记录。"""
        with self.lock:
            key = result.get("idempotency_key", "")
            if any(r["result"].get("idempotency_key") == key for r in self.receipts):
                return False
            self.receipts.append({"task_id": task_id, "result": result})
            return True

    def snapshot(self) -> dict:
        with self.lock:
            return {
                "queued": [t["task_id"] for t in self.queue],
                "cards": list(self.cards),
                "progress": list(self.progress),
                "receipts": list(self.receipts),
                "heartbeats": self.heartbeats,
            }


def make_server(host: str = "127.0.0.1", port: int = 8766,
                tasks: list[dict] | None = None,
                token: str = "") -> ThreadingHTTPServer:
    state = MockTasknetState(tasks)

    class Handler(BaseHTTPRequestHandler):
        def _reply(self, status: int, body: dict) -> None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _authorized(self) -> bool:
            if not token:
                return True
            return self.headers.get("Authorization") == f"Bearer {token}"

        def _payload(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > 1024 * 1024:
                return {}
            try:
                parsed = json.loads(self.rfile.read(length).decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                return {}
            return parsed if isinstance(parsed, dict) else {}

        def do_GET(self):  # noqa: N802
            if urlsplit(self.path).path == "/v1/state":
                self._reply(200, state.snapshot())
            else:
                self._reply(404, {"error": "not found"})

        def do_POST(self):  # noqa: N802
            if not self._authorized():
                self._reply(401, {"error": "unauthorized"})
                return
            path = urlsplit(self.path).path
            payload = self._payload()
            if path == "/v1/agents/register":
                with state.lock:
                    state.cards.append(payload.get("card") or {})
                self._reply(200, {"ok": True})
            elif path == "/v1/agents/heartbeat":
                with state.lock:
                    state.heartbeats += 1
                self._reply(200, {"ok": True})
            elif path == "/v1/tasks/poll":
                task = state.poll(payload.get("capabilities") or {})
                if task is not None:
                    task = {k: v for k, v in task.items() if k != "force_deliver"}
                self._reply(200, {"task": task})
            elif path.startswith("/v1/tasks/") and path.endswith("/progress"):
                task_id = unquote(path[len("/v1/tasks/"):-len("/progress")])
                with state.lock:
                    state.progress.append({"task_id": task_id, **payload})
                self._reply(200, {"ok": True})
            elif path.startswith("/v1/tasks/") and path.endswith("/receipt"):
                task_id = unquote(path[len("/v1/tasks/"):-len("/receipt")])
                first = state.record_receipt(task_id, payload.get("result") or {})
                self._reply(200, {"ok": True, "duplicate": not first})
            else:
                self._reply(404, {"error": "not found"})

        def log_message(self, *a):  # 不打访问日志，避免刷屏
            pass

    server = ThreadingHTTPServer((host, port), Handler)
    server.mock_state = state  # 自测直接读状态用
    return server


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="模拟任务网服务端（仅供本地自测）")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8766)
    args = parser.parse_args(argv)
    server = make_server(args.host, args.port,
                         token=os.environ.get("MOCK_TASKNET_TOKEN", ""))
    print(f"模拟任务网监听 http://{args.host}:{args.port}（仅供本地自测，非生产）")
    print("客户端配置示例：COWORKER_TASK_GATEWAY_URL="
          f"http://{args.host}:{args.port} open-ai-coworker tasknet run-once")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
