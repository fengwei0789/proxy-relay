#!/usr/bin/env python3
"""@proxy_pub -> 自建群 的代理链接转发 bot + Web 后台

数据源: https://t.me/s/<SOURCE_CHANNEL>  (公开频道预览页, 无需入群/管理员权限)
目标:   通过 Bot API 发送到 TARGET_CHAT_ID (可在后台修改)
后台:   http://0.0.0.0:8080  (单页控制台, 账号密码来自环境变量)
"""

import os
import re
import time
import json
import html
import threading
import logging
from pathlib import Path
from datetime import datetime

import requests
from fastapi import FastAPI, Request, Form, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
import hmac, hashlib
import uvicorn

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("proxy-relay")

# ---------------- 基础配置(仅环境变量给默认值, 可在后台覆盖) ----------------
ENV_TOKEN = os.getenv("BOT_TOKEN", "")
ENV_CHAT_ID = os.getenv("TARGET_CHAT_ID", "")
ENV_SOURCE = os.getenv("SOURCE_CHANNEL", "proxy_pub")
WEB_USER = os.getenv("WEB_USER", "admin")
WEB_PASS = os.getenv("WEB_PASS", "admin123")
SECRET_KEY = os.getenv("SECRET_KEY", "change-me-" + ENV_TOKEN[:8])
DATA_DIR = Path(os.getenv("DATA_DIR", "/data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
STATE_FILE = DATA_DIR / "state.json"
CONF_FILE = DATA_DIR / "config.json"
SENT_FILE = DATA_DIR / "sent.json"
WEBJSON = CONF_FILE  # config.json remembers optional web_user / web_pass_hash

PROXY_RE = re.compile(r'https?://t\.me/proxy\?[^\s"\'<>]+')
POST_RE = re.compile(r'data-post="([^"]+?)/(\d+)"')

DEFAULT_CONFIG = {
    "source_channel": ENV_SOURCE or "proxy_pub",
    "bot_token": ENV_TOKEN,
    "target_chat_id": ENV_CHAT_ID,
    "poll_interval": 90,
    "forward_enabled": True,
    "filter_regex": "",            # 仅当链接匹配此正则时才转发(空=全部)
    "exclude_regex": "",           # 链接匹配此正则时排除
    "header_text": "",             # 每条消息前加的前缀(支持 {date}/{time})
    "footer_text": "",             # 每条消息后加的后缀
    "prefix_link": "",             # 在转发块内加一个固定说明链接/文本
    "dedupe": True,                 # 相同链接不重复发送
    "max_links_per_msg": 0,        # 0=全部, >0 每个消息块最多发几条
}


# ---------------- 存储 ----------------
def load_json(path, default):
    try:
        return json.loads(path.read_text())
    except Exception:
        return default


def save_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2))


_conf_lock = threading.Lock()


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    cfg.update(load_json(CONF_FILE, {}))
    return cfg


def save_config(cfg):
    with _conf_lock:
        current = load_config()
        current.update(cfg)
        save_json(CONF_FILE, current)


def load_state():
    return load_json(STATE_FILE, {"last_id": 0})


def save_state(st):
    save_json(STATE_FILE, st)


def load_sent():
    return load_json(SENT_FILE, {})


def save_sent(sent):
    # 限制历史大小
    if len(sent) > 5000:
        items = sorted(sent.items(), key=lambda kv: kv[1])[-3000:]
        sent = dict(items)
    save_json(SENT_FILE, sent)


# ---------------- Telegram 操作 ----------------
def tg_get(token, method, params=None):
    return requests.get(f"https://api.telegram.org/bot{token}/{method}",
                        params=params or {}, timeout=20).json()


def tg_post(token, method, data):
    return requests.post(f"https://api.telegram.org/bot{token}/{method}",
                         json=data, timeout=20).json()


def send_message(token, chat_id, text):
    r = tg_post(token, "sendMessage",
                {"chat_id": chat_id, "text": text, "disable_web_page_preview": True})
    return bool(r.get("ok")), (r.get("description") or r)


