#!/usr/bin/env python3
"""Telegram 代理链接转发 bot + Web 后台（多任务版）

每条「任务」= 一个源频道 -> 一个目标群/频道 + 自己的 Bot Token / 模板 / 正则。
数据源: https://t.me/s/<SOURCE_CHANNEL>  (公开频道预览页, 无需入群/管理员权限)
后台:   http://0.0.0.0:8080
"""

import os
import re
import time
import json
import html
import hmac
import hashlib
import threading
import logging
import uuid
from pathlib import Path
from datetime import datetime

import requests
from fastapi import FastAPI, Request, Form
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
import uvicorn

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("proxy-relay")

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

POST_RE = re.compile(r'data-post="([^"]+?)/(\d+)"')

TASK_DEFAULTS = {
    "name": "",
    "source_channel": "proxy_pub",
    "bot_token": "",
    "target_chat_id": "",
    "poll_interval": 90,
    "forward_enabled": True,
    "filter_regex": "",
    "exclude_regex": "",
    "header_text": "",
    "footer_text": "",
    "prefix_link": "",
    "dedupe": True,
    "max_links_per_msg": 0,
    "forward_media": False,
    "max_age_days": 0,
    "ai_comment": False,
    "ai_prompt": "用一句简短自然的中文评论这条内容（15~30字，口语化，不夸张，不加引号）",
    "llm_base": "https://api.openai.com/v1",
    "llm_key": "",
    "llm_model": "gpt-4o-mini",
    "ad_text": "",
    "submission_enabled": False,
    "submission_admin": "",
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


def _migrate(cfg):
    if not isinstance(cfg, dict):
        cfg = {}
    if "tasks" in cfg:
        return cfg
    legacy = {"id": "default", "name": "默认任务"}
    for k in TASK_DEFAULTS:
        if k in cfg:
            legacy[k] = cfg[k]
    legacy.setdefault("source_channel", ENV_SOURCE or "proxy_pub")
    legacy.setdefault("bot_token", ENV_TOKEN)
    legacy.setdefault("target_chat_id", ENV_CHAT_ID)
    out = {"tasks": [legacy]}
    for k in ("web_user", "web_pass_hash"):
        if k in cfg:
            out[k] = cfg[k]
    return out


def load_config():
    cfg = _migrate(load_json(CONF_FILE, {}))
    tasks = []
    for t in cfg.get("tasks") or []:
        m = {"id": t.get("id") or uuid.uuid4().hex[:8]}
        for k, dv in TASK_DEFAULTS.items():
            m[k] = t.get(k, dv)
        for k in ("poll_interval", "max_links_per_msg", "max_age_days"):
            try:
                m[k] = int(m.get(k) or 0)
            except Exception:
                m[k] = TASK_DEFAULTS[k]
        m["name"] = m.get("name") or m.get("source_channel") or "未命名"
        tasks.append(m)
    cfg["tasks"] = tasks
    return cfg


def save_config(cfg):
    with _conf_lock:
        save_json(CONF_FILE, cfg)


def get_task(task_id):
    for t in load_config()["tasks"]:
        if t.get("id") == task_id:
            return t
    return None


def upsert_task(task_id, data):
    cfg = load_config()
    tasks = cfg["tasks"]
    if task_id:
        target = next(t for t in tasks if t.get("id") == task_id)
    else:
        target = {"id": uuid.uuid4().hex[:8]}
        tasks.append(target)
    for k in TASK_DEFAULTS:
        if k in data:
            target[k] = data[k]
    # 数值字段：只有本次请求传了才更新（编辑时传部分字段不会把未传的归零）
    for k in ("poll_interval", "max_links_per_msg", "max_age_days"):
        if k in data:
            try:
                target[k] = int(data[k] or 0)
            except Exception:
                target[k] = TASK_DEFAULTS[k]
        else:
            try:
                target[k] = int(target.get(k) or 0)
            except Exception:
                target[k] = TASK_DEFAULTS[k]
    try:
        if int(target.get("poll_interval") or 0) < 10:
            target["poll_interval"] = TASK_DEFAULTS["poll_interval"]
    except Exception:
        target["poll_interval"] = TASK_DEFAULTS["poll_interval"]
    if not target.get("name"):
        target["name"] = target.get("source_channel") or "未命名"
    save_config(cfg)
    return target


def load_state():
    st = load_json(STATE_FILE, {})
    if not isinstance(st, dict):
        return {}
    if "last_id" in st:
        st = {"default": {"last_id": st["last_id"]}}
        save_state(st)
    return st


def save_state(st):
    save_json(STATE_FILE, st)


def load_sent():
    sent = load_json(SENT_FILE, {})
    if not isinstance(sent, dict):
        return {}
    if sent and all(str(k).isdigit() for k in sent.keys()):
        sent = {"default": sent}
        save_sent(sent)
    return sent


def save_sent(sent):
    for tid, m in list(sent.items()):
        if isinstance(m, dict) and len(m) > 5000:
            sent[tid] = dict(sorted(m.items(), key=lambda kv: kv[1])[-3000:])
    save_json(SENT_FILE, sent)


# ---------------- Telegram ----------------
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


# ---------------- 私聊查询 (/id) ----------------
ID_HELP = ("用法：\n"
           "/id @newsoh  ── 查频道/群的数字 ID\n"
           "/id -100xxxxxxxxxx  ── 反查名字\n"
           "直接发 t.me/newsoh 链接也行\n"
           "把频道里的一条消息转发给 bot（不用命令）也能查出来")


def parse_id_query(text):
    """从 /id 后面的参数里剥出目标（username 或数字 id）。"""
    arg = (text or "").strip()
    m = re.match(r"^/id(?:@\w+)?\s*(.*)$", arg, re.S)
    if m:
        arg = m.group(1)
    arg = arg.strip()
    m = re.search(r"t\.me/(?:s/)?([A-Za-z0-9_+\-]+)", arg)
    if m and not re.match(r"^[-+]?\d+$", arg):
        return m.group(1)
    arg = arg.strip().strip("@").split()[0] if arg else ""
    return arg


def format_chat_info(res):
    kind = {"channel": "频道", "supergroup": "超级群", "group": "群", "private": "私聊", "bot": "机器人"}.get(
        res.get("type"), res.get("type") or "未知")
    lines = [f"类型：{kind}",
             f"数字 ID：{res.get('id')}",
             f"名称：{res.get('title') or res.get('username') or res.get('first_name') or '-'}"]
    if res.get("username"):
        lines.append(f"用户名：@{res['username']}")
    if res.get("members_count") is not None:
        lines.append(f"成员数：{res['members_count']}")
    if res.get("description"):
        lines.append("简介：" + str(res["description"]).replace("\n", " ")[:200])
    return "\n".join(lines)


def _fwd_chat(msg):
    """从转发消息/被回复消息里取出源 chat 对象（Bot API 7.0 forward_origin 与旧字段都兼容）。"""
    for key in ("forward_origin", "forward_from_chat"):
        o = msg.get(key)
        if isinstance(o, dict):
            ch = o.get("chat") if key == "forward_origin" else o
            if isinstance(ch, dict) and ch.get("id") is not None:
                return ch
    return None


def handle_chat_id_query(token, chat_id, text, msg=None):
    """处理 /id 查询；返回 None 表示这条消息不是查询请求。"""
    raw = (text or "").strip()
    is_cmd = raw.startswith("/id")
    if not (is_cmd or "t.me/" in raw):
        return None
    msg = msg or {}
    q = parse_id_query(raw)
    if not q:
        # 没带参数：先报发消息的人自己的 ID（/id 最常见的用法就是查自己），
        # 再顺带看是不是在回复一条转发来的消息
        f = msg.get("from") or {}
        if f.get("id"):
            uid = f["id"]
            info = "你的 ID：<code>%s</code>" % uid
            if f.get("username"):
                info += "（@%s）" % f["username"]
            if (msg.get("chat") or {}).get("type") != "private":
                info += "\n当前群 ID：<code>%s</code>" % chat_id
            send_message_html(token, chat_id, info)
            return True
        rep = msg.get("reply_to_message") or {}
        ch = _fwd_chat(msg) or _fwd_chat(rep)
        if ch:
            send_message(token, chat_id, format_chat_info(ch))
            return True
        send_message(token, chat_id, ID_HELP + "\n\n也可以直接把频道的一条消息转发给 bot，或在群/频道里引用一条消息发 /id")
        return True
    res = tg_get(token, "getChat", {"chat_id": q})
    if res.get("ok"):
        send_message(token, chat_id, format_chat_info(res.get("result") or {}))
        return True
    # 公开频道 bot 可能解析不到（如已改名/受限），尝试从转发信息兜底
    rep = msg.get("reply_to_message") or {}
    ch = _fwd_chat(msg) or _fwd_chat(rep)
    if ch:
        send_message(token, chat_id, format_chat_info(ch))
        return True
    send_message(token, chat_id, f"查不到 {q}：{res.get('description') or res}\n\n"
                                 "试一下：把该频道里任意一条消息转发给 bot（不用输命令），"
                                 "或直接发 /id（不带参数）；在群里引用一条消息发 /id 也行。")
    return True


def poll_commands(token, offset, task=None):
    """拉一次 bot 私聊/群消息，返回新的 offset。task 给了就顺便处理投稿和审核按钮。"""
    try:
        r = tg_get(token, "getUpdates",
                   {"offset": offset, "timeout": 0,
                    "allowed_updates": json.dumps(["message", "callback_query"])})
    except Exception as e:
        log.warning("getUpdates 异常: %s", e)
        return offset
    if not r.get("ok"):
        return offset
    for u in r.get("result") or []:
        offset = max(offset, int(u.get("update_id") or 0) + 1)
        cb = u.get("callback_query")
        if cb:
            try:
                handle_sub_callback(token, task, cb)
            except Exception as e:
                log.warning("处理投稿按钮失败: %s", e)
            continue
        msg = u.get("message") or u.get("channel_post") or {}
        chat = msg.get("chat") or {}
        cid = chat.get("id")
        text = msg.get("text") or msg.get("caption") or ""
        if cid is None:
            continue
        try:
            if handle_submission(token, task, cid, text, msg):
                continue
        except Exception as e:
            log.warning("处理投稿失败: %s", e)
        if not text and _fwd_chat(msg) and not msg.get("forward_from_origin_only"):
            # 直接转发一条消息过来（无文字）→ 查它的来源 ID
            try:
                send_message(token, cid, format_chat_info(_fwd_chat(msg)))
            except Exception as e:
                log.warning("处理转发查 ID 失败: %s", e)
            continue
        if not text:
            continue
        try:
            handle_chat_id_query(token, cid, text, msg)
        except Exception as e:
            log.warning("处理 /id 失败: %s", e)
    return offset


# ---------------- 抓取 & 解析 ----------------
def fetch_page(source):
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36",
               "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"}
    source = str(source).lstrip("@").strip()
    r = requests.get(f"https://t.me/s/{source}", headers=headers, timeout=20)
    r.raise_for_status()
    return r.text


