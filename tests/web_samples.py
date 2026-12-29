"""后台单测和浏览器试看用的数据：人名、群名和内容全部虚构。

python3 tests/web_samples.py 目录   在空目录里生成一份，再用 web serve 打开看。
"""
import contextlib
import io
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from open_ai_coworker.cli import Store, main  # noqa: E402

SECRET = "不该出现的正文"
ATTACK = "<script>alert(1)</script><img src=x onerror=alert(2)>"
HOST = "https://example.feishu.cn"
OPEN_DOC, LIMITED_DOC = f"{HOST}/docx/AbcOpen1", f"{HOST}/docx/AbcLimited2"


def build(directory: Path, now: float) -> Store:
    """建一位在职的同事，并放进各种状态的记录。返回打开的 Store。"""
    def run(*args):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            assert main(["--data-dir", str(directory), *args]) == 0, args

    def iso(hours_ago: float) -> str:
        return datetime.fromtimestamp(now - hours_ago * 3600, timezone.utc).isoformat()

    def write(name: str, data) -> None:
        (directory / name).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    store = Store(str(directory))
    ids = {}
    for name, open_id in (("王经理", "ou_wang0001"), ("赵小红", "ou_zhao0001"), ("李小明", "ou_li0001")):
        person, code = store.people.invite(name, "admin")
        store.people.confirm(person["id"], store.people.bind(code, open_id), "admin")
        ids[name] = person["id"]
    run("init", "--name", "小同", "--department", "产品部", "--supervisor", "王经理",
        "--department-approver", "赵小红", "--groups", "g-week,g-product,g-guest,g-hr",
        "--sensitive-groups", "g-hr", "--external-groups", "g-guest",
        "--model-host", "model.example.com", "--model-name", "demo-model",
        "--model-groups", "g-week,g-product,g-guest", "--auto-reply-groups", "g-product",
        "--patrol-groups", "g-week", "--file-groups", "g-week,g-product", "--task-groups", "g-week,g-product",
        "--meeting-groups", "g-week", "--private-chat", "李小明,赵小红",
        "--document", "值班表", OPEN_DOC, "g-week", "--allow-write", "值班表", "g-week",
        "--document", "报销明细", LIMITED_DOC, "g-product", "--document-askers", "报销明细", "李小明",
        "--approval", "请假", "FAKE-LEAVE", "g-week", "--share-memory", "g-week,g-product", "--exempt", "g-week", "建任务,约会议",
        "--mailbox", "客服邮箱", "support@example.com", "李小明")
    run("auth", "set", "feishu")
    state = json.loads((directory / "coworker.json").read_text(encoding="utf-8"))
    write("coworker.json", {**state, "status": "active"})
    write("chat_names.json", {"g-week": "项目周会群", "g-product": "产品讨论群",
                              "g-guest": f"客户答疑群{ATTACK}", "g-hr": "人事群"})

    def draft(key: str, hours_ago: float, status: str = "sent", by: str | None = "王经理", **extra) -> dict:
        decided = status != "pending"
        return {
            "id": key, "content": f"回答 {key}", "group_id": "g-week", "created_by": "小同",
            "created_at": iso(hours_ago), "status": status, "decided_by": by if decided else None,
            "decided_at": iso(hours_ago - 0.05) if decided else None,
            "sent_by": "小同" if status == "sent" else None,
            "sent_at": iso(hours_ago - 0.06) if status == "sent" else None, "allow_mentions": False,
            "reply_to": f"om_{key}", "question": f"问题 {key}", "run_id": "", "schedule": "",
            "external": False, "about": [], "practice_ids": [], "practice_note": "", "private_to": "",
            "source_groups": [], "documents": [], "document_note": "", **extra,
        }

    write("drafts.json", [
        *(draft(f"old{day}{n}", day * 24 + 1) for day in range(1, 8) for n in range((day * 3) % 5 + 1)),
        draft("d-open", 3, documents=[OPEN_DOC], content="本周值班：李小明，联系 ou_li0001"),
        draft("d-auto", 2.5, by="auto_reply", group_id="g-product"),
        draft("d-attack", 2, group_id="g-guest", question=ATTACK, content=f"好的 {ATTACK}"),
        draft("d-private", 1.5, by="auto_reply", group_id="oc-p2p", private_to=ids["李小明"],
              source_groups=["g-week"], question=f"私聊{SECRET}", content=SECRET),
        draft("d-limited", 1.4, group_id="g-product", documents=[LIMITED_DOC], answer_to="ou_li0001",
              answer_person={"id": ids["李小明"], "name": "李小明"}, own_columns={},
              question=f"报销{SECRET}", content=SECRET),
        draft("d-hr", 1.3, group_id="g-hr", question=f"人事{SECRET}", content=SECRET),
        draft("d-gone", 1.2, group_id="g-removed", question=SECRET, content=SECRET),
        draft("d-wait", 1, status="pending", question="下周评审安排在哪天？", content="建议放在周三下午"),
        draft("d-stuck", 5, status="pending", content="这张卡片已经过期"),
        draft("d-cron", 4, reply_to="", run_id="run1", schedule="晨报 09:30", question="写一份晨报"),
        draft("d-recalled", 0.9, status="rejected", by="recalled"),
        draft("d-no", 0.8, status="rejected"),
        draft("d-shared", 0.7, status="rejected", memory_groups=["g-product"]),
        draft("d-shared-hr", 0.7, status="rejected", memory_groups=["g-hr"], question=SECRET, content=SECRET),
    ])

    def request(kind: str, target: str, hours_ago: float, approver: str = "王经理", **extra) -> dict:
        return {"id": f"r-{target}", "kind": kind, "target": target, "digest": "", "created_at": iso(hours_ago),
                "approver_ids": [ids.get(approver, "")], "expires_at": now + (24 - hours_ago) * 3600,
                "status": "pending", "decided_at": None, **extra}

    write("approvals.json", [
        request("draft", "d-wait", 1), {**request("draft", "d-stuck", 5), "expires_at": now - 60},
        request("memory", "m1", 2), request("memory", "m2", 2), request("todo", "t1", 2.2),
        request("change", "c1", 0.5), request("meeting", "e1", 0.4),
        request("filing", "f1", 0.3, "", open_id="ou_li0001"),
    ])
    person = {"requester_open_id": "ou_li0001", "requester": "李小明"}
    base = {"decided_by": None, "decided_at": None, "finished_at": None, "reason": "", "status": "pending"}

    def memory(key: str, group: str, content: str) -> dict:
        return {"id": key, "kind": "rule", "content": content, "group_id": group, "message_id": f"om_{key}",
                "proposer_open_id": "ou_li0001", "proposer": "李小明", "created_at": iso(2),
                "status": "pending", "decided_by": None, "decided_at": None, "entry_id": None}

    write("memory_proposals.json", [memory("m1", "g-week", "周报周四 17 点前交"), memory("m2", "g-hr", SECRET)])
    write("changes.json", [{**base, **person, "id": "c1", "group_id": "g-week", "message_id": "om_c1",
                            "document": "值班表", "action": "append", "request": SECRET, "wanted": SECRET,
                            "content": SECRET, "created_at": iso(0.5)}])
    todo = {**base, **person, "group_id": "g-product", "number": 1, "title": "整理接口清单", "request": SECRET,
            "description": SECRET, "closed_at": None, "created_at": iso(2.2)}
    write("todos.json", [{**todo, "id": "t1", "message_id": "om_t1"},
                         {**todo, "id": "t2", "message_id": "om_t2", "number": 2, "title": "准备演示环境",
                          "status": "open", "decided_by": "王经理", "decided_at": iso(2)}])
    write("meetings.json", [{**base, **person, "id": "e1", "group_id": "g-week", "message_id": "om_e1",
                             "action": "create", "number": 1, "title": SECRET, "created_at": iso(0.4)}])
    write("filings.json", [{**base, "id": "f1", "group_id": "g-week", "message_id": "om_f1", "type": "请假",
                            "requester_open_id": "ou_li0001", "request": SECRET, "lines": [SECRET],
                            "notes": [], "widgets": [], "created_at": iso(0.3)}])

    def job(key: str, hours_ago: float, status: str = "done", draft_id: str = "", **extra) -> dict:
        at = now - hours_ago * 3600
        finished = status in ("done", "failed", "skipped")
        return {"message_id": key, "group_id": "g-week", "question": "" if finished else SECRET,
                "asked_at": at, "status": status, "attempts": 1, "reason": "", "draft_id": draft_id,
                "started_at": at + 2, "finished_at": at + 20 if finished else None, **extra}

    write("jobs.json", [
        job("om_d-open", 3.02, draft_id="d-open", asker="ou_li0001"),
        job("om_d-private", 1.52, draft_id="d-private", private_to=ids["李小明"], group_id="oc-p2p"),
        job("om_fail", 2.8, "failed", asker="ou_zhao0001", group_id="g-product", reason="模型超时"),
        job("om_failp", 2.7, "failed", private_to=ids["赵小红"], group_id="oc-p2p2", reason=SECRET),
        job("om_stranger", 0.2, "running", asker="ou_stranger9"),
        job("om_t2", 2.21, todo=True, requester="ou_li0001", requester_name="李小明", group_id="g-product"),
        job("approval:1", 0.6, group_id="approval:FAKE-LEAVE", code="FAKE-LEAVE", task_id="1",
            instance_code="i1", approver="ou_wang0001"),
        job("om_mail", 0.5, "failed", mail=True, group_id="oc-p2p", requester="ou_li0001",
            requester_name="李小明", reason=SECRET),
        job("om_early", 0.1, "skipped", unseen=True),
    ])
    lines = []
    for n, (hours, group, purpose, tokens, name) in enumerate((
            (3, "g-week", "question", 5200, "om_d-open"), (2.8, "g-product", "question", 0, "om_fail"),
            (1.5, "oc-p2p", "private", 2100, "om_d-private"), (0.6, "approval:FAKE-LEAVE", "precheck", 900, ""),
            (0.5, "oc-p2p", "mail", 700, "om_mail"), (4, "g-week", "schedule", 3300, "run1"), (26, "g-week", "learning", 8800, ""),
            (50, "g-product", "question", 4100, ""))):
        at = now - hours * 3600
        lines.append({"time": at, "event": "start", "id": str(n), "group": group, "host": "h",
                      "model": "demo-model", "purpose": purpose, "job": name})
        lines.append({"time": at + 6, "event": "end", "id": str(n), "result": "ok" if tokens else "error",
                      "seconds": 6.0, "input_tokens": tokens or None, "output_tokens": tokens // 10 or None})
    (directory / "usage.jsonl").write_text(
        "".join(json.dumps(line) + "\n" for line in lines) + '{"time": 1, "ev', encoding="utf-8")
    return store


if __name__ == "__main__":
    import time

    target = Path(sys.argv[1])
    target.mkdir(mode=0o700, parents=True, exist_ok=True)
    if any(target.iterdir()):
        raise SystemExit(f"{target} 不是空目录")
    build(target, time.time())
    print(f"已生成虚构数据：{target}")
