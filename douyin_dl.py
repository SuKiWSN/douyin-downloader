#!/usr/bin/env python3
"""抖音图文 / 视频封面下载器

命令行用法 (python 指项目虚拟环境里的: macOS/Linux 是 .venv/bin/python, Windows 是 .venv\\Scripts\\python):
    python douyin_dl.py "复制的分享文案或链接" ["另一条" ...]
    python douyin_dl.py --dir 我的收藏 "链接"      # 存到 download/我的收藏/

网页用法 (粘贴链接预览, 点哪张存哪张): 运行 start.sh / start.bat, 或
    python server.py

默认存到 download/作者名_抖音号/ 下:
- 图文作品: 全部图片 -> 标题_1.jpg, 标题_2.jpg ...
- 视频作品: 封面 + 视频 -> 标题_封面.jpg, 标题_视频.mp4

原理: 用 Chrome (没装就用自带 Chromium) 以无头 + 手机模式打开公开分享页, 读取页面自己拿到的作品数据,
再按其中的图片地址下载。不弹窗口, 不需要登录。
"""

from __future__ import annotations

import io
import json
import re
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

from PIL import Image
from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

ROOT = Path(__file__).resolve().parent
OUT_DIR = ROOT / "download"

MOBILE_UA = (
    "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"
)
# 图文分享页自己会请求这类接口拿作品数据 (slidesinfo / iteminfo 等)
DATA_API_RE = re.compile(r"/web/api/v2/aweme/")
URL_RE = re.compile(r"https?://[^\s一-鿿，。！]+")
ALLOWED_HOSTS = ("douyin.com", "iesdouyin.com")


@dataclass
class Item:
    """作品里一个可下载的东西: 一张图, 或视频本身。"""
    suffix: str                   # 文件名后缀: 1 / 2 / 封面 / 视频
    urls: list[str]               # 候选地址, 依次尝试
    width: int = 0
    height: int = 0
    kind: str = "image"           # image / video

    @property
    def ext(self) -> str:
        return "mp4" if self.kind == "video" else "jpg"


@dataclass
class Post:
    aweme_id: str
    title: str
    kind: str                     # "图文" / "视频"
    referer: str
    items: list[Item] = field(default_factory=list)
    author: str = "未知作者"       # 默认保存目录名: 作者名_抖音号

    def filename(self, index: int) -> str:
        it = self.items[index]
        return f"{self.title}_{it.suffix}.{it.ext}"

    def has_video(self) -> bool:
        return any(it.kind == "video" for it in self.items)


def extract_url(text: str) -> str:
    m = URL_RE.search(text or "")
    if not m:
        raise ValueError("没在这段文字里找到链接")
    url = m.group(0)
    host = (urlparse(url).hostname or "").lower()
    if not any(host == h or host.endswith("." + h) for h in ALLOWED_HOSTS):
        raise ValueError(f"不是抖音链接: {host}")
    return url


def safe_title(desc: str, fallback: str) -> str:
    title = re.sub(r"#\S+", "", desc or "")          # 去掉话题
    title = re.sub(r"@\S+", "", title)                # 去掉 @人
    title = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", title)
    title = re.sub(r"\s+", " ", title).strip(" ._。，！？、；：~～…")
    return title[:60] or fallback


def safe_dirname(name: str) -> str:
    """一段目录名: 去掉文件系统不允许的字符和首尾的点/空格。"""
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", name or "")
    name = re.sub(r"\s+", " ", name).strip(" .")
    return name[:80]


def author_dir(author: dict | None) -> str:
    """作者 -> 默认保存目录名「作者名_抖音号」。"""
    author = author or {}
    nick = safe_dirname(author.get("nickname", ""))
    uid = safe_dirname(author.get("unique_id") or str(author.get("short_id") or ""))
    if nick and uid and uid != "0":
        return f"{nick}_{uid}"
    return nick or (uid if uid != "0" else "") or "未知作者"