def parse_messages(page_html):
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
    parts = []
    if cfg.get("header_text"):
        parts.append(cfg["header_text"].replace("{date}", now.strftime("%Y-%m-%d"))
                     .replace("{time}", now.strftime("%H:%M")))
    if cfg.get("prefix_link"):
        parts.append(cfg["prefix_link"])
    parts.append("\n".join(picked))
    if cfg.get("footer_text"):
        parts.append(cfg["footer_text"])
    return "\n".join(parts)


# ---------------- 媒体(视频/图片)抓取 ----------------
MEDIA_MAX_BYTES = int(os.getenv("MEDIA_MAX_MB", "50")) * 1024 * 1024
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")
VIDEO_RE = re.compile(r'<video[^>]+src="([^"]+)"')
PHOTO_RE = re.compile(r"background-image:url\('(https?://[^']+)'\)")
VIDEO_THUMB_RE = re.compile(r'tgme_widget_message_video_thumb"[^>]*background-image:url\(\'([^\']+)\'\)')
TEXT_RE = re.compile(r'js-message_text[^>]*>(.*?)</div>', re.S)
TIME_RE = re.compile(r'<time[^>]+datetime="([^"]+)"')


def _strip_tags(fragment):
    txt = re.sub(r"<br\s*/?>", "\n", fragment or "")
    txt = re.sub(r"<[^>]+>", "", txt)
    return html.unescape(txt).strip()


def parse_rich(page_html):
    """解析出每条 post 的：链接 / 视频 / 图片 / 正文。"""
    out = []
    for b in re.split(r'(?=data-post=")', page_html):
        m = POST_RE.search(b)
        if not m:
            continue
        pid = int(m.group(2))
        u = html.unescape(b)
        # 源频道页面里的 href 是 &amp;amp;（双重转义），u 已 unescape 一次，这里再解一次，否则出站变 &amp;amp;
        links = list(dict.fromkeys(html.unescape(x) for x in re.findall(r'href="(https?://t\.me/proxy\?[^"]+)"', u)))
        videos = []
        for v in VIDEO_RE.findall(u):
            v = html.unescape(v)
            if v not in videos:
                videos.append(v)
        photos = []
        # 去掉视频缩略图，避免把视频封面当图片重复发
        u_for_photo = VIDEO_THUMB_RE.sub("", u)
        for ph in PHOTO_RE.findall(u_for_photo):
            ph = html.unescape(ph)
            if ph.startswith("//"):
                ph = "https:" + ph
            if ph not in photos:
                photos.append(ph)
        tm = TEXT_RE.search(u)
        text = _strip_tags(tm.group(1)) if tm else ""
        dt = TIME_RE.search(b)
        posted = 0
        if dt:
            try:
                posted = int(datetime.fromisoformat(dt.group(1)).timestamp())
            except Exception:
                posted = 0
        out.append({"pid": pid, "links": links, "videos": videos,
                    "photos": photos, "text": text, "ts": posted})
    out.sort(key=lambda x: x["pid"])
    return out


def download_media(url, max_bytes=None):
    """下载媒体到内存，超过 max_bytes 返回 None（不落盘）。"""
    max_bytes = max_bytes or MEDIA_MAX_BYTES
    r = requests.get(url, headers={"User-Agent": UA}, stream=True, timeout=60)
    r.raise_for_status()
    size = int(r.headers.get("content-length") or 0)
    if size and size > max_bytes:
        return None, size
    buf = bytearray()
    for chunk in r.iter_content(65536):
        buf.extend(chunk)
        if len(buf) > max_bytes:
            return None, len(buf)
    return bytes(buf), len(buf)


def send_message_html(token, chat_id, text):
    """发 HTML 正文消息；HTML 被 Telegram 拒绝时退回纯文本再试一次。"""
    r = tg_post(token, "sendMessage",
                {"chat_id": chat_id, "text": text, "disable_web_page_preview": True,
                 "parse_mode": "HTML"})
    if not r.get("ok") and "parse" in (r.get("description") or "").lower():
        plain = _TAG_RE.sub("", text)
        r = tg_post(token, "sendMessage",
                    {"chat_id": chat_id, "text": plain, "disable_web_page_preview": True})
    return bool(r.get("ok")), (r.get("description") or r)


def send_media(token, chat_id, url, caption, kind):
    """下载后立即上传，内存里用完就丢，不占磁盘。"""
    try:
        data, size = download_media(url)
    except Exception as e:
        return False, f"下载失败: {e}"
    if data is None:
        return False, f"文件超过 {MEDIA_MAX_BYTES // 1048576}MB 上限，跳过({size} 字节)"
    method = "sendVideo" if kind == "video" else "sendPhoto"
    field = "video" if kind == "video" else "photo"
    try:
        files = {field: (f"media.{ 'mp4' if kind == 'video' else 'jpg' }", data)}
        payload = {"chat_id": chat_id, "parse_mode": "HTML"}
        if caption:
            payload["caption"] = caption[:1024]
        r = requests.post(f"https://api.telegram.org/bot{token}/{method}",
                          data=payload,
                          files=files, timeout=180)
        j = r.json()
        if not j.get("ok") and caption and "parse" in (j.get("description") or "").lower():
            # HTML 解析失败（原文含未转义的 < &）→ 退回纯文本 caption
            payload = {"chat_id": chat_id, "caption": _TAG_RE.sub("", caption)[:1024]}
            r = requests.post(f"https://api.telegram.org/bot{token}/{method}",
                              data=payload, files=files, timeout=180)
            j = r.json()
        return bool(j.get("ok")), (j.get("description") or "ok")
    except Exception as e:
        return False, f"上传失败: {e}"
    finally:
        del data




_TAG_RE = re.compile(r"<[^>]+>")
_AD_RE = re.compile(r"\[([^\[\]\n]+)\]\(\s*(https?://[^\s)]+)\s*\)")
# 裸链接：Markdown 链接之外的 http(s)，吃掉中文全角/半角括号包围写法
_URL_RE = re.compile(r"\(?(https?://[^\s()<>\u4e00-\u9fff]+)\)?")


