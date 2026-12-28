#!/usr/bin/env python3
"""
Wispbyte 自动保活：登录 + 进入服务器控制台 + 必要时启动服务器。

只登录仪表盘做不到保活，必须进到服务器控制台；服务器没在跑时
点击 Start/Restart（处理广告流程与 Turnstile 弹窗），轮询确认 running。
账号成功 = 登录成功且其全部服务器确认 running；任一失败脚本退出码为 1，
让 workflow 结论诚实（避免假 success）。

登录/控制台/广告/Turnstile 处理移植自同账号体系下已验证可用的
Wispbyte 自动重启项目（SeleniumBase UC 模式过 Turnstile；
Playwright 点复选框过不了，页面提示 Please complete the CAPTCHA verification）。
"""

import os
import sys
import time
import random
import json
import logging
import tempfile
import subprocess
from pathlib import Path
from datetime import datetime
from typing import List, Tuple, Optional

import requests
from seleniumbase import SB
from seleniumbase.common.exceptions import TimeoutException

# ====================== 配置 ======================
LOGIN_URL = "https://wispbyte.com/client"

# 登录表单选择器：Wispbyte 登录页改版后邮箱框可能不再是 id="email"，
# 按优先级尝试多个选择器（id -> type -> name -> placeholder）
EMAIL_SELECTORS = ['input#email', 'input[type="email"]', 'input[name="email"]', 'input[placeholder*="Email"]']
PASSWORD_SELECTORS = ['input#password', 'input[type="password"]', 'input[name="password"]']

# 控制台 Start/Restart 按钮选择器：控制台页改版后按钮可能不再是 #start-btn/#restart-btn，
# 按优先级尝试多个选择器（id -> 文字 -> id 包含）
START_BUTTON_SELECTORS = [
    'button#start-btn', 'button#restart-btn',
    'button:contains("Start")', 'button:contains("Restart")',
    '[id*="start-btn"]', '[id*="restart-btn"]',
]
DASHBOARD_URL = "https://wispbyte.com/client/dashboard"
CONSOLE_URL_TEMPLATE = "https://wispbyte.com/client/servers/{identifier}/console"
REWARD_VIDEO_URL = "https://wispbyte.com/client/reward-video"

WORKSPACE = os.environ.get("GITHUB_WORKSPACE", str(Path.cwd()))
OUTPUT_DIR = Path(WORKSPACE) / "output/screenshots"
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
)
logger = logging.getLogger("wispbyte_keepalive")

for _noisy in ("seleniumbase", "selenium", "urllib3", "undetected_chromedriver"):
    logging.getLogger(_noisy).setLevel(logging.ERROR)


# ====================== 工具函数 ======================
def mask_email(email: str) -> str:
    if '@' not in email:
        return email[:1] + "***"
    local, domain = email.split('@', 1)
    masked_local = local[:1] + "***" if local else "***"
    if '.' in domain:
        parts = domain.split('.')
        tld = parts[-1]
        first_char = domain[0]
        masked_domain = f"{first_char}***.{tld}"
    else:
        masked_domain = domain[:1] + "***"
    return f"{masked_local}@{masked_domain}"


def mask_server_id(identifier: str) -> str:
    if not identifier:
        return "***"
    if len(identifier) <= 4:
        return "***"
    return identifier[:2] + "***" + identifier[-2:]


def log(msg: str, level: str = "INFO"):
    prefix = {"INFO": "[INFO]", "WARN": "[WARN]", "ERROR": "[ERROR]"}.get(level, "[INFO]")
    logger.info(f"{prefix} {msg}")


def send_tg_photo(token: str, chat_id: str, photo_path: str, caption: str):
    if not token or not chat_id:
        return
    if not photo_path or not os.path.exists(photo_path):
        log(f"截图文件不存在: {photo_path}", "WARN")
        return
    url = f"https://api.telegram.org/bot{token}/sendPhoto"
    try:
        with open(photo_path, "rb") as f:
            resp = requests.post(
                url,
                data={"chat_id": chat_id, "caption": caption},
                files={"photo": f},
                timeout=30
            )
        resp.raise_for_status()
        log("Telegram 图片通知发送成功")
    except Exception as e:
        log(f"Telegram 通知异常: {e}", "ERROR")


def restart_warp():
    log("已改用 hysteria2 节点代理，跳过 WARP 重启")
    return True
    log("正在重启 WARP 以更换 IP...")
    try:
        old_ip = requests.get("https://api.ipify.org", timeout=10).text
        log(f"当前 IP: {old_ip}")
    except Exception:
        old_ip = "未知"
    try:
        subprocess.run(["sudo", "warp-cli", "--accept-tos", "disconnect"],
                       check=False, timeout=30, capture_output=True)
        time.sleep(3)
        try:
            subprocess.run(["sudo", "warp-cli", "--accept-tos", "registration", "delete"],
                           check=True, timeout=30, capture_output=True)
        except subprocess.CalledProcessError:
            log("删除注册失败（可能未注册），继续...", "WARN")
        subprocess.run(["sudo", "warp-cli", "--accept-tos", "registration", "new"],
                       check=True, timeout=30, capture_output=True)
        time.sleep(3)
        subprocess.run(["sudo", "warp-cli", "--accept-tos", "connect"],
                       check=True, timeout=30, capture_output=True)
        time.sleep(10)
        new_ip = requests.get("https://api.ipify.org", timeout=10).text
        log(f"WARP 重连成功，新 IP: {new_ip}")
        return True
    except Exception as e:
        log(f"WARP 重连失败: {e}", "ERROR")
        return False