# ---------------- 抓取 & 解析 ----------------
def fetch_page(source):
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36",
               "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"}
    r = requests.get(f"https://t.me/s/{source}", headers=headers, timeout=20)
    r.raise_for_status()
    return r.text


def parse_messages(page_html):
    """返回 [(post_id, [规范链接...]), ...] 升序"""
    blocks = re.split(r'(?=data-post=")', page_html)
    out = []
    for b in blocks:
        m = POST_RE.search(b)
        if not m:
            continue
        pid = int(m.group(2))
        text = html.unescape(b)
        raw = re.findall(r'href="(https?://t\.me/proxy\?[^"]+)"', text)
        links = list(dict.fromkeys(html.unescape(x) for x in raw))
        if links:
            out.append((pid, links))
    out.sort(key=lambda x: x[0])
    return out


def build_content(links, cfg):
    """按后台配置拼出要发送的文本"""
    flt = cfg.get("filter_regex") or ""
    exc = cfg.get("exclude_regex") or ""
    picked = []
    for l in links:
        if flt:
            try:
                if not re.search(flt, l):
                    continue
            except re.error:
                pass
        if exc:
            try:
                if re.search(exc, l):
                    continue
            except re.error:
                pass
        picked.append(l)
    limit = int(cfg.get("max_links_per_msg") or 0)
    if limit > 0:
        picked = picked[:limit]
    if not picked:
        return None

    now = datetime.now()
    body = "\n".join(picked)
    parts = []
    if cfg.get("header_text"):
        parts.append(cfg["header_text"].replace("{date}", now.strftime("%Y-%m-%d"))
                     .replace("{time}", now.strftime("%H:%M")))
    if cfg.get("prefix_link"):
        parts.append(cfg["prefix_link"])
    parts.append(body)
    if cfg.get("footer_text"):
        parts.append(cfg["footer_text"])
    return "\n".join(parts)


# ---------------- 后台轮询线程 ----------------
class Relay:
    def __init__(self):
        self.stop = False
        self.last_run = None
        self.last_error = ""

    def run_forever(self):
        while not self.stop:
            try:
                self.tick()
            except Exception as e:
                self.last_error = str(e)
                log.warning("tick 异常: %s", e)
            cfg = load_config()
            time.sleep(max(10, int(cfg.get("poll_interval") or 90)))

    def tick(self):
        cfg = load_config()
        if not cfg.get("forward_enabled", True):
            return
        token = cfg.get("bot_token") or ENV_TOKEN
        chat_id = cfg.get("target_chat_id") or ENV_CHAT_ID
        source = cfg.get("source_channel") or ENV_SOURCE
        if not token or not chat_id or not source:
            self.last_error = "缺少 token/chat/source 配置"
            return

        page = fetch_page(source)
        msgs = parse_messages(page)
        if not msgs:
            return

        st = load_state()
        last_id = int(st.get("last_id") or 0)
        sent = load_sent()

        for pid, links in msgs:
            if pid <= last_id:
                continue
            content = build_content(links, cfg)
            if not content:
                last_id = pid
                save_state({"last_id": last_id})
                continue

            if cfg.get("dedupe", True):
                # 去重键: 消息id
                if str(pid) in sent:
                    last_id = pid
                    save_state({"last_id": last_id})
                    continue

            ok, info = send_message(token, chat_id, content)
            if ok:
                log.info("已推送 post=%s (%d 链接)", pid, len(links))
                sent[str(pid)] = int(time.time())
                save_sent(sent)
                last_id = pid
                save_state({"last_id": last_id})
                self.last_run = datetime.now().isoformat(timespec="seconds")
                self.last_error = ""
            else:
                self.last_error = str(info)
                log.warning("发送失败 post=%s: %s", pid, info)
                break


relay = Relay()

