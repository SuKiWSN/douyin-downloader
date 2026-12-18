#!/usr/bin/env python3
"""本地网页: 粘贴抖音链接 -> 浏览 -> 点哪张就把哪张存到 download/

- 作品链接: 显示作品里的全部图片; 视频显示封面和视频
- 用户主页链接: 显示 TA 的作品墙 (封面 + 标题), 点进某个作品再挑
  未登录只能看到最新 15 个; 在页面上点「登录抖音」扫码后可以滚动加载全部

    start.sh / start.bat                  # 一键启动, 然后打开 http://127.0.0.1:8765 (被占用就往后顺延)
    python server.py --port 9000          # python 指 .venv 里的
    start.bat --host 100.x.x.x            # 让 Tailscale 里的其他设备也能打开 (填本机的 Tailscale IP)
"""

from __future__ import annotations

import argparse
import errno
import io
import ipaddress
import os
import sys
import json
import queue
import re
import shutil
import socket
import subprocess
import threading
import uuid
import webbrowser
from concurrent.futures import Future
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from PIL import Image
from playwright.sync_api import sync_playwright

import douyin_dl as dl

WEB_DIR = dl.ROOT / "web"
THUMB_WIDTH = 480
PC_REFERER = dl.PC_REFERER

POSTS: dict[str, dict] = {}   # token -> {"post": Post, "cache": {i: bytes}, "thumbs": {i: bytes}}
# token -> {"user": UserPage, "covers": {}, "posts": {aweme_id: post_token}, "source": "share"|"pc",
#           "lists": {标签: new_list(...)}, "tab_state": {标签: "open"|"private"|"login"|"locked"}}
USERS: dict[str, dict] = {}
LOCK = threading.Lock()

# 收藏的用户: 本地只存 sec_uid (用户唯一标识), 昵称和头像每次打开页面重新读
FAV_FILE = dl.ROOT / "favorites.json"
FAV_AVATARS: dict[str, tuple[list[str], str]] = {}   # sec_uid -> (头像地址, referer), 只在内存里
SEC_UID_RE = re.compile(r"^[A-Za-z0-9_-]{10,200}$")


def fav_load() -> list[str]:
    try:
        data = json.loads(FAV_FILE.read_text(encoding="utf-8"))
        return [x for x in data.get("users", []) if isinstance(x, str) and SEC_UID_RE.match(x)]
    except FileNotFoundError:
        return []