def take_screenshot(sb, account_index: int, suffix: str) -> str:
    timestamp = datetime.now().strftime("%H%M%S")
    filename = f"acc{account_index}-{suffix}-{timestamp}.png"
    filepath = str(OUTPUT_DIR / filename)
    try:
        sb.save_screenshot(filepath)
        log(f"📸 截图保存: {filepath}")
        return filepath
    except Exception as e:
        log(f"截图失败: {e}", "WARN")
        return ""


# ====================== 广告弹窗 CSS 屏蔽 ======================
def block_ads_modals(sb):
    """屏蔽干扰性广告弹窗（不屏蔽广告本身，只屏蔽无关弹窗）"""
    css = """
    .wisp-offer-modal, .instagram-modal, .qc-cmp2-summary-section {
        display: none !important;
    }
    """
    try:
        sb.execute_script(f'''
            var style = document.createElement('style');
            style.textContent = {json.dumps(css)};
            document.head.appendChild(style);
        ''')
        log("✅ 已注入广告屏蔽 CSS")
    except Exception as e:
        log(f"注入屏蔽 CSS 失败: {e}", "WARN")


# ====================== Turnstile 处理 ======================
def check_turnstile_solved(sb) -> bool:
    """检查当前页面/弹窗中的 Turnstile 是否已完成"""
    try:
        return bool(sb.execute_script('''
            var inp = document.querySelector('input[name="cf-turnstile-response"]');
            if (inp && inp.value && inp.value.length > 20) return true;
            var iframe = document.querySelector('iframe[src*="challenges.cloudflare.com"]');
            if (iframe && iframe.getAttribute("data-state") === "solved") return true;
            var success = document.getElementById('success');
            return !!(success && getComputedStyle(success).display !== 'none');
        '''))
    except Exception:
        return False


def _turnstile_diag(sb):
    """Turnstile 诊断：iframe 数量/位置、token 长度，帮助定位点不中还是被拒。"""
    try:
        return sb.execute_script('''
            var frames = document.querySelectorAll('iframe');
            var srcs = [];
            for (var i = 0; i < frames.length && i < 5; i++) {
                srcs.push((frames[i].src || '').slice(0, 80));
            }
            var inp = document.querySelector('input[name="cf-turnstile-response"]');
            return {iframes: frames.length, srcs: srcs,
                    token_len: inp ? inp.value.length : -1};
        ''')
    except Exception as e:
        return {"diag_error": str(e)[:100]}


def wait_for_turnstile_success(sb, timeout: int = 90) -> bool:
    """等待并点击登录页 Turnstile。点一次后耐心等，避免反复点击重置验证。"""
    log("等待 Turnstile 验证...")
    start = time.time()
    last_click = 0
    while time.time() - start < timeout:
        if check_turnstile_solved(sb):
            log("✅ Turnstile 验证成功")
            return True
        if time.time() - last_click > 25:
            try:
                sb.uc_gui_click_captcha()
                last_click = time.time()
                log(f"点击 Turnstile，诊断: {_turnstile_diag(sb)}")
            except Exception as e:
                log(f"点击 Turnstile 异常: {e}", "WARN")
        time.sleep(1)
    log(f"⏰ Turnstile 验证超时，诊断: {_turnstile_diag(sb)}", "WARN")
    return False