def esc_text(x):
    """把源帖纯文本转义成 Telegram HTML 安全文本（保留换行）。"""
    return (x or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _href_for(raw_url):
    """t.me/proxy、t.me/socks 这类 Telegram 代理链接：href 用 tg:// 协议，客户端点开直接弹"添加代理"，
    不会当成 t.me 用户名页面打开。显示文本仍是原 https://t.me/... 不变。"""
    if raw_url.startswith("https://t.me/proxy?") or raw_url.startswith("https://t.me/socks?"):
        return "tg://" + raw_url[len("https://t.me/"):]
    return raw_url


def linkify_esc(text):
    """转义文本，同时把裸 URL 变成可点击 <a>（先匹配原 URL 再转义，避免 &amp; 吞掉后面的内容）。"""
    out = []
    pos = 0
    for m in _URL_RE.finditer(text or ""):
        u = esc_text(m.group(1))
        out.append(esc_text(text[pos:m.start()]).rstrip("("))
        out.append('<a href="' + esc_text(_href_for(m.group(1))) + '">' + u + '</a>')
        pos = m.end()
    out.append(esc_text((text or "")[pos:]))
    return "".join(out)


def parse_ad_text(raw):
    """把文案解析成 Telegram HTML：支持 [文字](链接) 可点击、裸链接自动变可点击（含「优惠购(http://...)」这种写法）、换行保留。"""
    raw = (raw or "").strip()
    if not raw:
        return ""
    # 先处理 [文字](链接)，再从剩余文本里找裸链接；已生成 <a> 的部分占位保护
    held = []
    def _mk(m):
        held.append('<a href="%s">%s</a>' % (esc_text(_href_for(m.group(2).strip())), esc_text(m.group(1))))
        return "\x00%d\x00" % (len(held) - 1)
    s = _AD_RE.sub(_mk, raw)
    out = linkify_esc(s)
    for idx, h in enumerate(held):
        out = out.replace("\x00%d\x00" % idx, h)
    return out


def parse_ai_comment(text):
    """AI 回复解析成 HTML：支持 [文字](链接) / Markdown 链接自动变可点击 / 裸链接自动变链接，换行保留。"""
    return parse_ad_text(text)


def ai_comment(text, t):
    """用 OpenAI 兼容接口给内容生成一条短评。失败返回空串（不影响转发）。"""
    text = (text or "").strip()
    if not text:
        return ""
    base = (t.get("llm_base") or "https://api.openai.com/v1").rstrip("/")
    key = t.get("llm_key") or ""
    model = t.get("llm_model") or "gpt-4o-mini"
    if not key:
        return ""
    prompt = t.get("ai_prompt") or "用一句简短自然的中文评论这条内容"
    try:
        r = requests.post(base + "/chat/completions",
                          headers={"Authorization": "Bearer " + key,
                                   "Content-Type": "application/json"},
                          json={"model": model,
                                "max_tokens": 120,
                                "temperature": 0.9,
                                "messages": [{"role": "system", "content": prompt},
                                             {"role": "user", "content": text[:1500]}]},
                          timeout=30)
        j = r.json()
        msg = ((j.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        return parse_ai_comment(msg.strip().strip('"').strip())
    except Exception as e:
        log.warning("AI 评论失败: %s", e)
        return ""


def compose_caption(original, t, is_caption=False, ai=None):
    """原文 + AI 点评 + 广告文案（均解析成 Telegram HTML）。AI 关闭/失败时退化为 原文+广告。
    ai 可传入预先算好的点评（避免同一帖多次调 LLM）。"""
    orig = (original or "").strip()
    orig_html = linkify_esc(orig)
    ad = (t.get("ad_text") or "").strip()
    ad_html = parse_ad_text(ad)
    if ai is None and t.get("ai_comment"):
        # 原文为空（纯视频/图片帖）时也能点评，用兜底描述
        ai = ai_comment(orig or "一条视频/图片内容（无文字说明）", t)
    ai = ai or ""
    ai_part = ("【点评】" + ai) if ai else ""
    if is_caption:
        # 媒体 caption 上限 1024：超了先保广告、再保点评，原文做头部截断
        out = "\n\n".join(p for p in (orig_html, ai_part, ad_html) if p)
        if len(out) > 1024:
            tail = "\n\n".join(p for p in (ai_part, ad_html) if p)
            if len(tail) > 1024:
                out = tail[:1024]
            else:
                budget = 1024 - len(tail) - (2 if tail else 0)
                head = orig_html[:budget] if (budget > 0 and orig_html) else ""
                out = "\n\n".join(p for p in (head, tail) if p)
        return out
    # 链接文本消息：原文 + 点评 + 广告（不限长）
    return "\n\n".join(p for p in (orig_html, ai_part, ad_html) if p)


# ---------------- 投稿人（投稿箱） ----------------
SUB_FILE = DATA_DIR / "submissions.json"
SUB_LOCK = threading.Lock()
SUB_PREFIX = "SUBM"

SUB_HELP = ("投稿怎么玩：\n"
            "① 把要发的文字 / 图片 / 视频 / 链接直接发给我\n"
            "② 点下面的「📤 提交审核」\n"
            "③ 管理员通过后就会发出去\n\n"
            "默认带你的 @用户名；想匿名就点「🕶 匿名投稿」，发布时只写「匿名投稿」。\n"
            "命令也能用：/submit 提交 · /status 看草稿 · /cancel 取消 · /anon 切换匿名")


def load_subs():
    subs = load_json(SUB_FILE, {})
    return subs if isinstance(subs, dict) else {}


def save_subs(subs):
    with SUB_LOCK:
        save_json(SUB_FILE, subs)


def _sub_next_id(subs):
    """投稿编号 SUBM0001，同时用作 inline 回调的 payload。"""
    n = 1
    for k in subs:
        if str(k).startswith(SUB_PREFIX):
            try:
                n = max(n, int(str(k)[len(SUB_PREFIX):]) + 1)
            except Exception:
                pass
    return "%s%04d" % (SUB_PREFIX, n)


def _who(msg):
    """投稿人身份：@username 优先，其次姓名，最后数字 id。"""
    f = msg.get("from") or {}
    uid = f.get("id")
    uname = f.get("username") or ""
    name = (" ".join(x for x in (f.get("first_name"), f.get("last_name")) if x) or "").strip()
    return {"id": uid, "username": uname, "name": name,
            "chat_id": (msg.get("chat") or {}).get("id"),
            "label": ("@" + uname) if uname else (name or str(uid or "未知"))}


def _msg_media(msg):
    """取消息里的媒体：返回 (kind, file_id, unique_key) 或 None。kind: photo / video"""
    photos = msg.get("photo")
    if photos:
        best = max(photos, key=lambda p: (p.get("width") or 0) * (p.get("height") or 0))
        return "photo", best.get("file_id"), "ph_%s" % (best.get("file_unique_id") or best.get("file_id") or "")
    for k in ("video", "animation"):
        v = msg.get(k)
        if v:
            return "video", v.get("file_id"), "vd_%s" % (v.get("file_unique_id") or v.get("file_id") or "")
    doc = msg.get("document")
    if doc and (doc.get("mime_type") or "").lower().startswith("video/"):
        return "video", doc.get("file_id"), "dm_%s" % (doc.get("file_unique_id") or doc.get("file_id") or "")
    return None


def _sub_for_user(subs, uid):
    """该用户正在攒的那条草稿投稿。"""
    for sid, s in subs.items():
        if s.get("status") == "draft" and (s.get("from") or {}).get("id") == uid:
            return sid, s
    return None, None


def _send_file_id(token, chat_id, file_id, kind, caption):
    """用 file_id 直接发媒体（不用重新上传）。"""
    method = "sendVideo" if kind == "video" else "sendPhoto"
    field = "video" if kind == "video" else "photo"
    payload = {"chat_id": chat_id, "parse_mode": "HTML", field: file_id}
    if caption:
        payload["caption"] = caption[:1024]
    try:
        r = requests.post("https://api.telegram.org/bot%s/%s" % (token, method),
                          data=payload, timeout=120).json()
        if not r.get("ok") and caption and "parse" in (r.get("description") or "").lower():
            payload = {"chat_id": chat_id, "caption": _TAG_RE.sub("", caption)[:1024], field: file_id}
            r = requests.post("https://api.telegram.org/bot%s/%s" % (token, method),
                              data=payload, timeout=120).json()
        return bool(r.get("ok")), (r.get("description") or r)
    except Exception as e:
        return False, str(e)


def _preview_text(s):
    lines = ["投稿人：%s" % (s.get("from") or {}).get("label", "?")]
    for i, it in enumerate(s.get("items") or [], 1):
        if it.get("kind") == "text":
            lines.append("%d. [文字] %s" % (i, (it.get("text") or "")[:200]))
        else:
            cap = (it.get("caption") or "")[:100]
            lines.append("%d. [%s]%s" % (i, "图片" if it.get("kind") == "photo" else "视频",
                                         (" " + cap) if cap else ""))
    return "\n".join(lines)[:3500]


def _submit_for_review(token, task, subs, sid):
    """把草稿送审：先把媒体转发给管理员，再发一条带 发布/拒绝 按钮的摘要。"""
    s = subs.get(sid)
    if not s:
        return False
    admin = str((task or {}).get("submission_admin") or "").strip()
    if not admin:
        log.warning("投稿 %s 未配置审核人 submission_admin，暂存草稿", sid)
        src = (s.get("from") or {}).get("chat_id")
        if src:
            send_message(token, src,
                         "管理员还没配好审核人（后台任务里「2.5 投稿人功能」的审核人 chat_id 没填/没保存，或这行任务没打开投稿开关），"
                         "这条先存着，不丢。")
        return False
    s["status"] = "pending"
    s["submitted_at"] = time.time()
    subs[sid] = s
    save_subs(subs)
    for it in s.get("items") or []:
        if it.get("file_id"):
            method = "sendVideo" if it.get("kind") == "video" else "sendPhoto"
            field = "video" if it.get("kind") == "video" else "photo"
            payload = {"chat_id": admin, field: it["file_id"]}
            cap = (it.get("caption") or "").strip()
            if cap:
                payload["caption"] = cap[:1024]
            try:
                requests.post("https://api.telegram.org/bot%s/%s" % (token, method),
                              data=payload, timeout=120)
            except Exception as e:
                log.warning("投稿 %s 媒体转发管理员失败: %s", sid, e)
    kb = {"inline_keyboard": [[
        {"text": "✅ 发布", "callback_data": "sub:pub:" + sid},
        {"text": "❌ 拒绝", "callback_data": "sub:rej:" + sid},
        {"text": ("🔁 改成实名" if s.get("anonymous") else "🔁 改成匿名"),
         "callback_data": "sub:anon:" + sid},
    ]]}
    r = tg_post(token, "sendMessage",
                {"chat_id": admin,
                 "text": "【新投稿】%s\n%s\n\n%s" % (
                     sid,
                     "投稿方式：匿名（发布为「匿名投稿」）" if s.get("anonymous") else "投稿方式：实名（发布带「投稿：@用户名」）",
                     _preview_text(s)),
                 "disable_web_page_preview": True, "reply_markup": kb})
    ok = bool(r.get("ok"))
    if ok:
        log.info("投稿 %s 已送审 → %s", sid, admin)
    else:
        log.warning("投稿 %s 送审失败: %s", sid, r.get("description"))
        s["status"] = "draft"
        subs[sid] = s
        save_subs(subs)
    src_chat = (s.get("from") or {}).get("chat_id")
    if src_chat:
        send_message(token, src_chat,
                     "投稿 %s 已送出，等管理员审核。" % sid if ok
                     else "投稿 %s 送到一半失败了，稍后再 /submit 试一次。" % sid)
    return ok


SUB_KEYBOARD = {
    "keyboard": [
        [{"text": "📝 投稿"}],
        [{"text": "📤 提交审核"}, {"text": "📝 看我的草稿"}],
        [{"text": "🕶 匿名投稿"}, {"text": "❌ 取消投稿"}],
    ],
    "resize_keyboard": True,
    "is_persistent": True,
}

SUB_MENU = [
    {"command": "post", "description": "投稿（发送你要投稿的内容）"},
    {"command": "submit", "description": "提交当前草稿给管理员审核"},
    {"command": "status", "description": "查看我的草稿"},
    {"command": "anon", "description": "切换匿名 / 实名"},
    {"command": "cancel", "description": "取消当前投稿"},
    {"command": "id", "description": "查频道或用户 ID"},
    {"command": "help", "description": "投稿用法"},
]

_BTN_ALIAS = {
    "📝 投稿": "/post",
    "📤 提交审核": "/submit",
    "📝 看我的草稿": "/status",
    "🕶 匿名投稿": "/anon",
    "❌ 取消投稿": "/cancel",
}


def set_my_commands(token):
    """给 bot 设置菜单按钮（/ 列表）。失败只记日志，不影响主流程。"""
    try:
        r = tg_post(token, "setMyCommands", {"commands": SUB_MENU})
        if not r.get("ok"):
            log.warning("setMyCommands 失败: %s", r.get("description"))
        return bool(r.get("ok"))
    except Exception as e:
        log.warning("setMyCommands 异常: %s", e)
        return False


def _kb_msg(token, chat_id, text):
    """投稿相关的回复统一带常驻键盘，点按钮就行，不用背命令。"""
    try:
        return tg_post(token, "sendMessage",
                       {"chat_id": chat_id, "text": text, "reply_markup": SUB_KEYBOARD})
    except Exception as e:
        log.warning("sendMessage(键盘) 异常: %s", e)
        return {"ok": False, "description": str(e)}


def handle_submission(token, task, chat_id, text, msg):
    """处理一条私聊消息。返回 True 表示被投稿逻辑消费，不再走 /id 等逻辑。"""
    t = task or {}
    if not t.get("submission_enabled"):
        return False
    if (msg.get("chat") or {}).get("type") != "private":
        return False
    if (msg.get("from") or {}).get("is_bot"):
        return False
    raw = (text or "").strip()
    # 常驻键盘按钮的文字 → 对应的命令
    if raw in _BTN_ALIAS:
        raw = _BTN_ALIAS[raw]
    f = msg.get("from") or {}
    uid = f.get("id")
    cmd = ""
    if raw.startswith("/"):
        parts = raw.split()
        cmd = parts[0].split("@")[0].lower() if parts else ""

    # 其他 bot 命令（/id、/help 之类）不是投稿内容，交还给下层命令处理
    if cmd and cmd not in ("/cancel", "/status", "/submit", "/anon", "/anonymous",
                           "/post", "/tougao", "/start", "/help"):
        return False

    if cmd in ("/post", "/tougao"):
        _kb_msg(token, chat_id, "请发送你要投稿的内容（文字 / 图片 / 视频 / 链接），发完再点「📤 提交审核」。")
        return True

    if cmd == "/cancel":
        subs = load_subs()
        sid, s = _sub_for_user(subs, uid)
        if sid:
            subs.pop(sid, None)
            save_subs(subs)
            _kb_msg(token, chat_id, "已取消当前投稿，之前发的内容作废。")
        else:
            _kb_msg(token, chat_id, "你现在没有进行中的投稿。")
        return True

    if cmd == "/status":
        subs = load_subs()
        sid, s = _sub_for_user(subs, uid)
        if not sid:
            _kb_msg(token, chat_id, "你当前没有进行中的投稿。直接发内容就能开始。")
        else:
            _kb_msg(token, chat_id, "草稿 %s：已收 %d 条内容。发送 /submit 提交审核。"
                         % (sid, len(s.get("items") or [])))
        return True

    if cmd == "/submit":
        subs = load_subs()
        sid, s = _sub_for_user(subs, uid)
        body = raw[len("/submit"):].strip()
        if body:
            sid = sid or _sub_next_id(subs)
            s = s or {"id": sid, "from": _who(msg), "items": [], "status": "draft",
                      "anonymous": False, "created_at": time.time(), "task_id": t.get("id")}
            s["items"].append({"kind": "text", "text": body, "ts": time.time()})
            subs[sid] = s
        if not s or not s.get("items"):
            if s is not None:
                _kb_msg(token, chat_id, "草稿 %s 里还没有内容，先发文字/图片/视频，再 /submit。" % sid)
            else:
                _kb_msg(token, chat_id, SUB_HELP)
            save_subs(subs)
            return True
        _submit_for_review(token, task, subs, sid)
        return True

    if cmd in ("/anon", "/anonymous"):
        subs = load_subs()
        sid, s = _sub_for_user(subs, uid)
        if sid and s.get("status") == "pending":
            _kb_msg(token, chat_id, "这条已经送审了，等管理员审核；要改匿名请等审核后重新投稿。")
            return True
        if not s:
            # 还没有草稿：建一个空草稿，只记匿名标记
            sid = _sub_next_id(subs)
            s = {"id": sid, "from": _who(msg), "items": [], "status": "draft",
                 "anonymous": False, "created_at": time.time(), "task_id": t.get("id")}
            subs[sid] = s
        s["anonymous"] = not bool(s.get("anonymous"))
        subs[sid] = s
        save_subs(subs)
        _kb_msg(token, chat_id,
                     "已切换为匿名：发布时显示「匿名投稿」，不会带你的名字。" if s.get("anonymous")
                     else "已切换为实名：发布时会带「投稿：@你的用户名」。")
        return True

    if cmd in ("/start", "/help"):
        _kb_msg(token, chat_id, SUB_HELP)
        return True

    media = _msg_media(msg)
    if not media and not raw:
        return False
    subs = load_subs()
    sid, s = _sub_for_user(subs, uid)
    if not sid:
        sid = _sub_next_id(subs)
        s = {"id": sid, "from": _who(msg), "items": [], "status": "draft",
             "anonymous": False, "created_at": time.time(), "task_id": t.get("id")}
        subs[sid] = s
    if media:
        kind, fid, magik = media
        if any((i.get("file_id") == fid) or (i.get("magik") == magik) for i in s.get("items") or []):
            return True
        s["items"].append({"kind": kind, "file_id": fid, "magik": magik,
                           "caption": (msg.get("caption") or "").strip(), "ts": time.time()})
    else:
        last = (s.get("items") or [None])[-1]
        if last and last.get("kind") == "text" and time.time() - (last.get("ts") or 0) < 120:
            last["text"] = (last.get("text") or "") + "\n" + raw
            last["ts"] = time.time()
        else:
            s["items"].append({"kind": "text", "text": raw, "ts": time.time()})
    s["updated_at"] = time.time()
    subs[sid] = s
    save_subs(subs)
    _kb_msg(token, chat_id,
                 "已收到第 %d 条内容（编号 %s）。继续发，或 /submit 提交审核，/cancel 取消。"
                 % (len(s["items"]), sid))
    return True


def handle_sub_callback(token, task, cb):
    """处理「发布 / 拒绝」inline 回调。返回 True 表示已处理。"""
    data = cb.get("data") or ""
    m = re.match(r"^sub:(pub|rej|anon):(.+)$", data)
    if not m:
        return False
    action, sid = m.group(1), m.group(2)
    subs = load_subs()
    s = subs.get(sid)
    chat_id = (task or {}).get("target_chat_id")
    cb_id = cb.get("id")
    if not s:
        tg_post(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "投稿不存在"})
        return True
    if s.get("status") == "published":
        tg_post(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "已经发布过了"})
        return True
    if action == "anon":
        if s.get("status") == "published":
            tg_post(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "已经发布，改不了匿名了"})
            return True
        s["anonymous"] = not bool(s.get("anonymous"))
        subs[sid] = s
        save_subs(subs)
        # 重新发一条带按钮的预览，按钮文字跟着变
        admin = str((task or {}).get("submission_admin") or "").strip()
        if admin:
            kb = {"inline_keyboard": [[
                {"text": "✅ 发布", "callback_data": "sub:pub:" + sid},
                {"text": "❌ 拒绝", "callback_data": "sub:rej:" + sid},
                {"text": ("🔁 改成实名" if s.get("anonymous") else "🔁 改成匿名"),
                 "callback_data": "sub:anon:" + sid},
            ]]}
            tg_post(token, "sendMessage",
                    {"chat_id": admin,
                     "text": "【新投稿】%s\n%s\n\n%s" % (
                         sid,
                         "投稿方式：匿名（发布为「匿名投稿」）" if s.get("anonymous") else "投稿方式：实名（发布带「投稿：@用户名」）",
                         _preview_text(s)),
                     "disable_web_page_preview": True, "reply_markup": kb})
        tg_post(token, "answerCallbackQuery",
                {"callback_query_id": cb_id,
                 "text": "已改为匿名" if s.get("anonymous") else "已改为实名"})
        return True
    if action == "rej":
        s["status"] = "rejected"
        subs[sid] = s
        save_subs(subs)
        tg_post(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "已拒绝"})
        if (s.get("from") or {}).get("chat_id"):
            send_message(token, s["from"]["chat_id"], "你的投稿 %s 未通过审核，可以修改后重新投稿。" % sid)
        return True

    if s.get("anonymous"):
        attr = "匿名投稿"
    else:
        who = (s.get("from") or {}).get("label") or ""
        # 非匿名：@投稿人本人（投稿人的 username，不是审核人/我）
        if who.startswith("@"):
            attr = "投稿：<a href=\"https://t.me/%s\">%s</a>" % (who[1:], who)
        else:
            attr = "投稿：" + (who or "匿名")
    ok_any = False
    for it in s.get("items") or []:
        if it.get("kind") == "text":
            body = linkify_esc(it.get("text") or "") + "\n\n" + attr
            ok, info = send_message_html(token, chat_id, body)
        else:
            cap = linkify_esc(it.get("caption") or "")
            cap = (cap + "\n\n" + attr) if cap else attr
            ok, info = _send_file_id(token, chat_id, it.get("file_id"),
                                     "video" if it.get("kind") == "video" else "photo", cap)
        ok_any = ok_any or ok
        if not ok:
            log.warning("投稿 %s 发布失败: %s", sid, info)
    if ok_any:
        s["status"] = "published"
        s["published_at"] = time.time()
    subs[sid] = s
    save_subs(subs)
    tg_post(token, "answerCallbackQuery", {"callback_query_id": cb_id,
                                           "text": "已发布" if ok_any else "发布失败"})
    if ok_any and (s.get("from") or {}).get("chat_id"):
        send_message(token, s["from"]["chat_id"], "你的投稿 %s 已发布，感谢投稿！" % sid)
    return True