def save_dir(post: "Post", custom: str | None = None) -> Path:
    """保存目录: 自己指定了就是 download/指定的目录 (可以用 / 分多级), 否则 download/作者名_抖音号。
    一定落在 download/ 里面。"""
    parts = [safe_dirname(x) for x in re.split(r"[\\/]+", (custom or "").strip())]
    parts = [x for x in parts if x and x not in (".", "..")]
    path = OUT_DIR.joinpath(*parts) if parts else OUT_DIR / post.author
    root = OUT_DIR.resolve()
    resolved = path.resolve()
    if resolved != root and root not in resolved.parents:
        raise ValueError("保存目录必须在 download/ 里面")
    return path


def find_aweme(obj, depth=0):
    """在作品数据里找到作品对象 (带 aweme_id 且有 images 或 video 的 dict)。"""
    if depth > 10:
        return None
    if isinstance(obj, dict):
        if "aweme_id" in obj and ("images" in obj or "video" in obj):
            return obj
        for v in obj.values():
            r = find_aweme(v, depth + 1)
            if r:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = find_aweme(v, depth + 1)
            if r:
                return r
    return None


def url_list(node) -> list[str]:
    if isinstance(node, dict):
        return [u for u in (node.get("url_list") or []) if isinstance(u, str)]
    return []


def build_post(aweme: dict, referer: str) -> Post:
    aweme_id = str(aweme.get("aweme_id", "douyin"))
    title = safe_title(aweme.get("desc", ""), aweme_id)
    author = author_dir(aweme.get("author"))

    images = aweme.get("images") or []
    if images:
        post = Post(aweme_id, title, "图文", referer, author=author)
        for i, img in enumerate(images, 1):
            urls = url_list(img)
            if urls:
                post.items.append(Item(str(i), urls, img.get("width") or 0, img.get("height") or 0))
        return post

    post = Post(aweme_id, title, "视频", referer, author=author)
    video = aweme.get("video") or {}
    curls, cw, ch = video_cover(video)
    if curls:
        post.items.append(Item("封面", curls, cw, ch))
    vurls, vw, vh = video_urls(video)
    if vurls:
        post.items.append(Item("视频", vurls, vw, vh, "video"))
    return post


def video_cover(video: dict) -> tuple[list[str], int, int]:
    """作者选的封面 (作品墙上看到的那张)。返回 (地址, 宽, 高)。

    - cover_original_scale: 完整的封面
    - cover: 同一张封面, 但有时被抖音裁成了横图; 分享页只有这个
    - origin_cover: 不是"原图", 是视频里的一帧画面, 前两个都没有时才用
    - dynamic_cover: 一般是动图; 图片编号 (uri) 和封面相同时是这张封面的原图, 更清晰"""
    for key in ("cover_original_scale", "cover", "origin_cover", "dynamic_cover"):
        node = video.get(key)
        urls = url_list(node)
        if urls:
            break
    else:
        return [], 0, 0
    full = video.get("dynamic_cover")
    if node is not full and node.get("uri") and url_list(full) and full.get("uri") == node["uri"]:
        urls = url_list(full) + urls
    return urls, node.get("width") or 0, node.get("height") or 0


def video_urls(video: dict) -> tuple[list[str], int, int]:
    """视频的播放地址 (页面自己播放用的那些), 清晰度从高到低; 同清晰度 H.264 优先 (兼容性好)。
    返回 (地址, 宽, 高)。"""
    def rank(b):
        pa = b["play_addr"]
        return (min(pa.get("width") or 0, pa.get("height") or 0), not b.get("is_h265"), b.get("bit_rate") or 0)
    rates = [b for b in (video.get("bit_rate") or []) if url_list(b.get("play_addr"))]
    rates.sort(key=rank, reverse=True)
    urls: list[str] = []
    w = h = 0
    for b in rates:
        pa = b["play_addr"]
        if not urls:
            w, h = pa.get("width") or 0, pa.get("height") or 0
        urls += url_list(pa)
    urls += url_list(video.get("play_addr"))
    if not w:
        w, h = video.get("width") or 0, video.get("height") or 0
    seen, out = set(), []
    for u in urls:
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out, w, h