# ---------------- Web ----------------
app = FastAPI(title="Proxy Relay 控制台")
def _sign(s):
    return hmac.new(SECRET_KEY.encode(), s.encode(), hashlib.sha256).hexdigest()


def _verify(sig, s):
    return hmac.compare_digest(_sign(s), str(sig or ""))


def _pw_hash(pw: str) -> str:
    return hmac.new(SECRET_KEY.encode(), ("pw::" + pw).encode(), hashlib.sha256).hexdigest()


def get_auth():
    cfg = load_json(WEBJSON, {})
    user = cfg.get("web_user") or WEB_USER
    ph = cfg.get("web_pass_hash") or _pw_hash(WEB_PASS)
    return user, ph


def auth_ok(username: str, password: str) -> bool:
    user, ph = get_auth()
    return username == user and hmac.compare_digest(ph, _pw_hash(password))


def is_logged_in(req: Request) -> bool:
    tok = req.cookies.get("sid") or ""
    if ":" not in tok:
        return False
    user, sig = tok.split(":", 1)
    if user != get_auth()[0] or not _verify(sig, user):
        return False
    # 改密后旧 cookie 自动失效
    ts = req.cookies.get("pwstamp") or ""
    return hmac.compare_digest(ts, get_auth()[1][:16])


def login_page(msg=""):
    return f"""<!doctype html><html><head><meta charset="utf-8">
<title>登录 - Proxy Relay</title><meta name="viewport" content="width=device-width,initial-scale=1">
<style>body{{font-family:system-ui,sans-serif;background:#0f172a;color:#e2e8f0;display:flex;align-items:center;justify-content:center;height:100vh;margin:0}}
.box{{background:#1e293b;padding:28px;border-radius:12px;width:320px}}
input{{width:100%;padding:10px;margin:6px 0 14px;border-radius:8px;border:1px solid #334155;background:#0f172a;color:#e2e8f0}}
button{{width:100%;padding:10px;border:0;border-radius:8px;background:#3b82f6;color:#fff;font-size:15px;cursor:pointer}}
.err{{color:#f87171;font-size:14px;margin-bottom:8px}}</style></head><body>
<div class="box"><h3>Proxy Relay 登录</h3>{f'<div class="err">{msg}</div>' if msg else ''}
<form method="post" action="/login">
<input name="username" placeholder="用户名" required>
<input name="password" type="password" placeholder="密码" required>
<button type="submit">登录</button></form></div></body></html>"""


@app.get("/", response_class=HTMLResponse)
def index(req: Request):
    if not is_logged_in(req):
        return RedirectResponse("/login")
    cfg = load_config()
    st = load_state()
    sent = load_sent()
    return HTMLResponse(render_console(cfg, st, sent))


@app.get("/login", response_class=HTMLResponse)
def login_get():
    return HTMLResponse(login_page())


@app.post("/login")
def login_post(username: str = Form(...), password: str = Form(...)):
    if auth_ok(username, password):
        resp = RedirectResponse("/", status_code=302)
        resp.set_cookie("sid", f"{username}:{_sign(username)}", max_age=7 * 86400, httponly=True)
        resp.set_cookie("pwstamp", get_auth()[1][:16], max_age=7 * 86400, httponly=True)
        return resp
    return HTMLResponse(login_page("用户名或密码错误"))


@app.get("/logout")
def logout():
    resp = RedirectResponse("/login", status_code=302)
    resp.delete_cookie("sid")
    return resp


@app.post("/api/config")
async def api_config(req: Request):
    if not is_logged_in(req):
        return JSONResponse({"ok": False, "msg": "未登录"}, status_code=401)
    data = await req.json()
    allowed = set(DEFAULT_CONFIG.keys())
    upd = {k: v for k, v in data.items() if k in allowed}
    # 数值类转换
    for k in ("poll_interval", "max_links_per_msg"):
        if k in upd:
            try:
                upd[k] = int(upd[k] or 0)
            except Exception:
                upd[k] = 0
    save_config(upd)
    return {"ok": True, "config": load_config()}