def handle_restart_turnstile_modal(sb, timeout: int = 90) -> bool:
    """
    处理点击 Start 后弹出的 CF Turnstile 验证弹窗。
    弹窗选择器: .wisp-start-captcha-modal
    """
    log("等待 CF Turnstile 重启验证弹窗...")
    start = time.time()

    # 先等弹窗出现（最多 20 秒）
    modal_appeared = False
    for _ in range(20):
        try:
            exists = sb.execute_script('''
                var el = document.querySelector('.wisp-start-captcha-modal');
                return !!(el && getComputedStyle(el).display !== 'none');
            ''')
            if exists:
                modal_appeared = True
                log("CF Turnstile 弹窗已出现")
                break
        except Exception:
            pass
        time.sleep(1)

    if not modal_appeared:
        # 弹窗从未出现，可能服务器已启动或不需要验证
        log("CF Turnstile 弹窗未出现，可能无需验证", "WARN")
        return True

    last_click = 0
    while time.time() - start < timeout:
        try:
            # 检查弹窗是否还存在
            modal_visible = sb.execute_script('''
                var el = document.querySelector('.wisp-start-captcha-modal');
                return !!(el && getComputedStyle(el).display !== 'none');
            ''')
            if not modal_visible:
                log("✅ CF Turnstile 弹窗已关闭，验证完成")
                return True

            # 检查是否已解决
            if check_turnstile_solved(sb):
                log("Turnstile 已解决，等待弹窗自动关闭...")
                # 等待弹窗自动关闭（最多 15 秒）
                for _ in range(15):
                    closed = sb.execute_script('''
                        var el = document.querySelector('.wisp-start-captcha-modal');
                        return !(el && getComputedStyle(el).display !== 'none');
                    ''')
                    if closed:
                        log("✅ 弹窗已自动关闭")
                        return True
                    time.sleep(1)
                # 尝试手动关闭
                try:
                    sb.execute_script('''
                        var btn = document.querySelector(
                            '.wisp-start-captcha-btn[data-action="cancel"],' +
                            '.wisp-start-captcha-modal button[type="submit"],' +
                            '.wisp-start-captcha-modal .submit-btn'
                        );
                        if (btn) btn.click();
                    ''')
                    time.sleep(2)
                    return True
                except Exception:
                    pass
                return True  # 即使关闭失败，Turnstile已完成视为成功

            # 尝试点击 Turnstile
            now = time.time()
            if now - last_click > 3:
                try:
                    sb.uc_gui_click_captcha()
                    last_click = now
                    log("CF弹窗内点击 Turnstile (uc_gui)")
                except Exception:
                    try:
                        sb.execute_script('''
                            var ts = document.querySelector(
                                '.wisp-start-captcha-modal .cf-turnstile,' +
                                '.wisp-start-captcha-modal iframe'
                            );
                            if (ts) ts.click();
                        ''')
                        last_click = now
                        log("CF弹窗内点击 Turnstile (JS)")
                    except Exception as e:
                        log(f"CF弹窗 Turnstile 点击失败: {e}", "WARN")

        except Exception as e:
            log(f"CF Turnstile 弹窗处理异常: {e}", "WARN")

        time.sleep(1)

    # 超时最终检查
    try:
        if sb.execute_script('return !document.querySelector(".wisp-start-captcha-modal") || getComputedStyle(document.querySelector(".wisp-start-captcha-modal")).display === "none";'):
            log("✅ 超时后弹窗已消失")
            return True
        if check_turnstile_solved(sb):
            log("✅ 超时后 Turnstile 已完成")
            return True
    except Exception:
        pass

    log("CF Turnstile 弹窗处理超时", "WARN")
    return False


# ====================== 广告页面处理 ======================
def _get_page_situation(sb) -> str:
    """
    检测当前页面/弹出情况，返回:
      'adblocker'  - 检测到广告拦截器页面
      'reward'     - 在广告奖励页面（reward-video page）
      'alert'      - 有 JS alert 弹窗（No ad available）
      'console'    - 在控制台页面（正常）
      'unknown'    - 未知
    """
    try:
        current_url = sb.get_current_url()
    except Exception:
        return 'unknown'

    # 检查是否在 reward video 页面
    if "reward-video" in current_url or "reward_video" in current_url:
        return 'reward'

    # 检查 AdBlocker 拦截页
    try:
        adblocker = sb.execute_script('''
            var box = document.querySelector('.check-box');
            var title = document.querySelector('.check-title');
            return !!(box || (title && title.textContent.toLowerCase().includes('adblocker')));
        ''')
        if adblocker:
            return 'adblocker'
    except Exception:
        pass

    # 检查广告按钮是否在当前页面出现（内嵌情况）
    try:
        has_embed_btn = sb.execute_script('''
            return !!(document.getElementById('embedWatchBtn') || 
                      document.getElementById('embedPlayBtn'));
        ''')
        if has_embed_btn:
            return 'reward'
    except Exception:
        pass

    return 'unknown'


def _dismiss_alert_if_present(sb) -> bool:
    """
    处理 JS alert 弹窗（如 'No ad available right now...'）
    返回 True 如果处理了弹窗
    """
    try:
        alert = sb.driver.switch_to.alert
        alert_text = alert.text
        log(f"发现 Alert 弹窗: {alert_text[:100]}")
        alert.accept()
        log("✅ Alert 弹窗已关闭（点击确定）")
        time.sleep(1)
        return True
    except Exception:
        return False


def _handle_adblocker_page(sb) -> bool:
    """
    处理广告拦截器检测页面。
    点击 'Check again' 按钮。
    """
    log("检测到广告拦截器页面，尝试点击 'Check again'...")
    try:
        sb.execute_script('''
            var btn = document.getElementById('recheck-btn');
            if (btn) btn.click();
        ''')
        log("✅ 已点击 'Check again'")
        time.sleep(3)
        return True
    except Exception as e:
        log(f"点击 'Check again' 失败: {e}", "WARN")
        return False