@dataclass
class UserPage:
    """用户主页 (不登录时抖音分享页只给最新一页作品, 通常 15 个)。"""
    sec_uid: str
    nickname: str
    unique_id: str
    signature: str
    avatar_urls: list[str]
    aweme_count: int
    follower_count: int
    following_count: int
    total_favorited: int
    referer: str
    has_more: bool
    # [{"id", "type", "title", "desc", "cover_urls", "digg", "is_images", "duration"}]
    posts: list[dict] = field(default_factory=list)
    favoriting_count: int = 0          # TA 喜欢了多少个作品
    show_favorite_list: bool = False   # 喜欢列表是否公开 (收藏没有对应字段, 要请求一次才知道)


IMAGE_POST_TYPES = {2, 68, 150}   # 图文 / 图集


def _router(page):
    try:
        return page.evaluate("() => window._ROUTER_DATA || null")
    except Exception:  # 页面还在跳转
        return None


def _open(context, url: str):
    """打开分享页, 记录页面自己请求回来的作品数据接口。返回 (page, captured)。"""
    page = context.new_page()
    captured: list[tuple[str, dict]] = []

    def on_response(resp):
        if DATA_API_RE.search(resp.url):
            try:
                captured.append((resp.url, resp.json()))
            except Exception:
                pass

    page.on("response", on_response)
    try:
        page.goto(url, wait_until="commit", timeout=60000)
    except PWTimeout:
        pass  # 网络慢时继续等数据, 下面有总超时
    return page, captured


def _wait_aweme(page, captured, tries: int = 60) -> dict:
    # 作品数据有两种来源:
    #   - 图文分享页 (share/slides): 页面 JS 请求 /web/api/v2/aweme/... 接口
    #   - 视频分享页 (share/video): 服务端直接写进 window._ROUTER_DATA
    #     (带音乐的图集也走这个页面)
    for _ in range(tries):
        for _url, data in captured:
            aweme = find_aweme(data)
            if aweme:
                return aweme
        router = _router(page)
        aweme = find_aweme(router) if router else None
        if aweme:
            return aweme
        page.wait_for_timeout(500)
    raise RuntimeError("没拿到作品数据。作品可能已删除/私密, 或页面改版了。")


def _read_user(page, captured) -> UserPage:
    # 全新浏览器会话第一次打开主页时还没有设备 ID, 页面会带着 web_id=undefined 去请求作品列表,
    # 拿回来的是空列表。看到这种请求 (或 12 秒没结果) 就刷新一次, 刷新后设备 ID 就有了。
    info, post_list = None, None
    reloads, seen, need_reload = 0, 0, False
    for n in range(80):
        if post_list is None and reloads < 2 and (need_reload or n in (24, 48)):
            reloads += 1
            need_reload = False
            try:
                page.reload(wait_until="commit", timeout=30000)
            except Exception:
                pass
        if info is None:
            router = _router(page)
            info = _find_key(router, "user_info") if router else None
        if post_list is None:
            for url, data in captured[seen:]:
                if "/aweme/post/" not in url or not isinstance(data, dict):
                    continue
                if "web_id=undefined" in url or (not data.get("aweme_list") and data.get("has_more")):
                    need_reload = True
                elif "aweme_list" in data:
                    post_list = data
            seen = len(captured)
        if info is not None and post_list is not None:
            break
        page.wait_for_timeout(500)
    if info is None:
        raise RuntimeError("没读到用户信息, 可能是账号不存在或页面改版了")

    user = make_user(info, page.url, bool((post_list or {}).get("has_more")))
    for a in (post_list or {}).get("aweme_list") or []:
        user.posts.append(post_summary(a, duration_unit=1))   # 分享页列表的时长单位是秒
    return user


def make_user(info: dict, referer: str, has_more: bool) -> UserPage:
    return UserPage(
        sec_uid=info.get("sec_uid", ""),
        nickname=info.get("nickname", ""),
        unique_id=info.get("unique_id") or str(info.get("short_id") or ""),
        signature=info.get("signature", ""),
        avatar_urls=(url_list(info.get("avatar_medium")) or url_list(info.get("avatar_larger"))
                     or url_list(info.get("avatar_thumb"))),
        aweme_count=info.get("aweme_count") or 0,
        follower_count=info.get("mplatform_followers_count") or info.get("follower_count") or 0,
        following_count=info.get("following_count") or 0,
        total_favorited=int(info.get("total_favorited") or 0),
        referer=referer,
        has_more=has_more,
        favoriting_count=info.get("favoriting_count") or 0,
        show_favorite_list=bool(info.get("show_favorite_list")),
    )