def fav_save(ids: list[str]) -> None:
    tmp = FAV_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps({"users": ids}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(FAV_FILE)


# ---------------------------------------------------------------- 浏览器
class BrowserWorker:
    """常驻浏览器。Playwright 同步接口只能在创建它的线程里用, 所以所有抓取任务都排队交给这个线程。

    - mobile: 无头手机模式, 打开公开分享页 (不带登录)
    - pc:     无头电脑版, 用专用配置目录, 带你的抖音登录状态 (登录模式才用)
    """

    def __init__(self):
        self.jobs: queue.Queue = queue.Queue()
        self.p = None
        self.browser = None
        self.mobile = None
        self.pc = None
        self.feeds: dict[str, dl.PcFeed] = {}
        self.login = {"state": "idle"}          # idle / waiting / ok / closed / timeout / error
        self.logged_in: bool | None = None      # None = 还没检查过
        threading.Thread(target=self._run, daemon=True, name="browser").start()

    def submit(self, fn, *args, timeout=150):
        return self.submit_async(fn, *args).result(timeout=timeout)

    def submit_async(self, fn, *args) -> Future:
        fut: Future = Future()
        self.jobs.put((fut, fn, args))
        return fut

    def _run(self):
        with sync_playwright() as p:
            self.p = p
            while True:
                fut, fn, args = self.jobs.get()
                try:
                    self._ensure_mobile()
                    fut.set_result(fn(self, *args))
                except Exception as e:  # noqa: BLE001
                    fut.set_exception(e)

    def _ensure_mobile(self):
        if self.browser is None or not self.browser.is_connected():
            self.browser = dl.launch_browser(self.p, headless=True)
            self.mobile = dl.new_mobile_context(self.browser)

    def ensure_pc(self):
        if self.pc is None:
            self.pc = dl.launch_pc(self.p, headless=True)
        return self.pc

    def close_pc(self):
        for f in self.feeds.values():
            f.close()
        self.feeds.clear()
        if self.pc is not None:
            try:
                self.pc.close()
            except Exception:
                pass
            self.pc = None


# 以下 job_* 都在浏览器线程里执行
def job_open_link(w: BrowserWorker, text: str):
    return dl.open_link(w.mobile, text)


def job_open_post(w: BrowserWorker, aweme_id: str, aweme_type: int):
    return dl.open_post(w.mobile, aweme_id, aweme_type)


def job_pc_post(w: BrowserWorker, aweme_id: str):
    return dl.pc_post(w.ensure_pc(), aweme_id)


def job_profiles(w: BrowserWorker, ids: list[str]):
    # 先用不带账号的公开分享页读 (不消耗登录账号), 读不到的再用电脑版 (登录状态)
    found = dl.fetch_profiles(w.mobile, ids, pc=False, timeout=12)
    rest = [x for x in ids if x not in found]
    if rest:
        if w.logged_in is None:
            job_check_login(w)
        if w.logged_in:
            found.update(dl.fetch_profiles(w.ensure_pc(), rest, pc=True))
    return found


def job_check_login(w: BrowserWorker) -> bool:
    w.logged_in = dl.is_logged_in(w.ensure_pc())
    return w.logged_in


def job_login(w: BrowserWorker):
    w.close_pc()                         # 配置目录同一时间只能被一个 Chrome 用
    w.login = {"state": "waiting"}
    result = {"state": "waiting"}        # 窗口的结果先记在这里, 确认完 cookie 再一次性公布
    try:
        dl.login_interactive(w.p, result)
    except Exception as e:  # noqa: BLE001
        result = {"state": "error", "error": str(e)}
    job_check_login(w)
    w.login = {"state": "ok"} if w.logged_in else result


def job_logout(w: BrowserWorker):
    ctx = w.ensure_pc()
    ctx.clear_cookies()
    w.close_pc()
    w.logged_in = False
    w.login = {"state": "idle"}


MAX_FEEDS = 4


def job_feed_start(w: BrowserWorker, token: str, sec_uid: str):
    while len(w.feeds) >= MAX_FEEDS:     # 只保留最近几个主页的滚动页面 (可能开着多个标签页)
        oldest = next(iter(w.feeds))
        w.feeds.pop(oldest).close()
    feed = dl.PcFeed(w.ensure_pc(), sec_uid)
    try:
        items = feed.first()
        user = feed.user_page()
    except Exception:
        feed.close()
        raise
    # 收藏没有「是否公开」的字段, 先请求第一页: 公开就顺便留着, 点「收藏」时直接显示
    try:
        collect = ("open", feed.list_page("collect"))
    except dl.PrivateList:
        collect = ("private", [])
    except Exception:  # noqa: BLE001  这次没读到: 标签照样显示, 点开时再试
        collect = ("open", None)
    w.feeds[token] = feed
    return items, feed.has_more, user, collect, feed.lists["collect"]["has_more"]


def _feed(w: BrowserWorker, token: str) -> dl.PcFeed:
    feed = w.feeds.get(token)
    if feed is None:
        raise KeyError("这个主页的加载已过期, 请重新粘贴链接")
    return feed


def job_feed_more(w: BrowserWorker, token: str):
    feed = _feed(w, token)
    return feed.more(), feed.has_more


def job_list_page(w: BrowserWorker, token: str, tab: str):
    feed = _feed(w, token)
    return feed.list_page(tab), feed.lists[tab]["has_more"]


WORKER: BrowserWorker | None = None


# ---------------------------------------------------------------- 工具
def sniff_type(data: bytes) -> str:
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[4:12] in (b"ftypheic", b"ftypheix", b"ftypmif1", b"ftypavif"):
        return "image/avif" if b"avif" in data[4:12] else "image/heic"
    return "application/octet-stream"


def make_thumb(data: bytes, width: int = THUMB_WIDTH) -> bytes:
    img = Image.open(io.BytesIO(data))
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    if img.width > width:
        img = img.resize((width, round(img.height * width / img.width)), Image.LANCZOS)
    out = io.BytesIO()
    img.save(out, "JPEG", quality=85)
    return out.getvalue()


def post_entry(token: str, index: int):
    with LOCK:
        entry = POSTS.get(token)
    if not entry:
        raise KeyError("这次抓取已过期, 请重新粘贴链接")
    if not 0 <= index < len(entry["post"].items):
        raise KeyError("图片序号不对")
    return entry


def user_entry(token: str) -> dict:
    with LOCK:
        entry = USERS.get(token)
    if not entry:
        raise KeyError("这次抓取已过期, 请重新粘贴链接")
    return entry


# 用户主页的标签页, 顺序和抖音一样
TABS = {"post": "作品", "like": "喜欢", "collect": "收藏"}


def new_list(posts: list[dict] | None = None, has_more: bool = True) -> dict:
    """一个标签页的作品列表。posts=None 表示还没加载过 (点到这个标签时再加载)。"""
    return {"posts": list(posts or []), "ids": {p["id"] for p in posts or []},
            "has_more": has_more, "loaded": posts is not None}


def tab_list(entry: dict, tab: str) -> dict:
    lst = entry["lists"].get(tab)
    if lst is None:
        raise KeyError("这个标签页没有内容")
    return lst


def tab_hint(entry: dict, tab: str) -> str:
    """标签页打不开时给的说明。"""
    state = entry["tab_state"][tab]
    if state == "private":
        return f"TA 没有公开{TABS[tab]}列表"
    if state == "login":
        return "登录后才能看 TA 的喜欢和收藏"
    if state == "locked":
        return "登录模式加载失败, 看不了喜欢和收藏, 重新抓取试试"
    return ""


def image_bytes(token: str, index: int) -> bytes:
    entry = post_entry(token, index)
    post = entry["post"]
    item = post.items[index]
    if item.kind != "image":
        raise KeyError("这一项是视频, 不是图片")
    data = entry["cache"].get(index)
    if data is None:
        data = dl.fetch_bytes(item.urls, post.referer)
        entry["cache"][index] = data
    return data


def cover_index(post: dl.Post) -> int | None:
    for i, it in enumerate(post.items):
        if it.kind == "image":
            return i
    return None


def thumb_bytes(token: str, index: int) -> bytes:
    entry = post_entry(token, index)
    post = entry["post"]
    if post.items[index].kind == "video":          # 视频用封面当缩略图
        ci = cover_index(post)
        if ci is None:
            raise KeyError("这个视频没有封面")
        index = ci
    data = entry["thumbs"].get(index)
    if data is None:
        data = make_thumb(image_bytes(token, index))
        entry["thumbs"][index] = data
    return data


def cover_bytes(token: str, index: int, tab: str = "post") -> bytes:
    entry = user_entry(token)
    user = entry["user"]
    if index == -1:                     # 头像
        key, urls = "avatar", user.avatar_urls
    else:
        posts = tab_list(entry, tab)["posts"]
        if not 0 <= index < len(posts):
            raise KeyError("作品序号不对")
        key, urls = f"{tab}:{index}", posts[index]["cover_urls"]
    data = entry["covers"].get(key)
    if data is None:
        data = dl.fetch_bytes(urls, user.referer)
        entry["covers"][key] = data
    return data


def rel_dir(folder) -> str:
    """download/ 下的相对目录, 给页面显示用。"""
    rel = folder.relative_to(dl.OUT_DIR)
    return "" if str(rel) == "." else rel.as_posix()


def saved_flags(post: dl.Post, folder) -> list[bool]:
    return [(folder / post.filename(i)).exists() for i in range(len(post.items))]


def post_json(token: str, post: dl.Post, custom: str = "") -> dict:
    folder = dl.save_dir(post, custom)
    saved = saved_flags(post, folder)
    return {
        "type": "post",
        "token": token,
        "id": post.aweme_id,
        "title": post.title,
        "kind": post.kind,
        "dir": rel_dir(folder),
        "default_dir": post.author,
        "items": [
            {
                "label": it.suffix,
                "kind": it.kind,
                "file": post.filename(i),
                "width": it.width,
                "height": it.height,
                "saved": saved[i],
            }
            for i, it in enumerate(post.items)
        ],
    }


def register_post(post: dl.Post) -> str:
    token = uuid.uuid4().hex
    with LOCK:
        POSTS[token] = {"post": post, "cache": {}, "thumbs": {}}
    return token


POST_FIELDS = ("id", "type", "title", "digg", "is_images", "duration", "is_top", "author")


def slim(posts: list[dict]) -> list[dict]:
    return [{k: p[k] for k in POST_FIELDS} for p in posts]


def user_json(token: str, entry: dict) -> dict:
    user = entry["user"]
    counts = {"post": user.aweme_count, "like": user.favoriting_count, "collect": None}
    tabs = []
    for key, label in TABS.items():
        lst = entry["lists"].get(key)
        tabs.append({
            "key": key, "label": label, "count": counts[key],
            "state": entry["tab_state"][key], "hint": tab_hint(entry, key),
            "loaded": bool(lst and lst["loaded"]), "has_more": bool(lst and lst["has_more"]),
            "posts": slim(lst["posts"]) if lst else [],
        })
    return {
        "type": "user",
        "token": token,
        "source": entry["source"],
        "source_note": entry.get("note", ""),
        "sec_uid": user.sec_uid,
        "nickname": user.nickname,
        "unique_id": user.unique_id,
        "signature": user.signature,
        "aweme_count": user.aweme_count,
        "follower_count": user.follower_count,
        "following_count": user.following_count,
        "total_favorited": user.total_favorited,
        "tabs": tabs,
    }


def add_pc_posts(entry: dict, items: list[dict], tab: str = "post") -> list[dict]:
    """把电脑版列表的作品加进某个标签页 (按 ID 去重), 返回新增的那些。"""
    lst = tab_list(entry, tab)
    lst["loaded"] = True
    added = []
    for a in items:
        s = dl.post_summary(a, duration_unit=1000)     # 电脑版时长单位是毫秒
        if s["id"] in lst["ids"]:
            continue
        lst["ids"].add(s["id"])
        lst["posts"].append(s)
        added.append(s)
    return added


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "douyin-dl"

    def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None):
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)
        except ConnectionError:
            # 浏览器等不及先断开了 (刷新/关了页面): 结果没人要了, 也不用再补发错误
            # (Windows 上是 WinError 10053 ConnectionAbortedError)
            self.close_connection = True

    def _json(self, code: int, obj):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode(), "application/json; charset=utf-8")

    def _image(self, data: bytes):
        self._send(200, data, sniff_type(data), {"Cache-Control": "max-age=3600"})

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    def log_message(self, fmt, *args):  # 只打印 API 调用, 不刷图片和轮询请求
        if not any(p in self.path for p in ("/api/img", "/api/thumb", "/api/cover", "/api/video", "/api/favavatar", "/api/login/status")):
            super().log_message(fmt, *args)

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        try:
            if u.path in ("/", "/index.html"):
                self._send(200, (WEB_DIR / "index.html").read_bytes(), "text/html; charset=utf-8")
            elif u.path == "/api/img":
                self._image(image_bytes(q["t"][0], int(q["i"][0])))
            elif u.path == "/api/thumb":
                self._image(thumb_bytes(q["t"][0], int(q["i"][0])))
            elif u.path == "/api/cover":
                self._image(cover_bytes(q["u"][0], int(q["i"][0]), q.get("tab", ["post"])[0]))
            elif u.path == "/api/video":
                self.stream_video(q["t"][0], int(q["i"][0]))
            elif u.path == "/api/favorites":
                self._json(200, {"ids": fav_load()})
            elif u.path == "/api/favavatar":
                self.fav_avatar(q["s"][0])
            elif u.path == "/api/login/status":
                self._json(200, self.login_status())
            else:
                self._json(404, {"error": "not found"})
        except KeyError as e:
            self._json(404, {"error": str(e.args[0] if e.args else e)})
        except Exception as e:  # noqa: BLE001
            self._json(502, {"error": str(e)})

    def do_POST(self):
        u = urlparse(self.path)
        try:
            body = self._body()
            if u.path == "/api/parse":
                self._json(200, self.parse(body.get("text", ""), body.get("dir", "")))
            elif u.path == "/api/open":
                self._json(200, self.open(body["user"], int(body["index"]), body.get("dir", ""),
                                          body.get("tab", "post")))
            elif u.path == "/api/more":
                self._json(200, self.more(body["user"], body.get("tab", "post")))
            elif u.path == "/api/save":
                self._json(200, self.save(body["token"], int(body["index"]), body.get("dir", "")))
            elif u.path == "/api/saved":
                self._json(200, self.saved(body["token"], body.get("dir", "")))
            elif u.path == "/api/favorites/profiles":
                self._json(200, self.fav_profiles())
            elif u.path == "/api/favorites/add":
                self._json(200, self.fav_change(body.get("sec_uid", ""), add=True))
            elif u.path == "/api/favorites/remove":
                self._json(200, self.fav_change(body.get("sec_uid", ""), add=False))
            elif u.path == "/api/login":
                self._json(200, self.login())
            elif u.path == "/api/logout":
                WORKER.submit(job_logout)
                self._json(200, self.login_status())
            elif u.path == "/api/reveal":
                self.reveal(body.get("token"), body.get("dir", ""), body.get("file"))
                self._json(200, {"ok": True})
            else:
                self._json(404, {"error": "not found"})
        except (ValueError, KeyError) as e:
            self._json(400, {"error": str(e.args[0] if e.args else e)})
        except Exception as e:  # noqa: BLE001
            self.log_error("%s 失败: %r", u.path, e)
            self._json(500, {"error": str(e) or type(e).__name__})

    # ---------- 收藏的用户 ----------
    def fav_change(self, sec_uid: str, add: bool) -> dict:
        if not SEC_UID_RE.match(sec_uid or ""):
            raise ValueError("用户标识不对")
        with LOCK:
            ids = fav_load()
            if add and sec_uid not in ids:
                ids.append(sec_uid)
            elif not add and sec_uid in ids:
                ids.remove(sec_uid)
            fav_save(ids)
        return {"ids": ids}

    def fav_profiles(self) -> dict:
        """重新读一遍所有收藏用户的昵称和头像 (不落盘)。"""
        ids = fav_load()
        if not ids:
            return {"users": {}}
        if WORKER.login["state"] == "waiting":
            raise ValueError("正在等你扫码登录")
        found = WORKER.submit(job_profiles, ids, timeout=60 + 15 * len(ids))
        users = {}
        for sec, u in found.items():
            FAV_AVATARS[sec] = (u.avatar_urls, u.referer)
            users[sec] = {"nickname": u.nickname, "unique_id": u.unique_id if u.unique_id != "0" else ""}
        return {"users": users}

    def fav_avatar(self, sec_uid: str):
        hit = FAV_AVATARS.get(sec_uid)
        if not hit or not hit[0]:
            raise KeyError("没有这个用户的头像")
        data = dl.fetch_bytes(*hit)
        self._send(200, data, sniff_type(data), {"Cache-Control": "no-store"})   # 每次都重新读

    # ---------- 登录 ----------
    def login_status(self) -> dict:
        if WORKER.logged_in is None and WORKER.login["state"] != "waiting":
            WORKER.submit(job_check_login, timeout=60)
        return {"state": WORKER.login["state"], "logged_in": bool(WORKER.logged_in)}

    def login(self) -> dict:
        if WORKER.login["state"] != "waiting":
            WORKER.login = {"state": "waiting"}
            WORKER.submit_async(job_login)
        return {"state": "waiting", "logged_in": bool(WORKER.logged_in)}

    # ---------- 抓取 ----------
    def parse(self, text: str, custom: str = "") -> dict:
        dl.extract_url(text)                         # 先校验, 错了马上报
        if WORKER.login["state"] == "waiting":
            raise ValueError("正在等你扫码登录, 登录完成或关掉登录窗口后再抓取")
        if WORKER.logged_in is None:
            WORKER.submit(job_check_login, timeout=60)
        pc_err = None
        if WORKER.logged_in:
            # 登录模式: 全程走电脑版 douyin.com (清晰度更高, 主页能加载全部作品,
            # 也不依赖分享页域名 iesdouyin.com —— 有的网络会拦它)
            try:
                return self.parse_pc(text, custom)
            except Exception as e:  # noqa: BLE001
                pc_err = e
        try:
            result = WORKER.submit(job_open_link, text)
        except Exception as e:
            if pc_err:
                raise RuntimeError(f"电脑版: {pc_err}; 分享页: {e}") from None
            raise
        if not isinstance(result, dl.UserPage):
            return post_json(register_post(result), result, custom)
        token = uuid.uuid4().hex
        # 分享页只给作品列表; 喜欢和收藏要登录后用电脑版看
        locked = "locked" if pc_err else "login"
        entry = {"user": result, "covers": {}, "posts": {}, "source": "share",
                 "lists": {"post": new_list(result.posts, result.has_more)},
                 "tab_state": {"post": "open", "like": locked, "collect": locked}}
        if pc_err:
            entry["note"] = f"登录模式加载失败, 先显示未登录能看到的作品 ({pc_err})"
        with LOCK:
            USERS[token] = entry
        return user_json(token, entry)

    def parse_pc(self, text: str, custom: str = "") -> dict:
        kind, ident = dl.resolve_link(text)
        if kind == "post":
            post = WORKER.submit(job_pc_post, ident)
            return post_json(register_post(post), post, custom)
        token = uuid.uuid4().hex
        items, has_more, user, (collect_state, collect_items), collect_more = \
            WORKER.submit(job_feed_start, token, ident)
        if user is None:
            raise RuntimeError("电脑版主页没返回用户资料")
        entry = {"user": user, "covers": {}, "posts": {}, "source": "pc",
                 "lists": {"post": new_list([], has_more), "like": new_list(), "collect": new_list()},
                 "tab_state": {"post": "open",
                               "like": "open" if user.show_favorite_list else "private",
                               "collect": collect_state}}
        add_pc_posts(entry, items)
        if collect_items is not None:
            entry["lists"]["collect"]["has_more"] = collect_more
            add_pc_posts(entry, collect_items, "collect")
        with LOCK:
            USERS[token] = entry
        return user_json(token, entry)

    def more(self, user_token: str, tab: str = "post") -> dict:
        """某个标签页加载下一页 (喜欢/收藏第一次点开时也走这里)。"""
        entry = user_entry(user_token)
        if tab not in TABS:
            raise ValueError("没有这个标签页")
        if entry["tab_state"][tab] != "open":
            raise ValueError(tab_hint(entry, tab))
        if entry["source"] != "pc":
            raise ValueError("未登录不能加载更多")
        lst = tab_list(entry, tab)
        start = len(lst["posts"])
        if tab == "post":
            items, has_more = WORKER.submit(job_feed_more, user_token)
        else:
            try:
                items, has_more = WORKER.submit(job_list_page, user_token, tab)
            except dl.PrivateList:
                entry["tab_state"][tab] = "private"
                raise ValueError(tab_hint(entry, tab)) from None
        added = add_pc_posts(entry, items, tab)
        lst["has_more"] = has_more
        return {"tab": tab, "start": start, "posts": slim(added), "has_more": has_more}

    def open(self, user_token: str, index: int, custom: str = "", tab: str = "post") -> dict:
        entry = user_entry(user_token)
        posts = tab_list(entry, tab)["posts"]
        if not 0 <= index < len(posts):
            raise KeyError("作品序号不对")
        p = posts[index]
        token = entry["posts"].get(p["id"])
        if token is None:
            post = None
            if p.get("aweme") and entry["source"] == "pc":   # 电脑版列表里已经带了图片/视频地址
                post = dl.build_post(p["aweme"], PC_REFERER)
                if not dl.post_complete(post, p["is_images"]):
                    post = None
            if post is None and entry["source"] == "pc":
                post = WORKER.submit(job_pc_post, p["id"])
            if post is None:
                post = WORKER.submit(job_open_post, p["id"], p["type"])
            # 电脑版作品列表里的作者只有昵称没有抖音号, 用主页资料里的。
            # 喜欢/收藏里的作品是别人发的, 保持作品自己的作者
            if tab == "post":
                u = entry["user"]
                post.author = dl.author_dir({"nickname": u.nickname, "unique_id": u.unique_id}) or post.author
            token = register_post(post)
            entry["posts"][p["id"]] = token
        with LOCK:
            post = POSTS[token]["post"]
        return post_json(token, post, custom)

    def save(self, token: str, index: int, custom: str = "") -> dict:
        entry = post_entry(token, index)
        post = entry["post"]
        path = dl.save_dir(post, custom) / post.filename(index)
        if post.items[index].kind == "video":
            dl.download_to(post.items[index].urls, post.referer, path)
        else:
            dl.save_jpg(image_bytes(token, index), path)   # 预览时已经下过的直接用缓存
        return {"file": path.name, "dir": rel_dir(path.parent), "path": str(path.relative_to(dl.ROOT))}

    def saved(self, token: str, custom: str = "") -> dict:
        """换了保存目录后, 重新看哪些已经存在新目录里。"""
        with LOCK:
            entry = POSTS.get(token)
        if entry is None:
            raise KeyError("这个作品已过期, 请重新抓取")
        post = entry["post"]
        folder = dl.save_dir(post, custom)
        return {"dir": rel_dir(folder), "saved": saved_flags(post, folder)}

    def stream_video(self, token: str, index: int):
        """把视频转发给浏览器播放, 支持 Range (拖动进度条)。"""
        entry = post_entry(token, index)
        post = entry["post"]
        item = post.items[index]
        if item.kind != "video":
            raise KeyError("这一项不是视频")
        extra = {"Range": self.headers["Range"]} if self.headers.get("Range") else {}
        upstream = dl.open_url(item.urls, post.referer, extra, timeout=30)
        try:
            self.send_response(upstream.status)
            for h in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges"):
                if upstream.headers.get(h):
                    self.send_header(h, upstream.headers[h])
            self.end_headers()
            try:
                shutil.copyfileobj(upstream, self.wfile, 256 * 1024)
            except ConnectionError:   # 浏览器拖动进度条时会主动断开 (Windows 上是 ConnectionAbortedError)
                self.close_connection = True
        finally:
            upstream.close()

    def reveal(self, token: str | None, custom: str, name: str | None):
        """在访达/资源管理器里显示保存的文件; 没有文件就打开保存目录 (还没建就打开 download/)。"""
        folder = dl.OUT_DIR
        with LOCK:
            entry = POSTS.get(token) if token else None
        if entry is not None or custom:
            post = entry["post"] if entry else dl.Post("", "", "", "")
            try:
                folder = dl.save_dir(post, custom)
            except ValueError:
                folder = dl.OUT_DIR
        if name:
            p = (folder / name).resolve()
            if p.parent == folder.resolve() and p.exists():
                reveal_path(p, select=True)
                return
        while folder != dl.OUT_DIR and not folder.exists():
            folder = folder.parent
        dl.OUT_DIR.mkdir(exist_ok=True)
        reveal_path(folder)


