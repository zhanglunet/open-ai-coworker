# 项目网站：用 Cloudflare 发布

网站是一组静态文件，放在 `site/`，没有构建步骤，也不加载外部资源。
发布配置是仓库根目录的 `wrangler.jsonc`。Cloudflare 连接本仓库后，
`main` 有新提交就会自动重新发布。
其他分支的提交只生成预览，不影响正式网站。

网站已于 2026-12-24 上线：<https://open-ai-coworker.zhanglu-net.workers.dev/>。下面的首次连接步骤
已经做过，换 Cloudflare 账号或另行部署时才需要再做。

## 首次连接

前提：`site/` 与 `wrangler.jsonc` 已经在 `main` 分支上。

1. 登录 Cloudflare 控制台，打开 Workers & Pages，新建一个应用，
   来源选 GitHub。
2. 按提示授权 GitHub。仓库访问范围只勾选 `open-ai-coworker` 即可。
3. 选中本仓库，按下表填写，然后保存并部署。

| 设置 | 填写 |
|---|---|
| 项目名称 | `open-ai-coworker`（须与 `wrangler.jsonc` 的 `name` 一致，否则构建失败） |
| 生产分支 | `main` |
| 构建命令 | 留空 |
| 部署命令 | `npx wrangler deploy`（默认值） |
| 根目录 | 留空，即仓库根目录 |

部署完成后，网址显示在该项目页面上，形如
`open-ai-coworker.<你的子域>.workers.dev`。不需要在仓库里存放
Cloudflare 的密钥。自定义域名在项目设置里添加。

## 修改网站

- 页面是 `site/index.html`，样式是 `site/style.css`；`site/_headers`
  设置安全响应头，其中的内容安全策略禁止内联脚本、内联样式和外部资源。
- 架构图是 `site/architecture.svg`，README 和网站共用；手机上显示竖排的
  `site/architecture-narrow.svg`。功能状态变化时，两张图要一起改。
- 能力状态以 README 为准，两边一起改；未验证的功能要写明未验证。
- 发新版本时，同步更新页面里的版本号。`tests/test_site.py` 会检查版本号、
  站内引用和指向本仓库文件的链接。
- 本地预览：`npx wrangler dev`；只看页面内容也可以用
  `python3 -m http.server --directory site`。
