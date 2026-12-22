# 团队记忆

- 需求 ID：`memory`
- 当前状态：已实现（v1）

<!-- kb:manual:start -->
需求出处：PRD 第一期范围第 4 条。rule/skill/fact 三类，纠正 supersede 不删旧。skill 类条目是技能沉淀入口，流程见 docs/SKILLS.md。
<!-- kb:manual:end -->

<!-- kb:generated:start -->
### 代码模块与关键符号（生成）

- `src/open_ai_coworker/memory.py` — 团队记忆存储（JSON 文件）。
  - 类 `MemoryStore`：`add(self, kind, content, source, supersedes)`, `correct(self, entry_id, new_content, source)`, `list(self, kind, include_superseded)`

### 需求文档（生成）

- [`docs/PRD.md`](../../docs/PRD.md) — PRD · Open AI Coworker 第一期（MVP）
- [`docs/SKILLS.md`](../../docs/SKILLS.md) — 技能层：引用 Superpowers 与 livepowers

### 对应测试（生成）

- `tests/test_open_ai_coworker.py`：`ProfileTest`, `OnboardingTest`, `PermissionsTest`, `MemoryTest`, `DraftsTest`, `AuditTest`, `CliSmokeTest`

### 最小完备上下文清单（生成）

改本需求前只需读：

- `docs/PRD.md`
- `docs/SKILLS.md`
- `src/open_ai_coworker/memory.py`
- `tests/test_open_ai_coworker.py`
<!-- kb:generated:end -->
