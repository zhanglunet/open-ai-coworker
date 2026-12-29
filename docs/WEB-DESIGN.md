# 只读后台

> 状态：第一批五个页面已实现。2026-12-29 经 SSH 转发在真实数据上打开过，数字对得上，私聊提问没有露出正文；
> **敏感群、会议等的隐藏和反向代理没有验过**，逐项见 [FEISHU.md](FEISHU.md#真机验收清单)。

直属上级和管理员用浏览器看 AI 同事在做什么：答了多少、什么在等人、额度用了多少、每个群能做什么。后台只能看，不能批准、
不能授权、不能改设置；批准仍在飞书卡片上，授权仍用 `handover` 并重新走两道入职审批。

## 五个页面

| 页面 | 看什么 |
|---|---|
| 总览 | 今天回答数、在等人的事、今天没有成功的、用得最多的一项上限、需要留意的事、最近 7 天回答数 |
| 待处理 | 草稿、记忆、做法、工作要求、导入、写资料、任务、会议、代拟审批单和入职审批，各在等谁、卡片还剩多久 |
| 活动记录 | 按时间、群、类型、结果筛选；点开看从提问到批准、发出的每一步 |
| 用量 | 各项上限用了多少；按用途、群、模型、日期看次数、token 和金额 |
| 权限和群 | 群和能力的对照表、互通记忆的群、登记的资料、飞书审批、邮箱、审批人、模型 |

- 总览写的是「最近一次活动」，不写「运行正常」：现有数据没有记录服务是否在运行。
- 没有成功的提问来自 `jobs.json`，只保留 7 天；更早的活动只有草稿和各类提议。
- 数字和 `model usage`、`draft list` 用同一份数据和同一套统计。

## 怎么启动和登录

```bash
# 在服务器上启动，只监听本机
python3 -m open_ai_coworker --data-dir /var/lib/coworker web serve --port 8090

# 管理员：后台启动之后，在服务器上生成登录码
python3 -m open_ai_coworker --data-dir /var/lib/coworker web login-code --by admin
```

直属上级在飞书私聊机器人，说「后台登录」，会收到登录码；其他人说这句话和平时一样，不会收到登录码。须同时满足：

- 收飞书消息的服务正在运行，并且已更新到有这项功能的版本；
- 已启用飞书认证（`auth set feishu`），说话的飞书账号就是档案固定的那位直属上级。`local` 模式下只有管理员能登录。

登录码随机生成，5 分钟有效，只能用一次，数据文件 `web_codes.json` 里只存哈希，生成时记审计 `web.login_code`。登录后 8 小时
有效；换了上级、停用这个人、重启后台，会话立即失效。登录成功和失败写在后台进程自己的日志里。

发登录码时会顺便把白名单里的群名存进 `chat_names.json`，因为后台没有飞书凭据，查不到群名。没存过的显示群 ID。
管理员的命令要设了 `FEISHU_APP_ID` 和 `FEISHU_APP_SECRET` 才会更新群名，没设也能生成登录码。

## 哪些内容不显示

页面上不出现密钥、`open_id` 和配对码，下面这些只显示发生过什么，不显示正文：

| 内容 | 显示 | 不显示 |
|---|---|---|
| 私聊提问 | 提问人、时间、可用的群、读了哪些资料 | 问题、回答、失败原因 |
| 私聊里查邮件、拟回信 | 提出人、时间、成没成功 | 要求、邮件、拟好的回信、失败原因 |
| 用到了限定谁能问的资料 | 资料名、提问人（有记录时） | 问题、回答 |
| 敏感群 | 时间和结果 | 原话、回答、要记住的内容、任务标题 |
| 代拟审批单、审批预审 | 种类和结果 | 申请人、单子内容、意见 |
| 会议 | 编号、提出人、结果 | 主题、参会人、时间 |
| 写资料 | 资料名、提出人、结果 | 要写的内容 |

拿不准的按不能显示处理：资料已撤回登记、群已移出白名单时，相关正文也不显示；回答用到了别的群的记忆时，那些群也都能显示才显示。

**普通群的问题和回答会显示**，所以能登录后台的人能看到各个群的问答，包括他不在的群。

## 安全

- **独立进程，只读数据目录**：不加锁、不建文件、不改权限；「登录码已用」和会话都在内存里。重启后不知道启动前发的码用没用过，
  一律不认，重新要一个即可。
- **不持有密钥**：不需要飞书凭据和模型密钥，不要把密钥文件交给它。
- **只监听本机地址**，填别的会拒绝启动。
- **只接受读取请求**，登录和退出除外；这两个请求核对 `Origin`，所有请求核对 `Host`。
- **登录凭据**：Cookie 带 `HttpOnly` 和 `SameSite=Strict`，经 HTTPS 访问时带 `Secure`。
- **页面不含脚本**，内容安全策略也禁止脚本；所有文字都转义，群消息里的网页代码只显示成文字。

能登录服务器读数据目录的人本来就能看到全部内容，后台挡不住他们。

## 部署

用和飞书服务相同的系统账号，另起一个 systemd 服务。用量上限和单价的环境变量（`COWORKER_MODEL_*_LIMIT`、
`COWORKER_MODEL_ALERT_PERCENT`、`COWORKER_MODEL_GROUP_LIMITS`、`COWORKER_MODEL_PRICES`）要和飞书服务一致，否则显示的
上限不对：把它们单独放在 `/etc/coworker/limits.env`，两个服务都读；密钥留在原来的文件，只给飞书服务。

```ini
[Service]
User=coworker
WorkingDirectory=/opt/open-ai-coworker
Environment=PYTHONPATH=src PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
EnvironmentFile=/etc/coworker/limits.env
ExecStart=/usr/bin/python3 -m open_ai_coworker --data-dir /var/lib/coworker web serve --public-url https://coworker.example.com
ReadOnlyPaths=/var/lib/coworker
Restart=always
RestartSec=30
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
```

上面是系统级服务的写法。改用**用户级服务**（`systemctl --user`）时，要去掉 `User=`，`WantedBy=` 改为 `default.target`。
这时 `ProtectSystem`、`ProtectHome`、`PrivateTmp`、`ReadOnlyPaths` 这些隔离要靠非特权用户命名空间；服务器限制了它
（如 Ubuntu 的 `kernel.apparmor_restrict_unprivileged_userns=1`）时，**设置可能写了也不生效，而服务照样启动**，
在一台服务器上遇到过。请在部署后实际核对，例如看后台进程能不能写数据目录。不生效时，后台能读写运行账号的所有文件，包括放密钥的文件；要隔离，
请管理员改成系统级服务。为此关掉整台服务器的这项限制不值得。

从别的电脑访问有两种办法：

- **SSH 转发**，不用开端口：`ssh -L 8090:127.0.0.1:8090 服务器`，再打开 `http://127.0.0.1:8090`。两边端口要一样。
- **内网 HTTPS 反向代理**：转发到 `127.0.0.1:8090`，原样传递 `Host` 和 `Origin`，并用 `--public-url` 写明对外网址。

不支持直接开放到公网：登录只靠一次性登录码，没有接企业统一登录。

## 试看

用虚构数据在本机看效果，不需要飞书和模型：

```bash
python3 tests/web_samples.py /tmp/coworker-demo
PYTHONPATH=src python3 -m open_ai_coworker --data-dir /tmp/coworker-demo web serve
PYTHONPATH=src python3 -m open_ai_coworker --data-dir /tmp/coworker-demo web login-code --by admin  # 另开一个终端
```

## 之后

- 第二批：记忆和做法、工作要求、定时任务、审计日志、人员名册的查看页，多个数据目录汇总。
- 不做：在网页上批准草稿或入职、加授权、改群白名单、插件市场、网页聊天、新建 AI 同事。