def post_summary(a: dict, duration_unit: int) -> dict:
    """作品列表里的一项 -> 作品墙需要的字段。duration_unit: 1=秒, 1000=毫秒。"""
    video = a.get("video") or {}
    cover = url_list(video.get("cover")) or url_list(video.get("origin_cover"))
    atype = a.get("aweme_type") or 0
    images = a.get("images") or []
    if not cover and images:
        cover = url_list(images[0])
    return {
        "id": str(a.get("aweme_id")),
        "type": atype,
        "desc": a.get("desc") or "",
        "title": safe_title(a.get("desc", ""), str(a.get("aweme_id"))),
        "cover_urls": cover,
        "digg": (a.get("statistics") or {}).get("digg_count") or 0,
        "is_images": atype in IMAGE_POST_TYPES or bool(images),
        "duration": round((video.get("duration") or 0) / duration_unit),
        "is_top": bool(a.get("is_top")),
        "author": (a.get("author") or {}).get("nickname") or "",   # 喜欢/收藏里的作品作者不是主页主人
        # 电脑版列表自带图片/视频地址, 点开时可以直接用, 不用再打开分享页
        # (分享页列表里没有, 打开时会发现不完整, 自动换成打开分享页)
        "aweme": a,
    }


def _find_key(obj, key, depth=0):
    if depth > 8:
        return None
    if isinstance(obj, dict):
        if key in obj and isinstance(obj[key], dict):
            return obj[key]
        for v in obj.values():
            r = _find_key(v, key, depth + 1)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = _find_key(v, key, depth + 1)
            if r is not None:
                return r
    return None


def open_link(context, text: str) -> "Post | UserPage":
    """分享文案/链接 -> 作品 (Post) 或 用户主页 (UserPage)。"""
    page, captured = _open(context, extract_url(text))
    aweme_id = None
    try:
        for _ in range(20):          # 等短链跳转到最终页面
            path = urlparse(page.url).path
            if "/share/user/" in path or path.startswith("/user/"):
                return _read_user(page, captured)
            m = re.search(r"/(?:share/(?:slides|video|note)|note|video)/(\d+)", path)
            if m:
                aweme_id = m.group(1)
                break
            page.wait_for_timeout(500)
        try:
            post = build_post(_wait_aweme(page, captured, 24 if aweme_id else 60), page.url)
            if post.items:
                return post
        except RuntimeError:
            if not aweme_id:
                raise
    finally:
        page.close()
    # 图文分享页偶尔拿不到数据 (新会话第一次访问), 换视频分享页再试
    return open_post(context, aweme_id, 0)


def open_post(context, aweme_id: str, aweme_type: int) -> Post:
    """按作品 ID 打开它的分享页并解析。

    图文先试图文分享页 (部分图片分辨率更高), 6 秒没拿到就换视频分享页
    (数据直接写在页面里, 最稳)。"""
    is_images = aweme_type in IMAGE_POST_TYPES
    attempts = ([("slides", 12)] if is_images else []) + [("video", 60)]
    last_err: Exception | None = None
    for kind, tries in attempts:
        page, captured = _open(context, f"https://www.iesdouyin.com/share/{kind}/{aweme_id}/")
        try:
            post = build_post(_wait_aweme(page, captured, tries), page.url)
            if post_complete(post, is_images):
                return post
        except RuntimeError as e:
            last_err = e
        finally:
            page.close()
    raise last_err or RuntimeError("作品里没找到图片或封面地址")


def new_mobile_context(browser):
    """手机模式的浏览器上下文 (用来打开公开分享页, 不带登录状态)。"""
    return browser.new_context(
        user_agent=MOBILE_UA,
        viewport={"width": 375, "height": 812},
        device_scale_factor=2,
        is_mobile=True,
        has_touch=True,
        locale="zh-CN",
    )


def launch_browser(p, **opts):
    """优先用本机装的 Google Chrome; 没装就用 Playwright 自带的 Chromium (install 脚本会下载)。"""
    try:
        return p.chromium.launch(channel="chrome", **opts)
    except Exception:  # noqa: BLE001
        return p.chromium.launch(**opts)