# ---------------- 轮询 ----------------
def _owns_bot_polling(t):
    """同一个 bot 可能被多行任务共用：只让「打开投稿开关的第一行」去拉 bot 更新（getUpdates 全局唯一，
    多行都拉会互相抢消息、把投稿丢给错的任务 → 发错群）。都没开投稿时，退回第一行用同一个 bot 的任务。"""
    tk = (t or {}).get("bot_token") or ENV_TOKEN
    if not tk:
        return False
    try:
        tasks = load_config().get("tasks") or []
    except Exception:
        return True
    same = [x for x in tasks if (x.get("bot_token") or ENV_TOKEN) == tk]
    if not same:
        return True
    with_sub = [x for x in same if x.get("submission_enabled")]
    owner = (with_sub or same)[0]
    return owner.get("id") == (t or {}).get("id")


class TaskRunner:
    def __init__(self, task_id):
        self.task_id = task_id
        self.last_run = None
        self.last_error = ""
        self.last_check = None
        self._stop = threading.Event()

    def stop(self):
        self._stop.set()

    def alive(self):
        th = getattr(self, "_thread", None)
        return bool(th and th.is_alive())

    def run_forever(self):
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as e:
                self.last_error = str(e)
                log.warning("[%s] tick 异常: %s", self.task_id, e)
            t = get_task(self.task_id) or {}
            self._stop.wait(max(10, int(t.get("poll_interval") or 90)))

    def tick(self):
        self.last_check = datetime.now().isoformat(timespec="seconds")
        t = get_task(self.task_id)
        if not t:
            self.last_error = "任务不存在"
            return
        if not t.get("forward_enabled", True):
            return
        token = t.get("bot_token") or ENV_TOKEN
        chat_id = t.get("target_chat_id") or ENV_CHAT_ID
        source = t.get("source_channel") or ENV_SOURCE
        if token and _owns_bot_polling(t):
            # bot 私聊命令（/id 查询）与投稿，在转发逻辑之前先处理
            key = hashlib.sha1(token.encode()).hexdigest()[:12]
            st = load_state()
            if not st.get("_menu_" + key):
                if set_my_commands(token):
                    st["_menu_" + key] = 1
                    save_state(st)
            off = int(st.get("_upd_" + key) or 0)
            new_off = poll_commands(token, off, t)
            if new_off != off:
                st["_upd_" + key] = new_off
                save_state(st)
        if not token or not chat_id or not source:
            self.last_error = "缺少 token/chat/source 配置"
            return
        page = fetch_page(source)
        rich = parse_rich(page)
        if not rich:
            return
        st = load_state()
        last_id = int((st.get(self.task_id) or {}).get("last_id") or 0)
        sent = load_sent()
        mine = sent.get(self.task_id) if isinstance(sent.get(self.task_id), dict) else {}
        changed = False
        for m in rich:
            pid = m["pid"]
            links = m["links"]
            if pid <= last_id:
                continue
            # 时间窗口：只抓最近 N 天（0=不限），超窗的直接跳过（推进 last_id）
            max_age = int(t.get("max_age_days") or 0)
            if max_age > 0 and m.get("ts"):
                if time.time() - m["ts"] > max_age * 86400:
                    last_id = pid
                    continue
            if t.get("dedupe", True) and str(pid) in mine:
                last_id = pid
                continue
            sent_ok = False
            # 每帖只调一次 LLM，媒体 caption 和链接正文共用
            _ai = ai_comment(m["text"] or "一条视频/图片内容（无文字说明）", t) if t.get("ai_comment") else ""
            # 一条 post 内所有媒体（视频在前、图片在后，保持原顺序），整组连续发送
            if t.get("forward_media"):
                media_list = [("video", v) for v in m["videos"]] + [("photo", ph) for ph in m["photos"]]
                media_done = mine.get("m_%s" % pid)
                if not isinstance(media_done, dict):
                    media_done = {}
                pending = []
                for idx, (kind, url) in enumerate(media_list):
                    mkey = "%d_%s" % (idx, hashlib.sha1(url.encode()).hexdigest()[:10])
                    if mkey not in media_done:
                        pending.append((mkey, kind, url))
                media_failed = False
                cap = compose_caption(m["text"], t, is_caption=True, ai=_ai) if pending else ""
                for mkey, kind, url in pending:
                    ok, info = send_media(token, chat_id, url, cap, kind)
                    if ok:
                        sent_ok = True
                        media_done[mkey] = int(time.time())
                        log.info("[%s] 已推送 %s post=%s", self.task_id, kind, pid)
                    else:
                        self.last_error = str(info)
                        media_failed = True
                        log.warning("[%s] %s 发送失败 post=%s: %s", self.task_id, kind, pid, info)
                        break  # 失败的这条及后面的留到下次 tick 重试（已成功的不再重发）
                if media_done:
                    mine["m_%s" % pid] = media_done
                    changed = True
                if pending and not any(mk in media_done for mk, _, _ in pending) and not media_done:
                    sent_ok = False  # 整条一个都没发出去 → 下次重试
            content = build_content(links, t)
            if content and (t.get("ai_comment") or (t.get("ad_text") or "").strip()):
                extra = compose_caption(m["text"], t, ai=_ai)
                if extra:
                    content = linkify_esc(content) + "\n\n" + extra
                else:
                    content = linkify_esc(content)
            elif content:
                content = linkify_esc(content)
            if content:
                # 与源频道一致：一条源帖 = 一条消息，不分条
                ok, info = send_message_html(token, chat_id, content)
                if ok:
                    sent_ok = True
                    log.info("[%s] 已推送 post=%s (%d 链接)", self.task_id, pid, len(links))
                else:
                    self.last_error = str(info)
                    log.warning("[%s] 发送失败 post=%s: %s", self.task_id, pid, info)
            if sent_ok:
                mine[str(pid)] = int(time.time())
                changed = True
                last_id = pid
                self.last_run = datetime.now().isoformat(timespec="seconds")
                self.last_error = ""
            else:
                # 无任何可用内容（无链接无媒体）→ 跳过这条
                if not links and not (t.get("forward_media") and (m["videos"] or m["photos"])):
                    last_id = pid
                else:
                    break
        st[self.task_id] = {"last_id": last_id}
        save_state(st)
        if changed:
            sent[self.task_id] = mine
            save_sent(sent)


