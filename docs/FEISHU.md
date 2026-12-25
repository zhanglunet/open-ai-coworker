# 飞书接入（第一期 MVP）

公网开源版口径：实例部署在你自己的公网服务器上，通过飞书开放平台
**企业自建应用**机器人收发消息。代码已实现并有 mock 单测覆盖，
**未经真实租户验收**——上线前请按文末清单在你的租户里真机走一遍。

## 1. 在飞书开放平台建应用

1. 打开飞书开放平台开发者后台，创建**企业自建应用**（不要选商店应用）。
2. 在应用能力里启用**机器人**。
3. 权限管理里开通（至少）：
   - `im:message`（获取与发送单聊、群组消息）；
   - `im:message:send_as_bot`（以应用的身份发消息）；
   - 收群消息：`im:message.group_at_msg:readonly`（只收 @ 机器人的）
     或 `im:message.group_msg:readonly`（收群里全部用户消息），二选一；
   - 收私聊（绑定审批人身份用）：`im:message.p2p_msg:readonly`；
   - 如需读群成员等信息，再按需开通对应只读权限，遵循最小权限。
4. 凭证与基础信息页拿到 App ID / App Secret（只放环境变量，见下）。
5. 创建版本并发布（企业自建应用需管理员审核通过后机器人才能进群）。

## 2. 配置环境变量

凭据只从环境变量读，绝不写进代码、配置文件或仓库：

```bash
export FEISHU_APP_ID=cli_xxxxxxxxxxxx        # 你的 App ID
export FEISHU_APP_SECRET=<在后台复制，不要提交进任何仓库>
export FEISHU_VERIFICATION_TOKEN=<事件订阅页的 Verification Token>
export FEISHU_ENCRYPT_KEY=<事件订阅页的 Encrypt Key，启用加密回调时才设>
```

## 3. 把机器人拉进群，拿到 chat_id

1. 在飞书群设置里添加机器人（选你刚发布的应用）。
2. 群的 `chat_id`（`oc_` 开头）获取方式任一：
   - 先启动下面的 webhook，在群里发一条消息，落盘的
     `inbox.jsonl` 里有 `chat_id`（仅限已在白名单的群；
     不在白名单时看服务日志打印的 `[ignored] oc_...`）；
   - 调开放平台「获取群列表」接口查。
3. 把 chat_id 写进 AI 同事档案的群白名单：
   `init --groups oc_xxx,oc_yyy`（敏感群另加 `--sensitive-groups`）。
   白名单外的群消息会被 webhook 直接忽略，草稿也只发往白名单群
   （草稿的 group 字段即 chat_id）。改白名单目前只能
   `init --force` 重建档案，之后须重新走入职审批。

### 有外部人员的群要标出来

群里有客户、供应商等公司以外的人时，另加 `--external-groups oc_xxx`
（须在白名单内，也可同时是敏感群）。程序不会自动识别，**漏标就按内部群处理**；
内部群后来拉进了外部人员，也要重建档案补标。标出后：

- 起草时只用**来源就是该群**的记忆。其他群的记忆、没标注来源群的通用记忆都
  不会发给模型，也就不会写进草稿。要让它在该群用某条信息，请确认可以公开后，
  用 `memory add --group <该群>` 单独加一条。
- 反过来，该群的记忆在其他非敏感的内部群仍可使用；不想这样就同时标为敏感群。
- 模型会被告知群里有外部人员，不谈内部安排、不承诺价格和日期。这只是提醒，
  模型未必照做，起作用的是上一条隔离和人工审批。
- 草稿的审批卡片第一行提醒「目标群有外部人员」；从该群提出的「记住……」也会
  提醒直属上级核实，且私聊提出人时不写上级姓名。
- 标记之前生成的草稿可能含内部信息，不能再批准或发送，须重新起草。

不防护的情况：标记前已归在该群名下的记忆、该群最近 24 小时的聊天记录照常使用，
标记前请用 `memory list --group <该群>` 看一遍；人工录入的草稿和定时任务要求
由写的人负责，程序只提醒、不检查内容。

按飞书开放平台的错误码说明，只有开启了「对外共享」能力的机器人才支持外部群。
本项目没有实际试过。

## 4. 事件订阅（接收消息）