@app.post("/api/password")
async def api_password(req: Request):
    if not is_logged_in(req):
        return JSONResponse({"ok": False, "msg": "未登录"}, status_code=401)
    data = await req.json()
    old = data.get("old_password", "")
    new = data.get("new_password", "")
    if not auth_ok(get_auth()[0], old):
        return {"ok": False, "msg": "当前密码不正确"}
    if len(new) < 4:
        return {"ok": False, "msg": "新密码至少 4 位"}
    cfg = load_json(WEBJSON, {})
    cfg["web_user"] = get_auth()[0]
    cfg["web_pass_hash"] = _pw_hash(new)
    WEBJSON.write_text(json.dumps(cfg, ensure_ascii=False, indent=2))
    resp = JSONResponse({"ok": True, "msg": "密码已修改，旧登录全部失效"})
    resp.set_cookie("pwstamp", cfg["web_pass_hash"][:16], max_age=7 * 86400, httponly=True)
    return resp


@app.get("/api/config")
def api_config_get(req: Request):
    if not is_logged_in(req):
        return JSONResponse({"ok": False, "msg": "未登录"}, status_code=401)
    return {"ok": True, "config": load_config()}


@app.post("/api/test")
async def api_test(req: Request):
    if not is_logged_in(req):
        return JSONResponse({"ok": False, "msg": "未登录"}, status_code=401)
    data = await req.json()
    token = data.get("bot_token") or load_config().get("bot_token")
    chat_id = data.get("target_chat_id") or load_config().get("target_chat_id")
    text = data.get("text") or "测试消息: Proxy Relay 连接正常 ✅"
    if not token:
        return {"ok": False, "msg": "缺少 bot_token"}
    me = tg_get(token, "getMe")
    if not me.get("ok"):
        return {"ok": False, "msg": f"token 无效: {me.get('description')}"}
    if chat_id:
        ok, info = send_message(token, chat_id, text)
        return {"ok": ok, "msg": "已发送测试消息" if ok else f"发送失败: {info}",
                "bot": me.get("result", {}).get("username")}
    return {"ok": True, "msg": f"token 有效 @{me.get('result', {}).get('username')}", "bot": me.get("result", {}).get("username")}


@app.post("/api/run")
def api_run(req: Request):
    if not is_logged_in(req):
        return JSONResponse({"ok": False, "msg": "未登录"}, status_code=401)
    try:
        relay.tick()
        return {"ok": True, "msg": f"已执行一轮 (last_id={load_state().get('last_id')})",
                "last_run": relay.last_run, "last_error": relay.last_error}
    except Exception as e:
        return {"ok": False, "msg": str(e)}


@app.post("/api/preview")
async def api_preview(req: Request):
    """预览: 用当前后台配置, 把最新一条消息渲染成要发送的文本"""
    if not is_logged_in(req):
        return JSONResponse({"ok": False, "msg": "未登录"}, status_code=401)
    data = await req.json() if await req.body() else {}
    cfg = load_config()
    cfg.update({k: v for k, v in data.items() if k in DEFAULT_CONFIG})
    source = cfg.get("source_channel") or "proxy_pub"
    try:
        page = fetch_page(source)
        msgs = parse_messages(page)
        if not msgs:
            return {"ok": False, "msg": "未解析到消息"}
        pid, links = msgs[-1]
        content = build_content(links, cfg)
        return {"ok": True, "post_id": pid, "links": links, "content": content or "(过滤后为空, 不会发送)"}
    except Exception as e:
        return {"ok": False, "msg": str(e)}


@app.get("/api/status")
def api_status(req: Request):
    if not is_logged_in(req):
        return JSONResponse({"ok": False, "msg": "未登录"}, status_code=401)
    cfg = load_config()
    return {"ok": True, "last_id": load_state().get("last_id"),
            "sent_count": len(load_sent()),
            "last_run": relay.last_run, "last_error": relay.last_error,
            "username": "admin"}