_runners_lock = threading.Lock()
runners = {}


def _start_runner(task_id):
    r = TaskRunner(task_id)
    runners[task_id] = r
    th = threading.Thread(target=r.run_forever, daemon=True)
    r._thread = th
    th.start()
    return r


def sync_runners():
    with _runners_lock:
        wanted = {t["id"] for t in load_config()["tasks"]}
        for tid in list(runners):
            if tid not in wanted:
                runners.pop(tid).stop()
        for tid in wanted:
            if tid not in runners:
                _start_runner(tid)


def runner_for(task_id):
    with _runners_lock:
        return runners.get(task_id) or _start_runner(task_id)


# ---------------- Web ----------------
app = FastAPI(title="Proxy Relay 控制台")


def _sign(s):
    return hmac.new(SECRET_KEY.encode(), s.encode(), hashlib.sha256).hexdigest()


def _verify(sig, s):
    return hmac.compare_digest(_sign(s), str(sig or ""))


def _pw_hash(pw: str) -> str:
    return hmac.new(SECRET_KEY.encode(), ("pw::" + pw).encode(), hashlib.sha256).hexdigest()


def get_auth():
    cfg = load_json(CONF_FILE, {})
    return cfg.get("web_user") or WEB_USER, cfg.get("web_pass_hash") or _pw_hash(WEB_PASS)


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
    return HTMLResponse(render_console())