def is_wsl() -> bool:
    try:
        return "microsoft" in Path("/proc/version").read_text().lower()
    except OSError:
        return False


def reveal_path(path, select: bool = False) -> None:
    """在系统文件管理器里打开目录, select=True 时定位到这个文件。"""
    path = str(path)
    if sys.platform == "darwin":
        cmd = ["open", "-R", path] if select else ["open", path]
    elif os.name == "nt":
        cmd = ["explorer", f"/select,{path}"] if select else ["explorer", path]
    elif is_wsl():  # WSL: 用 Windows 资源管理器打开 (路径转成 \\wsl$\... 形式)
        try:
            win = subprocess.run(["wslpath", "-w", path], capture_output=True, text=True, check=True).stdout.strip()
        except (OSError, subprocess.CalledProcessError):
            return
        cmd = ["explorer.exe", f"/select,{win}"] if select else ["explorer.exe", win]
    else:  # Linux: 大多数文件管理器不支持定位文件, 打开所在目录
        cmd = ["xdg-open", os.path.dirname(path) if select else path]
    try:
        subprocess.Popen(cmd)
    except OSError:
        pass


class Server(ThreadingHTTPServer):
    # Windows 上 SO_REUSEADDR 的意思是"可以抢别人正在用的端口": 开两个本程序会绑到
    # 同一个端口上互相抢请求. 关掉它, 端口被占时才会老实报错, 好换下一个
    allow_reuse_address = os.name != "nt"

    def handle_error(self, request, client_address):
        # 浏览器中途断开不算出错, 别打印一大段 traceback; 其他异常照常打印
        if isinstance(sys.exc_info()[1], ConnectionError):
            return
        super().handle_error(request, client_address)


