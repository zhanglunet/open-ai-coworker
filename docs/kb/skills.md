# 技能层（引用 Superpowers / livepowers）

- 需求 ID：`skills`
- 当前状态：引用已落地；装配工具二期

<!-- kb:manual:start -->
需求出处：docs/SKILLS.md。本仓管身份治理，技能包引用 Superpowers（编码方法）与 livepowers（业务工作流），只链接不 vendor。装什么技能才声明什么 scope；记忆 skill 条目是沉淀入口。
<!-- kb:manual:end -->

<!-- kb:generated:start -->
### 代码模块与关键符号（生成）

- `src/open_ai_coworker/memory.py` — 团队记忆存储（JSON 文件）。
  - 类 `AliasResolver`：`from_file(cls, path)`, `resolve(self, ref, entity)`, `names(self, entity)`, `current(self, urn, entity)`
  - 类 `MemoryStore`：`add(self, kind, content, source, supersedes, source_group, about_person, about_project, about_person_ref, about_project_ref, proposal_id)`, `withdraw_proposal(self, proposal_id)`, `withdraw(self, entry_id)`, `correct(self, entry_id, new_content, source, about_person, about_project, about_person_ref, about_project_ref)`, `list(self, kind, include_superseded)`, `list_for_group(self, group_id, policy, kind)`, `split_for_group(self, entries, group_id, policy)`, `recall(self, about_person, about_project, kind, include_superseded, for_group, policy)`, `person_names(self)`, `history(self, entry_id)`, `link_rate(self)`
  - 函数 `validate_link_urn(urn, entity)`
  - 函数 `entry_urn(entry)`
- `src/open_ai_coworker/profile.py` — AI 同事档案：组织身份（姓名/部门/直属上级）与权限边界声明。
  - 类 `CoworkerProfile`：`sensitive_model_groups(self)`, `memory_peers(self, group_id)`, `to_dict(self)`, `from_dict(cls, data)`

### 需求文档（生成）

- [`docs/SKILLS.md`](../../docs/SKILLS.md) — 技能层：引用 Superpowers 与 livepowers

### 对应测试（生成）

- （暂无直接测试，状态见上）

### 最小完备上下文清单（生成）

改本需求前只需读：

- `docs/SKILLS.md`
- `src/open_ai_coworker/memory.py`
- `src/open_ai_coworker/profile.py`
<!-- kb:generated:end -->