@app.get("/task/{task_id}", response_class=HTMLResponse)
def task_page(req: Request, task_id: str):
    if not is_logged_in(req):
        return RedirectResponse("/login")
    if task_id != "new" and not get_task(task_id):
        return RedirectResponse("/")
    return HTMLResponse(render_task_editor(task_id))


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
    resp.delete_cookie("pwstamp")
    return resp


@app.get("/api/config")
def api_config_get(req: Request):
    if not is_logged_in(req):
        return JSONResponse({"ok": False, "msg": "未登录"}, status_code=401)
    return {"ok": True, "config": load_config()}


@app.post("/api/task")
async def api_task_save(req: Request):
    if not is_logged_in(req):
        return JSONResponse({"ok": False, "msg": "未登录"}, status_code=401)
    data = await req.json()
    task_id = data.get("id") or ""
    if task_id and not get_task(task_id):
        return {"ok": False, "msg": "任务不存在"}
    t = upsert_task(task_id or None, data)
    sync_runners()
    return {"ok": True, "task": t, "config": load_config()}


@app.post("/api/task/delete")
async def api_task_delete(req: Request):
    if not is_logged_in(req):
        return JSONResponse({"ok": False, "msg": "未登录"}, status_code=401)
    data = await req.json()
    task_id = data.get("id") or ""
    if not task_id or not get_task(task_id):
        return {"ok": False, "msg": "任务不存在"}
    cfg = load_config()
    cfg["tasks"] = [t for t in cfg["tasks"] if t.get("id") != task_id]
    save_config(cfg)
    st = load_state()
    if task_id in st:
        st.pop(task_id)
        save_state(st)
    sent = load_sent()
    if task_id in sent:
        sent.pop(task_id)
        save_sent(sent)
    sync_runners()
    return {"ok": True, "config": load_config()}


@app.post("/api/run")
async def api_run(req: Request):
    if not is_logged_in(req):
        return JSONResponse({"ok": False, "msg": "未登录"}, status_code=401)
    body = await req.body()
    data = await req.json() if body else {}
    task_id = data.get("id") or ""
    if task_id:
        if not get_task(task_id):
            return {"ok": False, "msg": "任务不存在"}
        r = runner_for(task_id)
        try:
            r.tick()
            return {"ok": True, "msg": f"已执行一轮 (last_id={load_state().get(task_id, {}).get('last_id')})",
                    "last_run": r.last_run, "last_error": r.last_error}
        except Exception as e:
            return {"ok": False, "msg": str(e)}
    for t in load_config()["tasks"]:
        try:
            runner_for(t["id"]).tick()
        except Exception as e:
            log.warning("tick %s: %s", t["id"], e)
    return {"ok": True, "msg": "已执行所有任务一轮"}


@app.post("/api/test")
async def api_test(req: Request):
    if not is_logged_in(req):
        return JSONResponse({"ok": False, "msg": "未登录"}, status_code=401)
    body = await req.body()
    data = await req.json() if body else {}
    t = get_task(data.get("id") or "") or {}
    token = data.get("bot_token") or t.get("bot_token") or ""
    chat_id = data.get("target_chat_id") or t.get("target_chat_id") or ""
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
    return {"ok": True, "msg": f"token 有效 @{me.get('result', {}).get('username')}",
            "bot": me.get("result", {}).get("username")}


@app.post("/api/preview")
async def api_preview(req: Request):
    if not is_logged_in(req):
        return JSONResponse({"ok": False, "msg": "未登录"}, status_code=401)
    body = await req.body()
    data = await req.json() if body else {}
    t = get_task(data.get("id") or "") or {}
    cfg = dict(TASK_DEFAULTS)
    cfg.update(t)
    cfg.update({k: v for k, v in data.items() if k in TASK_DEFAULTS})
    source = cfg.get("source_channel") or "proxy_pub"
    try:
        page = fetch_page(source)
        rich = parse_rich(page)
        if not rich:
            return {"ok": False, "msg": "未解析到消息"}
        last = rich[-1]
        pid, links = last["pid"], last["links"]
        content = build_content(links, cfg)
        cap = compose_caption(last.get("text"), cfg, is_caption=True)
        return {"ok": True, "post_id": pid, "links": links,
                "content": content or "(过滤后为空, 不会发送)",
                "caption": cap or "(无媒体文案)"}
    except Exception as e:
        return {"ok": False, "msg": str(e)}