@contextmanager
def browser_context():
    """启动无头浏览器 (手机模式), 用完自动关闭。"""
    with sync_playwright() as p:
        browser = launch_browser(p, headless=True)
        try:
            yield new_mobile_context(browser)
        finally:
            browser.close()


# ---------------------------------------------------------------- 登录模式 (电脑版主页)
# 专用的 Chrome 配置目录, 只用来保存这个工具的抖音登录状态。里面有登录凭据, 别分享。
PROFILE_DIR = ROOT / ".douyin_profile"
LOGIN_COOKIES = ("sessionid", "sessionid_ss", "sid_tt")
PC_POST_API = "/aweme/v1/web/aweme/post/"
PC_PROFILE_API = "/aweme/v1/web/user/profile/other/"
PC_DETAIL_API = "/aweme/v1/web/aweme/detail/"
PC_LIKE_API = "/aweme/v1/web/aweme/favorite/"          # GET, 按 max_cursor 翻页
PC_COLLECT_API = "/aweme/v1/web/aweme/listcollection/"  # POST, 按 cursor 翻页
PC_API_PARAMS = "device_platform=webapp&aid=6383&channel=channel_pc_web&pc_client_type=1"
COLLECT_PRIVATE = 3002279                                 # 「该用户已将收藏列表设为私密」
PC_REFERER = "https://www.douyin.com/"

# 在页面里发请求: 抖音页面自带的签名脚本会接管 XMLHttpRequest 给它加签名 (a_bogus),
# 和页面自己发的请求一样, 我们不用自己算签名
_XHR_JS = """async ([method, url, body]) => await new Promise((resolve) => {
  const x = new XMLHttpRequest();
  x.open(method, url, true);
  x.withCredentials = true;
  if (body) x.setRequestHeader("Content-Type", "application/x-www-form-urlencoded");
  x.timeout = 20000;
  x.onload = () => resolve({status: x.status, text: x.responseText});
  x.onerror = x.ontimeout = () => resolve({status: 0, text: ""});
  x.send(body);
})"""


class PrivateList(RuntimeError):
    """对方没公开这个列表。"""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _classify(url: str):
    path = urlparse(url).path
    m = re.search(r"/(?:share/)?user/([\w-]+)", path)
    if m and m.group(1) != "self":
        return "user", m.group(1)
    m = re.search(r"/(?:share/(?:slides|video|note)|note|video)/(\d+)", path)
    if m:
        return "post", m.group(1)
    return None


def resolve_link(text: str) -> tuple[str, str]:
    """分享文案/链接 -> ("user", sec_uid) 或 ("post", 作品ID)。

    短链只读跳转地址 (Location), 不打开跳转后的分享页, 所以分享页域名打不开时也能用。"""
    url = extract_url(text)
    opener = urllib.request.build_opener(_NoRedirect)
    for _ in range(4):
        hit = _classify(url)
        if hit:
            return hit
        try:
            with opener.open(urllib.request.Request(url, headers={"User-Agent": MOBILE_UA}), timeout=15):
                break                                    # 没有跳转
        except urllib.error.HTTPError as e:
            loc = e.headers.get("Location")
            if e.code not in (301, 302, 303, 307, 308) or not loc:
                break
            url = urllib.parse.urljoin(url, loc)
    raise ValueError("没认出这个链接是作品还是用户主页")


def pc_post(ctx, aweme_id: str, timeout: int = 30) -> Post:
    """用电脑版 (登录状态) 打开作品页, 读页面自己请求回来的作品详情。"""
    page = ctx.new_page()
    found: list[dict] = []

    def on_response(resp):
        if PC_DETAIL_API in resp.url:
            try:
                d = resp.json().get("aweme_detail")
                if d:
                    found.append(d)
            except Exception:
                pass

    page.on("response", on_response)
    try:
        try:
            page.goto(f"https://www.douyin.com/video/{aweme_id}", wait_until="commit", timeout=60000)
        except PWTimeout:
            pass
        for _ in range(timeout * 2):
            if found:
                return build_post(found[0], PC_REFERER)
            page.wait_for_timeout(500)
    finally:
        page.close()
    raise RuntimeError("电脑版没返回作品详情 (作品可能已删除/不公开)")


