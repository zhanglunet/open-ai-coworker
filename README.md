# Open AI Coworker · 开源 AI 同事

给团队智能体一个**组织身份**：姓名、部门、直属上级、入职审批、独立权限边界、团队记忆、审计留痕。开源、自托管、零第三方依赖（纯 Python 3.11+ 标准库）。

## 与豆包「AI 同事」的差异

字节豆包「AI 同事」把智能体做成飞书通讯录里的正式成员——独立账号、工牌、部门与直属上级、两道入职审批、独立权限、全程审计。本项目对标这套语义，但走另一条路：

| | 豆包 AI 同事 | Open AI Coworker |
|---|---|---|
| 身份 | 飞书通讯录正式编制（平台特权） | 机器人身份模拟编制，档案与审批在自有系统 |
| 部署 | 字节云端 | **开源自托管，可进企业内网**（豆包版目前不支持内网） |
| 模型 | 豆包大模型 | BYO 模型（任意 OpenAI 兼容接口/开源权重，后续期接入） |
| 治理 | 平台权限与审计 | 自有权限策略 + append-only 审计日志，数据不出企业 |
| 价格 | 按席位/点数订阅 | MIT 开源，只付自己的模型与算力成本 |

一句话：**豆包有工牌，我们有档案、审批和审计**——编制模拟不了，但治理可以做得更透明。

## 架构六层

1. **身份层**（本期）：AI 同事档案——姓名/部门/直属上级/可协作范围；入职状态机 `draft → pending_supervisor → pending_department → active`，可停用，停用后恢复须重新审批。
2. **权限层**（本期）：群白名单、敏感群记忆隔离、写操作默认人工审批、scope 能力声明检查。
3. **记忆层**（本期 v1）：团队记忆（rule/skill/fact），带来源与版本；纠正时旧条目标记 superseded 不删除，可追溯可回滚。
4. **运行时**（后续期）：长程任务、例行/主动工作、沙箱执行——计划借 openclaw / hermes-agent 等开源发动机。
5. **连接层**（本期仅接口桩）：飞书/钉钉/企微/Slack 通道与业务系统（MCP 连接器）。`FeishuAdapter` 目前是桩，**未接通飞书**，接通位置已在代码中注明（lark-cli）。
6. **模型与计费**（后续期）：BYO 模型网关、点数额度、部门成本归集。

草稿队列贯穿各层：AI 只起草回复，人工 approve 后才标记 `sendable`；本期不真正发送。

## 快速开始

```bash
cd open-ai-coworker
export PYTHONPATH=src

# 1. 建档案（状态 draft）
python3 -m open_ai_coworker init --name 小同 --department 产品部 \
  --supervisor 张路 --groups g1,g-secret --sensitive-groups g-secret

# 2. 入职两道审批（上级审批须直属上级本人）
python3 -m open_ai_coworker onboard submit --actor admin
python3 -m open_ai_coworker onboard approve-supervisor --actor 张路
python3 -m open_ai_coworker onboard approve-department --actor 部门负责人

# 3. 团队记忆：被纠正的规则沉淀下来，全组受益
python3 -m open_ai_coworker memory add --kind rule \
  --content "周报周四 17 点前交" --source 张路纠正
python3 -m open_ai_coworker memory list

# 4. 回复草稿：AI 起草，人工确认
python3 -m open_ai_coworker draft add --group g1 --content "收到，明天给结论" --by 小同
python3 -m open_ai_coworker draft list
python3 -m open_ai_coworker draft approve <草稿ID> --by 张路

# 5. 审计留痕
python3 -m open_ai_coworker audit tail
```

数据默认存 `./.coworker/`（`coworker.json` / `memory.json` / `drafts.json` / `audit.jsonl`），可用 `--data-dir` 指定。

跑测试：

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

## MVP 范围与路线图

**第一期（本仓库现状）**：单同事试点——档案+上级+两道审批、群白名单与敏感群隔离、只读+起草回复人工确认、团队记忆 v1、审计日志。详见 [docs/PRD.md](docs/PRD.md)。

- **第二期**：接任务派单与验收（立案—质证—打回—归档）、接 1 个业务系统（MCP 连接器）、例行主动工作（晨报/催办/巡检）、用量计量与部门成本归集、飞书通道接通（lark-cli）。
- **第三期**：多同事分工（协调员+专业智能体）、技能沉淀与共享、定制工作台、钉钉/企微/Slack 通道、会中实时互动（视全双工模型成熟度）。

## 许可证

MIT，见 [LICENSE](LICENSE)。