@app.get("/api/status")
def api_status(req: Request):
    if not is_logged_in(req):
        return JSONResponse({"ok": False, "msg": "未登录"}, status_code=401)
    cfg = load_config()
    st = load_state()
    sent = load_sent()
    out = []
    for t in cfg["tasks"]:
        tid = t["id"]
        r = runners.get(tid)
        out.append({"id": tid, "name": t.get("name"),
                    "source_channel": t.get("source_channel"),
                    "target_chat_id": t.get("target_chat_id"),
                    "forward_enabled": t.get("forward_enabled"),
                    "forward_media": t.get("forward_media"),
                    "max_age_days": t.get("max_age_days"),
                    "last_id": (st.get(tid) or {}).get("last_id", 0),
                    "sent_count": len(sent.get(tid) or {}) if isinstance(sent.get(tid), dict) else 0,
                    "last_run": r.last_run if r else None,
                    "last_check": r.last_check if r else None,
                    "alive": bool(r and r.alive()),
                    "last_error": r.last_error if r else ""})
    return {"ok": True, "tasks": out, "username": get_auth()[0]}


@app.get("/submissions")
def page_submissions(req: Request):
    if not is_logged_in(req):
        return RedirectResponse("/login")
    subs = load_subs()
    rows = []
    for sid, s in sorted(subs.items(), key=lambda kv: kv[1].get("updated_at") or 0, reverse=True):
        st = {"draft": "草稿", "pending": "待审核", "published": "已发布", "rejected": "已拒绝"}.get(s.get("status"), s.get("status"))
        who = (s.get("from") or {}).get("label", "?")
        n = len(s.get("items") or [])
        rows.append("<tr><td>%s</td><td>%s</td><td>%s</td><td>%d</td></tr>" % (
            esc(sid), esc(who), esc(str(st)), n))
    body = "".join(rows) or '<tr><td colspan="4">还没有投稿</td></tr>'
    return HTMLResponse("""<!doctype html><html><head><meta charset="utf-8"><title>投稿箱</title>
<style>%s</style></head><body><header><h1>投稿箱</h1><div><a href="/">&larr; 返回</a></div></header>
<main><div class="card"><table style="width:100%%;border-collapse:collapse"><tr><th style="text-align:left">编号</th><th style="text-align:left">投稿人</th><th style="text-align:left">状态</th><th style="text-align:left">条数</th></tr>%s</table></div></main></body></html>""" % (COMMON_CSS, body))


@app.post("/api/password")
async def api_password(req: Request):
    if not is_logged_in(req):
        return JSONResponse({"ok": False, "msg": "未登录"}, status_code=401)
    data = await req.json()
    if not auth_ok(get_auth()[0], data.get("old_password", "")):
        return {"ok": False, "msg": "当前密码不正确"}
    new = data.get("new_password", "")
    if len(new) < 4:
        return {"ok": False, "msg": "新密码至少 4 位"}
    cfg = load_json(CONF_FILE, {})
    cfg["web_user"] = get_auth()[0]
    cfg["web_pass_hash"] = _pw_hash(new)
    save_json(CONF_FILE, cfg)
    resp = JSONResponse({"ok": True, "msg": "密码已修改，旧登录全部失效"})
    resp.set_cookie("pwstamp", cfg["web_pass_hash"][:16], max_age=7 * 86400, httponly=True)
    return resp


# ---------------- 页面 ----------------
COMMON_CSS = """
:root{--bg:#0f172a;--card:#1e293b;--line:#334155;--txt:#e2e8f0;--mut:#94a3b8;--pri:#3b82f6}
*{box-sizing:border-box} body{margin:0;font-family:system-ui,-apple-system,sans-serif;background:var(--bg);color:var(--txt)}
header{display:flex;justify-content:space-between;align-items:center;padding:14px 22px;border-bottom:1px solid var(--line)}
header h1{font-size:18px;margin:0} a{color:var(--pri);text-decoration:none}
main{max-width:900px;margin:0 auto;padding:18px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:18px;margin-bottom:16px}
.card h2{font-size:15px;margin:0 0 12px;color:#93c5fd}
label{display:block;font-size:13px;color:var(--mut);margin:10px 0 4px}
input[type=text],input[type=number],input[type=password],textarea{width:100%;padding:9px;border-radius:8px;border:1px solid var(--line);background:#0f172a;color:var(--txt);font-size:14px}
textarea{font-family:ui-monospace,monospace;min-height:64px}
.row{display:flex;gap:14px;flex-wrap:wrap} .row>div{flex:1;min-width:180px}
.chk{display:flex;align-items:center;gap:8px;margin-top:14px;font-size:14px}
button{padding:9px 16px;border:0;border-radius:8px;background:var(--pri);color:#fff;font-size:14px;cursor:pointer;margin-right:6px}
button.ghost{background:#334155} button.danger{background:#7f1d1d}
.out{background:#0b1220;border:1px solid var(--line);border-radius:8px;padding:12px;white-space:pre-wrap;font-family:ui-monospace,monospace;font-size:13px;min-height:50px}
.status{font-size:13px;color:var(--mut)}
.task-row{display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;padding:14px 0;border-bottom:1px solid var(--line)}
.task-row:last-child{border-bottom:0}
.task-name{font-size:15px;font-weight:600}
.task-meta{font-size:12px;color:var(--mut);margin-top:4px}
.btns{display:flex;gap:8px;flex-wrap:wrap}
"""