def _wait_for_reward_btn_ready(sb, timeout: int = 90) -> bool:
    """
    等待广告奖励页面的 embedWatchBtn 变为可点击状态。
    就绪条件：
      - embedPlayBtn 显示 (display: flex)
      - embedStatus 已隐藏（说明广告加载完成）
    """
    log(f"等待广告视频加载就绪（最长 {timeout}s）...")
    start = time.time()

    while time.time() - start < timeout:
        elapsed = int(time.time() - start)
        try:
            result = sb.execute_script('''
                var btn = document.getElementById('embedWatchBtn');
                var panel = document.getElementById('embedPlayBtn');
                var status = document.getElementById('embedStatus');

                if (!btn || !panel) return {ready: false, reason: 'no_element'};

                var panelDisplay = window.getComputedStyle(panel).display;
                var btnDisplay = window.getComputedStyle(btn).display;
                var btnVis = window.getComputedStyle(btn).visibility;

                // panel 必须是 flex（showEmbedPlayButton 设置的）
                if (panelDisplay === 'none') {
                    // 检查 embedStatus 当前内容
                    var statusText = status ? status.textContent : '';
                    return {ready: false, reason: 'panel_hidden', statusText: statusText};
                }

                return {
                    ready: btnDisplay !== 'none' && btnVis !== 'hidden',
                    reason: 'ok'
                };
            ''')

            if result and result.get('ready'):
                log("✅ 广告已就绪，Watch ad 按钮可点击")
                return True
            else:
                reason = result.get('reason', '?') if result else '?'
                status_text = result.get('statusText', '') if result else ''
                if elapsed % 10 == 0:
                    log(f"广告加载中... [{elapsed}s] reason={reason} status='{status_text[:60]}'")

        except Exception as e:
            log(f"检查广告就绪状态异常: {e}", "WARN")

        time.sleep(2)

    log(f"⏰ 广告按钮等待超时 ({timeout}s)", "WARN")
    return False


def _click_watch_ad_btn(sb) -> bool:
    """
    点击 embedWatchBtn 按钮。
    使用多种方式确保点击成功。
    """
    log("点击 'Watch ad to continue' 按钮...")
    methods = [
        # 方式1: JS click（最可靠，绕过遮挡）
        lambda: sb.execute_script('''
            var btn = document.getElementById('embedWatchBtn');
            if (!btn) return false;
            btn.click();
            return true;
        '''),
        # 方式2: SeleniumBase click
        lambda: (sb.click('#embedWatchBtn') or True),
        # 方式3: JS dispatchEvent
        lambda: sb.execute_script('''
            var btn = document.getElementById('embedWatchBtn');
            if (!btn) return false;
            btn.dispatchEvent(new MouseEvent('click', {bubbles: true, cancelable: true}));
            return true;
        '''),
    ]

    for i, method in enumerate(methods, 1):
        try:
            result = method()
            if result:
                log(f"✅ 广告按钮点击成功（方式{i}）")
                time.sleep(1)
                return True
        except Exception as e:
            log(f"广告按钮点击方式{i}失败: {e}", "WARN")

    log("❌ 所有广告按钮点击方式均失败", "ERROR")
    return False


def _wait_for_ad_completion(sb, identifier: str, timeout: int = 300) -> bool:
    """
    等待广告观看完成。
    完成信号（任意一个触发即可）：
      1. URL 回到控制台页面（含 identifier）
      2. URL 含 rewardDone=1
      3. embedStatus 显示 "starting/saving/returning/session"
      4. 页面离开 reward-video URL 且非 adblocker 页
    """
    safe_id = mask_server_id(identifier)
    log(f"广告开始播放，等待完成（最长 {timeout}s）: {safe_id}")
    start = time.time()
    console_path = f"/servers/{identifier}/console"

    while time.time() - start < timeout:
        elapsed = int(time.time() - start)
        try:
            current_url = sb.get_current_url()

            # 信号1: URL 含 rewardDone=1
            if "rewardDone=1" in current_url:
                log(f"✅ 广告完成 [rewardDone]: {safe_id}")
                return True

            # 信号2: 回到控制台
            if console_path in current_url:
                log(f"✅ 广告完成 [回到控制台]: {safe_id}")
                return True

            # 信号3: embedStatus 显示完成文字
            try:
                status_info = sb.execute_script('''
                    var st = document.getElementById('embedStatus');
                    if (!st) return {visible: false, text: ''};
                    var display = window.getComputedStyle(st).display;
                    return {
                        visible: display !== 'none',
                        text: st.textContent || ''
                    };
                ''')
                if status_info and status_info.get('visible'):
                    text = status_info.get('text', '').lower()
                    if any(kw in text for kw in ['starting', 'saving', 'returning', 'session']):
                        log(f"✅ 广告完成 [embedStatus='{text[:50]}']: {safe_id}")
                        # 等待实际跳转
                        time.sleep(8)
                        return True
            except Exception:
                pass

            # 信号4: 离开 reward 页面
            if "reward-video" not in current_url and elapsed > 10:
                situation = _get_page_situation(sb)
                if situation not in ('reward', 'adblocker', 'unknown'):
                    log(f"✅ 广告完成 [页面已跳转到: {current_url[:80]}]: {safe_id}")
                    return True

            if elapsed % 15 == 0:
                log(f"等待广告完成... [{elapsed}s] URL={current_url[:60]}")

        except Exception as e:
            log(f"广告完成检测异常: {e}", "WARN")

        time.sleep(3)

    log(f"⚠️ 广告等待超时 ({timeout}s): {safe_id}", "WARN")
    return False


