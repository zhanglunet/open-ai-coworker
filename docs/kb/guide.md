# 上手指南与岗位示例

- 需求 ID：`guide`
- 当前状态：已写好；示例能导入，回答效果未用真实模型验证

<!-- kb:manual:start -->
需求出处：issue 93。给不写代码的人看，不放实现细节。改了群里的固定说法、授权规则、外发内容或限额时，要同步改 docs/GUIDE.md；某项功能在真实飞书验过后，去掉文中的「未验」。岗位示例是 import 能读的内容包，内容全部虚构，单测会真的导入一遍；新增示例要在指南里链接。
<!-- kb:manual:end -->

<!-- kb:generated:start -->
### 代码模块与关键符号（生成）

- `src/open_ai_coworker/bundle.py` — 内容包：导出和导入共用的 Markdown 格式（说明见 docs/PORTABILITY.md，空白模板见 docs/import-template.md）。
  - 函数 `clean(text)`
  - 函数 `days_text(days)`
  - 函数 `render(items)`
  - 函数 `parse(text)`
  - 函数 `texts(item)`
  - 函数 `secret_like(text)`
- `src/open_ai_coworker/abilities.py` — 功能清单：按本群现在的授权和服务的启动选项，列出能用什么、怎么用、哪些没开通（见 drafting）。
  - 类 `Service`
  - 类 `Ability`
  - 函数 `abilities(onboarding, group_id, host, model, images, service)`
  - 函数 `sources(onboarding, group_id, host, model)`
  - 函数 `render(items, refer_to)`

### 需求文档（生成）

- [`docs/GUIDE.md`](../../docs/GUIDE.md) — 上手指南：它能做什么，怎么用，怎么教
- [`docs/examples/team-assistant.md`](../../docs/examples/team-assistant.md) — AI 同事内容包（格式 1）
- [`docs/examples/internal-helpdesk.md`](../../docs/examples/internal-helpdesk.md) — AI 同事内容包（格式 1）
- [`docs/examples/project-followup.md`](../../docs/examples/project-followup.md) — AI 同事内容包（格式 1）

### 对应测试（生成）

- `tests/test_guide.py`：`GuideTest`, `ExampleTest`

### 最小完备上下文清单（生成）

改本需求前只需读：

- `docs/GUIDE.md`
- `docs/examples/team-assistant.md`
- `docs/examples/internal-helpdesk.md`
- `docs/examples/project-followup.md`
- `src/open_ai_coworker/bundle.py`
- `src/open_ai_coworker/abilities.py`
- `tests/test_guide.py`
<!-- kb:generated:end -->
