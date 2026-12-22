# PRD · Open AI Coworker 第一期（MVP）

## 背景与定位

对标字节豆包「AI 同事」：团队智能体的分水岭不是聊天能力，而是组织身份——独立档案、直属上级、入职审批、独立权限边界、团队记忆、审计留痕。开源版用机器人身份模拟编制，自托管、可进内网，治理透明。

## 第一期范围（单同事试点）

1. **档案与入职审批**
   - 档案字段：姓名、部门、直属上级、可协作同事、scopes（能力范围）、群白名单、敏感群。
   - 状态机：`draft → pending_supervisor → pending_department → active`；可 `suspended`；停用恢复回到 `draft` 重新审批。
   - 直属上级审批只能由档案中的直属上级本人执行；非法迁移抛错；每次迁移写审计。
2. **权限边界**
   - 群白名单：不在白名单的群不可读。
   - 敏感群隔离：敏感群沉淀的记忆不跨群使用，也不向敏感群注入其他群记忆。
   - 写操作默认需要人工审批；档案 scopes 含 `write:auto` 才免审批；未声明的 scope 直接拒绝。
3. **只读 + 起草回复，人工确认**
   - AI 只生成回复草稿入队（pending）；人工 approve 后标记 `sendable`，reject 后关闭；已裁决草稿不可再次裁决。
   - 本期**不真正发送到飞书**；`FeishuAdapter` 为接口桩（抛 `NotImplementedError`），注明后续接 lark-cli 的位置，且只发送 sendable 草稿。
4. **团队记忆 v1**
   - 条目：kind（rule/skill/fact）、content、source（谁纠正/来源）、created_at、version。
   - 纠正时新增新版本，旧条目标记 `superseded` 并保留（可追溯、可回滚）；已 superseded 的条目不能再次被替代。
   - 支持按 kind 查询，默认只看 active。
5. **审计日志**
   - Append-only JSONL：timestamp / actor / action / target / detail。
   - 覆盖建档案、入职迁移、记忆写入、草稿入队与裁决。
6. **CLI**：`init`、`onboard submit/approve-supervisor/approve-department/suspend/reinstate`、`memory add/list`、`draft add/list/approve/reject`、`audit tail`；数据目录默认 `./.coworker`，`--data-dir` 可指定。

技术约束：纯 Python 3.11+ 标准库，零第三方依赖；状态存 JSON/JSONL 文件。

## 非目标（第一期不做）

- 真正接通飞书/钉钉/企微（只留接口桩）。
- 模型调用与 Agent 运行时（长程任务、主动工作、沙箱）。
- 多同事分工、技能市场、定制工作台、会中实时互动。
- 用量计费与部门成本归集。
- Web UI（CLI 先行）。

## 验收标准

1. CLI 冒烟全流程可跑：init → submit → 两道审批 → active → memory add/list → draft add → approve → audit tail，输出可核对。
2. unittest 全绿，覆盖：状态机合法/非法迁移、上级审批身份校验、停用与重新审批、群白名单、敏感群隔离、写审批默认与 `write:auto`、未声明 scope 拒绝、记忆 supersede 保留旧条目、草稿审批流与防重复裁决、审计追加与 tail、飞书桩抛错。
3. 非法操作有明确报错且不改变状态（如 draft 直接部门审批、上级审批人不对、敏感群不在白名单）。
4. 文档如实标注未接通项（飞书接口桩），不宣称已接通。