def handle_reward_ad_flow(sb, identifier: str, console_url: str) -> bool:
    """
    完整广告流程处理器。
    在点击 Start 按钮后调用。

    处理以下所有情况：
      A. 跳转到 reward-video 页面 → 等待按钮 → 点击 → 等待完成
      B. Alert 弹窗 "No ad available" → 关闭弹窗 → 继续（走CF验证）
      C. AdBlocker 检测页 → 点击 Check again → 重新检测
      D. 没有广告页面 → 直接返回 True（继续CF验证）

    返回 True 表示可以继续执行 CF 验证流程
    """
    safe_id = mask_server_id(identifier)
    log(f"广告流程处理开始: {safe_id}")

    # 等待页面响应（最多 15 秒）
    ad_flow_timeout = 15
    start = time.time()

    while time.time() - start < ad_flow_timeout:
        # 优先处理 Alert 弹窗（因为 alert 会阻塞其他操作）
        if _dismiss_alert_if_present(sb):
            log("✅ 已处理 Alert 弹窗（无广告情况），继续CF验证")
            return True

        situation = _get_page_situation(sb)
        log(f"当前页面情况: {situation}")

        if situation == 'reward':
            # 进入广告观看流程
            return _execute_reward_ad_watch(sb, identifier)

        elif situation == 'adblocker':
            # 处理广告拦截器检测页
            log("检测到广告拦截器页面")
            _handle_adblocker_page(sb)
            time.sleep(3)
            # 再次检查（可能变成 reward 或 alert）
            continue

        elif situation == 'console':
            log("当前在控制台页面，无需处理广告")
            return True

        time.sleep(1)

    # 超时：再检查一次 alert
    if _dismiss_alert_if_present(sb):
        log("✅ 超时后处理 Alert 弹窗")
        return True

    log("广告流程等待超时，继续执行CF验证", "WARN")
    return True


def _execute_reward_ad_watch(sb, identifier: str) -> bool:
    """
    在 reward-video 页面执行完整广告观看流程。
    返回 True 表示广告流程结束（无论成功与否都应继续CF验证）
    """
    safe_id = mask_server_id(identifier)
    log(f"进入广告观看流程: {safe_id}")

    # 等待 Watch ad 按钮就绪
    btn_ready = _wait_for_reward_btn_ready(sb, timeout=90)

    if not btn_ready:
        # 按钮未就绪，检查是否有 alert（No ad available）
        if _dismiss_alert_if_present(sb):
            log("✅ 广告按钮未就绪但检测到 Alert（无广告），继续CF验证")
            return True

        # 检查是否 failRewardReturn 已经把页面跳回
        current_url = sb.get_current_url()
        if "reward-video" not in current_url:
            log(f"广告页面已自动跳转: {current_url[:80]}")
            return True

        log("广告按钮未就绪，继续CF验证", "WARN")
        return True

    # 在点击前再检查一次 alert
    if _dismiss_alert_if_present(sb):
        log("✅ 点击前检测到 Alert（无广告），继续CF验证")
        return True

    # 点击 Watch ad 按钮
    if not _click_watch_ad_btn(sb):
        log("广告按钮点击失败，继续CF验证", "WARN")
        return True

    # 等待广告完成
    _wait_for_ad_completion(sb, identifier, timeout=300)

    # 广告完成后处理可能的 alert
    _dismiss_alert_if_present(sb)

    log(f"广告流程结束: {safe_id}")
    return True


# ====================== 登录流程 ======================
def find_visible_selector(sb, candidates, timeout=5):
    """按顺序尝试多个选择器，返回第一个可见的，未找到返回 None。"""
    for sel in candidates:
        try:
            sb.wait_for_element_visible(sel, timeout=timeout)
            return sel
        except Exception:
            continue
    return None



def _page_diag(sb):
    """页面诊断：Turnstile 对象/容器/相关资源加载情况。"""
    try:
        return sb.execute_script('''
            var out = {};
            out.turnstile_obj = typeof window.turnstile;
            var c = document.querySelector('.cf-turnstile')
                 || document.querySelector('[class*="turnstile"]')
                 || document.querySelector('[id*="turnstile"]');
            out.container = c ? c.outerHTML.slice(0, 300) : null;
            out.cf_resources = performance.getEntriesByType('resource')
                .filter(function(r) {
                    return r.name.indexOf('cloudflare') >= 0
                        || r.name.indexOf('turnstile') >= 0;
                })
                .map(function(r) {
                    return [r.name.slice(0, 90), r.transferSize,
                            Math.round(r.duration)];
                });
            return out;
        ''')
    except Exception as e:
        return {"diag_error": str(e)[:100]}


