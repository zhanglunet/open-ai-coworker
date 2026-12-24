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

## 4. 事件订阅（接收消息）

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

白名单群消息追加落盘到数据目录 `inbox.jsonl` 并打印，飞书重复推送的
同一条消息按 `message_id` 去重；
加 `--auto-draft` 后，群里 @ 机器人的问题会自动起草并发审批卡片，批准后
回复原消息；默认关闭，启用方法见 [MODEL-DESIGN.md](MODEL-DESIGN.md)。

## 5. 发送（过草稿门）

AI 只起草，人工批准后才发送：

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
- `--draft-approvers` 可增加批准草稿的人，`--allow-same-approver` 允许
  两道审批由同一人执行。
- 服务器管理员可以改数据文件，也可以切回 `local`（会写审计），
  所以服务须用独立账号运行，数据目录权限设为 `0700`。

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

## 真机验收清单（未经真实租户验收，逐项打勾）

- [ ] 自建应用发布成功，机器人能被拉进测试群
- [ ] 环境变量配置后 `feishu send-draft` 能把批准草稿发进测试群
- [ ] 未批准（pending）草稿发送被拒绝
- [ ] 事件订阅 challenge 验证通过（后台保存成功）
- [ ] 群里发消息，`inbox.jsonl` 出现对应记录，chat_id/sender/text 正确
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

启用自动起草时另加：

- [ ] `--auto-draft` 能启动（取到机器人 `open_id`）
- [ ] 群里 @ 机器人提问，审批人收到含原问题与草稿的卡片，批准前群里无消息
- [ ] 批准后，回复挂在原消息下面
- [ ] 启动时打印的时间和时区正确；问「今天几号、星期几」，草稿答对
- [ ] @ 其他人、@所有人、不带 @ 的消息都不触发起草
- [ ] 同一条消息只产生一份草稿（`model jobs` 核对）
- [ ] 未加入 `model_groups` 的群里 @ 机器人，不调用模型