def launch_pc(p, headless: bool = True):
    """用专用配置目录启动电脑版 Chrome (带登录状态)。"""
    PROFILE_DIR.mkdir(exist_ok=True)
    opts = dict(headless=headless, locale="zh-CN")
    if headless:
        opts["viewport"] = {"width": 1280, "height": 900}
    else:
        opts["no_viewport"] = True
    try:
        return p.chromium.launch_persistent_context(str(PROFILE_DIR), channel="chrome", **opts)
    except Exception:  # noqa: BLE001  没装 Chrome
        return p.chromium.launch_persistent_context(str(PROFILE_DIR), **opts)


def is_logged_in(ctx) -> bool:
    return any(
        c["name"] in LOGIN_COOKIES and c.get("value") and "douyin.com" in c.get("domain", "")
        for c in ctx.cookies()
    )


def login_interactive(p, state: dict, timeout: int = 300) -> bool:
    """弹出一个可见的 Chrome 窗口打开抖音, 等用户自己扫码登录。
    state["state"] 实时更新: waiting / ok / closed / timeout。"""
    ctx = launch_pc(p, headless=False)
    try:
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            page.goto("https://www.douyin.com/", wait_until="commit", timeout=60000)
        except PWTimeout:
            pass
        deadline = time.time() + timeout
        while time.time() < deadline:
            if not ctx.pages:                       # 用户把窗口关了
                state["state"] = "closed"
                return False
            try:
                if is_logged_in(ctx):
                    state["state"] = "ok"
                    time.sleep(2)                   # 让页面把剩下的 cookie 写完
                    return True
            except Exception:                       # 浏览器被关掉
                state["state"] = "closed"
                return False
            time.sleep(1)
        state["state"] = "timeout"
        return False
    finally:
        try:
            ctx.close()
        except Exception:
            pass


def fetch_profiles(ctx, sec_uids: list[str], pc: bool, timeout: int = 25, batch: int = 1) -> dict[str, UserPage]:
    """按 sec_uid 读一批用户的资料 (昵称、抖音号、头像地址)。

    pc=True: 用电脑版主页 (登录状态), 读页面请求回来的 /user/profile/other/;
    pc=False: 用手机分享页, 读写在页面里的 user_info。读不到的用户不在结果里。
    默认一个一个按正常方式打开 (不并发、不拦图片), 免得像机器人触发抖音的风控验证。"""
    out: dict[str, UserPage] = {}
    for i in range(0, len(sec_uids), batch):
        group = sec_uids[i:i + batch]
        pages, got = {}, {}
        for sec in group:
            page = ctx.new_page()
            if pc:
                def on_response(resp, sec=sec):
                    if PC_PROFILE_API in resp.url and sec not in got:
                        try:
                            u = resp.json().get("user") or {}
                            if u.get("sec_uid") == sec:
                                got[sec] = u
                        except Exception:
                            pass
                page.on("response", on_response)
                url = f"https://www.douyin.com/user/{sec}"
            else:
                url = f"https://www.iesdouyin.com/share/user/{sec}"
            try:
                page.goto(url, wait_until="commit", timeout=30000)
            except Exception:
                pass
            pages[sec] = page
        for _ in range(timeout * 2):
            if not pc:
                for sec, page in pages.items():
                    if sec not in got:
                        router = _router(page)
                        info = _find_key(router, "user_info") if router else None
                        if info:
                            got[sec] = info
            if len(got) == len(group):
                break
            next(iter(pages.values())).wait_for_timeout(500)
        if len(sec_uids) > batch:
            next(iter(pages.values())).wait_for_timeout(1500)       # 两个用户之间歇一下
        for sec, page in pages.items():
            try:
                page.close()
            except Exception:
                pass
            if sec in got:
                out[sec] = make_user(got[sec], PC_REFERER if pc else "https://www.iesdouyin.com/", False)
    return out