def _slow_type(sb, selector, text):
    """逐字慢速输入，模拟真人打字节奏。"""
    el = sb.find_element(selector)
    el.click()
    time.sleep(random.uniform(0.3, 0.7))
    for ch in text:
        el.send_keys(ch)
        time.sleep(random.uniform(0.05, 0.15))


def login(sb, email: str, password: str) -> bool:
    # Turnstile 组件偶尔加载失败（human check couldn't load），
    # 重新加载登录页重试多次，每次都是全新的验证。
    turnstile_ok = False
    for attempt in range(1, 5):
        log(f"访问登录页（第 {attempt} 次尝试）...")
        sb.uc_open_with_reconnect(LOGIN_URL, reconnect_time=10)
        time.sleep(4)

        email_sel = find_visible_selector(sb, EMAIL_SELECTORS, timeout=8)
        if not email_sel:
            log("未找到登录表单，重新加载...", "WARN")
            continue
        log(f"✅ 找到登录表单 ({email_sel})")
        log(f"页面诊断: {_page_diag(sb)}")

        # 先等 Turnstile 组件初始化并尝试验证，再填表，
        # 避免秒填表单被判机器人行为。
        log("等待 Turnstile 组件初始化...")
        time.sleep(8)
        if wait_for_turnstile_success(sb, timeout=45):
            log("填写登录信息（慢速输入）...")
            _slow_type(sb, email_sel, email)
            password_sel = find_visible_selector(sb, PASSWORD_SELECTORS, timeout=8)
            if not password_sel:
                log("未找到密码输入框", "ERROR")
                return False
            _slow_type(sb, password_sel, password)
            time.sleep(1)
            turnstile_ok = True
            break
        log(f"Turnstile 未通过，诊断: {_page_diag(sb)}", "WARN")
        log("重新加载登录页重试...", "WARN")
        time.sleep(3)

    if not turnstile_ok:
        log("登录 Turnstile 多次重试仍未通过", "ERROR")
        return False

    log("提交登录...")
    submitted = False
    for btn_sel in ['button.login-btn', 'button:contains("Log In")']:
        try:
            sb.click(btn_sel)
            submitted = True
            break
        except Exception:
            continue
    if not submitted:
        sb.execute_script('var f=document.querySelector("form#login-form"); if(f){f.submit();}')

    log("等待跳转到仪表盘...")
    for _ in range(15):
        if "/dashboard" in sb.get_current_url() or "/client/dashboard" in sb.get_current_url():
            log("已跳转到仪表盘")
            break
        time.sleep(1)
    else:
        log("登录后未成功跳转到仪表盘", "ERROR")
        return False

    block_ads_modals(sb)

    DASHBOARD_SELECTORS = [
        'div.server-list', 'div.servers-container', 'div.card',
        'div.server-card', 'table', 'main', 'section', '#app',
    ]
    dashboard_ready = False
    for sel in DASHBOARD_SELECTORS:
        try:
            sb.wait_for_element_present(sel, timeout=3)
            dashboard_ready = True
            log(f"✅ 仪表盘已就绪 ({sel})")
            break
        except Exception:
            continue

    if not dashboard_ready:
        try:
            body_len = sb.execute_script("return document.body.innerText.length")
            if body_len and int(body_len) > 100:
                log("✅ 仪表盘页面有内容，继续执行")
                dashboard_ready = True
        except Exception:
            pass

    if not dashboard_ready:
        log("仪表盘结构未识别，但继续执行", "WARN")

    log("✅ 登录成功并进入仪表盘")
    return True


# ====================== 获取服务器列表 ======================
def get_servers(sb) -> List[str]:
    log("通过 fetch 请求服务器列表...")
    try:
        result = sb.execute_async_script('''
            var callback = arguments[arguments.length - 1];
            fetch('/client/api/servers/status', {
                method: 'GET',
                headers: { 'Accept': 'application/json' }
            })
            .then(function(res) { return res.json(); })
            .then(function(data) {
                if (data.servers) {
                    callback(data.servers.map(function(s) { return s.identifier; }));
                } else {
                    callback([]);
                }
            })
            .catch(function(err) { callback([]); });
        ''')
        if result and isinstance(result, list):
            ids = [str(i) for i in result if i]
            if ids:
                masked = [mask_server_id(i) for i in ids]
                log(f"成功获取服务器列表，共 {len(ids)} 台: {masked}")
                return ids
    except Exception as e:
        log(f"fetch 请求失败: {e}", "ERROR")

    # 备用 DOM 提取
    try:
        dom_ids = sb.execute_script('''
            var cards = document.querySelectorAll(
                '[data-server-id], .server-card, .server-item'
            );
            return Array.from(cards).map(function(el) {
                return el.getAttribute('data-server-id') || el.id;
            }).filter(Boolean);
        ''')
        if dom_ids:
            masked = [mask_server_id(i) for i in dom_ids]
            log(f"从 DOM 提取到服务器，共 {len(dom_ids)} 台: {masked}")
            return list(dom_ids)
    except Exception as e:
        log(f"DOM 提取失败: {e}", "WARN")

    log("未能获取任何服务器标识符", "ERROR")
    return []

