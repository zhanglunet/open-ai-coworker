# 与任务网/AgentNet 结合

- 需求 ID：`tasknet-agentnet`
- 当前状态：架构设计，未接通

<!-- kb:manual:start -->
需求出处：docs/TASKNET-AGENTNET.md。三层分工（目录/派单验收/执行）、公网实例出站领单桥、L1/L2 与草稿门复用、数据分级。本期只有架构与能力卡片示例，未实现领单客户端；二期实现时在本页补代码与测试。
<!-- kb:manual:end -->

<!-- kb:generated:start -->
### 代码模块与关键符号（生成）

- `src/open_ai_coworker/permissions.py` — 权限判定：群白名单、敏感群隔离、写操作审批、scope 检查。
  - 类 `Decision`
  - 类 `PermissionPolicy`：`has_scope(self, scope)`, `can_read_group(self, group_id)`, `is_sensitive_group(self, group_id)`, `can_use_memory_across_groups(self, source_group, target_group)`, `check_write(self, action, scope)`
  - 函数 `authorize_group_action(onboarding, group_id, scope)`
  - 函数 `authorize_model_use(onboarding, group_id, host, model)`
- `src/open_ai_coworker/drafts.py` — 回复草稿队列：AI 只起草，人工 approve 后才标记 sendable。
  - 类 `DraftQueue`：`add(self, content, group_id, created_by, allow_mentions, reply_to, question)`, `approve(self, draft_id, actor, **identity)`, `reject(self, draft_id, actor, **identity)`, `revoke_approvals(self, actor)`, `get(self, draft_id)`, `find_reply(self, message_id)`, `mark_sent(self, draft_id, actor, detail, **identity)`, `list(self, status)`
  - 函数 `send_draft(queue, draft_id, adapter, authorize, actor, **identity)`
- `src/open_ai_coworker/audit.py` — Append-only JSONL 审计日志：每行一条事件，只追加不修改。
  - 类 `AuditLog`：`append(self, actor, action, target, detail, via, auth, actor_id, request_id, event_id)`, `tail(self, n)`, `all(self)`
  - 函数 `utc_now_iso()`

### 需求文档（生成）

- [`docs/TASKNET-AGENTNET.md`](../../docs/TASKNET-AGENTNET.md) — 与任务网 / AgentNet 结合（架构设计，未接通）
- [`docs/DEPLOYMENT-MODES.md`](../../docs/DEPLOYMENT-MODES.md) — 双部署模式：一套代码，公网 / 内网两种部署（设计，未实现）
- [`docs/agent-card.example.json`](../../docs/agent-card.example.json) — docs/agent-card.example.json

### 对应测试（生成）

- （暂无直接测试，状态见上）

### 最小完备上下文清单（生成）

改本需求前只需读：

- `docs/TASKNET-AGENTNET.md`
- `docs/DEPLOYMENT-MODES.md`
- `docs/agent-card.example.json`
- `src/open_ai_coworker/permissions.py`
- `src/open_ai_coworker/drafts.py`
- `src/open_ai_coworker/audit.py`
<!-- kb:generated:end -->
