"""
Wispbyte 自动保活：登录 + 进入服务器控制台 + 必要时启动服务器。

只登录仪表盘做不到保活，必须进到服务器控制台；服务器没在跑时
点击 Start/Restart（处理广告流程与 Turnstile 弹窗），轮询确认 running。
账号成功 = 登录成功且其全部服务器确认 running；任一失败脚本退出码为 1，
让 workflow 结论诚实（避免假 success）。
"""
import os
import sys
import asyncio
import time
import aiohttp
from datetime import datetime
from playwright.async_api import async_playwright

LOGIN_URL = "https://wispbyte.com/client/servers"
CONSOLE_URL_TEMPLATE = "https://wispbyte.com/client/servers/{identifier}/console"

EMAIL_SELECTORS = ['input#email', 'input[type="email"]', 'input[name="email"]',
                   'input[placeholder*="Email"]', 'input[placeholder*="Username"]']
PASSWORD_SELECTORS = ['input#password', 'input[type="password"]',
                      'input[name="password"]', 'input[placeholder*="Password"]']
START_BUTTON_SELECTORS = ['button#start-btn', 'button#restart-btn',
                          'button:has-text("Start")', 'button:has-text("Restart")',
                          '[id*="start-btn"]', '[id*="restart-btn"]']


def mask_server_id(identifier: str) -> str:
    if not identifier or len(identifier) <= 4:
        return identifier or "?"
    return identifier[:2] + "***" + identifier[-2:]


async def tg_notify(message: str):
    token = os.getenv("TG_BOT_TOKEN")
    chat_id = os.getenv("TG_CHAT_ID")
    if not token or not chat_id:
        print("Warning: 未设置 TG_BOT_TOKEN / TG_CHAT_ID，跳过通知")
        return
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    async with aiohttp.ClientSession() as session:
        try:
            await session.post(url, data={
                "chat_id": chat_id,
                "text": message,
                "parse_mode": "HTML",
                "disable_web_page_preview": True
            })
        except Exception as e:
            print(f"Warning: Telegram 消息发送失败: {e}")


async def tg_notify_photo(photo_path: str, caption: str = ""):
    token = os.getenv("TG_BOT_TOKEN")
    chat_id = os.getenv("TG_CHAT_ID")
    if not token or not chat_id:
        return
    url = f"https://api.telegram.org/bot{token}/sendPhoto"
    async with aiohttp.ClientSession() as session:
        try:
            with open(photo_path, "rb") as f:
                data = aiohttp.FormData()
                data.add_field("chat_id", chat_id)
                data.add_field("photo", f, filename=os.path.basename(photo_path))
                if caption:
                    data.add_field("caption", caption)
                    data.add_field("parse_mode", "HTML")
                await session.post(url, data=data)
        except Exception as e:
            print(f"Warning: Telegram 图片发送失败: {e}")
        finally:
            try:
                os.remove(photo_path)
            except Exception:
                pass