# ====================== 服务器状态 / 保活 ======================
def get_server_state(sb, identifier: str) -> Optional[str]:
    """通过状态 API 查询单台服务器 current_state，失败返回 None。"""
    status_script = f'''
        var callback = arguments[arguments.length - 1];
        var serverId = {json.dumps(identifier)};
        fetch('/client/api/servers/status', {{
            method: 'GET',
            headers: {{ 'Accept': 'application/json' }}
        }})
        .then(function(res) {{ return res.json(); }})
        .then(function(data) {{
            var server = data.servers.find(function(s) {{
                return s.identifier === serverId;
            }});
            callback(server ? server.current_state : null);
        }})
        .catch(function() {{ callback(null); }});
    '''
    try:
        return sb.execute_async_script(status_script)
    except Exception:
        return None


def keepalive_server(sb, identifier: str) -> bool:
    """
    进入服务器控制台保活：
    1. 导航到控制台（进服务器本身就是保活动作）
    2. 已 running 直接成功，不无谓重启
    3. 未 running 点击 Start，处理广告流程与 CF Turnstile 弹窗
    4. 轮询确认 running
    """
    console_url = CONSOLE_URL_TEMPLATE.format(identifier=identifier)
    safe_id = mask_server_id(identifier)
    log(f"{'─'*40}")
    log(f"保活服务器: {safe_id}")
    log(f"{'─'*40}")

    # ── Step 1: 导航到控制台 ──
    log(f"导航到控制台: {safe_id}")
    sb.get(console_url)
    time.sleep(5)
    block_ads_modals(sb)

    # ── Step 2: 已 running 则保活完成 ──
    state = get_server_state(sb, identifier)
    log(f"服务器 {safe_id} 当前状态: {state or '未知'}")
    if state and 'running' in str(state).lower():
        log(f"✅ 服务器 {safe_id} 已在 running，进入控制台保活完成")
        return True

    # ── Step 3: 点击 Start / Restart ──
    start_sel = find_visible_selector(sb, START_BUTTON_SELECTORS, timeout=8)
    if not start_sel:
        clicked = sb.execute_script('''
            var btns = [...document.querySelectorAll('button')];
            var b = btns.find(function(x) {
                return /start|restart/i.test(x.textContent) && x.offsetParent !== null;
            });
            if (b) { b.click(); return b.textContent.trim(); }
            return null;
        ''')
        if clicked:
            log(f"✅ 已通过 JS 点击 Start/Restart 按钮 ({clicked})")
        else:
            log("未找到 Start/Restart 按钮", "ERROR")
            return False
    else:
        log(f"找到 Start/Restart 按钮 ({start_sel})")
        try:
            sb.click(start_sel)
            log("✅ 已点击 Start/Restart 按钮")
        except Exception:
            try:
                sb.execute_script(f'document.querySelector({json.dumps(start_sel)}).click()')
                log("✅ 已通过 JS 点击 Start/Restart 按钮")
            except Exception as e:
                log(f"点击 Start/Restart 失败: {e}", "ERROR")
                return False

    time.sleep(3)

    # ── Step 4: 处理广告流程 ──
    log("=== 开始处理广告流程 ===")
    handle_reward_ad_flow(sb, identifier, console_url)
    log("=== 广告流程处理完毕 ===")

    # ── Step 5: 确保回到控制台页面 ──
    time.sleep(2)
    current_url = sb.get_current_url()
    if identifier not in current_url or "reward" in current_url:
        log(f"当前不在控制台页面（{current_url[:80]}），重新导航...")
        sb.get(console_url)
        time.sleep(5)
        block_ads_modals(sb)
    else:
        log("当前在控制台页面，无需重新导航")
        block_ads_modals(sb)

    # ── Step 6: 处理 CF Turnstile 验证弹窗 ──
    log("=== 开始处理 CF Turnstile 验证 ===")
    cf_result = handle_restart_turnstile_modal(sb, timeout=90)
    if not cf_result:
        log("CF Turnstile 验证失败", "WARN")
    else:
        log("=== CF Turnstile 验证完成 ===")

    block_ads_modals(sb)

    # ── Step 7: 轮询服务器状态 ──
    log(f"开始轮询服务器状态（最长 90 秒）: {safe_id}")
    start_poll = time.time()
    while time.time() - start_poll < 90:
        state = get_server_state(sb, identifier)
        if state and 'running' in str(state).lower():
            log(f"✅ 服务器 {safe_id} 状态: {state}，启动成功！")
            return True
        log(f"当前状态: {state or '未知'}，5s 后重试...")
        time.sleep(5)

    state = get_server_state(sb, identifier)
    if state and 'running' in str(state).lower():
        log(f"✅ 最终检查成功: {safe_id} 状态: {state}")
        return True
    log(f"❌ 轮询超时，最终状态: {state or '未知'}", "ERROR")
    return False


