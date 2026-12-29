# 只读后台

- 需求 ID：`web-console`
- 当前状态：第一批五页已实现，未经真实租户和反向代理验收

<!-- kb:manual:start -->
需求出处：docs/WEB-DESIGN.md。直属上级和管理员用浏览器查看总览、待处理、活动记录、用量、权限和群；只能看，批准和授权不在网页上做。独立进程、只监听本机、不写数据目录、不持有密钥。改动时注意：新的正文字段先决定能不能显示（web_data.hidden_draft / hidden_group），文字一律经 web_pages.tag 转义。
<!-- kb:manual:end -->

<!-- kb:generated:start -->
### 代码模块与关键符号（生成）

- `src/open_ai_coworker/web.py` — 只读后台的网页服务，见 docs/WEB-DESIGN.md。
  - 类 `Session`
  - 类 `Sessions`：`login(self, code)`, `get(self, token)`, `logout(self, token)`
  - 类 `Server`
  - 函数 `check_host(host)`
  - 函数 `check_public_url(url)`
  - 函数 `make_server(store, host, port, public_url, clock)`
  - 函数 `serve(store, host, port, public_url)`
- `src/open_ai_coworker/web_login.py` — 后台登录码：谁能进只读后台，见 docs/WEB-DESIGN.md。
  - 类 `LoginCodes`：`issue(self, actor, person_id, message_id, via, auth)`, `find(self, text)`
  - 类 `ChatNames`：`load(self)`, `refresh(self, chats, wanted)`
  - 函数 `is_login_command(text)`
  - 函数 `supervisor_for_login(coworker, approvals)`
- `src/open_ai_coworker/web_data.py` — 后台各页要显示的内容：从状态文件汇总，决定哪些正文不能显示。见 docs/WEB-DESIGN.md。
  - 类 `Waiting`
  - 类 `Activity`
  - 类 `View`：`group(self, group_id)`, `groups(self, group_ids)`, `person(self, person_id, open_id)`, `requester(self, item)`, `hidden_group(self, group_id)`, `hidden_draft(self, draft)`, `waiting(self)`, `activities(self, days)`, `day_start(self, days_ago)`, `answered(self, days)`, `failed_today(self)`, `last_activity(self)`, `limits(self)`, `usage_rows(self, by, days)`
  - 函数 `scrub(text)`
  - 函数 `timestamp(text)`
- `src/open_ai_coworker/web_pages.py` — 后台的五个页面和登录页，服务端拼出 HTML，不用脚本。见 docs/WEB-DESIGN.md。
  - 类 `Html`
  - 函数 `join(*children)`
  - 函数 `tag(*children, **attrs)`
  - 函数 `document(title, body)`
  - 函数 `login_page(error)`
  - 函数 `message_page(title, text)`
  - 函数 `overview(view, params)`
  - 函数 `pending(view, params)`
  - 函数 `activity(view, params)`
  - 函数 `usage(view, params)`
  - 函数 `access(view, params)`
  - 函数 `render(view, path, params, name)`

### 需求文档（生成）

- [`docs/WEB-DESIGN.md`](../../docs/WEB-DESIGN.md) — 只读后台

### 对应测试（生成）

- `tests/test_web.py`：`LoginCodesTest`, `PrivateCommandTest`, `LoginTest`, `RequestTest`, `SettingsTest`, `ContentTest`, `NumbersTest`

### 最小完备上下文清单（生成）

改本需求前只需读：

- `docs/WEB-DESIGN.md`
- `src/open_ai_coworker/web.py`
- `src/open_ai_coworker/web_login.py`
- `src/open_ai_coworker/web_data.py`
- `src/open_ai_coworker/web_pages.py`
- `tests/test_web.py`
<!-- kb:generated:end -->