async def find_visible_selector(page, selectors, timeout_ms=8000):
    """按顺序尝试多个选择器，返回第一个可见的，未找到返回 None。"""
    per = max(1500, timeout_ms // max(1, len(selectors)))
    for sel in selectors:
        try:
            await page.wait_for_selector(sel, state="visible", timeout=per)
            return sel
        except Exception:
            continue
    return None


async def block_ads_modals(page):
    """屏蔽干扰性广告弹窗（不屏蔽广告本身）。"""
    css = ".wisp-offer-modal, .instagram-modal, .qc-cmp2-summary-section { display: none !important; }"
    try:
        await page.evaluate(
            """(css) => { var s = document.createElement('style'); s.textContent = css; document.head.appendChild(s); }""",
            css,
        )
    except Exception:
        pass


async def get_servers(page):
    """通过 API 获取服务器列表 [{identifier, current_state}]，失败回退 DOM。"""
    try:
        servers = await page.evaluate("""async () => {
            const res = await fetch('/client/api/servers/status', {
                method: 'GET', headers: { 'Accept': 'application/json' }
            });
            const data = await res.json();
            if (data.servers) {
                return data.servers.map(s => ({
                    identifier: s.identifier,
                    current_state: s.current_state || null
                }));
            }
            return [];
        }""")
        if servers:
            return servers
    except Exception as e:
        print(f"fetch 服务器列表失败: {e}")
    try:
        dom_ids = await page.evaluate("""() => {
            var cards = document.querySelectorAll('[data-server-id], .server-card, .server-item');
            return Array.from(cards).map(el => el.getAttribute('data-server-id') || el.id).filter(Boolean);
        }""")
        if dom_ids:
            return [{"identifier": i, "current_state": None} for i in dom_ids]
    except Exception as e:
        print(f"DOM 提取服务器失败: {e}")
    return []


async def server_state(page, identifier):
    try:
        return await page.evaluate("""async (serverId) => {
            const res = await fetch('/client/api/servers/status', {
                method: 'GET', headers: { 'Accept': 'application/json' }
            });
            const data = await res.json();
            const server = (data.servers || []).find(s => s.identifier === serverId);
            return server ? server.current_state : null;
        }""", identifier)
    except Exception:
        return None


async def turnstile_solved(page) -> bool:
    try:
        return bool(await page.evaluate("""() => {
            var inp = document.querySelector('input[name="cf-turnstile-response"]');
            if (inp && inp.value && inp.value.length > 20) return true;
            var iframe = document.querySelector('iframe[src*="challenges.cloudflare.com"]');
            if (iframe && iframe.getAttribute('data-state') === 'solved') return true;
            var success = document.getElementById('success');
            return !!(success && getComputedStyle(success).display !== 'none');
        }"""))
    except Exception:
        return False


async def click_turnstile(page):
    """尝试点击 Turnstile 复选框（iframe 内 / 文案 / JS 兜底）。"""
    for frame in page.frames:
        if "challenges.cloudflare.com" in frame.url:
            try:
                await frame.locator('input[type="checkbox"]').first.click(timeout=3000)
                return True
            except Exception:
                pass
    try:
        await page.click('text=确认您是真人', timeout=3000)
        return True
    except Exception:
        pass
    try:
        await page.evaluate("""() => {
            var ts = document.querySelector('.cf-turnstile, iframe[src*="challenges.cloudflare.com"]');
            if (ts) ts.click();
        }""")
        return True
    except Exception:
        return False


async def handle_restart_turnstile_modal(page, timeout=90) -> bool:
    """处理点击 Start 后弹出的 CF Turnstile 验证弹窗（.wisp-start-captcha-modal）。"""
    print("等待 CF Turnstile 重启验证弹窗...")
    modal_appeared = False
    for _ in range(20):
        try:
            exists = await page.evaluate("""() => {
                var el = document.querySelector('.wisp-start-captcha-modal');
                return !!(el && getComputedStyle(el).display !== 'none');
            }""")
            if exists:
                modal_appeared = True
                print("CF Turnstile 弹窗已出现")
                break
        except Exception:
            pass
        await asyncio.sleep(1)

    if not modal_appeared:
        print("CF Turnstile 弹窗未出现，可能无需验证")
        return True

    start = time.time()
    last_click = 0
    while time.time() - start < timeout:
        try:
            modal_visible = await page.evaluate("""() => {
                var el = document.querySelector('.wisp-start-captcha-modal');
                return !!(el && getComputedStyle(el).display !== 'none');
            }""")
            if not modal_visible:
                print("✅ CF Turnstile 弹窗已关闭，验证完成")
                return True
            if await turnstile_solved(page):
                print("Turnstile 已解决，等待弹窗自动关闭...")
                for _ in range(15):
                    closed = await page.evaluate("""() => {
                        var el = document.querySelector('.wisp-start-captcha-modal');
                        return !(el && getComputedStyle(el).display !== 'none');
                    }""")
                    if closed:
                        print("✅ 弹窗已自动关闭")
                        return True
                    await asyncio.sleep(1)
                return True
            now = time.time()
            if now - last_click > 3:
                if await click_turnstile(page):
                    last_click = now
                    print("CF 弹窗内点击 Turnstile")
        except Exception as e:
            print(f"CF Turnstile 弹窗处理异常: {e}")
        await asyncio.sleep(1)

    print("CF Turnstile 弹窗处理超时")
    return False


async def page_situation(page) -> str:
    try:
        url = page.url
    except Exception:
        return 'unknown'
    if "reward-video" in url or "reward_video" in url:
        return 'reward'
    try:
        adblocker = await page.evaluate("""() => {
            var box = document.querySelector('.check-box');
            var title = document.querySelector('.check-title');
            return !!(box || (title && title.textContent.toLowerCase().includes('adblocker')));
        }""")
        if adblocker:
            return 'adblocker'
    except Exception:
        pass
    try:
        has_embed = await page.evaluate(
            "() => !!(document.getElementById('embedWatchBtn') || document.getElementById('embedPlayBtn'))"
        )
        if has_embed:
            return 'reward'
    except Exception:
        pass
    if "/console" in url:
        return 'console'
    return 'unknown'


async def wait_reward_btn_ready(page, timeout=90) -> bool:
    print(f"等待广告视频加载就绪（最长 {timeout}s）...")
    start = time.time()
    while time.time() - start < timeout:
        try:
            ready = await page.evaluate("""() => {
                var btn = document.getElementById('embedWatchBtn');
                var panel = document.getElementById('embedPlayBtn');
                if (!btn || !panel) return false;
                if (window.getComputedStyle(panel).display === 'none') return false;
                return window.getComputedStyle(btn).display !== 'none'
                    && window.getComputedStyle(btn).visibility !== 'hidden';
            }""")
            if ready:
                print("✅ 广告已就绪，Watch ad 按钮可点击")
                return True
        except Exception:
            pass
        await asyncio.sleep(2)
    print(f"⏰ 广告按钮等待超时 ({timeout}s)")
    return False


async def wait_ad_completion(page, identifier, timeout=300) -> bool:
    print(f"广告开始播放，等待完成（最长 {timeout}s）...")
    start = time.time()
    console_path = f"/servers/{identifier}/console"
    while time.time() - start < timeout:
        elapsed = int(time.time() - start)
        try:
            url = page.url
            if "rewardDone=1" in url:
                print("✅ 广告完成 [rewardDone]")
                return True
            if console_path in url:
                print("✅ 广告完成 [回到控制台]")
                return True
            try:
                info = await page.evaluate("""() => {
                    var st = document.getElementById('embedStatus');
                    if (!st) return {visible: false, text: ''};
                    return { visible: window.getComputedStyle(st).display !== 'none',
                             text: st.textContent || '' };
                }""")
                if info and info.get('visible'):
                    text = (info.get('text') or '').lower()
                    if any(kw in text for kw in ['starting', 'saving', 'returning', 'session']):
                        print(f"✅ 广告完成 [embedStatus='{text[:50]}']")
                        await asyncio.sleep(8)
                        return True
            except Exception:
                pass
            if "reward-video" not in url and elapsed > 10:
                situation = await page_situation(page)
                if situation not in ('reward', 'adblocker', 'unknown'):
                    print(f"✅ 广告完成 [页面已跳转: {url[:80]}]")
                    return True
        except Exception as e:
            print(f"广告完成检测异常: {e}")
        await asyncio.sleep(3)
    print(f"⚠️ 广告等待超时 ({timeout}s)")
    return False


async def handle_ad_flow(page, identifier, alert_state) -> bool:
    """点击 Start 后的广告流程：alert / reward-video / adblocker / console。"""
    print("=== 开始处理广告流程 ===")
    start = time.time()
    while time.time() - start < 15:
        if alert_state.get("seen"):
            print("✅ 已处理 Alert 弹窗（无广告），继续 CF 验证")
            return True
        situation = await page_situation(page)
        print(f"当前页面情况: {situation}")
        if situation == 'reward':
            if await wait_reward_btn_ready(page, timeout=90):
                if alert_state.get("seen"):
                    print("✅ 点击前检测到 Alert（无广告），继续 CF 验证")
                    return True
                clicked = await page.evaluate("""() => {
                    var btn = document.getElementById('embedWatchBtn');
                    if (!btn) return false;
                    btn.click();
                    return true;
                }""")
                if clicked:
                    print("✅ 已点击 Watch ad 按钮")
                    await wait_ad_completion(page, identifier, timeout=300)
                else:
                    print("广告按钮点击失败，继续 CF 验证")
            elif alert_state.get("seen"):
                print("✅ 广告按钮未就绪但检测到 Alert（无广告），继续 CF 验证")
            else:
                print("广告按钮未就绪，继续 CF 验证")
            return True
        elif situation == 'adblocker':
            print("检测到广告拦截器页面，点击 Check again...")
            try:
                await page.evaluate("() => { var b = document.getElementById('recheck-btn'); if (b) b.click(); }")
            except Exception:
                pass
            await asyncio.sleep(3)
            continue
        elif situation == 'console':
            print("当前在控制台页面，无需处理广告")
            return True
        await asyncio.sleep(1)

    if alert_state.get("seen"):
        print("✅ 超时后已处理 Alert 弹窗")
        return True
    print("广告流程等待超时，继续执行 CF 验证")
    return True


async def keepalive_server(page, identifier, alert_state) -> bool:
    """进入服务器控制台保活：已 running 直接成功；未 running 则启动并确认。"""
    safe_id = mask_server_id(identifier)
    console_url = CONSOLE_URL_TEMPLATE.format(identifier=identifier)
    print(f"进入服务器控制台: {safe_id}")
    await page.goto(console_url, wait_until="load", timeout=90000)
    await asyncio.sleep(5)
    await block_ads_modals(page)

    state = await server_state(page, identifier)
    print(f"服务器 {safe_id} 当前状态: {state or '未知'}")
    if state and 'running' in str(state).lower():
        print(f"✅ 服务器 {safe_id} 已在 running，进入控制台保活完成")
        return True

    # 未 running：点击 Start / Restart
    alert_state["seen"] = False
    start_sel = await find_visible_selector(page, START_BUTTON_SELECTORS, timeout_ms=8000)
    if start_sel:
        print(f"找到 Start/Restart 按钮 ({start_sel})")
        try:
            await page.click(start_sel, timeout=10000)
            print("✅ 已点击 Start/Restart 按钮")
        except Exception:
            await page.evaluate(
                "(sel) => { var el = document.querySelector(sel); if (el) el.click(); }",
                start_sel,
            )
            print("✅ 已通过 JS 点击 Start/Restart 按钮")
    else:
        clicked = await page.evaluate("""() => {
            var btns = [...document.querySelectorAll('button')];
            var b = btns.find(x => /start|restart/i.test(x.textContent) && x.offsetParent !== null);
            if (b) { b.click(); return b.textContent.trim(); }
            return null;
        }""")
        if clicked:
            print(f"✅ 已通过 JS 点击 Start/Restart 按钮 ({clicked})")
        else:
            print(f"❌ 未找到 Start/Restart 按钮: {safe_id}")
            return False

    await asyncio.sleep(3)
    await handle_ad_flow(page, identifier, alert_state)

    # 确保回到控制台
    await asyncio.sleep(2)
    if identifier not in page.url or "reward" in page.url:
        print("当前不在控制台页面，重新导航...")
        await page.goto(console_url, wait_until="load", timeout=90000)
        await asyncio.sleep(5)
    await block_ads_modals(page)

    await handle_restart_turnstile_modal(page, timeout=90)
    await block_ads_modals(page)

    # 轮询确认 running
    print(f"轮询服务器状态（最长 90 秒）: {safe_id}")
    start_poll = time.time()
    while time.time() - start_poll < 90:
        state = await server_state(page, identifier)
        if state and 'running' in str(state).lower():
            print(f"✅ 服务器 {safe_id} 状态: {state}，启动成功！")
            return True
        print(f"当前状态: {state or '未知'}，5s 后重试...")
        await asyncio.sleep(5)

    state = await server_state(page, identifier)
    if state and 'running' in str(state).lower():
        print(f"✅ 最终检查成功: {safe_id} 状态: {state}")
        return True
    print(f"❌ 服务器 {safe_id} 未能确认 running，最终状态: {state or '未知'}")
    return False


async def do_login(page, email, password) -> bool:
    print(f"[{email}] 打开登录页...")
    await page.goto(LOGIN_URL, wait_until="load", timeout=90000)
    await page.wait_for_load_state("domcontentloaded", timeout=30000)
    await asyncio.sleep(5)

    if "/client" in page.url and "login" not in page.url.lower():
        print(f"[{email}] 已登录！")
        return True

    email_sel = await find_visible_selector(page, EMAIL_SELECTORS, timeout_ms=20000)
    if not email_sel:
        print(f"[{email}] 未找到登录表单")
        return False
    await page.fill(email_sel, email)
    password_sel = await find_visible_selector(page, PASSWORD_SELECTORS, timeout_ms=8000)
    if not password_sel:
        print(f"[{email}] 未找到密码输入框")
        return False
    await page.fill(password_sel, password)

    # 登录 Turnstile（若有）：点一次后等它完成，不要反复点（会重置验证）
    if not await turnstile_solved(page):
        await click_turnstile(page)
        for i in range(15):
            await asyncio.sleep(2)
            if await turnstile_solved(page):
                print(f"[{email}] Turnstile 验证完成")
                break
            if i == 7:
                print(f"[{email}] Turnstile 仍未完成，再点一次")
                await click_turnstile(page)
        else:
            print(f"[{email}] ⚠️ Turnstile 未确认完成，仍尝试提交")

    submitted = False
    for btn_sel in ['button.login-btn', 'button:has-text("Log In")']:
        try:
            await page.click(btn_sel, timeout=8000)
            submitted = True
            break
        except Exception:
            continue
    if not submitted:
        await page.evaluate('() => { var f = document.querySelector("form#login-form"); if (f) f.submit(); }')

    # 等待离开登录页（旧代码 wait_for_url("**/client**") 会匹配 /client/login 本身，是假成功）
    for _ in range(15):
        await asyncio.sleep(2)
        if "/client" in page.url and "login" not in page.url.lower():
            print(f"[{email}] 登录成功，当前 URL: {page.url}")
            return True
    # 仍在登录页：抓页面上的错误提示帮助诊断
    err_text = ""
    try:
        err_text = await page.evaluate("""() => {
            var sels = ['.alert', '[role="alert"]', '.error', '.invalid-feedback', '.text-danger'];
            for (var s of sels) {
                var el = document.querySelector(s);
                if (el && el.textContent.trim()) return el.textContent.trim().slice(0, 200);
            }
            return (document.body.innerText || '').slice(0, 300);
        }""")
    except Exception:
        pass
    print(f"[{email}] 登录后仍在登录页，URL: {page.url}，页面提示: {err_text!r}")
    return False


async def login_one(email: str, password: str):
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=[
            "--no-sandbox", "--disable-setuid-sandbox",
            "--disable-dev-shm-usage", "--disable-gpu",
            "--disable-extensions", "--window-size=1920,1080",
            "--disable-blink-features=AutomationControlled"
        ])
        uas = [
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
        ]
        result = {"email": email, "success": False, "servers": []}
        max_retries = 2

        for attempt in range(max_retries + 1):
            context = await browser.new_context(
                viewport={"width": 1920, "height": 1080},
                user_agent=uas[min(attempt, len(uas) - 1)],
            )
            page = await context.new_page()
            page.set_default_timeout(90000)
            alert_state = {"seen": False, "text": ""}

            async def _on_dialog(dialog):
                alert_state["seen"] = True
                alert_state["text"] = dialog.message
                print(f"发现 Alert 弹窗: {dialog.message[:100]}")
                try:
                    await dialog.accept()
                except Exception:
                    pass

            page.on("dialog", lambda d: asyncio.ensure_future(_on_dialog(d)))

            try:
                print(f"[{email}] 尝试 {attempt + 1}...")
                if not await do_login(page, email, password):
                    raise RuntimeError("登录失败")

                servers = await get_servers(page)
                if not servers:
                    raise RuntimeError("未获取到任何服务器，无法进入控制台保活")
                print(f"[{email}] 共 {len(servers)} 台服务器: "
                      f"{[mask_server_id(s['identifier']) for s in servers]}")

                server_results = []
                for srv in servers:
                    ok = await keepalive_server(page, srv["identifier"], alert_state)
                    server_results.append({
                        "id": mask_server_id(srv["identifier"]),
                        "ok": ok,
                    })
                result["servers"] = server_results
                result["success"] = all(r["ok"] for r in server_results)
                if result["success"]:
                    print(f"[{email}] ✅ 全部服务器保活成功")
                else:
                    print(f"[{email}] ❌ 部分服务器未能确认 running")
                await context.close()
                break

            except Exception as e:
                print(f"[{email}] 尝试 {attempt + 1} 失败: {e}")
                if attempt < max_retries:
                    await context.close()
                    await asyncio.sleep(2)
                else:
                    try:
                        screenshot = f"error_{email.replace('@', '_')}_{int(datetime.now().timestamp())}.png"
                        await page.screenshot(path=screenshot, full_page=True)
                        await tg_notify_photo(
                            screenshot,
                            caption=f"Wispbyte 保活失败\n账号: <code>{email}</code>\n错误: <i>{str(e)[:200]}</i>\nURL: {page.url}"
                        )
                    except Exception:
                        pass
                    await context.close()

        await browser.close()
        return result