def render_console(cfg, st, sent):
    import json as _json
    cfg_json = _json.dumps(cfg, ensure_ascii=False)
    return f"""<!doctype html><html><head><meta charset="utf-8">
<title>Proxy Relay 控制台</title><meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{{--bg:#0f172a;--card:#1e293b;--line:#334155;--txt:#e2e8f0;--mut:#94a3b8;--pri:#3b82f6}}
*{{box-sizing:border-box}} body{{margin:0;font-family:system-ui,-apple-system,sans-serif;background:var(--bg);color:var(--txt)}}
header{{display:flex;justify-content:space-between;align-items:center;padding:14px 22px;border-bottom:1px solid var(--line)}}
header h1{{font-size:18px;margin:0}} a{{color:var(--pri);text-decoration:none}}
main{{max-width:860px;margin:0 auto;padding:18px}}
.card{{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:18px;margin-bottom:16px}}
.card h2{{font-size:15px;margin:0 0 12px;color:#93c5fd}}
label{{display:block;font-size:13px;color:var(--mut);margin:10px 0 4px}}
input[type=text],input[type=number],input[type=password],textarea{{width:100%;padding:9px;border-radius:8px;border:1px solid var(--line);background:#0f172a;color:var(--txt);font-size:14px}}
textarea{{font-family:ui-monospace,monospace;min-height:70px}}
.row{{display:flex;gap:14px;flex-wrap:wrap}} .row>div{{flex:1;min-width:180px}}
.chk{{display:flex;align-items:center;gap:8px;margin-top:14px;font-size:14px}}
button{{padding:9px 16px;border:0;border-radius:8px;background:var(--pri);color:#fff;font-size:14px;cursor:pointer}}
button.ghost{{background:#334155}}
.out{{background:#0b1220;border:1px solid var(--line);border-radius:8px;padding:12px;white-space:pre-wrap;font-family:ui-monospace,monospace;font-size:13px;min-height:50px}}
.status{{font-size:13px;color:var(--mut)}}
.tag{{display:inline-block;padding:2px 8px;border-radius:999px;background:#1e3a5f;font-size:12px;margin-left:8px}}
</style></head><body>
<header><h1>Proxy Relay 控制台 <span class="tag">@{cfg.get('source_channel','')}</span></h1>
<div><span class="status" id="stat"></span> <a href="/logout">退出</a></div></header>
<main>
<div class="card"><h2>1. 基本配置</h2>
<div class="row">
<div><label>源频道 username</label><input type="text" id="source_channel" value="{cfg.get('source_channel','')}"></div>
<div><label>目标群 chat_id</label><input type="text" id="target_chat_id" value="{cfg.get('target_chat_id','')}"></div>
</div>
<label>Bot Token</label><input type="password" id="bot_token" value="{cfg.get('bot_token','')}">
<div class="row">
<div><label>轮询间隔(秒)</label><input type="number" id="poll_interval" value="{cfg.get('poll_interval',90)}"></div>
<div><label>每条消息最多链接数 (0=全部)</label><input type="number" id="max_links_per_msg" value="{cfg.get('max_links_per_msg',0)}"></div>
</div>
<div class="chk"><input type="checkbox" id="forward_enabled" {'checked' if cfg.get('forward_enabled',True) else ''}><label style="margin:0">启用转发</label></div>
<div class="chk"><input type="checkbox" id="dedupe" {'checked' if cfg.get('dedupe',True) else ''}><label style="margin:0">相同消息不重复发送</label></div>
<div style="margin-top:14px;display:flex;gap:10px"><button onclick="save()">保存配置</button>
<button class="ghost" onclick="testConn()">测试连接</button>
<button class="ghost" onclick="runNow()">立即执行一轮</button></div>
<div class="out" id="msg" style="margin-top:12px">就绪</div>
</div>

<div class="card"><h2>2. 转发内容自定义</h2>
<label>每条消息前加的前缀文本 (支持 {{date}} / {{time}} 占位)</label>
<textarea id="header_text">{cfg.get('header_text','')}</textarea>
<label>每条消息后加的后缀文本</label>
<textarea id="footer_text">{cfg.get('footer_text','')}</textarea>
<label>固定说明/链接(插在链接块之前, 可留空)</label>
<input type="text" id="prefix_link" value="{cfg.get('prefix_link','')}">
<div class="row">
<div><label>包含正则 (仅匹配的链接才转发, 空=全部)</label><input type="text" id="filter_regex" value="{cfg.get('filter_regex','')}" placeholder="如 proxy\\?server"></div>
<div><label>排除正则</label><input type="text" id="exclude_regex" value="{cfg.get('exclude_regex','')}" placeholder="如 广告|推广"></div>
</div>
<label>预览 (用当前表单配置渲染最新一条消息)</label>
<div class="out" id="preview">点击下方按钮预览</div>
<div style="margin-top:12px"><button onclick="preview()">预览最新消息</button>
<button class="ghost" onclick="save(true)">保存自定义内容</button></div>
</div>

<div class="card"><h2>3. 修改后台密码</h2>
<div class="row">
<div><label>当前密码</label><input type="password" id="old_password" placeholder="当前密码"></div>
<div><label>新密码</label><input type="password" id="new_password" placeholder="至少 4 位"></div>
</div>
<div style="margin-top:12px"><button onclick="chpw()">修改密码</button></div>
<div class="out" id="pmsg" style="margin-top:12px">改完立即生效，下次登录用新密码</div>
</div>

<div class="card"><h2>4. 状态</h2>
<div class="status">最后已推送消息 ID: <b>{st.get('last_id',0)}</b> · 已推送记录: <b>{len(sent)}</b> 条 · 最近一轮: <b>{relay.last_run or '-'}</b></div>
</div>
</main>
<script>
const F={{bot_token:'', target_chat_id:'', source_channel:'', forward_enabled:true, dedupe:true, poll_interval:90, max_links_per_msg:0,
 header_text:'', footer_text:'', prefix_link:'', filter_regex:'', exclude_regex:''}};
function collect(){{const o={{}};for(const k of Object.keys(F)){{const el=document.getElementById(k);if(!el)continue;o[k]=el.type==='checkbox'?el.checked:(el.type==='number'?parseInt(el.value||0):el.value)}}return o}}
function show(t){{document.getElementById('msg').textContent=t}}
async function post(url,body){{const r=await fetch(url,{{method:'POST',headers:{{'Content-Type':'application/json'}},body:JSON.stringify(body||{{}})}});return r.json()}}
async function save(silent){{const d=await post('/api/config',collect());show(d.ok?'配置已保存':'失败: '+JSON.stringify(d));if(!silent)return}}
async function testConn(){{const d=await post('/api/test',collect());show(d.msg+ (d.bot?' (@'+d.bot+')':''))}}
async function runNow(){{const d=await post('/api/run');show(d.msg+(d.last_error?' | 最近错误: '+d.last_error:''))}}
async function preview(){{const d=await post('/api/preview',collect());if(d.ok){{document.getElementById('preview').textContent=(d.content||'')+'\\n\\n[post_id='+d.post_id+']'}}else document.getElementById('preview').textContent='预览失败: '+d.msg}}
async function chpw(){{const d=await post('/api/password',{{old_password:document.getElementById('old_password').value,new_password:document.getElementById('new_password').value}});document.getElementById('pmsg').textContent=d.msg}}
async function refresh(){{try{{const r=await fetch('/api/status');const d=await r.json();if(d.ok)document.getElementById('stat').textContent='最近一轮 '+(d.last_run||'-')+' · 已推送 '+d.sent_count+' 条'}}catch(e){{}}}}
refresh(); setInterval(refresh, 15000);
</script></body></html>"""


def main():
    threading.Thread(target=relay.run_forever, daemon=True).start()
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("WEB_PORT", "8080")), log_level="info")


if __name__ == "__main__":
    main()
