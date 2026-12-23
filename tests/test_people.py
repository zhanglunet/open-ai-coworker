"""人员名册单测：配对、核对、重发、停用、审计身份标记。"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from open_ai_coworker import AuditLog, PeopleStore  # noqa: E402
from open_ai_coworker.cli import main as cli_main  # noqa: E402


class PeopleTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.now = 1000.0
        self.audit = AuditLog(self.dir / "audit.jsonl")
        self.people = PeopleStore(
            self.dir / "people.json", audit=self.audit, clock=lambda: self.now
        )

    def status(self, person_id):
        return next(p for p in self.people.list() if p["id"] == person_id)["status"]

    def bound(self, name="王经理", open_id="ou_wang"):
        person, code = self.people.invite(name, "admin")
        return person["id"], self.people.bind(code, open_id)

    def test_full_flow_and_code_is_single_use(self):
        person, code = self.people.invite("王经理", "admin")
        check = self.people.bind(f"  {code}\n", "ou_wang")
        self.assertRegex(check, r"^\d{6}$")
        self.assertEqual(self.status(person["id"]), "bound")  # 核对前不生效
        self.assertIsNone(self.people.bind(code, "ou_other"))
        self.people.confirm(person["id"], check, "admin")
        self.assertEqual(self.status(person["id"]), "active")
        with self.assertRaises(ValueError):
            self.people.confirm(person["id"], check, "admin")

    def test_expired_wrong_or_empty_sender_rejected(self):
        _, code = self.people.invite("王经理", "admin")
        self.assertIsNone(self.people.bind("AAAA-AAAA-AAAA-AAAA", "ou_wang"))
        self.assertIsNone(self.people.bind("你好", "ou_wang"))
        self.assertIsNone(self.people.bind(code, ""))
        self.now += 601
        self.assertIsNone(self.people.bind(code, "ou_wang"))

    def test_wrong_check_code_not_activated(self):
        person_id, check = self.bound()
        wrong = "000000" if check != "000000" else "000001"
        with self.assertRaises(ValueError):
            self.people.confirm(person_id, wrong, "admin")
        self.assertEqual(self.status(person_id), "bound")

    def test_reinvite_voids_old_code_and_binding(self):
        _, old_code = self.people.invite("王经理", "admin")
        person_id, check = self.bound(open_id="ou_attacker")
        self.assertIsNone(self.people.bind(old_code, "ou_wang"))
        again, _ = self.people.invite("王经理", "admin")
        self.assertEqual(again["id"], person_id)
        self.assertIsNone(self.people.list()[0]["open_id"])
        with self.assertRaises(ValueError):
            self.people.confirm(person_id, check, "admin")

    def test_one_account_binds_one_person(self):
        self.bound()
        person_id, check = self.bound(name="李小明", open_id="ou_wang")
        self.assertIsNone(check)
        self.assertEqual(self.status(person_id), "invited")
        self.assertEqual(self.audit.tail(1)[0]["action"], "people.bind_rejected")

    def test_disable_then_rebind_as_new_person(self):
        person_id, check = self.bound()
        self.people.confirm(person_id, check, "admin")
        with self.assertRaises(ValueError):  # 已生效的不能直接换绑
            self.people.invite("王经理", "admin")
        self.people.disable(person_id, "admin")
        new_id, new_check = self.bound()
        self.assertNotEqual(new_id, person_id)
        self.people.confirm(new_id, new_check, "admin")
        self.assertEqual(self.status(person_id), "disabled")

    def test_list_hides_hashes(self):
        self.bound()
        self.assertFalse([k for k in self.people.list()[0] if k.endswith("_hash")])

    def test_cli_errors(self):
        base = ["--data-dir", str(self.dir), "people"]
        self.assertEqual(cli_main(base + ["list"]), 0)
        self.assertEqual(cli_main(base + ["invite", "--name", "王经理"]), 0)
        self.assertEqual(cli_main(base + ["confirm", "nope", "--check", "1"]), 1)
        self.assertEqual(cli_main(base + ["disable", "nope"]), 1)


class AuditIdentityTest(unittest.TestCase):
    def test_auth_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = AuditLog(Path(tmp) / "audit.jsonl")
            entry = log.append("王经理", "draft.approve", "d1")
            self.assertEqual((entry["via"], entry["auth"]), ("cli", "self_asserted"))
            self.assertNotIn("actor_id", entry)
            entry = log.append("王经理", "draft.approve", "d1", via="feishu_card",
                               auth="verified", actor_id="p1")
            self.assertEqual(entry["actor_id"], "p1")
            with self.assertRaises(ValueError):
                log.append("王经理", "x", "d1", auth="yes")

    def test_legacy_entry_still_shown(self):
        with tempfile.TemporaryDirectory() as tmp:
            legacy = {"timestamp": "t", "actor": "a", "action": "b", "target": "c", "detail": ""}
            (Path(tmp) / "audit.jsonl").write_text(json.dumps(legacy) + "\n", encoding="utf-8")
            self.assertEqual(cli_main(["--data-dir", tmp, "audit", "tail"]), 0)


if __name__ == "__main__":
    unittest.main()