def build_report(results, start_time, end_time):
    success = [r for r in results if r["success"]]
    failed = [r for r in results if not r["success"]]

    lines = [
        "Wispbyte 自动保活报告",
        f"目标: <a href='https://wispbyte.com/client'>控制面板</a>",
        f"时间: {start_time} → {end_time}",
        f"结果: <b>{len(success)} 成功</b> | <b>{len(failed)} 失败</b>",
        ""
    ]

    for r in results:
        mark = "✅" if r["success"] else "❌"
        lines.append(f"{mark} <code>{r['email']}</code>")
        for srv in r.get("servers", []):
            lines.append(f"   {'✅' if srv['ok'] else '❌'} 服务器 {srv['id']} "
                         f"{'running' if srv['ok'] else '未确认 running'}")

    return "\n".join(lines)


async def main() -> int:
    start_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    accounts_str = os.getenv("LOGIN_ACCOUNTS")
    if not accounts_str:
        await tg_notify("Failed: 未配置任何账号")
        return 1

    accounts = [a.strip() for a in accounts_str.split(",") if ":" in a]
    if not accounts:
        await tg_notify("Failed: LOGIN_ACCOUNTS 格式错误，应为 email:password")
        return 1

    tasks = [login_one(email, pwd) for email, pwd in (acc.split(":", 1) for acc in accounts)]
    results = await asyncio.gather(*tasks)

    end_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    final_msg = build_report(results, start_time, end_time)
    await tg_notify(final_msg)
    print(final_msg)

    return 0 if all(r["success"] for r in results) else 1


if __name__ == "__main__":
    accounts = os.getenv('LOGIN_ACCOUNTS', '').strip()
    count = len([a for a in accounts.split(',') if ':' in a]) if accounts else 0
    print(f"[{datetime.now()}] login.py 开始运行（登录 + 进入控制台保活）", file=sys.stderr)
    print(f"Python: {sys.version.split()[0]}, 有效账号数: {count}", file=sys.stderr)
    sys.exit(asyncio.run(main()))