def esc(s):
    return (str(s if s is not None else "")
            .replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;").replace("'", "&#39;"))


def render_console():
    return """<!doctype html><html><head><meta charset="utf-8">
<title>Proxy Relay 控制台</title><meta name="viewport" content="width=device-width,initial-scale=1">
<style>""" + COMMON_CSS + """</style></head><body>
<header><h1>Proxy Relay 控制台</h1><div><span class="status" id="stat"></span> <a href="/logout">退出</a></div></header>
<main>
<div class="card">
  <div style="display:flex;justify-content:space-between;align-items:center">
    <h2 style="margin:0">转发任务</h2>
    <button class="ghost" onclick="location.href='/task/new'">+ 新建任务</button>
  </div>
  <div id="tasks">加载中...</div>
</div>
<div class="card"><h2>投稿箱</h2><div class="status"><a href="/submissions">查看投稿列表 →</a>（投稿人私聊 bot 的内容都在这里）</div></div>
<div class="card"><h2>修改后台密码</h2>
<div class="row">
<div><label>当前密码</label><input type="password" id="old_password"></div>
<div><label>新密码</label><input type="password" id="new_password" placeholder="至少 4 位"></div>
</div>
<div style="margin-top:12px"><button onclick="chpw()">修改密码</button></div>
<div class="out" id="pmsg" style="margin-top:12px">改完立即生效，旧登录全部失效</div>
</div>
<div class="card"><h2>说明</h2>
<div class="status">每条任务 = 一个源频道 → 一个目标群/频道，各用各自的 Bot Token 发送，互不影响。想转发别的频道，点「新建任务」即可，不用改 .env、不用重启。<br>私聊任一条任务的 Bot 发送 <b>/id @频道</b>（或 t.me 链接）即可查询数字 ID，发 <b>/id -100xxxx</b> 可反查名字。</div>
</div>
</main>
<script>
async function post(u,b){const r=await fetch(u,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b||{})});return r.json()}
async function chpw(){const d=await post('/api/password',{old_password:document.getElementById('old_password').value,new_password:document.getElementById('new_password').value});document.getElementById('pmsg').textContent=d.msg}
function esc(s){return String(s==null?'':s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]))}
async function runNow(id){const d=await post('/api/run',{id});alert(d.ok?d.msg:('失败: '+d.msg));load()}
async function load(){
  const r=await fetch('/api/status'); const d=await r.json();
  if(!d.ok){document.getElementById('tasks').textContent='加载失败(可能未登录)';return}
  document.getElementById('stat').textContent='共 '+d.tasks.length+' 条任务';
  const box=document.getElementById('tasks'); box.innerHTML='';
  if(!d.tasks.length){box.innerHTML='<div class="status">还没有任务，点右上角新建</div>';return}
  for(const t of d.tasks){
    const div=document.createElement('div'); div.className='task-row';
    div.innerHTML='<div><div class="task-name">'+esc(t.name)
      +' <span class="status">'+(t.forward_enabled?'运行中':'已暂停')+'</span></div><div class="task-meta">@'+esc(t.source_channel)+' → '+esc(String(t.target_chat_id||'(未填)'))
      +(t.forward_media?' · <span class="status">含视频</span>':'')
      +' · 已推 '+t.sent_count+' 条 · last_id='+t.last_id+' · 最近发 '+(t.last_run||'-')+' · 最近查 '+(t.last_check||'-')
      +(t.last_error?' · <span style="color:#f87171">'+esc(t.last_error)+'</span>':'')+'</div></div>'
      +`<div class="btns"><a class="ghost" href="/task/${t.id}">编辑</a>`
      +`<button class="ghost" onclick="runNow('${t.id}')">立即执行</button></div>`;
    box.appendChild(div);
  }
}
load(); setInterval(load,15000);
</script></body></html>"""


def render_task_editor(task_id):
    t = None if task_id == "new" else get_task(task_id)
    c = dict(TASK_DEFAULTS)
    if t:
        c.update(t)
    tid = "" if not t else c["id"]
    title = "新建任务" if not t else ("编辑任务 · " + str(c.get("name") or c.get("source_channel")))
    e = esc
    chk1 = "checked" if c.get("forward_enabled") else ""
    chk2 = "checked" if c.get("dedupe") else ""
    chk3 = "checked" if c.get("forward_media") else ""
    chk4 = "checked" if c.get("ai_comment") else ""
    chk5 = "checked" if c.get("submission_enabled") else ""
    return f"""<!doctype html><html><head><meta charset="utf-8">
<title>{e(title)} - Proxy Relay</title><meta name="viewport" content="width=device-width,initial-scale=1">
<style>{COMMON_CSS}</style></head><body>
<header><h1>{e(title)}</h1><div><a href="/">&larr; 返回任务列表</a> &nbsp; <a href="/logout">退出</a></div></header>
<main>
<input type="hidden" id="task_id" value="{e(tid)}">
<div class="card"><h2>1. 基本配置</h2>
<label>任务名称（自己看的）</label><input type="text" id="name" value="{e(c.get('name'))}">
<div class="row">
<div><label>源频道 username（不带 @）</label><input type="text" id="source_channel" value="{e(c.get('source_channel'))}"></div>
<div><label>目标 chat_id</label><input type="text" id="target_chat_id" value="{e(c.get('target_chat_id'))}" placeholder="-100..."></div>
</div>
<label>Bot Token（这条任务专用的 bot）</label><input type="password" id="bot_token" value="{e(c.get('bot_token'))}" placeholder="123456:AA....">
<div class="row">
<div><label>轮询间隔（秒，最小 10）</label><input type="number" id="poll_interval" value="{e(c.get('poll_interval'))}" min="10"></div>
<div><label>每条消息最多发几条链接（0=全部）</label><input type="number" id="max_links_per_msg" value="{e(c.get('max_links_per_msg'))}" min="0"></div>
</div>
<div class="chk"><input type="checkbox" id="forward_enabled" {chk1}><label style="margin:0">启用转发（关掉只是暂停，不删数据）</label></div>
<div class="chk"><input type="checkbox" id="dedupe" {chk2}><label style="margin:0">去重（同一 post 只发一次）</label></div>
<div class="chk"><input type="checkbox" id="forward_media" {chk3}><label style="margin:0">转发视频/图片（下载后立即上传，不缓存、不留文件；超过 50MB 跳过）</label></div>
<label>只抓最近 N 天（0=不限；1=只抓最新一天，按帖子发布时间算）</label><input type="number" id="max_age_days" value="{e(c.get('max_age_days'))}" min="0">
<div class="chk"><input type="checkbox" id="ai_comment" {chk4}><label style="margin:0">AI 自动评论（OpenAI 兼容接口，给每条内容生成一句短评）</label></div>
<div class="row">
<div><label>LLM 接口地址</label><input type="text" id="llm_base" value="{e(c.get('llm_base'))}" placeholder="https://api.openai.com/v1"></div>
<div><label>LLM 模型</label><input type="text" id="llm_model" value="{e(c.get('llm_model'))}"></div>
</div>
<label>LLM API Key</label><input type="password" id="llm_key" value="{e(c.get('llm_key'))}">
<label>AI 评论提示词</label><textarea id="ai_prompt">{e(c.get('ai_prompt'))}</textarea>
<label>广告/引流文案（拼接在评论之后，支持换行）</label><textarea id="ad_text">{e(c.get('ad_text'))}</textarea>
</div>

<div class="card"><h2>2. 内容自定义</h2>
<label>前缀文字（支持 {{date}} / {{time}}）</label><textarea id="header_text">{e(c.get('header_text'))}</textarea>
<label>固定说明链接/文字（放在链接前面）</label><input type="text" id="prefix_link" value="{e(c.get('prefix_link'))}">
<label>后缀文字</label><textarea id="footer_text">{e(c.get('footer_text'))}</textarea>
<div class="row">
<div><label>包含正则（留空=全部）</label><input type="text" id="filter_regex" value="{e(c.get('filter_regex'))}"></div>
<div><label>排除正则（命中就丢弃）</label><input type="text" id="exclude_regex" value="{e(c.get('exclude_regex'))}"></div>
</div>
</div>

<div class="card"><h2>2.5 投稿人功能</h2>
<div class="chk"><input type="checkbox" id="submission_enabled" {chk5}><label style="margin:0">启用投稿（别人私聊这个 bot 发内容 → 送给你审核 → 点按钮发布到目标群）</label></div>
<label>审核人 chat_id（接收投稿并点「发布/拒绝」的人，填自己的数字 ID）</label><input type="text" id="submission_admin" value="{e(c.get('submission_admin'))}" placeholder="123456789">
<div class="status">投稿人私聊发送文字/图片/视频 → 发 <b>/submit</b> 提交 → 审核人收到带按钮的预览 → 点「发布」后原样发到目标群，末尾加「投稿：@username」。</div>
</div>

<div class="card"><h2>3. 操作</h2>
<div class="btns">
<button onclick="save()">保存</button>
<button class="ghost" onclick="test()">测试连接</button>
<button class="ghost" onclick="preview()">预览一条</button>
<button class="ghost" onclick="run()">立即执行一轮</button>
<button class="danger" id="delbtn" onclick="del()">删除任务</button>
</div>
<div class="out" id="msg" style="margin-top:12px">保存后立即生效：后台线程每轮都重新读取最新配置，无需重启。</div>
<div class="status" id="lastinfo" style="margin-top:8px"></div>
</div>
<div class="card"><h2>4. 说明</h2>
<div class="status">保存后任务会立即出现在控制台。点「测试连接」会先校验 Bot Token，填了目标 chat_id 还会发一条测试消息；点「预览一条」用当前表单里的正则和模板渲染源频道最新一条消息，不会真的发送。</div>
</div>
</main>
<script>
const TID=document.getElementById('task_id').value;
document.getElementById('delbtn').style.display=TID?'inline-block':'none';
const COLS=['name','source_channel','bot_token','target_chat_id','poll_interval','max_links_per_msg','max_age_days',
            'forward_enabled','dedupe','forward_media','ai_comment','llm_base','llm_model','llm_key','ai_prompt','ad_text','submission_enabled','submission_admin','header_text','footer_text','prefix_link','filter_regex','exclude_regex'];
async function post(u,b){{const r=await fetch(u,{{method:'POST',headers:{{'Content-Type':'application/json'}},body:JSON.stringify(b||{{}})}});return r.json()}}
function val(id){{const el=document.getElementById(id);if(!el)return '';return el.type==='checkbox'?el.checked:(el.type==='number'?parseInt(el.value||0):el.value)}}
function collect(){{const o={{}};if(TID)o.id=TID;for(const k of COLS)o[k]=val(k);return o}}
function show(t){{document.getElementById('msg').textContent=t}}
async function save(){{const d=await post('/api/task',collect());if(d.ok){{show('已保存');location.href='/'}}else show('保存失败: '+d.msg)}}
async function test(){{show('测试中...');const d=await post('/api/test',collect());show((d.ok?'OK: ':'失败: ')+d.msg+(d.bot?' (@'+d.bot+')':''))}}
async function preview(){{show('抓取中...');const d=await post('/api/preview',collect());if(d.ok){{show('预览(不会真的发送, post_id='+d.post_id+'):\\n'+d.content+(d.caption?'\\n---\\n媒体文案:\\n'+d.caption:''))}}else show('预览失败: '+d.msg)}}
async function run(){{let d;if(TID){{d=await post('/api/run',{{id:TID}})}}else{{d=await post('/api/run',{{}})}}show((d.ok?'':'失败: ')+d.msg+(d.last_error?' | 最近错误: '+d.last_error:''))}}
async function del(){{if(!confirm('确定删除这个任务吗？该任务的发送记录和进度也会一并删除。'))return;const d=await post('/api/task/delete',{{id:TID}});if(d.ok){{location.href='/'}}else show('删除失败: '+d.msg)}}
async function refresh(){{if(!TID)return;try{{const r=await fetch('/api/status');const d=await r.json();if(d.ok){{const t=d.tasks.find(x=>x.id===TID);if(t)document.getElementById('lastinfo').textContent='已推送 '+t.sent_count+' 条 · last_id='+t.last_id+' · 最近发 '+(t.last_run||'-')+' · 最近查 '+(t.last_check||'-')+(t.last_error?' · 错误: '+t.last_error:'')}}}}catch(e){{}}}}
refresh(); setInterval(refresh,10000);
</script></body></html>"""


def main():
    sync_runners()
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("WEB_PORT", "8080")), log_level="info")


if __name__ == "__main__":
    main()
