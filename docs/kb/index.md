# 代码+需求知识库

按需求建页，每页只给最小完备上下文（需求出处、代码模块与关键符号、
对应测试、当前状态），方法参考
[req-code-kb](https://github.com/zhanglunet/req-code-kb)（MIT，
按需求建代码知识库：一个需求只给最小完备上下文）。

## 开发流程

1. 改代码/需求前，先查对应需求页的最小上下文清单，只读清单内文件。
2. 改完跑 `python3 scripts/build_kb.py` 更新知识库，随 PR 一起提交；
   需求页人工区可手改，生成区勿手改。
3. CI 跑 `build_kb.py --check` + unittest + 脱敏检查：改了代码/文档
   没同步知识库，PR 就红。「随仓更新」靠 CI 门禁保证，
   没有独立实时同步服务。

## 需求页

| 需求 | 状态 | 页 |
|---|---|---|
| 档案与入职审批 | 已实现 | [identity-onboarding.md](identity-onboarding.md) |
| 权限边界 | 已实现 | [permissions.md](permissions.md) |
| 团队记忆 | 已实现（v1） | [memory.md](memory.md) |
| 草稿门与飞书接入 | 已实现（基本流程已在真实飞书走通，未全面验收） | [drafts-feishu.md](drafts-feishu.md) |
| 模型接入与自动起草 | 已实现、默认关闭（自动起草、定时任务、巡检、读文档等基本流程已在真实飞书走通，未全面验收） | [model.md](model.md) |
| IM 抽象与微信研究 | 飞书已实现；微信为研究结论（不接入） | [im-wechat.md](im-wechat.md) |
| 与任务网/AgentNet 结合 | 领单客户端+模拟服务端已实现，未联调 | [tasknet-agentnet.md](tasknet-agentnet.md) |
| 技能层（引用 Superpowers / livepowers） | 引用已落地；装配工具二期 | [skills.md](skills.md) |
| 导出、导入积累的内容 | 已实现，未在真实飞书验收 | [portability.md](portability.md) |
| 上手指南与岗位示例 | 已写好；示例能导入，回答效果未用真实模型验证 | [guide.md](guide.md) |
| 审计与 CLI | 已实现 | [audit-cli.md](audit-cli.md) |
| 只读后台 | 第一批五页已实现，未经真实租户和反向代理验收 | [web-console.md](web-console.md) |
| 脱敏、知识库与开发日志 | 已实现 | [public-safe-kb.md](public-safe-kb.md) |

- [code-index.md](code-index.md)：全仓代码/文档/测试索引（生成）
- [context.jsonl](context.jsonl)：机器可读最小上下文清单（每行一条需求）

## 与开发日志的分工

知识库是**需求页**（按主题、随代码更新）；
[开发日志](../devlog/README.md) 是**时间线**（每天一篇、可公开发布）。
日志不进 context.jsonl，避免污染最小上下文。