# ====================== 账号处理 ======================
def process_account(idx: int, email: str, password: str, tg_token: str, tg_chat: str) -> dict:
    log(f"{'='*50}")
    log(f"开始处理账号 {idx} | {mask_email(email)}")
    log(f"{'='*50}")

    result = {"email": email, "success": False, "servers": []}
    user_data_dir = tempfile.mkdtemp(prefix=f"wisp_usr_{idx}_")
    with SB(uc=True, test=True, locale="en", xvfb=True,
            user_data_dir=user_data_dir,
            chromium_arg="--disable-blink-features=AutomationControlled,--proxy-server=socks5://127.0.0.1:1080") as sb:
        try:
            # 时区与节点出口（美国西部）对齐，减少指纹不一致
            try:
                sb.execute_cdp_cmd("Emulation.setTimezoneOverride",
                                   {"timezoneId": "America/Los_Angeles"})
            except Exception:
                pass
            if not login(sb, email, password):
                screenshot = take_screenshot(sb, idx, "login-fail")
                send_tg_photo(tg_token, tg_chat, screenshot,
                              f"❌ 登录失败\n账号: {mask_email(email)}\n\nWispbyte 自动保活")
                return result

            servers = get_servers(sb)
            if not servers:
                screenshot = take_screenshot(sb, idx, "no-server")
                send_tg_photo(tg_token, tg_chat, screenshot,
                              f"❌ 未找到服务器\n账号: {mask_email(email)}\n\nWispbyte 自动保活")
                return result

            all_ok = True
            for server_id in servers:
                ok = keepalive_server(sb, server_id)
                result["servers"].append({"id": mask_server_id(server_id), "ok": ok})
                if not ok:
                    all_ok = False
                    screenshot = take_screenshot(sb, idx, "keepalive-fail")
                    send_tg_photo(tg_token, tg_chat, screenshot,
                                  f"❌ 保活失败（未确认 running）\n账号: {mask_email(email)}\n"
                                  f"服务器: {mask_server_id(server_id)}\n\nWispbyte 自动保活")

            result["success"] = all_ok
            return result

        except Exception as e:
            log(f"账号 {idx} 处理异常: {e}", "ERROR")
            screenshot = take_screenshot(sb, idx, "exception")
            send_tg_photo(tg_token, tg_chat, screenshot,
                          f"❌ 脚本异常\n账号: {mask_email(email)}\n信息: {str(e)[:200]}\n\nWispbyte 自动保活")
            return result


def send_tg_message(token: str, chat_id: str, text: str):
    if not token or not chat_id:
        log("未设置 TG_BOT_TOKEN / TG_CHAT_ID，跳过通知", "WARN")
        return
    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data={"chat_id": chat_id, "text": text, "parse_mode": "HTML",
                  "disable_web_page_preview": True},
            timeout=30,
        )
        resp.raise_for_status()
    except Exception as e:
        log(f"Telegram 消息发送失败: {e}", "ERROR")


def build_report(results, start_time, end_time) -> str:
    success = [r for r in results if r["success"]]
    failed = [r for r in results if not r["success"]]
    lines = [
        "Wispbyte 自动保活报告",
        "目标: <a href='https://wispbyte.com/client'>控制面板</a>",
        f"时间: {start_time} → {end_time}",
        f"结果: <b>{len(success)} 成功</b> | <b>{len(failed)} 失败</b>",
        "",
    ]
    for r in results:
        mark = "✅" if r["success"] else "❌"
        lines.append(f"{mark} <code>{r['email']}</code>")
        for srv in r.get("servers", []):
            lines.append(f"   {'✅' if srv['ok'] else '❌'} 服务器 {srv['id']} "
                         f"{'running' if srv['ok'] else '未确认 running'}")
    return "\n".join(lines)


# ====================== 入口 ======================
def main():
    tg_token = os.environ.get("TG_BOT_TOKEN", "").strip()
    tg_chat = os.environ.get("TG_CHAT_ID", "").strip()
    if not tg_token or not tg_chat:
        log("缺少 TG_BOT_TOKEN 或 TG_CHAT_ID，通知功能将不可用", "WARN")

    accounts_str = os.environ.get("LOGIN_ACCOUNTS", "").strip()
    accounts = []
    for part in accounts_str.split(","):
        part = part.strip()
        if ":" in part:
            email, pwd = part.split(":", 1)
            if email.strip() and pwd.strip():
                accounts.append((email.strip(), pwd.strip()))
    if not accounts:
        log("未配置任何账号（LOGIN_ACCOUNTS 应为 email:password，多个逗号分隔）", "ERROR")
        send_tg_message(tg_token, tg_chat, "Failed: 未配置任何账号")
        sys.exit(1)

    start_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    results = []
    for idx, (email, password) in enumerate(accounts, start=1):
        if idx > 1:
            restart_warp()
        results.append(process_account(idx, email, password, tg_token, tg_chat))
        if idx < len(accounts):
            time.sleep(5)

    end_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    report = build_report(results, start_time, end_time)
    send_tg_message(tg_token, tg_chat, report)
    print(report)

    if not all(r["success"] for r in results):
        log("存在保活失败的账号", "ERROR")
        sys.exit(1)
    log("全部账号保活成功")


if __name__ == "__main__":
    main()
