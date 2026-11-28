# Wispbyte 自动登录机器人

约每 **10 天**自动登录 wispbyte 服务器，防止掉线。

## 配置步骤

1. **创建 Telegram Bot**
   - 找 [@BotFather](https://t.me/BotFather) 创建 Bot
   - 获取 `TG_BOT_TOKEN`
   - 发消息给 Bot，获取 `TG_CHAT_ID`（可用 [@userinfobot](https://t.me/userinfobot)）

2. **GitHub Secrets 设置**
   - 进入仓库 → Settings → Secrets and variables → Actions
   - 添加以下 Secrets：

   | Name | Value |
   |------|-------|
   | `TG_BOT_TOKEN` | 你的 Bot Token |
   | `TG_CHAT_ID` | 你的 Chat ID |
   | `LOGIN_ACCOUNTS` | `email1:pass1,email2:pass2` |

3. **启用 Actions**
   - 第一次运行会自动安装 Chromium 并执行

## 定时规则

```yaml
cron: '0 1 1,11,21 * *'  # 每月 1/11/21 日 UTC 01:00（北京时间 09:00），约每 10 天一次
