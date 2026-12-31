"""unittest：记忆本体字段真接入（about_person/about_project、别名归一、
recall 敏感群只报数量、纠正链、三条探针真实代码路径）。

示例全部虚构：Example Person / Example Project，编号 example-001。
"""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from open_ai_coworker import CoworkerProfile, MemoryStore, PermissionPolicy, entry_urn  # noqa: E402
from open_ai_coworker.cli import Store, build_parser  # noqa: E402
from open_ai_coworker.memory import KINDS, AliasResolver  # noqa: E402

PERSON = "urn:onto:core:Person:example-001"
PROJECT = "urn:onto:core:Project:example-001"
ALIASES = {
    "Example Person": PERSON,
    "E. Person": PERSON,
    "example.person@example.com": PERSON,
    "Example Project": PROJECT,
}


def make_policy() -> PermissionPolicy:
    return PermissionPolicy(
        CoworkerProfile(
            name="小同",
            department="产品部",
            supervisor="王经理",
            collaborators=["李小明"],
            scopes=["read:group", "draft:reply"],
            group_allowlist=["g1", "g-secret"],
            sensitive_groups=["g-secret"],
        )
    )


class OntologyMemoryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "memory.json"
        self.store = MemoryStore(self.path, aliases=ALIASES)

    def tearDown(self):
        self.tmp.cleanup()

    def test_link_fields_roundtrip(self):
        entry = self.store.add(
            "fact", "负责示例项目排期", source="群公告",
            about_person=PERSON, about_project=PROJECT,
        )
        reloaded = MemoryStore(self.path).list()
        self.assertEqual(reloaded[0]["about_person"], PERSON)
        self.assertEqual(reloaded[0]["about_project"], PROJECT)
        self.assertEqual(entry_urn(entry), f"urn:onto:coworker:MemoryEntry:{entry['id']}")

    def test_invalid_urn_rejected(self):
        with self.assertRaises(ValueError):
            self.store.add("fact", "x", source="s", about_person="Example Person")
        with self.assertRaises(ValueError):
            self.store.add("fact", "x", source="s", about_person=PROJECT)

    def test_old_entries_without_link_fields_compatible(self):
        old = [{
            "id": "abc123", "kind": "rule", "content": "旧规则", "source": "王经理",
            "source_group": None, "created_at": "2026-01-01T00:00:00Z",
            "version": 1, "status": "active", "supersedes": None, "superseded_by": None,
        }]
        self.path.write_text(json.dumps(old, ensure_ascii=False), encoding="utf-8")
        entries = MemoryStore(self.path).list()
        self.assertEqual(len(entries), 1)
        self.assertIsNone(entries[0]["about_person"])
        self.assertFalse(entries[0]["about_person_unresolved"])
        # 旧条目可被纠正并补挂关联，不丢数据
        store = MemoryStore(self.path, aliases=ALIASES)
        new = store.correct("abc123", "新规则", source="王经理", about_person_ref="Example Person")
        self.assertEqual(new["about_person"], PERSON)
        self.assertEqual(len(store.list(include_superseded=True)), 2)

    def test_alias_spellings_resolve_to_same_urn(self):
        for ref in ("Example Person", "e. person", "EXAMPLE.PERSON@example.com"):
            entry = self.store.add("fact", f"写法 {ref}", source="s", about_person_ref=ref)
            self.assertEqual(entry["about_person"], PERSON)
            self.assertEqual(entry["about_person_ref"], ref)
            self.assertFalse(entry["about_person_unresolved"])

    def test_unresolved_ref_kept_and_flagged_not_dropped(self):
        entry = self.store.add("fact", "某位同事的偏好", source="s",
                               about_person_ref="Unknown Colleague")
        self.assertIsNone(entry["about_person"])
        self.assertEqual(entry["about_person_ref"], "Unknown Colleague")
        self.assertTrue(entry["about_person_unresolved"])
        rate = self.store.link_rate()["about_person"]
        self.assertEqual(rate, {"linked": 0, "should_link": 1, "rate": 0.0})

    def test_alias_resolver_entity_mismatch(self):
        resolver = AliasResolver(ALIASES)
        self.assertEqual(resolver.resolve("Example Project", "Project"), PROJECT)
        self.assertIsNone(resolver.resolve("Example Project", "Person"))

    def test_conflicting_aliases_rejected_not_overwritten(self):
        other = "urn:onto:core:Person:example-002"
        with self.assertRaisesRegex(ValueError, "两个编号"):
            AliasResolver({"E. Person": PERSON, " e.  person": other})
        resolver = AliasResolver({"E. Person": PERSON, "e. person": PERSON})
        self.assertEqual(resolver.resolve("E. PERSON", "Person"), PERSON)
        alias_file = Path(self.tmp.name) / "aliases.json"
        alias_file.write_text(f'{{"aliases": {{"A": "{PERSON}", "A": "{other}"}}}}',
                              encoding="utf-8")
        store = MemoryStore(self.path, alias_file=alias_file)
        with self.assertRaisesRegex(ValueError, "重复的写法"):
            store.add("fact", "x", source="s", about_person_ref="A")
        self.assertEqual(store.list(), [])

    def test_declared_mapping_matches_stored_entries(self):
        """ontology/ 声明的列和状态与代码实际写入的一致。"""
        root = Path(__file__).resolve().parents[1] / "ontology"
        mapping = json.loads((root / "mappings.json").read_text(encoding="utf-8"))
        mapping = mapping["mappings"]["MemoryEntry"]
        model = json.loads((root / "model.json").read_text(encoding="utf-8"))
        self.assertEqual(mapping["table"], "memory")
        entry = self.store.add("fact", "x", source="s", source_group="g1", proposal_id="p1")
        for column in mapping["fields"].values():
            self.assertIn(column["column"] if isinstance(column, dict) else column, entry)
        # 新增存储字段要在 model.json 声明，否则质证器不检查它
        columns = {c["column"] if isinstance(c, dict) else c for c in mapping["fields"].values()}
        declared = model["entities"]["MemoryEntry"]
        self.assertLessEqual(
            set(entry),
            columns | set(declared["attributes"]) | set(declared["relations"])
            | {"id", "version", "about_person_ref", "about_project_ref"},
        )
        old = self.store.add("rule", "旧", source="s")
        self.store.correct(old["id"], "新", source="s")
        self.store.withdraw_proposal("p1")
        self.assertEqual(
            {e["status"] for e in self.store.list(include_superseded=True)},
            set(model["entities"]["MemoryEntry"]["attributes"]["status"]["enum"]),
        )
        # 每个取值都要写明意思，智能体查定义时不用猜
        for name in ("kind", "status"):
            attribute = declared["attributes"][name]
            self.assertEqual(set(attribute["meanings"]), set(attribute["enum"]))
        self.assertEqual(set(declared["attributes"]["kind"]["enum"]), set(KINDS))

    def test_correct_inherits_or_relinks(self):
        old = self.store.add("rule", "周报周五交", source="s", about_person=PERSON)
        inherited = self.store.correct(old["id"], "周报周四交", source="s")
        self.assertEqual(inherited["about_person"], PERSON)
        relinked = self.store.correct(inherited["id"], "周报周四 17 点交", source="s",
                                      about_project_ref="Example Project")
        self.assertEqual(relinked["about_person"], PERSON)
        self.assertEqual(relinked["about_project"], PROJECT)

    def test_recall_by_person_and_project_active_only(self):
        self.store.add("fact", "关于人的事实", source="s", about_person=PERSON)
        old = self.store.add("rule", "旧规则", source="s", about_person=PERSON)
        self.store.correct(old["id"], "新规则", source="s")
        self.store.add("fact", "关于项目的事实", source="s", about_project=PROJECT)
        by_person = self.store.recall(about_person=PERSON)
        self.assertEqual(
            sorted(e["content"] for e in by_person["entries"]),
            ["关于人的事实", "新规则"],
        )
        self.assertEqual(by_person["withheld_count"], 0)
        with_history = self.store.recall(about_person=PERSON, include_superseded=True)
        self.assertEqual(len(with_history["entries"]), 3)
        by_project = self.store.recall(about_project=PROJECT)
        self.assertEqual([e["content"] for e in by_project["entries"]], ["关于项目的事实"])

    def test_recall_sensitive_group_withheld_count_only(self):
        self.store.add("fact", "敏感群里的项目事实", source="s",
                       about_project=PROJECT, source_group="g-secret")
        self.store.add("fact", "普通群的项目事实", source="s",
                       about_project=PROJECT, source_group="g1")
        result = self.store.recall(about_project=PROJECT,
                                   for_group="g1", policy=make_policy())
        self.assertEqual([e["content"] for e in result["entries"]], ["普通群的项目事实"])
        self.assertEqual(result["withheld_count"], 1)
        # 同群查询不扣留
        same = self.store.recall(about_project=PROJECT,
                                 for_group="g-secret", policy=make_policy())
        self.assertEqual(same["withheld_count"], 1)  # g1 来源也不能进敏感群
        self.assertEqual([e["content"] for e in same["entries"]], ["敏感群里的项目事实"])

    def test_old_version_withheld_after_moved_to_sensitive_group(self):
        v1 = self.store.add("rule", "v1", source="s", about_person=PERSON)
        v2 = self.store.add("rule", "v2", source="s", supersedes=v1["id"])
        self.store.add("rule", "v3", source="s", supersedes=v2["id"],
                       source_group="g-secret")
        policy = make_policy()
        result = self.store.recall(about_person=PERSON, include_superseded=True,
                                   for_group="g1", policy=policy)
        self.assertEqual(result, {"entries": [], "withheld_count": 3})
        chain = self.store.history(v1["id"])
        self.assertEqual(self.store.split_for_group(chain, "g1", policy), ([], 3))
        self.assertEqual(self.store.split_for_group(chain, "g-secret", policy), (chain, 0))

    def test_recall_requires_group_and_policy_together(self):
        with self.assertRaises(ValueError):
            self.store.recall(about_person=PERSON, for_group="g1")
        with self.assertRaises(ValueError):
            self.store.recall(about_person=PERSON, policy=make_policy())

    def test_cli_history_applies_group_isolation(self):
        old = self.store.add("rule", "旧机密", source="s")
        new = self.store.add("rule", "新机密", source="s", supersedes=old["id"],
                             source_group="g-secret")
        store = SimpleNamespace(
            memory=self.store,
            load_onboarding=lambda: SimpleNamespace(profile=make_policy().profile),
        )
        for group, shown in (("g1", False), ("g-secret", True)):
            args = build_parser().parse_args(
                ["memory", "list", "--history", new["id"], "--group", group])
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(args.func(store, args), 0)
            self.assertEqual("机密" in out.getvalue(), shown)
            self.assertEqual("另有 2 条" in out.getvalue(), not shown)

    def test_broken_alias_file_only_blocks_raw_refs(self):
        alias_file = Path(self.tmp.name) / "aliases.json"
        for bad in ("{bad", "[]", '{"aliases": {"某部门": "urn:onto:core:Org:1"}}',
                    '{"aliases": {"某人": null}}'):
            alias_file.write_text(bad, encoding="utf-8")
            store = MemoryStore(self.path, alias_file=alias_file)
            store.add("fact", "不带关联", source="s")
            store.add("fact", "直接给编号", source="s", about_person=PERSON)
            count = len(store.list())
            with self.assertRaisesRegex(ValueError, "别名表"):
                store.add("fact", "按原文关联", source="s", about_person_ref="某人")
            self.assertEqual(len(store.list()), count)

    def test_recall_follows_merged_ids(self):
        """注册表把旧编号合并进新编号后，两边的记忆都查得到，存的编号不变。"""
        old = "urn:onto:core:Person:example-002"
        self.store.add("fact", "合并前", source="s", about_person=old)
        self.store.add("fact", "合并后", source="s", about_person=PERSON)
        self.assertEqual(len(self.store.recall(about_person=PERSON)["entries"]), 1)
        merged = MemoryStore(self.path, aliases={**ALIASES, old: PERSON})
        for urn in (old, PERSON):
            entries = merged.recall(about_person=urn)["entries"]
            self.assertEqual([e["about_person"] for e in entries], [old, PERSON])
        alias_file = Path(self.tmp.name) / "aliases.json"
        alias_file.write_text("{bad", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "别名表"):
            MemoryStore(self.path, alias_file=alias_file).recall(about_person=PERSON)

    def test_private_alias_table_in_data_dir_wins(self):
        data = Path(self.tmp.name) / "data"
        data.mkdir()
        self.assertIsNone(Store(data).memory._resolver().resolve("chat-aaa", "Person"))
        (data / "aliases.json").write_text(
            json.dumps({"aliases": {"chat-aaa": PERSON}}), encoding="utf-8")
        entry = Store(data).memory.add("fact", "c", source="s", about_person_ref="chat-aaa")
        self.assertEqual(entry["about_person"], PERSON)

    def test_history_chain_oldest_to_newest(self):
        v1 = self.store.add("rule", "v1", source="s", about_person=PERSON)
        v2 = self.store.correct(v1["id"], "v2", source="s")
        v3 = self.store.correct(v2["id"], "v3", source="s")
        chain = self.store.history(entry_urn(v2))
        self.assertEqual([e["id"] for e in chain], [v1["id"], v2["id"], v3["id"]])
        self.assertEqual([e["version"] for e in chain], [1, 2, 3])
        self.assertEqual(chain[0]["status"], "superseded")
        self.assertEqual(chain[-1]["status"], "active")

    def test_three_probes_real_code_path(self):
        """ontology/probes.json 三问，全部走真实代码路径。"""
        # 探针 1：某人 active 记忆，superseded 除非要历史否则不出现
        self.store.add("fact", "探针事实", source="群公告", about_person=PERSON)
        old = self.store.add("rule", "探针旧规则", source="王经理", about_person=PERSON)
        new = self.store.correct(old["id"], "探针新规则", source="王经理纠正")
        probe1 = self.store.recall(about_person=PERSON)
        contents = [e["content"] for e in probe1["entries"]]
        self.assertIn("探针事实", contents)
        self.assertIn("探针新规则", contents)
        self.assertNotIn("探针旧规则", contents)
        self.assertTrue(all(e["status"] == "active" for e in probe1["entries"]))

        # 探针 2：项目记忆中敏感群来源对其他群只报数量不露内容
        self.store.add("fact", "敏感来源", source="s",
                       about_project=PROJECT, source_group="g-secret")
        probe2 = self.store.recall(about_project=PROJECT,
                                   for_group="g1", policy=make_policy())
        self.assertEqual(probe2["withheld_count"], 1)
        self.assertNotIn("敏感来源", [e["content"] for e in probe2["entries"]])

        # 探针 3：纠正链完整、版本齐、什么都不删
        probe3 = self.store.history(f"urn:onto:coworker:MemoryEntry:{new['id']}")
        self.assertEqual([e["content"] for e in probe3], ["探针旧规则", "探针新规则"])

    def test_acceptance_sample_and_answers_match_the_code(self):
        """验收门（ontology-core 的 accept.py）查的虚构样本就是代码写出的样子，
        probes.json 的标准答案与 recall / history 一致。

        改了存储字段后更新样本：UPDATE_FIXTURES=1 跑本测试。"""
        root = Path(__file__).resolve().parent
        sample = root / "fixtures" / "ontology_memory" / "memory.json"
        ids = [SimpleNamespace(hex=f"example-{n:03}") for n in range(1, 6)]
        with mock.patch("open_ai_coworker.memory.uuid.uuid4", side_effect=ids), \
                mock.patch("open_ai_coworker.memory.utc_now_iso",
                           return_value="2026-12-01T00:00:00Z"):
            old = self.store.add("rule", "周报周五交", source="示例主管",
                                 about_person_ref="Example Person")
            new = self.store.correct(old["id"], "周报周四交", source="示例主管纠正")
            self.store.add("fact", "负责示例项目排期", source="示例群公告",
                           source_group="g1", about_person=PERSON)
            self.store.add("fact", "示例项目的敏感事实", source="示例群消息",
                           source_group="g-secret", about_project=PROJECT)
            self.store.add("fact", "示例项目的普通事实", source="示例群消息",
                           source_group="g1", about_project=PROJECT)
        if os.environ.get("UPDATE_FIXTURES"):
            sample.write_text(self.path.read_text(encoding="utf-8"), encoding="utf-8")
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")),
                         json.loads(sample.read_text(encoding="utf-8")))

        probes = json.loads((root.parent / "ontology" / "probes.json")
                            .read_text(encoding="utf-8"))["probes"]
        by_person, withheld, history = [probe["answer"] for probe in probes]
        self.assertEqual(
            sorted(by_person),
            sorted(entry_urn(e) for e in self.store.recall(about_person=PERSON)["entries"]))
        self.assertEqual(withheld, self.store.recall(
            about_project=PROJECT, for_group="g1", policy=make_policy())["withheld_count"])
        self.assertEqual(history, [entry_urn(e) for e in reversed(self.store.history(new["id"]))])


if __name__ == "__main__":
    unittest.main()
