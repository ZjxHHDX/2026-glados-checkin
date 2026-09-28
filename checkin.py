#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
2026 GLaDOS 自动签到 (积分增强版)

功能：
- 全自动签到
- 精准获取当前积分 (Points)
- 积分达标自动兑换会员天数（默认 500 分兑换 100 天，可配置/关闭）
- PushPlus 微信推送（包含积分、剩余天数、签到结果、兑换结果）
- 智能多域名切换 (优先 glados.cloud)
- 支持 Cookie-Editor 导出格式
"""

import html
import json
import os
import re
import sys
import time
import urllib.parse
from datetime import datetime

import requests

# Fix Windows Unicode Output
if sys.platform.startswith('win'):
    sys.stdout.reconfigure(encoding='utf-8')

# ================= 配置 =================

# 默认 User-Agent (现代主流浏览器)
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
)

USER_AGENT = os.environ.get("GLADOS_UA", "").strip() or os.environ.get("USER_AGENT", "").strip() or DEFAULT_UA

HEADERS = {
    'User-Agent': USER_AGENT,
    'Content-Type': 'application/json;charset=UTF-8',
    'Accept': 'application/json, text/plain, */*',
}

def get_configured_domains():
    pref = os.environ.get("GLADOS_DOMAIN", "").strip().rstrip('/')
    base = [
        "https://glados.rocks",
        "https://glados.cloud",
        "https://glados.network",
    ]
    if pref:
        if not pref.startswith("http"):
            pref = "https://" + pref
        return [pref] + [d for d in base if d != pref]
    return base

DOMAINS = get_configured_domains()

NORMAL_CHECKIN_MESSAGES = (
    "checkin! got",
    "checkin repeats! please try tomorrow",
    "today's observation logged",
    "已签到",
    "重复签到",
    "请明天再来",
)

# 积分兑换计划 (#11)：消耗 points 积分兑换 days 天会员。
# 通过环境变量 EXCHANGE_PLAN 选择，默认 plan500（500 分兑换 100 天），
# 设为 off 关闭自动兑换。
EXCHANGE_PLANS = {
    "plan100": {"points": 100, "days": 10},
    "plan200": {"points": 200, "days": 30},
    "plan500": {"points": 500, "days": 100},
}

EXCHANGE_DISABLED_VALUES = ("", "off", "no", "none", "false", "0", "disabled")

# ================= 工具函数 =================

def log(msg):
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)

def parse_cookie_chunk(text: str):
    """从一段文本中提取账号的 Cookie，支持 DevTools 表格复制、键值对及 JSON"""
    if not text:
        return None
    text = text.strip()

    # Case A: JSON 格式 {"token": "..."}
    if text.startswith('{'):
        try:
            d = json.loads(text)
            if 'token' in d:
                return f"koa:sess={d['token']}"
        except Exception:
            pass

    # Case B: 单独的 JWT Token (eyJ...)
    if text.count('.') == 2 and '=' not in text and '\t' not in text and '\n' not in text and len(text) > 50:
        return f"koa:sess={text.strip()}"

    # Case C: 键值对提取（支持制表符 \t、等号 =、冒号 : 或换行/分号分割）
    raw_items = re.split(r'[\r\n;]+', text)
    cookie_dict = {}

    for item in raw_items:
        item = item.strip()
        if not item:
            continue

        k, v = None, None
        if '\t' in item:
            parts = item.split('\t')
            if len(parts) >= 2:
                k, v = parts[0].strip(), parts[1].strip()
        elif '=' in item:
            parts = item.split('=', 1)
            k, v = parts[0].strip(), parts[1].strip()
        elif ':' in item and not (item.startswith('koa:') or item.startswith('gld:')):
            parts = item.split(':', 1)
            k, v = parts[0].strip(), parts[1].strip()
        else:
            m = re.match(r'^([a-zA-Z0-9_:\.\-]+)[\s:=]+(.*)$', item)
            if m:
                k, v = m.group(1).strip(), m.group(2).strip()

        if k and v:
            v = v.strip('"').strip("'").strip()
            if '\t' in v:
                v = v.split('\t')[0].strip('"').strip("'").strip()
            cookie_dict[k] = v

    if cookie_dict:
        # 优先保留 GLaDOS 相关的认证 Cookie（过滤掉无关的 _ga, _gid 等追踪 Cookie）
        relevant_keys = [k for k in cookie_dict if 'koa:' in k or 'gld:' in k]
        if relevant_keys:
            pairs = [f"{k}={cookie_dict[k]}" for k in relevant_keys]
        else:
            pairs = [f"{k}={v}" for k, v in cookie_dict.items()]
        return '; '.join(pairs)

    # 兜底清理非法字符
    return text.replace('\r', '').replace('\n', '; ').replace('\t', ' ').strip()

def parse_cookies(raw: str):
    """
    智能解析 GLADOS_COOKIE，全面支持：
    1. 标准格式: koa:sess=xxx; koa:sess.sig=yyy
    2. 浏览器 DevTools Application -> Cookies 表格多行复制 (含制表符 \t、引号等)
    3. Cookie-Editor 导出的 JSON 数组格式
    4. 多账号: 以 '&' 分隔，或者多行多账号配置
    5. 单独的 JWT 字符串 (eyJ...)
    """
    if not raw or not raw.strip():
        return []
    raw = raw.strip()

    # 1. Cookie-Editor 导出的 JSON 数组格式
    if raw.startswith('['):
        try:
            items = json.loads(raw)
            if isinstance(items, list):
                cookie_map = {}
                for item in items:
                    if isinstance(item, dict) and 'name' in item and 'value' in item:
                        cookie_map[item['name']] = str(item['value']).strip('"').strip("'")
                relevant_keys = [k for k in cookie_map if 'koa:' in k or 'gld:' in k]
                if relevant_keys:
                    pairs = [f"{k}={cookie_map[k]}" for k in relevant_keys]
                    return ['; '.join(pairs)]
        except Exception:
            pass

    # 2. 以 '&' 分隔的多账号
    if '&' in raw:
        chunks = [c.strip() for c in raw.split('&') if c.strip()]
        result = []
        for ch in chunks:
            result.extend(parse_cookies(ch))
        return result

    # 3. 按行检查：判断是多行属于同一个账号，还是每行一个账号
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    koa_count = sum(
        1 for line in lines
        if re.search(r'koa:sess(?!\.sig)', line) or (line.count('.') == 2 and len(line) > 50 and '=' not in line and '\t' not in line)
    )

    if koa_count > 1:
        # 存在多个独立 session 的行，说明是多账号
        accounts = []
        current = []
        for line in lines:
            is_new_account = bool(
                re.search(r'koa:sess(?!\.sig)', line) or
                (line.count('.') == 2 and len(line) > 50 and '=' not in line and '\t' not in line)
            )
            if is_new_account and current and any(re.search(r'koa:sess(?!\.sig)', c) for c in current):
                accounts.append('\n'.join(current))
                current = [line]
            else:
                current.append(line)
        if current:
            accounts.append('\n'.join(current))

        result = []
        for acc in accounts:
            parsed = parse_cookie_chunk(acc)
            if parsed:
                result.append(parsed)
        return result

    # 4. 单账号（即使多行也合并处理）
    parsed = parse_cookie_chunk(raw)
    return [parsed] if parsed else []

def extract_cookie(raw: str):
    """提取 Cookie，向后兼容"""
    res = parse_cookies(raw)
    return res[0] if res else None

def get_cookies():
    raw = os.environ.get("GLADOS_COOKIE", "")
    if not raw:
        log("❌ 未配置 GLADOS_COOKIE")
        return []
    return parse_cookies(raw)


def is_normal_checkin_result(result):
    """Return True for a new check-in or a harmless already-checked-in response."""
    if not isinstance(result, dict):
        return False

    if result.get('reason') == 'device-mismatch' or result.get('code') == 4:
        return False

    message = str(result.get('message', '')).strip().lower()
    if any(marker in message for marker in NORMAL_CHECKIN_MESSAGES):
        return True

    # GLaDOS has historically used code=0 for successful check-ins. Newer
    # duplicate/observation responses can use code=1 and are handled above.
    return result.get('code') == 0


def is_auth_error(result):
    """判断是否为认证/权限失效（此类错误重试无意义，应快速终止并提醒用户）"""
    if not isinstance(result, dict):
        return False
    if result.get('code') in (-2, -1):
        return True
    msg = str(result.get('message', '')).lower()
    if '没有权限' in msg or 'not authorized' in msg or 'permission denied' in msg:
        return True
    return False


def checkin_with_retry(client, attempts=2, delay_seconds=10):
    """Retry transient/unknown check-in failures without sending duplicate alerts."""
    attempts = max(1, attempts)
    last_result = None

    for attempt in range(1, attempts + 1):
        last_result = client.checkin()
        if is_normal_checkin_result(last_result):
            return last_result, True

        if last_result and (last_result.get('code') == 4 or last_result.get('reason') == 'device-mismatch'):
            log("⚠️ 检测到设备环境校验不匹配 (device-mismatch)，停止盲目重试。")
            break

        if is_auth_error(last_result):
            log("❌ 检测到认证失败 (没有权限/Cookie已失效)，停止盲目重试。")
            break

        if attempt < attempts:
            log(f"⚠️ 签到第 {attempt}/{attempts} 次失败，{delay_seconds} 秒后重试")
            time.sleep(max(0, delay_seconds))

    return last_result, False

# ================= 核心逻辑 =================

class GLaDOS:
    def __init__(self, cookie):
        self.cookie = cookie
        self.domains = list(DOMAINS)
        self.domain = self.domains[0]
        self.email = "?"
        self.left_days = "?"
        self.points = "?"
        self.points_change = "?"
        self.exchange_info = ""
        self.exchange_result = ""
        self.plan = "?"

    def req(self, method, path, data=None, form=False, token_override=None):
        """带自动域名切换与智能域名重定向的请求；form=True 时以表单提交（兑换接口要求）"""
        for d in self.domains:
            try:
                url = f"{d}{path}"
                h = HEADERS.copy()
                h['Cookie'] = str(self.cookie or '').replace('\r', '').replace('\n', '; ').strip()
                h['Origin'] = d
                h['Referer'] = f"{d}/console/checkin"

                post_data = data
                # 签到接口：按当前请求域名的 hostname 动态匹配 token（如 glados.rocks / glados.cloud）
                if path == '/api/user/checkin' and not form:
                    host = urllib.parse.urlparse(d).hostname or 'glados.rocks'
                    post_data = {'token': token_override or host}

                if form:
                    # 表单提交交给 requests 自动设置 Content-Type，
                    # 手动预设 JSON 头会被兑换接口拒绝。
                    h.pop('Content-Type', None)
                    resp = requests.post(url, headers=h, data=post_data, timeout=(5, 10))
                elif method == 'GET':
                    resp = requests.get(url, headers=h, timeout=(5, 10))
                else:
                    resp = requests.post(url, headers=h, json=post_data, timeout=(5, 10))

                if resp.status_code == 200:
                    self.domain = d  # 记录当前工作的域名
                    payload = resp.json()

                    # 检查服务端是否提示迁移到新域名（例如 "please checkin via https://glados.cloud"）
                    msg = str(payload.get('message', ''))
                    if 'please checkin via' in msg.lower():
                        match = re.search(r'https?://[^/\s\'"]+', msg)
                        if match:
                            target_domain = match.group(0).rstrip('/')
                            if target_domain != d:
                                log(f"🔄 检测到域名跳转指引: 从 {d} 切换到 {target_domain}...")
                                if target_domain in self.domains:
                                    self.domains.remove(target_domain)
                                self.domains.insert(0, target_domain)
                                return self.req(method, path, data, form, token_override)

                    return payload
                log(f"⚠️ {d} 返回 HTTP {resp.status_code}")
            except (requests.RequestException, ValueError) as e:
                log(f"⚠️ {d} 请求失败: {e}")
                continue
        return None

    def get_status(self):
        """获取状态：天数、邮箱"""
        res = self.req('GET', '/api/user/status')
        if res and 'data' in res:
            d = res['data']
            self.email = d.get('email', 'Unknown')
            self.left_days = str(d.get('leftDays', '?')).split('.')[0]
            return True
        return False

    def get_points(self):
        """获取积分、变化历史、兑换计划"""
        res = self.req('GET', '/api/user/points')
        if res and 'points' in res:
            # 当前积分
            self.points = str(res.get('points', '0')).split('.')[0]
            
            # 最近一次积分变化
            history = res.get('history', [])
            if history:
                last = history[0]
                change = str(last.get('change', '0')).split('.')[0]
                if not change.startswith('-'):
                    change = '+' + change
                self.points_change = change
            
            # 兑换计划
            plans = res.get('plans', {})
            pts = int(float(self.points))
            exchange_lines = []
            for plan_data in plans.values():
                need = int(plan_data.get('points', 0))
                days = plan_data.get('days', '?')
                if pts >= need:
                    exchange_lines.append(f"✅ {need}分→{days}天 (可兑换)")
                else:
                    exchange_lines.append(f"❌ {need}分→{days}天 (差{need-pts}分)")
            self.exchange_info = "<br>".join(exchange_lines)
            return True
        return False

    def checkin(self):
        """执行签到：自动适配当前域名的 token"""
        return self.req('POST', '/api/user/checkin')

    def exchange(self, plan):
        """兑换会员天数：表单提交 planType (plan100/plan200/plan500)"""
        return self.req('POST', '/api/user/exchange', {'planType': plan}, form=True)

# ================= 自动兑换 (#11) =================

def get_exchange_plan():
    """读取自动兑换配置，返回计划 ID；关闭或无效时返回 None"""
    raw = os.environ.get("EXCHANGE_PLAN", "plan500").strip().lower()
    if raw in EXCHANGE_DISABLED_VALUES:
        return None
    if raw in EXCHANGE_PLANS:
        return raw
    log(f"⚠️ EXCHANGE_PLAN 值 '{raw}' 无效 (可选: {'/'.join(EXCHANGE_PLANS)}/off)，本次跳过兑换")
    return None


def auto_exchange(g, plan_id):
    """积分达标时自动兑换会员天数，返回用于推送的兑换说明"""
    info = EXCHANGE_PLANS[plan_id]
    need, days = info["points"], info["days"]

    try:
        pts = int(float(g.points))
    except (TypeError, ValueError):
        log("⚠️ 积分查询失败，跳过兑换")
        return "⚠️ 兑换跳过(积分查询失败)"

    if pts < need:
        return f"⏭️ 积分不足({pts}/{need})，攒够自动兑换{days}天"

    res = g.exchange(plan_id)
    if res and res.get('code') == 0:
        log(f"🎁 自动兑换成功: {need}分 → +{days}天")
        # 兑换消耗积分、增加天数，刷新后推送里才是最新数据
        g.get_status()
        g.get_points()
        return f"🎁 兑换成功 +{days}天 (消耗{need}分)"

    err = res.get('message', 'Failure') if res else "Network Error"
    log(f"⚠️ 自动兑换失败: {err}")
    return f"⚠️ 兑换失败({err})"

# ================= 主程序 =================

def pushplus(token, title, content):
    if not token:
        return False
    try:
        url = "https://www.pushplus.plus/send"
        response = requests.post(
            url,
            json={'token': token, 'title': title, 'content': content, 'template': 'html'},
            timeout=10,
        )
        response.raise_for_status()
        payload = response.json()
        if payload.get('code') not in (None, 0, 200):
            raise RuntimeError(payload.get('msg', f"PushPlus code={payload.get('code')}"))
        log("✅ PushPlus 推送成功")
        return True
    except (requests.RequestException, ValueError, RuntimeError) as e:
        log(f"❌ PushPlus 推送失败: {e}")
        return False

def telegram_push(token, chat_id, title, content):
    if not token or not chat_id: return
    try:
        import re
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        # Convert HTML to be Telegram-compatible
        text = f"<b>{title}</b>\n\n{content}"
        
        # 1. Block elements replacements (handle tags with attributes)
        text = text.replace("<br>", "\n")
        # Handle H3 tags
        text = re.sub(r"<h3[^>]*>", "<b>", text)
        text = text.replace("</h3>", "</b>\n")
        
        # 2. Paragraph and Div tags
        text = re.sub(r"<(div|p)[^>]*>", "", text)
        text = re.sub(r"</(div|p)>", "\n", text)
        
        # 3. Span and small tags
        text = re.sub(r"<(span|small)[^>]*>", "", text)
        text = re.sub(r"</(span|small)>", "", text)
        
        # 4. Final cleaning: Strip all HTML tags EXCEPT the ones supported by Telegram: b, i, u, s, a, code, pre
        text = re.sub(r"<(?!\/?(b|i|u|s|a|code|pre)\b)[^>]+>", "", text)
        
        # 5. Dedent each line to fix alignment issues caused by HTML template indentation
        lines = [line.strip() for line in text.split('\n')]
        text = "\n".join(lines)
        
        # 6. Collapse multiple newlines
        text = re.sub(r"\n\s*\n", "\n\n", text).strip()
        
        data = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML"
        }
        resp = requests.post(url, json=data, timeout=10)
        if resp.status_code != 200:
            log(f"❌ Telegram 推送失败: HTTP {resp.status_code}")
            return False
        log("✅ Telegram 推送成功")
        return True
    except (requests.RequestException, ValueError) as e:
        log(f"❌ Telegram 推送失败: {e}")
        return False

def main():
    log("🚀 2026 GLaDOS Checkin Starting...")
    cookies = get_cookies()
    if not cookies:
        return 1

    exchange_plan = get_exchange_plan()
    if exchange_plan:
        plan = EXCHANGE_PLANS[exchange_plan]
        log(f"🎁 自动兑换已启用: {plan['points']}分 → {plan['days']}天 (EXCHANGE_PLAN={exchange_plan})")
    else:
        log("⏭️ 自动兑换未启用")

    results = []
    success_cnt = 0
    exchange_events = 0

    for i, cookie in enumerate(cookies, 1):
        g = GLaDOS(cookie)

        # 1. Checkin
        attempts = int(os.environ.get("CHECKIN_MAX_ATTEMPTS", "2"))
        delay_seconds = int(os.environ.get("CHECKIN_RETRY_DELAY_SECONDS", "10"))
        res, is_success = checkin_with_retry(g, attempts, delay_seconds)
        msg = res.get('message', 'Failure') if res else "Network Error"

        if res and (res.get('reason') == 'device-mismatch' or res.get('code') == 4):
            log("⚠️ GLaDOS 检测到设备环境校验不匹配 (device-mismatch)")
            log(f"   登录设备: {res.get('loginDevice', '-')} | 当前请求设备: {res.get('currentDevice', '-')}")
            log("   💡 建议：请在浏览器中退出并重新登录 glados.rocks，复制最新的 Cookie 到 GitHub Secrets；或在 Secrets 中添加 GLADOS_UA 设置为您的浏览器 User-Agent。")
            msg = f"{msg} (设备不匹配: 请重新登录获取最新 Cookie 或配置 GLADOS_UA)"
        elif res and is_auth_error(res):
            log("❌ GLaDOS 提示「没有权限」：说明当前 Cookie 已失效或已过期。")
            log("   💡 解决步骤：")
            log("      1. 在浏览器打开 https://glados.rocks/console/checkin 并登录")
            log("      2. 按 F12 打开开发者工具 -> Network (网络) -> 刷新网页")
            log("      3. 点击 status 或 checkin 请求，找到 Request Headers 中的 Cookie")
            log("      4. 复制完整的 Cookie（确保包含 koa:sess 和 koa:sess.sig）")
            log("      5. 更新到 GitHub 仓库 Settings -> Secrets and variables -> Actions -> GLADOS_COOKIE")
            msg = f"{msg} (Cookie失效: 请更新 GLADOS_COOKIE)"

        # 2. Get Info (Refresh data)
        g.get_status()
        g.get_points()

        # 2.5 Auto exchange (issue #11): runs after check-in so the
        # just-earned points count toward the threshold.
        if exchange_plan:
            g.exchange_result = auto_exchange(g, exchange_plan)
            if not g.exchange_result.startswith("⏭️"):
                exchange_events += 1

        # 3. Log
        status_icon = "✅" if is_success else "❌"
        # Actions logs are public in a public repository. Keep account details
        # inside the private notification instead of exposing the email here.
        log(f"{status_icon} 账号 {i} | 积分: {g.points} | 天数: {g.left_days} | 结果: {msg}")

        if is_success:
            success_cnt += 1

        # 4. Result Formatting
        exchange_line = ""
        if exchange_plan:
            exchange_line = f"""
    <p style="margin:8px 0; color:#000; font-size:16px;"><b>自动兑换:</b> {html.escape(g.exchange_result)}</p>"""
        results.append(f"""