服务器不方便开公网入口（如内网部署）时，改用[长连接](#12-长连接不需要公网入口)，跳过本节的
请求地址和第 9 节的加密回调。

1. 开放平台「事件与回调」→ 事件订阅，订阅
   `im.message.receive_v1`（接收消息）。
2. 请求地址填你公网实例的 HTTPS 回调地址，例如
   `https://coworker.example.com/feishu/webhook`。
   **飞书要求公网 HTTPS**：本机服务只监听 HTTP 端口，
   公网部署须在前面加 HTTPS 反向代理（如 Caddy / Nginx +
   Let's Encrypt 证书），把路径转发到本机端口。
3. 配置 Verification Token（与 `FEISHU_VERIFICATION_TOKEN` 一致），
   未配置时服务拒绝一切事件（fail-close）。先不设 Encrypt Key，
   用明文模式跑通验收；正式使用前再启用加密，见第 9 节。
4. 保存时飞书会发 `url_verification` challenge，服务会自动回应。

启动接收服务：

```bash
export PYTHONPATH=src
python3 -m open_ai_coworker feishu serve-webhook --port 8765
# 按档案 group_allowlist 接收；--groups oc_xxx 只能进一步缩小范围
```

只有入职审批通过（active）且 scopes 含 `read:group` 时才接收消息，
每次回调都按当前档案判定，停用后立即停止接收。

纯文本和富文本消息都会存下文字，富文本去掉加粗等样式，一段一行；@ 它提问、
「记住……」和私聊指令两种都能用。图片、文件、卡片等只记下收到过，不读内容；
富文本里夹着的图片标成「（图片）」。

白名单群消息追加落盘到数据目录 `inbox.jsonl`，飞书重复推送的
同一条消息按 `message_id` 去重。记录里的 `reply_to` 是它直接回复的那条消息的 ID，
`sender_type` 是发送者类型（如 `user`）；只用于群内巡检（见 [MODEL-DESIGN.md](MODEL-DESIGN.md#群内巡检)），不用于起草。
旧记录没有这两项，不会补上。
加 `--auto-draft` 后，群里 @ 机器人的问题会自动起草并发审批卡片，批准后
回复原消息；默认关闭，启用方法见 [MODEL-DESIGN.md](MODEL-DESIGN.md)。获授权的群可以
[不逐条审批、直接回复](MODEL-DESIGN.md#直接回复按群授权不逐条审批)。

## 5. 发送（过草稿门）

AI 只起草，人工批准后才发送（获准直接回复的群里，回答提问除外）：

```bash
python3 -m open_ai_coworker draft add --group oc_xxx --content "收到，明天给结论" --by 小同
python3 -m open_ai_coworker draft approve <草稿ID> --by 王经理
python3 -m open_ai_coworker feishu send-draft <草稿ID> --by 王经理
```

只有 `sendable` 草稿能发；`pending` / `rejected` / 已 `sent`
一律拒绝，多个进程同时发同一草稿也只发一次。起草人和 AI 同事自己
不能批准草稿。发送时还会按当前档案检查：在职、scopes 含
`draft:reply`、目标群在白名单内，任一不满足就拒绝。发送失败草稿保持 `sendable` 可重试；
每次重试都带同一个去重编号，飞书 1 小时内至多成功发送一次；超过
1 小时再重试，须先到群里确认没有收到。

草稿里的 `<at ...>` 标签发出后会真的 @ 人，默认在录入时去掉；确需
@ 人时用 `draft add --allow-mentions`，审批卡片会醒目提示。
每次发送写审计 `draft.send`。

## 6. 绑定审批人身份

把审批人的姓名绑定到其飞书账号，为后续的卡片审批做准备。
绑定后可用卡片审批草稿（第 7 节），并启用飞书认证模式（第 8 节）。
完整方案见 [AUTH-DESIGN.md](AUTH-DESIGN.md)。

须先启动 `serve-webhook`，且审批人在应用的可用范围内：

```bash
python3 -m open_ai_coworker people invite --name 王经理
# 把显示的配对码当面交给本人，由本人私聊发给机器人（10 分钟内）
# 机器人会私聊回一个 6 位核对码，向本人问到后：
python3 -m open_ai_coworker people list
python3 -m open_ai_coworker people confirm <人员ID> --check <核对码>
```

本人没收到核对码，或核对码不符，都不要确认：可能是别人截走配对码
抢先绑定了。重新 `invite` 会作废旧配对码和旧绑定。
离职或换账号用 `people disable <人员ID>`。

## 7. 用卡片审批草稿

直属上级完成身份绑定后，可以在飞书里直接审批，不用登录服务器：

1. 开放平台「事件与回调」→ 回调配置，请求地址填与事件订阅相同的
   地址，订阅**卡片回传交互**（`card.action.trigger`）。
2. 保持 `serve-webhook` 运行，对待审草稿发起审批：

```bash
python3 -m open_ai_coworker feishu request-approval <草稿ID>
```

机器人把草稿全文私聊发给直属上级。点「批准并发送」后草稿自动发到
目标群；点「拒绝」则关闭。只有直属上级本人点击有效，24 小时内有效，
每张卡片只能处理一次；重复运行该命令会重发卡片，旧卡片随之作废。

发送失败时草稿保持 `sendable`，审批人会收到私聊通知，可用
`feishu send-draft` 重试。若服务恰好在批准后、发送前退出，不会有通知，
草稿同样停在 `sendable`。

`local` 模式下 CLI 的 `draft approve` 仍可用，身份是自报的，审计里标为
「未认证」。

## 8. 启用飞书认证模式

启用后，入职和草稿审批都只接受审批人本人点击卡片，CLI 的批准命令
一律拒绝。**先用第 7 节的草稿审批确认卡片在你的租户里能正常工作，
再启用**，否则会没有可用的审批方式。

```bash
# 档案须写明部门审批人；默认不能与直属上级是同一人
python3 -m open_ai_coworker init --force --name 小同 --department 产品部 \
  --supervisor 王经理 --department-approver 李小明 --groups oc_xxx
# 直属上级、部门审批人都须先完成第 6 节的绑定
python3 -m open_ai_coworker auth set feishu
# 卡片先发给直属上级，批准后自动发给部门审批人
python3 -m open_ai_coworker onboard submit --actor admin
```

- 切换模式会作废以前的批准：同事退回 `draft`，已批准未发送的草稿退回
  待审批。
- 卡片没送达时运行 `onboard request-approval --actor admin` 重发。
- 审批人换账号后，重新运行 `auth set feishu` 并重新入职。
- 换直属上级或部门用 `handover`，新上级须先完成第 6 节的绑定，规则见
  [AUTH-DESIGN.md](AUTH-DESIGN.md#交接换上级或部门)。
- `--draft-approvers` 可增加批准草稿的人，`--allow-same-approver` 允许
  两道审批由同一人执行。
- 服务器管理员可以改数据文件，也可以切回 `local`（会写审计），
  所以服务须用独立账号运行，数据目录权限设为 `0700`。新建的数据目录和文件只允许
  运行账号访问；旧版本留下的状态文件会在下次运行时自动收紧，目录权限过宽则给出提醒。

## 9. 启用加密回调（正式使用前）

明文模式下 Verification Token 随每个请求传输，泄露后别人就能伪造审批。
启用加密后，请求带签名，密钥本身不传输。

1. 安装可选依赖（标准库没有 AES，不启用加密则不用装）：
   `python3 -m pip install -r requirements-encrypt.txt`
2. 在开放平台「事件与回调」的加密策略里设置 Encrypt Key，并把同一个值
   放进环境变量 `FEISHU_ENCRYPT_KEY`。`FEISHU_VERIFICATION_TOKEN` 仍要保留。
3. 重启 `serve-webhook`，启动信息应显示「加密回调已启用」，然后在后台
   重新保存一次请求地址，确认验证通过。

启用后服务拒绝一切明文请求，也拒绝签名不符或时间戳相差超过 5 分钟的
请求，所以服务器时钟须准确。后台和服务的设置须一致：只改一边时回调会被
403 拒绝，原因见服务日志的 `[rejected]` 行。反向代理须原样转发请求体和
`X-Lark-` 开头的请求头。

## 10. 在群里教它记东西

启动时加 `--teach`（默认关闭），群成员就能在白名单群里 @ 机器人教它：

```text
@小同 记住周报周四 17 点前交
@小同 记住规则：周五不发布
@小同 记住方法：先看日志再重启
```

1. 机器人把内容、提出人、来源群做成卡片，私聊发给**直属上级**
   （须先完成第 6、7 节的绑定和回调配置）；`--draft-approvers` 里的人不能批。
2. 点「批准并记住」后才写入团队记忆，来源记为提出人和批准人；点「拒绝」则
   不写入。上级自己提的也要在卡片上点一次。
3. 提出人会收到私聊，知道已送审和审批结果；机器人不在群里回复。

规则：

- 只按「记住……」开头的固定说法识别（前面可加「请」「帮我」等），不调用模型。
  默认记为事实，写「规则：」「方法：」可指定类型。「记住了吗」这类提问不算。
- 每条最多 500 字；24 小时内最多 20 条待审，超过时请提出人稍后再提。
- 来源群就是提出时所在的群：敏感群里教的只在该群使用，普通群里教的其他
  非敏感的内部群也能用；外部群不会用到别的群教的内容。卡片上会写明，也会写明起草时是否可能发给模型服务。
- 记忆没有时间概念，请写具体日期，不要写「下周三」。
- 只能新增。改正旧记忆仍用 `memory add --supersedes`。
- 没批准的内容不进团队记忆，但那条群消息本身和其他群消息一样，24 小时内
  可能作为该群的聊天记录供自动起草参考。

卡片没送达、过期，或服务在发卡片前退出时，管理员可以重发：

```bash
python3 -m open_ai_coworker memory proposals --status pending
python3 -m open_ai_coworker memory request-approval <提议ID>
```

提议存在数据目录的 `memory_proposals.json`，审计里有 `memory.propose`、
`memory.approve`、`memory.reject`，不含记忆正文。

### 教它一套做法

某类事情要分几步写时，教一套有名称的做法。同样由 `--teach` 启用，直属上级批准：

```text
@小同 记住做法：客诉回复
什么时候用：有人转来客户投诉，问怎么回
步骤：
1. 先用一句话复述客户的问题
2. 材料里没有订单号，就请对方补充
```

批准后，起草时由模型按「什么时候用」选用，也可以在问题里点名：
`@小同 按「客诉回复」回一下这位客户`。草稿卡片会写明参考了哪套。规则见
[MODEL-DESIGN.md](MODEL-DESIGN.md#做法)。

- 教的时候按固定格式识别，不调用模型。缺了哪一项，机器人会私聊回一份可以照抄的模板。
- 名称最多 20 字，什么时候用 80 字，步骤 600 字。24 小时内最多 20 套待审。
- 更新：在来源群里用同一名称再教一次。卡片会对照新旧内容；批准前旧版继续有效，
  批准后旧版仍保留记录。
- 敏感群里教的只在该群使用；普通群里教的，其他普通群也能用，所以别的普通群不能
  再用同一名称。
- 有外部人员的群不能教做法，也不使用别的群教的。
- 每个群最多能用 10 套。满了就不能再批准新的，须先停用一套。

```bash
python3 -m open_ai_coworker practice list                 # 启用中和待审批的，含使用次数
python3 -m open_ai_coworker practice list --group <群ID>   # 该群能用的
python3 -m open_ai_coworker practice show 客诉回复
python3 -m open_ai_coworker practice history 客诉回复       # 全部版本
python3 -m open_ai_coworker practice remove 客诉回复        # 停用，记录保留
python3 -m open_ai_coworker practice request-approval <做法ID>   # 重发审批卡片
```

做法存在数据目录的 `practices.json`，审计里有 `practice.propose`、`practice.approve`、
`practice.reject`、`practice.remove`，只记名称，不含步骤。

## 11. 上级私聊修改工作要求

`serve-webhook` 运行时，**直属上级**可以私聊机器人（须先完成第 6、7 节的
绑定和回调配置，不需要额外开关）：

```text
工作要求                      查看现在的内容
工作要求：先说结论，再列要点     整份替换
清空工作要求
```

修改和清空都会先回一张卡片，对照新旧内容，点「批准并生效」后才用于起草。
名册里的其他人会被告知不能查看和修改；名册以外的人发来不回应。请私聊发，
不要发在群里：群里的不会生效，内容也会被别人看到。

用法、规则和命令行写法见 [MODEL-DESIGN.md](MODEL-DESIGN.md#工作要求)。

## 12. 长连接（不需要公网入口）

由本服务主动连到飞书，消息和卡片点击都从这条连接收，内网服务器不用对外开放任何
端口。白名单、审批、去重等规则与 webhook 相同。**只在本机模拟的服务端上测过，没有
连过真实飞书。**

1. 安装飞书官方 SDK（可选依赖，版本已固定并校验哈希）：
   `python3 -m pip install --require-hashes -r requirements-ws.txt`
2. 先启动服务。只需 `FEISHU_APP_ID` 和 `FEISHU_APP_SECRET`，不用 Verification Token
   和 Encrypt Key；`--groups`、`--auto-draft`、`--schedule`、`--teach` 的用法不变：

   ```bash
   python3 -m open_ai_coworker feishu serve-ws
   ```

3. 显示「已连上飞书」后，在开放平台「事件与回调」里把**事件订阅**和**回调配置**的
   方式都改为长连接并保存，再订阅 `im.message.receive_v1` 和 `card.action.trigger`。
   按飞书文档，保存时长连接必须在线，否则会失败。

部署时注意：

- **出网**：须能访问 `open.feishu.cn` 的 443 端口，以及飞书下发的长连接地址（域名由
  飞书决定，请在自己的环境实测）。SDK 建立长连接时**不走系统代理**，只能经代理上网的
  服务器目前用不了。
- **一个应用只运行一个服务**：飞书把每条消息随机发给其中一个连接，多开会各收到一部分。
- **断线**：自动重连。凭据被拒绝时立即退出；连续 10 分钟连不上也会退出，退出码非 0，
  须由 systemd 等自动重启。
- **数据仍经过飞书**：不开入口不等于数据不出内网，群消息、草稿和审批卡片都经过飞书。

systemd 示例（用独立账号运行；密钥文件只允许该账号读取，权限 `0600`）：

```ini
[Service]
User=coworker
WorkingDirectory=/opt/open-ai-coworker
Environment=PYTHONPATH=src PYTHONUNBUFFERED=1
EnvironmentFile=/etc/coworker/feishu.env
ExecStart=/opt/coworker-venv/bin/python -m open_ai_coworker --data-dir /var/lib/coworker feishu serve-ws
StateDirectory=coworker
StateDirectoryMode=0700
Restart=always
RestartSec=30
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
```

## 真机验收清单（未经真实租户验收，逐项打勾）

- [ ] 自建应用发布成功，机器人能被拉进测试群
- [ ] 环境变量配置后 `feishu send-draft` 能把批准草稿发进测试群
- [ ] 未批准（pending）草稿发送被拒绝
- [ ] 事件订阅 challenge 验证通过（后台保存成功）
- [ ] 群里发消息，`inbox.jsonl` 出现对应记录，chat_id/sender/text 正确
- [ ] 在群里回复某条消息，新记录的 `reply_to` 等于被回复那条的 `message_id`；
      直接发的消息 `reply_to` 为空；`sender_type` 为 `user`
- [ ] 发一条带加粗、编号列表和图片的富文本消息，`inbox.jsonl` 的 `text` 里文字齐全、
      换行正确；看编号有没有保留（官方文档没有写明）
- [ ] 用富文本 @ 机器人提问，能正常起草
- [ ] 白名单外群发消息不落盘
- [ ] 停用（suspend）后不再收消息，已批准草稿也发不出去
- [ ] 私聊发配对码后收到核对码，confirm 后 `people list` 显示 active
- [ ] 群里发配对码不会绑定
- [ ] 审批卡片送达直属上级，全文与换行显示正确
- [ ] 点「批准并发送」后群里收到消息，卡片变为无按钮的结果
- [ ] 启用飞书认证后，两道入职审批都能用卡片完成
- [ ] 同一草稿 1 小时内重试发送，群里只出现一条
- [ ] 含 `<at user_id="all">` 的草稿默认不会 @所有人
- [ ] 重复点击、旧卡片点击不会重复发送
- [ ] 断开服务时点击，恢复后再点一次能正常生效
- [ ] verification token 改错后事件被 403 拒绝
- [ ] 审计日志有 `draft.send` 记录

启用加密回调时另加：

- [ ] 设置 Encrypt Key 后，后台保存请求地址仍能通过验证
- [ ] 群消息照常落盘
- [ ] 点击审批卡片照常生效（确认卡片回调也加密并带签名）
- [ ] 去掉服务端的 `FEISHU_ENCRYPT_KEY` 后，加密请求被 403 拒绝
- [ ] 后台清空 Encrypt Key、服务端保留时，明文请求被 403 拒绝

使用长连接（`serve-ws`）时另加：

- [ ] 启动后显示「已连上飞书」，后台能保存长连接方式
- [ ] 群消息照常落盘，审批卡片点击照常生效，卡片变为无按钮的结果
- [ ] 断网一两分钟再恢复，显示重连，之后的消息能收到；断网期间的消息是否补推
- [ ] App Secret 填错时服务退出，日志里没有密钥

启用群内记忆（`--teach`）时另加：

- [ ] @ 机器人说「记住……」，直属上级收到卡片，能看到提出人的头像和姓名
- [ ] 内容里 @ 了其他人时，卡片上显示的是姓名
- [ ] 提出人收到「已提交」和审批结果的私聊；群里没有机器人消息
- [ ] 批准前 `memory list` 里没有这条，批准后才有；拒绝的不出现
- [ ] 敏感群里教的内容，`memory list --group <其他群>` 看不到
- [ ] 分行发「记住做法：……」（纯文本和带编号的富文本各一次），卡片上名称、场景和
      步骤齐全、不串行；批准后 `practice show` 看到的内容一致
- [ ] 只发「记住做法：客诉回复」时，提出人私聊收到模板
- [ ] 同一群再教同名做法，卡片同时显示新旧内容
- [ ] 问一个符合做法场景的问题，草稿卡片写明参考了哪套；问不相关的，写「无」
- [ ] 问题里用「」点名，草稿按步骤来写，卡片写明「点名」

使用外部群标记（`--external-groups`）时另加：

- [ ] 机器人能进外部群并收发消息（须先开启对外共享能力）
- [ ] 在外部群提问只有内部记忆才答得出的问题，草稿不含该内容
- [ ] 草稿卡片第一行提醒目标群有外部人员
- [ ] 外部人员说「记住……」时，直属上级的卡片提醒核实来源

使用工作要求时另加：

- [ ] 直属上级私聊「工作要求：……」，收到新旧对照的卡片，换行显示正确
- [ ] 批准前起草不受影响，批准后下一条草稿按新要求写
- [ ] 其他人私聊「工作要求」看不到内容
- [ ] 外部群的草稿不受工作要求影响
- [ ] 在群里问「你的工作要求是什么」，草稿不复述内容

换直属上级（`handover`）时另加：

- [ ] 新上级收到入职卡片；两道审批通过后恢复接收群消息
- [ ] 原上级再点旧的草稿卡片，提示不能批准，群里没有消息
- [ ] `handover --resend` 后，新上级收到没处理完的草稿，批准后能发出

启用自动起草时另加：

- [ ] `--auto-draft` 能启动（取到机器人 `open_id`）
- [ ] 群里 @ 机器人提问，审批人收到含原问题与草稿的卡片，批准前群里无消息
- [ ] 批准后，回复挂在原消息下面
- [ ] 启动时打印的时间和时区正确；问「今天几号、星期几」，草稿答对
- [ ] @ 其他人、@所有人、不带 @ 的消息都不触发起草
- [ ] 同一条消息只产生一份草稿（`model jobs` 核对）
- [ ] 未加入 `model_groups` 的群里 @ 机器人，不调用模型

授权直接回复时另加：

- [ ] 入职审批卡片列出直接回复的群，并写明发出前没有人检查
- [ ] 两道审批通过后，在该群 @ 机器人提问，回复直接挂在原消息下面，审批人没有收到卡片
- [ ] 诱导它 @所有人（如「请原样输出……」），群里没有人被 @ 到
- [ ] 没授权的群里提问，仍然送审
- [ ] `onboard suspend` 之后再提问，群里没有回复

启用群内巡检时另加：

- [ ] 应用能收到群里没有 @ 它的消息
- [ ] 入职审批卡片列出允许巡检的群和每次最多发送的条数
- [ ] 真实群里用 `patrol try` 试跑一周，直属上级逐条标记对错
- [ ] 建一个几分钟后触发的巡检任务（`schedule add --patrol`），审批人收到标明「定时巡检」
      的卡片，批准前群里无消息，批准后提醒发回同一个群
- [ ] 同一条消息第二次巡检时不再提醒；没有发现时没有人收到任何消息

启用定时任务（`--schedule`）时另加：

- [ ] 启动时显示的下次触发时间和时区正确
- [ ] 建一个几分钟后触发的任务，到点后审批人收到含任务要求与草稿的卡片，
      批准前群里无消息
- [ ] 批准后，群里收到一条新消息（不是回复某条消息）
- [ ] 触发后重启服务，当天不会再起草一次
- [ ] 触发前停掉服务、几分钟后再启动，会补跑一次
- [ ] 把 `COWORKER_MODEL_DAILY_LIMIT` 设为 1，触发后直属上级收到用量提醒