class PcFeed:
    """电脑版用户主页。作品: 往下滚动, 收集页面自己请求回来的作品列表;
    喜欢 / 收藏: 在这个页面里直接请求对应接口翻页 (网页版主页上不显示别人的收藏, 但接口能用)。"""

    def __init__(self, ctx, sec_uid: str):
        self.sec_uid = sec_uid
        self.page = ctx.new_page()
        self.responses: list[dict] = []
        self.consumed = 0
        self.has_more = True
        self.profile: dict | None = None
        self.lists = {tab: {"cursor": 0, "has_more": True} for tab in ("like", "collect")}
        self.page.on("response", self._on_response)
        try:
            self.page.goto(f"https://www.douyin.com/user/{sec_uid}", wait_until="commit", timeout=60000)
        except PWTimeout:
            pass
        except Exception as e:  # noqa: BLE001  比如 ERR_CONNECTION_CLOSED
            self.page.close()
            msg = str(e).splitlines()[0]
            raise RuntimeError(f"打不开电脑版抖音 www.douyin.com, 可能是网络问题 ({msg})") from None

    def _on_response(self, resp):
        if PC_POST_API in resp.url:
            # 页面偶尔也会请求别人 (比如登录账号自己) 的列表, 只要这个主页的
            q = urllib.parse.parse_qs(urlparse(resp.url).query)
            if q.get("sec_user_id", [self.sec_uid])[0] != self.sec_uid:
                return
            try:
                self.responses.append(resp.json())
            except Exception:
                pass
        elif PC_PROFILE_API in resp.url and self.profile is None:
            try:
                self.profile = resp.json().get("user")
            except Exception:
                pass

    def user_page(self, timeout: int = 10) -> UserPage | None:
        """电脑版主页上的用户资料 (头像、昵称、粉丝数…)。"""
        for _ in range(timeout * 2):
            if self.profile:
                return make_user(self.profile, PC_REFERER, self.has_more)
            self.page.wait_for_timeout(500)
        return None

    def _take(self) -> list[dict]:
        out = []
        while self.consumed < len(self.responses):
            d = self.responses[self.consumed]
            self.consumed += 1
            out += d.get("aweme_list") or []
            self.has_more = bool(d.get("has_more"))
        return out

    def _scroll(self):
        try:
            self.page.mouse.move(640, 600)
            self.page.mouse.wheel(0, 6000)
        except Exception:
            pass

    def first(self, timeout: int = 30) -> list[dict]:
        for n in range(timeout * 2):
            if self.responses:
                return self._take()
            if n and n % 6 == 0:
                self._scroll()
            self.page.wait_for_timeout(500)
        raise RuntimeError("电脑版主页没有返回作品列表 (登录可能已失效)")

    def more(self, timeout: int = 20) -> list[dict]:
        if not self.has_more:
            return []
        start = len(self.responses)
        for n in range(timeout * 2):
            if len(self.responses) > start:
                return self._take()
            if n % 3 == 0:
                self._scroll()
            self.page.wait_for_timeout(500)
        return self._take()

    def _call(self, method: str, path: str, query: str, body: str | None = None) -> dict:
        url = f"{path}?sec_user_id={self.sec_uid}&{query + '&' if query else ''}{PC_API_PARAMS}"
        try:
            r = self.page.evaluate(_XHR_JS, [method, url, body])
        except Exception as e:  # noqa: BLE001  页面被关了 / 跳走了
            raise RuntimeError(f"请求抖音失败 ({str(e).splitlines()[0]})") from None
        try:
            return json.loads(r["text"])
        except ValueError:
            raise RuntimeError(f"抖音没有返回数据 (HTTP {r['status']}), 可能触发了验证, 过一会再试") from None

    def list_page(self, tab: str) -> list[dict]:
        """「喜欢」或「收藏」的下一页作品。对方没公开时抛 PrivateList。"""
        st = self.lists[tab]
        for _ in range(3):                      # 一页里全是失效作品时会是空页, 接着翻
            if not st["has_more"]:
                return []
            if tab == "like":
                d = self._call("GET", PC_LIKE_API, f"max_cursor={st['cursor']}&min_cursor=0&count=18")
                cursor = d.get("max_cursor")
            else:
                d = self._call("POST", PC_COLLECT_API, "", f"count=20&cursor={st['cursor']}")
                cursor = d.get("cursor")
            code = d.get("status_code")
            if code == COLLECT_PRIVATE:
                st["has_more"] = False
                raise PrivateList("TA 没有公开收藏列表")
            if code:
                raise RuntimeError(f"抖音返回错误 {code} {d.get('status_msg') or ''}".strip())
            items = d.get("aweme_list") or []
            st["has_more"] = bool(d.get("has_more")) and cursor not in (None, st["cursor"])
            st["cursor"] = cursor
            if items:
                return items
        return []

    def close(self):
        try:
            self.page.close()
        except Exception:
            pass


