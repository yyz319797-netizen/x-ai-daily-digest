# 每日 X 热门 AI 教程与技术干货邮件推送（GitHub Actions 云端版）

无需打开 Antigravity、甚至电脑关机也能在**每天中午 12:00（北京时间）**自动抓取 X（Twitter）近 24 小时热度最高的 **10 条 AI 教程或技术干货帖子**，并排版成 HTML 邮件发送到你的 QQ 邮箱或 163 邮箱。

---

## 3 分钟部署步骤

### 第一步：获取邮箱 SMTP 授权码

> 注意：必须填 **SMTP 授权码**，不要填邮箱登录密码。

- **QQ 邮箱**：登录网页版 QQ 邮箱 → 右上角「设置」→「账号」→ 往下找到「POP3/IMAP/SMTP/Exchange/CardDAV/CalDAV 服务」→ 开启「IMAP/SMTP 服务」→ 按提示发短信获取 **16 位授权码**。
- **网易 163 邮箱**：登录网页版 163 邮箱 → 顶部「设置」→「POP3/SMTP/IMAP」→ 开启「IMAP/SMTP 服务」→ 获取 **授权密码**。

---

### 第二步：准备 X 数据源凭证（三选一）

- **方式 A（推荐，免费）**：使用已登录的 X 浏览器 Cookie
  1. 在电脑浏览器中打开并登录 `https://x.com`。
  2. 按 `F12` 打开开发者工具 → 切换到 **Application（应用）** → **Cookies** → `https://x.com`。
  3. 分别复制 `auth_token` 和 `ct0` 的值。
  *(如果未来某天 Cookie 过期，脚本会自动发一封提醒邮件通知你更新。)*
- **方式 B**：如果你有官方 X API v2，直接使用 `X_BEARER_TOKEN`。
- **方式 C**：如果你有 Tavily API Key，直接使用 `TAVILY_API_KEY`。

---

### 第三步：上传到 GitHub 私有仓库并配置 Secrets

1. 在 GitHub 上新建一个 **Private（私有）** 仓库（例如 `x-ai-daily-digest`）。
2. 将本目录推送到该仓库：
   ```bash
   cd "d:\剪辑\复仇者联盟\x-ai-daily-digest"
   git init
   git add .
   git commit -m "feat: daily X AI tutorials email digest"
   git branch -M main
   git remote add origin https://github.com/<你的用户名>/x-ai-daily-digest.git
   git push -u origin main
   ```
3. 打开 GitHub 仓库页面 → **Settings** → **Secrets and variables** → **Actions** → 点击 **New repository secret**，添加以下变量：

| Secret 名称 | 必填 | 说明 |
| --- | :---: | --- |
| `SMTP_USER` | 必填 | 发件邮箱，如 `123456@qq.com` 或 `xxx@163.com` |
| `SMTP_PASSWORD` | 必填 | 第一步获取的 **SMTP 授权码** |
| `EMAIL_TO` | 选填 | 收件邮箱（不填默认发给 `SMTP_USER` 自己） |
| `X_AUTH_TOKEN` | 三选一 | 浏览器 `x.com` Cookie 中的 `auth_token` |
| `X_CT0` | 三选一 | 浏览器 `x.com` Cookie 中的 `ct0` |
| `X_BEARER_TOKEN` | 三选一 | （可选）官方 X API v2 Bearer Token |
| `TAVILY_API_KEY` | 三选一 | （可选）Tavily 搜索 API Key |
| `LLM_API_KEY` | 选填 | （可选）DeepSeek / OpenAI 等 API Key，用于自动生成中文标题与要点总结 |
| `LLM_BASE_URL` | 选填 | （可选）例如 DeepSeek 填 `https://api.deepseek.com/v1` |
| `LLM_MODEL` | 选填 | （可选）例如 DeepSeek 填 `deepseek-chat` |

---

### 第四步：立即手动测试发信

1. 进入仓库顶部的 **Actions** 标签页。
2. 点击左侧的 **Daily X AI Tutorials Digest**。
3. 点击右侧 **Run workflow** → **Run workflow**，等待约 1–2 分钟即可在邮箱收到第一封测试日报！

此后无需任何操作，GitHub Actions 会在**每天中午 12:00（UTC 04:00）**自动运行并推送到你的邮箱。

---

## 本地调试（可选）

```bash
pip install -r requirements.txt
python main.py --demo --dry-run
```
会在当前目录生成 `preview.html`，用浏览器打开即可预览邮件效果。