def bind_server(host: str, port: int, tries: int = 20) -> Server:
    """从 port 开始找一个能绑的端口. 端口可能被别的程序占着 (WinError 10048),
    或被独占绑定 / 被 Hyper-V、WSL 保留 (WinError 10013), 都往后顺延.
    地址本身不对 (不是本机的 IP / Tailscale 没连上) 换端口也没用, 直接退出"""
    for p in range(port, port + tries):
        try:
            return Server((host, p), Handler)
        except OSError as e:
            if isinstance(e, socket.gaierror) or e.errno == errno.EADDRNOTAVAIL:
                sys.exit(f"绑不上地址 {host} ({e.strerror or e})\n"
                         "--host 要填本机自己的 IPv4 地址 (ipconfig 里能看到); 用 Tailscale 地址要先连上 Tailscale")
            print(f"端口 {p} 用不了 ({e.strerror or e}), 换下一个")
    return Server((host, 0), Handler)  # 实在不行让系统随便给一个


def is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


def main():
    global WORKER
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1",
                    help="监听地址, 默认只有本机能打开. 想让别的设备访问就填本机的 IP "
                         "(如 Tailscale 的 100.x.x.x), 或 0.0.0.0 监听所有网卡")
    ap.add_argument("--port", type=int, default=8765, help="起始端口, 被占用时自动往后找")
    ap.add_argument("--no-open", action="store_true", help="不自动打开浏览器")
    args = ap.parse_args()
    dl.fix_console()

    srv = bind_server(args.host, args.port)
    WORKER = BrowserWorker()
    port = srv.server_address[1]
    wildcard = args.host in ("0.0.0.0", "")
    url = f"http://{'127.0.0.1' if wildcard else args.host}:{port}"
    print(f"抖音图片抓取: {url}  (Ctrl+C 退出)")
    if wildcard:
        print(f"其他设备用这台电脑的 IP 访问, 端口 {port}")
    if not is_loopback(args.host):
        print("注意: 网页没有密码, 能连到这个地址的设备都能用它 (包括已登录的抖音账号)")
    if not args.no_open:
        threading.Timer(0.5, webbrowser.open, [url]).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