def parse(context, text: str) -> Post:
    """分享文案/链接 -> Post (只解析, 不下载)。用户主页链接请用网页版。"""
    result = open_link(context, text)
    if isinstance(result, UserPage):
        raise ValueError("这是用户主页链接, 请用网页版 (server.py) 浏览后挑选")
    return result


def fetch_bytes(urls: list[str], referer: str) -> bytes:
    """按候选地址依次尝试下载图片, 返回原始字节。"""
    with open_url(urls, referer) as r:
        data = r.read()
    if not data:
        raise RuntimeError("下载到的图片是空的")
    return data


def open_url(urls: list[str], referer: str, headers: dict | None = None, timeout: int = 30):
    """按候选地址依次尝试, 返回第一个能打开的响应 (调用方负责关闭)。"""
    last_err = None
    for u in urls:
        try:
            h = {"User-Agent": MOBILE_UA, "Referer": referer, **(headers or {})}
            return urllib.request.urlopen(urllib.request.Request(u, headers=h), timeout=timeout)
        except Exception as e:  # noqa: BLE001
            last_err = e
    raise RuntimeError(f"下载失败: {last_err}")


def download_to(urls: list[str], referer: str, path: Path) -> Path:
    """边下边写 (视频可能几十 MB, 不整个读进内存)。先写临时文件, 完成后再改名。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".part")
    with open_url(urls, referer, timeout=60) as r, open(tmp, "wb") as f:
        shutil.copyfileobj(r, f, 1 << 20)
    if tmp.stat().st_size == 0:
        tmp.unlink()
        raise RuntimeError("下载到的文件是空的")
    tmp.replace(path)
    return path


def save_item(post: "Post", index: int, path: Path) -> Path:
    """图片转 JPG 保存; 视频直接存 MP4。"""
    it = post.items[index]
    if it.kind == "video":
        return download_to(it.urls, post.referer, path)
    save_jpg(fetch_bytes(it.urls, post.referer), path)
    return path


def post_complete(post: "Post", is_images: bool) -> bool:
    """解析出来的作品是否完整: 图文要有图, 视频要有视频地址。"""
    if not post.items:
        return False
    return post.kind == "图文" if is_images else post.has_video()


def save_jpg(data: bytes, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.open(io.BytesIO(data))
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    img.save(path, "JPEG", quality=95)


def fix_console() -> None:
    """Windows 控制台不是 UTF-8 时, 打印带 emoji 的标题不要崩。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except Exception:  # noqa: BLE001
            pass


def main(argv: list[str]) -> int:
    import argparse
    fix_console()
    ap = argparse.ArgumentParser(description="抖音图文 / 视频下载", usage=__doc__)
    ap.add_argument("links", nargs="*", help="分享文案或链接")
    ap.add_argument("-d", "--dir", default="", help="存到 download/这个目录/ (默认 download/作者名_抖音号/)")
    args = ap.parse_args(argv)
    if not args.links:
        print(__doc__)
        return 1

    failed = 0
    with browser_context() as context:
        for text in args.links:
            try:
                post = parse(context, text)
                folder = save_dir(post, args.dir)
                print(f"[{post.kind}] {post.title}  共 {len(post.items)} 个文件 -> {folder.relative_to(ROOT)}/")
                for i in range(len(post.items)):
                    path = save_item(post, i, folder / post.filename(i))
                    print(f"  ✓ {path.relative_to(ROOT)}")
            except Exception as e:  # noqa: BLE001
                failed += 1
                print(f"✗ {text[:60]}…\n  {e}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