<div style="border:2px solid #333; padding:15px; margin-bottom:15px; border-radius:10px; background:#fff;">
    <h3 style="margin:0 0 15px 0; color:#333; border-bottom:2px solid #333; padding-bottom:8px;">👤 {html.escape(str(g.email))}</h3>
    <p style="margin:8px 0; color:#000; font-size:16px;"><b>当前积分:</b> <span style="color:#e74c3c; font-size:22px; font-weight:bold;">{g.points}</span> <span style="color:#27ae60; font-weight:bold;">({g.points_change})</span></p>
    <p style="margin:8px 0; color:#000; font-size:16px;"><b>剩余天数:</b> <span style="font-weight:bold;">{g.left_days} 天</span></p>
    <p style="margin:8px 0; color:#000; font-size:16px;"><b>签到结果:</b> {html.escape(str(msg))}</p>{exchange_line}
    <div style="margin-top:15px; padding:12px; background:#f0f0f0; border-radius:8px; border:1px solid #ccc;">
        <p style="margin:0 0 8px 0; color:#333; font-weight:bold; font-size:15px;">🎁 兑换选项:</p>
        <p style="margin:0; color:#000; font-size:14px; line-height:1.8;">
{g.exchange_info}</p>
    </div>
</div>
""")

    # Push
    push_level = os.environ.get("PUSH_LEVEL", "fail_only").lower()

    # Exchange outcomes (success or failure) are worth notifying even when
    # PUSH_LEVEL=fail_only, otherwise an always-failing exchange stays silent.
    if push_level == "fail_only" and success_cnt == len(cookies) and exchange_events == 0:
        log("⏭️ 根据 PUSH_LEVEL=fail_only 设置，所有账号签到成功，跳过推送")
        return 0

    ptoken = os.environ.get("PUSHPLUS_TOKEN")
    tg_token = os.environ.get("TELEGRAM_BOT_TOKEN")
    tg_chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    
    if ptoken or (tg_token and tg_chat_id):
        title = f"GLaDOS签到: 成功{success_cnt}/{len(cookies)}"
        content = "".join(results)
        content += f"<br><small>时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}</small>"
        
        if ptoken:
            pushplus(ptoken, title, content)
        if tg_token and tg_chat_id:
            telegram_push(tg_token, tg_chat_id, title, content)

    return 0 if success_cnt == len(cookies) else 1

if __name__ == '__main__':
    sys.exit(main())
