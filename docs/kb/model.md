# 模型接入与自动起草

- 需求 ID：`model`
- 当前状态：方案设计，未实现

<!-- kb:manual:start -->
需求出处：docs/MODEL-DESIGN.md。被 @ 后起草回复并自动送审；模型无工具、只能写草稿；外发须在档案授权并经入职审批。实现时在本页补代码与测试。
<!-- kb:manual:end -->

<!-- kb:generated:start -->
### 代码模块与关键符号（生成）

- `src/open_ai_coworker/inbox.py` — 收件箱：白名单群消息追加落盘 inbox.jsonl，按 message_id 去重。
  - 类 `Inbox`：`append(self, message)`
- `src/open_ai_coworker/memory.py` — 团队记忆存储（JSON 文件）。
  - 类 `MemoryStore`：`add(self, kind, content, source, supersedes, source_group)`, `correct(self, entry_id, new_content, source)`, `list(self, kind, include_superseded)`, `list_for_group(self, group_id, policy, kind)`
- `src/open_ai_coworker/drafts.py` — 回复草稿队列：AI 只起草，人工 approve 后才标记 sendable。
  - 类 `DraftQueue`：`add(self, content, group_id, created_by)`, `approve(self, draft_id, actor, **identity)`, `reject(self, draft_id, actor, **identity)`, `revoke_approvals(self, actor)`, `get(self, draft_id)`, `mark_sent(self, draft_id, actor, detail, **identity)`, `list(self, status)`
  - 函数 `send_draft(queue, draft_id, adapter, authorize, actor, **identity)`
- `src/open_ai_coworker/approvals.py` — 卡片审批：入职两道审批与草稿审批的请求创建和裁决（方案见 docs/AUTH-DESIGN.md）。
  - 类 `_Stale`
  - 类 `Ticket`
  - 类 `Outcome`：`approved(self)`
  - 类 `Approvals`：`list(self)`, `create_draft(self, draft_id, actor)`, `create_onboarding(self, actor)`, `void(self, request_id)`, `decide(self, request_id, decision, open_id, event_id)`

### 需求文档（生成）

- [`docs/MODEL-DESIGN.md`](../../docs/MODEL-DESIGN.md) — 模型接入方案（设计稿，未实现）

### 对应测试（生成）

- （暂无直接测试，状态见上）

### 最小完备上下文清单（生成）

改本需求前只需读：

- `docs/MODEL-DESIGN.md`
- `src/open_ai_coworker/inbox.py`
- `src/open_ai_coworker/memory.py`
- `src/open_ai_coworker/drafts.py`
- `src/open_ai_coworker/approvals.py`
<!-- kb:generated:end -->
