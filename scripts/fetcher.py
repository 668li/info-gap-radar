"""
info-gap-radar · 采集服务（M1 ingest-service）

真实采集管道：读取 t_source 中已登记的信源，按协议类型抓取，原始内容落 t_raw_item，
content_hash 去重。出口严格受限——只访问 t_source 中登记的域名（白名单即信源表本身），
并对目标 IP 做 SSRF 私网拦截（对齐《安全设计》§5.2 出口管控）。

适配器：
  - RSS / ATOM：xml.etree 解析 <item>/<entry>
  - HTML_LIST：urllib 抓取 + html.parser 抽取 <a> 链接与 <title>

零依赖：仅标准库（sqlite3 / urllib / ssl / xml.etree / html.parser / socket / ipaddress / hashlib）。

用法：
  python fetcher.py --limit 10          # 抓前 10 个 ACTIVE 信源
  python fetcher.py --source-id 7       # 抓指定信源
  python fetcher.py --dry-run           # 不写库，仅打印抓取结果
"""

from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import os
import re
import socket
import ssl
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path

from db import DEFAULT_DB_PATH, get_connection, PROFILE_DEFAULT, set_config
from guards import is_ecom_noise
import urlnorm

ROOT = Path(__file__).resolve().parent.parent
TIMEOUT = 10
UA = "Mozilla/5.0 (info-gap-radar fetcher; +local)"
# Reddit 对 UA 较敏感（默认/空 UA 直接 429），用带身份描述的 UA 提升可达性
REDDIT_UA = "info-gap-radar/1.0 (local research aggregator; +https://github.com)"

# ---- 同域节流 + 瞬时错误重试（2026-09-09 迭代：当日 NewsNow 10 源 60 秒内连发被限流、
# rebang 14 源同 host 连发全败，而事后单测均 200 正常——根因是同域突发 + 瞬时网络抖动）----
HOST_GAP_SEC = 2.0     # 同域两次请求最小间隔
RETRY_BACKOFF_SEC = 2.0  # 瞬时失败重试退避
_HOST_LAST: dict[str, float] = {}


def _pace_host(url: str) -> None:
    """同域节流：距该 host 上次请求不足 HOST_GAP_SEC 时等待。

    NewsNow(10 源)/rebang(14 源)/TG(13 源) 都是同一 host 的批量连发，
    不节流会触发对端限流（429/拒连）。monotonic 计时不受系统对时影响。
    """
    host = urllib.parse.urlparse(url).netloc.lower()
    if not host:
        return
    now = time.monotonic()
    last = _HOST_LAST.get(host)
    if last is not None:
        wait = HOST_GAP_SEC - (now - last)
        if wait > 0:
            time.sleep(wait)
            now = time.monotonic()
    _HOST_LAST[host] = now


def _summarize_fails(fails: list, cap: int = 900) -> str:
    """把批次失败明细压缩成 scan_notes 摘要串（cap 截断）。

    fails 每项 = (source_id, name, error_str)。2026-09-09 前失败原因只打印到
    stdout 不落库（scan_notes 列一直是 NULL），事后无法回答"那天为什么挂"。
    """
    if not fails:
        return ""
    parts = [f"#{sid}:{(name or '')[:14]}:{(err or '')[:110]}" for sid, name, err in fails]
    out = "fail_sources: " + "; ".join(parts)
    return out[:cap]


# ---------------- 采集预过滤（P0-a） ----------------
# 仅对带 keyword_filter 的 JSON_API / GITHUB_TRENDING 信源生效（4 个 L0.5 新源）。
# HTML_LIST / RSS 的 keyword_filter 是"搜索提示"语义（写进信源表供 AI 探索通道用），
# 不是条目级过滤，保持原行为，避免误杀福利雷达的链接抽取（doubao/kimi 等）。
# 语法：+词=命中其一即保留（OR）；!词=命中即丢弃。兼容 "+open+source" 连写（按 + 拆）。
import re as _re_kw


def _parse_keyword_filter(kf: str | None):
    must, block = set(), set()
    if not kf:
        return must, block
    for tok in _re_kw.split(r"\s+", kf.strip()):
        if not tok:
            continue
        if tok.startswith("!"):
            block.add(tok[1:].lower())
        elif tok.startswith("+"):
            for part in tok[1:].split("+"):
                if part:
                    must.add(part.lower())
        else:
            must.add(tok.lower())
    return must, block


def _keyword_pass(text: str | None, kf: str | None) -> bool:
    """True=保留该条目。无 keyword_filter → 全部保留（旧信源零回归）。"""
    must, block = _parse_keyword_filter(kf)
    if not must and not block:
        return True
    t = (text or "").lower()
    for b in block:
        if b and b in t:
            return False
    if not must:
        return True
    return any(m in t for m in must)


# ---------------- SSRF 防护 ----------------
def is_safe_host(url: str) -> bool:
    """拒绝解析到私网/回环/链路本地/保留地址的域名。"""
    host = urllib.parse.urlparse(url).hostname
    if not host:
        return False
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return False
    for info in infos:
        ip_str = info[4][0]
        try:
            ip = ipaddress.ip_address(ip_str)
        except ValueError:
            continue
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            return False
    return True


# ---------------- HTTP 抓取 ----------------
def _apply_proxy_env() -> None:
    """RADAR_PROXY 覆盖：请求前写入进程 env，让 urlopen 走自己的默认代理机制。

    2026-09-09 补课：SKILL.md 一直声称"可设 RADAR_PROXY 覆盖"但 fetcher 从未实现——
    TG(t.me DNS 污染拒连)/tophub 等被墙源在系统代理未开时全灭，doctor 指引
    "开代理重跑即恢复"实际无生效通道（实测：RADAR_PROXY 未设时 617 TG 源 10061 拒连，
    设 HTTPS_PROXY 后秒通）。

    实现选型（踩坑存档）：曾用自定义 build_opener(ProxyHandler+HTTPSHandler(context))
    替换 urlopen——机制上等价，实测却 SSL 握手超时（同分钟 env 路径对照秒通），
    放弃自绘 opener，改为 _apply_proxy_env 把 RADAR_PROXY 写进 HTTP(S)_PROXY，
    urlopen 默认路径（含 getproxies/CONNECT 全套）与已验证可通的 env 行为逐字节一致。
    RADAR_PROXY 优先级高于外部 env（每次请求覆盖写入）；未设/空 → 不动 env，零回归。
    """
    proxy = os.environ.get("RADAR_PROXY", "").strip()
    if proxy:
        os.environ["HTTPS_PROXY"] = proxy
        os.environ["HTTP_PROXY"] = proxy


def fetch_http(url: str, user_agent: str | None = None, retries: int = 1) -> tuple[str, str, int]:
    """返回 (decoded_text, encoding, http_status)。仅允许 http/https。

    user_agent 可选（默认用全局 UA）；Reddit 等敏感源传专属 UA。
    retries=1：URLError/超时/5xx/429 自动重试 1 次（退避 RETRY_BACKOFF_SEC），
    4xx 客户端错误（404/403）不重试——重试无意义还拖慢批次。
    同域请求经 _pace_host 节流（防同源连发限流）。
    """
    _u = urllib.parse.urlparse(url or "")
    if _u.scheme not in ("http", "https") or not _u.hostname:
        raise ValueError(f"非 http(s) 协议被拒绝: {url}")
    if not is_safe_host(url):
        raise ValueError(f"SSRF 拦截：目标域名解析到非公网地址: {url}")
    # 非 ASCII URL 自动百分号编码（如 RSSHub 路径含中文 /hot/AI工具），
    # 否则 urllib 以 ascii 编码请求行直接 UnicodeEncodeError（#752 微博热搜事故）
    if any(ord(ch) > 127 for ch in url):
        url = urllib.parse.quote(url, safe=":/?#[]@!$&'()*+,;=%")
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    last_exc: Exception | None = None
    _apply_proxy_env()
    for attempt in range(retries + 1):
        _pace_host(url)
        req = urllib.request.Request(url, headers={"User-Agent": user_agent or UA})
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT, context=ctx) as resp:
                raw = resp.read(2_000_000)  # 上限 2MB
                enc = resp.headers.get_content_charset() or "utf-8"
                try:
                    text = raw.decode(enc)
                except (UnicodeDecodeError, LookupError):
                    text = raw.decode("utf-8", errors="replace")
                return text, enc, resp.status
        except urllib.error.HTTPError as e:
            last_exc = e
            if e.code < 500 and e.code != 429:
                raise  # 4xx（除 429）= 确定性失败，重试无意义
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last_exc = e  # 网络抖动/拒连/超时 → 可重试
        if attempt < retries:
            time.sleep(RETRY_BACKOFF_SEC)
    assert last_exc is not None
    raise last_exc


# ---------------- RSS / ATOM 解析 ----------------
def parse_feed(content: str, base_url: str, max_items: int = 50) -> list[dict]:
    """解析 RSS 2.0 / Atom，返回 [{title, url, published, summary}]。

    max_items=50：RSS 按时间倒序（最新在前），只取前 N 条最新内容——
    避免 arXiv(299条)/OpenAI(1129条) 等长 feed 把历史灌满数据库，只留"信息差"（新的）。
    """
    items: list[dict] = []
    # XXE/实体爆炸防护（Mimosa 2026-09-26 定性为真风险，按其建议修）：标准库
    # ElementTree 官方声明易受内部 DTD 实体炸弹（billion laughs），喂的是不可信 RSS。
    # 正常 RSS/Atom 不含 DOCTYPE/ENTITY 声明——命中即整条放弃（宁可丢一条奇 feed）；
    # 输入大小已在 fetch_http 上游限至 2MB。
    _head = content[:20000]
    if "<!ENTITY" in _head or "<!DOCTYPE" in _head:
        return items
    try:
        root = ET.fromstring(content)
    except ET.ParseError:
        return items
    # RSS
    for item in root.iter("item"):
        if len(items) >= max_items:
            break
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        pub = item.findtext("pubDate") or None
        desc = (item.findtext("description") or "").strip()
        if title or link:
            items.append({"title": title, "url": link, "published": pub, "summary": desc[:500]})
    # Atom
    for entry in root.iter("{http://www.w3.org/2005/Atom}entry"):
        if len(items) >= max_items:
            break
        title = (entry.findtext("{http://www.w3.org/2005/Atom}title") or "").strip()
        link = ""
        for l in entry.findall("{http://www.w3.org/2005/Atom}link"):
            if l.get("href"):
                link = l.get("href")
                break
        pub = entry.findtext("{http://www.w3.org/2005/Atom}updated") or None
        items.append({"title": title, "url": link, "published": pub, "summary": ""})
    return items


# ---------------- HTML 解析 ----------------
class _LinkExtractor(HTMLParser):
    def __init__(self, base_url: str):
        super().__init__()
        self.base = base_url
        self.title = ""
        self.links: list[tuple[str, str]] = []
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        if tag == "title":
            self._in_title = True
        if tag == "a":
            d = dict(attrs)
            href = d.get("href")
            if href:
                self.links.append((d.get("title") or "", href))

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._in_title:
            self.title += data

    def abs_url(self, href: str) -> str:
        return urllib.parse.urljoin(self.base, href)


def parse_html(content: str, base_url: str, max_links: int = 30, same_host_only: bool = True) -> list[dict]:
    """HTML_LIST 适配器：抽取页面标题与链接作为发现线索。

    same_host_only=True（默认）→ 仅站内链接（原有行为，抓取条目用）；
    same_host_only=False → 保留全部链接（含跨域），供开放世界探索的
    discovery.record_candidate 提取外链域名作候选信源。
    """
    p = _LinkExtractor(base_url)
    try:
        p.feed(content)
    except Exception:
        pass
    host = urllib.parse.urlparse(base_url).netloc
    out: list[dict] = []
    seen: set[str] = set()
    for text, href in p.links:
        abs_href = p.abs_url(href)
        if not abs_href.startswith(("http://", "https://")):
            continue
        if same_host_only and urllib.parse.urlparse(abs_href).netloc != host:
            continue  # 仅站内，避免外链噪声
        if abs_href in seen:
            continue
        seen.add(abs_href)
        title = (text or abs_href).strip()[:200]
        out.append({"title": title, "url": abs_href, "published": None, "summary": ""})
        if len(out) >= max_links:
            break
    if p.title:
        out.insert(0, {"title": p.title.strip()[:200], "url": base_url, "published": None, "summary": ""})
    return out


def parse_json_api(content: str, base_url: str, max_items: int = 40) -> list[dict]:
    """JSON_API 适配器：解析 Hacker News Algolia 等结构。

    通用约定：顶层含 `hits`（或本身是 list）数组，每项含
    title / url / points / num_comments / objectID / created_at / author。
    缺 url 时回退到 HN 条目页（ Algolia 的 Show HN 常无外链）。
    返回项额外携带 object_id / points，供 P1 社区信号萃取（fetch_hn_comments）。
    """
    import json as _json
    try:
        data = _json.loads(content)
    except Exception:
        return []
    hits = data.get("hits") if isinstance(data, dict) else data
    if not isinstance(hits, list):
        return []
    out: list[dict] = []
    for h in hits[:max_items]:
        if not isinstance(h, dict):
            continue
        title = (h.get("title") or h.get("story_title") or "").strip()
        if not title:
            continue
        url = h.get("url") or ""
        object_id = h.get("objectID") or h.get("id") or ""
        if not url and object_id:
            url = f"https://news.ycombinator.com/item?id={object_id}"
        points = h.get("points") or h.get("relevance") or 0
        comments = h.get("num_comments") or 0
        author = h.get("author") or ""
        summary = f"[HN] ↑{points} 💬{comments}" + (f" by {author}" if author else "")
        pub = h.get("created_at")
        out.append({
            "title": title[:200],
            "url": url,
            "published": pub,
            "summary": summary,
            "object_id": str(object_id),
            "points": int(points or 0),
        })
    return out


# ---------------- HN 社区信号萃取（P1） ----------------
def fetch_hn_comments(object_id: str, top_n: int = 3) -> str | None:
    """抓取单条 HN 故事的顶层评论，萃取「社区怎么看」双段式信号。

    走 Algolia items API（https://hn.algolia.com/api/v1/items/{id}），
    返回嵌套 children（顶层评论）。取作者 + 去 HTML 后的正文，
    筛掉过短/纯链接的灌水，取前 top_n 条拼成单行字符串。
    SSRF 防护 + 10s 超时；任何异常返回 None（不阻断采集）。
    """
    if not object_id:
        return None
    api = f"https://hn.algolia.com/api/v1/items/{object_id}"
    try:
        text, _, _ = fetch_http(api)
    except Exception:
        return None
    try:
        data = json.loads(text)
    except Exception:
        return None
    children = data.get("children") or []
    picked: list[str] = []
    for c in children:
        if not isinstance(c, dict):
            continue
        body = (c.get("text") or "").strip()
        if not body:
            continue
        # 去 HTML 标签 + 解码 HTML 实体（&quot; &#x27; &gt; 等）
        body = _re_kw.sub(r"<[^>]+>", " ", body)
        body = _re_kw.sub(r"\s+", " ", body).strip()
        try:
            import html as _html
            body = _html.unescape(body)
        except Exception:
            pass
        if len(body) < 25:  # 过短/灌水跳过
            continue
        author = (c.get("author") or "anon").strip()
        snippet = body[:160]
        picked.append(f"{author}：{snippet}")
        if len(picked) >= top_n:
            break
    if not picked:
        return None
    return " | ".join(picked)


def parse_bilibili_popular(content: str, base_url: str, max_items: int = 40, keyword_filter: str | None = None) -> list[dict]:
    """BILIBILI_POPULAR 适配器：解析 B站全站热门 API（api.bilibili.com/x/web-interface/popular）。

    返回结构 data.list[]，每项含 bvid / title / pubdate / desc。
    构造 url = https://www.bilibili.com/video/{bvid}。
    带 keyword_filter 时（如 "+AI +科技 +编程"），仅保留标题/简介命中关键词的条目——
    把"全站热门"降噪为"与技术圈/AI/数码相关的跨圈信号"，避免 30 条娱乐视频污染 raw_item。
    无 keyword_filter → 全部保留（旧行为）。
    """
    import json as _json
    try:
        data = _json.loads(content)
    except Exception:
        return []
    if not isinstance(data, dict):
        return []
    lst = (data.get("data") or {}).get("list") or []
    out: list[dict] = []
    for v in lst[:max_items]:
        if not isinstance(v, dict):
            continue
        title = (v.get("title") or "").strip()
        if not title:
            continue
        bvid = v.get("bvid") or ""
        url = f"https://www.bilibili.com/video/{bvid}" if bvid else ""
        pub = v.get("pubdate")
        pubiso = None
        if isinstance(pub, (int, float)):
            try:
                pubiso = datetime.utcfromtimestamp(pub).strftime("%Y-%m-%dT%H:%M:%SZ")
            except Exception:
                pubiso = None
        desc = (v.get("desc") or "").strip().replace("\n", " ")
        hay = f"{title} {desc}"
        # 关键词预过滤（与 JSON_API 同语义：+命中其一保留 / !命中丢弃）
        if keyword_filter and not _keyword_pass(hay, keyword_filter):
            continue
        summary = (desc[:200] if desc else "[B站热门]")
        out.append({"title": title[:200], "url": url, "published": pubiso, "summary": summary})
    return out


# ---------------- tophub 今日热榜聚合适配器 ----------------
# 定位：信息差"信号扫描仪"。88 个榜只挑 ~30 个高价值榜（AI/科技/商业财经/产品/开源/安全/白嫖），
# 电商便宜货、娱乐八卦、体育汽车音乐游戏全丢。大众榜（微博/知乎/微信/百度/抖音）再做方向锚点
# 过滤——只留"AI/科技/创业/副业/新机会/新产品/免费资源/认知职业"相关条目，纯娱乐条目丢弃。
# 这样 tophub 不是"热榜搬运机"，而是从热榜里筛"别人不知道但对你成长有用"的新信号。

TOPHUB_BOARD_KEEP = (
    # 大众信号榜（条目级再过滤）
    "微博", "知乎", "微信", "百度", "抖音",
    # AI / 科技
    "36氪", "虎嗅", "IT之家", "掘金", "机器之心", "量子位", "Readhub", "哔哩哔哩",
    # 商业 / 财经 / 投资（用户研究 AI 炒股/产业链）
    "雪球", "第一财经", "华尔街见闻", "新浪财经",
    # 产品 / 思维 / 机会
    "人人都是产品经理", "咖啡日报", "即刻圈子", "Product Hunt", "GitHub", "CSDN", "开源中国",
    # 应用 / 工具 / 白嫖
    "App Store", "爱范儿", "少数派", "AppSo", "吾爱破解",
    # 安全
    "先知社区", "安全客", "FreeBuf", "安全脉搏",
)

# 大众榜：条目标题须命中方向关键词 且 不命中娱乐排除词，才保留
TOPHUB_BOARD_FILTER = ("微博", "知乎", "微信", "百度", "抖音", "哔哩哔哩")

TOPHUB_BOARD_EXCLUDE = ("百度贴吧", "百度视频", "微信读书", "快手", "腾讯新闻", "AcFun", "知乎日报", "实时榜中榜")

TOPHUB_DIRECTION_KW = (
    "AI", "人工智能", "大模型", "智能", "机器人", "芯片", "算力", "算法", "模型", "GPT",
    "科技", "技术", "数码", "数字", "数据", "开源", "编程", "代码", "软件", "硬件",
    "英伟达", "苹果", "华为", "小米", "特斯拉", "OpenAI", "谷歌", "微软", "Meta",
    "融资", "上市", "收购", "投资", "创业", "副业", "赚钱", "变现", "收入", "营收", "利润",
    "商业", "市场", "行业", "风口", "赛道", "出海", "新品", "发布", "上线", "首发", "推出", "更新",
    "免费", "限免", "白嫖", "薅", "优惠", "福利", "补贴", "额度", "领取",
    "认知", "思维", "职场", "职业", "转型", "学习", "读书", "趋势", "前景", "岗位", "薪资",
    "就业", "人才", "招聘", "教育", "课程", "证书",
)

TOPHUB_NOISE_KW = (
    "明星", "演员", "歌手", "综艺", "电视剧", "电影", "票房", "演唱会", "偶像", "粉丝",
    "恋爱", "分手", "出轨", "离婚", "结婚", "八卦", "绯闻", "塌房",
    "球赛", "比分", "夺冠", "球员", "俱乐部", "NBA", "世界杯", "奥运",
    "皮肤", "抽卡", "副本", "战队", "主播", "吃鸡", "王者荣耀", "原神",
    "月饼", "券后", "秒杀", "拼团", "包邮", "零食", "美食",
)

def _tophub_board_keep(bname: str, bsub: str) -> bool:
    hay = bname + "/" + bsub
    if any(k in hay for k in TOPHUB_BOARD_EXCLUDE):
        return False
    return any(k in hay for k in TOPHUB_BOARD_KEEP)

def _tophub_item_pass(title: str) -> bool:
    if any(k in title for k in TOPHUB_NOISE_KW):
        return False
    return any(k in title for k in TOPHUB_DIRECTION_KW)

def parse_tophub(content: str, base_url: str, max_items: int = 200, per_board: int = 15) -> list[dict]:
    """TOHUB 适配器：解析 tophub.today 首页 SSR HTML（88 个榜）。

    榜容器 `<div class="cc-cd" id="node-XXXX">`，榜名 `cc-cd-lb` span（主）+ `cc-cd-sb-st`（子），
    条目 `<a href=原站链接><div class="cc-cd-cb-ll"><span class="t">标题</span><span class="e">热度</span>`。
    只保留白名单榜；大众榜条目按方向锚点过滤；单榜最多 per_board 条。
    """
    boards = re.split(r'<div class="cc-cd" id="node-\d+"[^>]*>', content)[1:]
    out: list[dict] = []
    for b in boards:
        m1 = re.search(r'cc-cd-lb[^>]*>.*?<span>\s*([^<]+?)\s*</span>', b, re.S)
        m2 = re.search(r'cc-cd-sb-st">\s*([^<]+?)\s*</span>', b, re.S)
        bname = (m1.group(1).strip() if m1 else "").replace("‧", "·")
        bsub = (m2.group(1).strip() if m2 else "")
        if not _tophub_board_keep(bname, bsub):
            continue
        need_filter = any(k in bname or k in bsub for k in TOPHUB_BOARD_FILTER)
        taken = 0
        for am in re.finditer(
            r'<a href="([^"]+)"[^>]*>\s*<div class="cc-cd-cb-ll">(.*?)</div>\s*</a>', b, re.S
        ):
            url, inner = am.group(1), am.group(2)
            tm = re.search(r'class="t">(.*?)</span>', inner, re.S)
            em = re.search(r'class="e">(.*?)</span>', inner, re.S)
            title = re.sub(r"<[^>]+>", "", tm.group(1) if tm else "").strip()
            heat = re.sub(r"<[^>]+>", "", em.group(1) if em else "").strip()
            if not title or not url:
                continue
            if need_filter and not _tophub_item_pass(title):
                continue
            out.append({
                "title": title[:200],
                "url": url[:400],
                "summary": f"[{bname}/{bsub}] {heat}"[:200],
            })
            taken += 1
            if taken >= per_board:
                break
            if len(out) >= max_items:
                break
        if len(out) >= max_items:
            break
    return out


def parse_github_trending(content: str, base_url: str, max_items: int = 30) -> list[dict]:
    """GITHUB_TRENDING 适配器：从 github.com/trending 抽取当日热门仓库。

    正则抽取每个 <article class="Box-row"> 内的
    仓库全名（h2 > a）、描述（<p>）、当日 star 数。
    """
    import re
    out: list[dict] = []
    # 每个仓库块
    blocks = re.findall(r'<article class="Box-row">(.*?)</article>', content, re.S)
    for block in blocks[:max_items]:
        # 仓库全名在 <h2> 内的真实 repo 链接（首个 <a> 是 data-hydro-click 跟踪链接，需跳过）
        h2 = re.search(r"<h2[^>]*>(.*?)</h2>", block, re.S)
        full_name = ""
        if h2:
            m = re.search(r'href="/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)"', h2.group(1))
            if m:
                full_name = m.group(1).strip().lstrip("/")
        if not full_name:
            continue
        # 描述（description 段落带 col-9 class；首个 <p> 是仓库名展示，跳过）
        dm = re.search(r'<p class="col-9[^"]*">(.*?)</p>', block, re.S)
        if not dm:
            dm = re.search(r"<p[^>]*>(.*?)</p>", block, re.S)
        desc = re.sub(r"<[^>]+>", "", dm.group(1)).strip() if dm else ""
        desc = re.sub(r"\s+", " ", desc)
        # 当日 star
        sm = re.search(r"([\d,]+)\s*stars today", block)
        stars = sm.group(1) if sm else "?"
        title = f"{full_name}"
        if desc:
            title = f"{full_name}: {desc}"
        out.append({
            "title": title[:200],
            "url": f"https://github.com/{full_name}",
            "published": None,
            "summary": f"[GitHub Trending] ★{stars}/today",
        })
    return out


# ---------------- NewsNow 自托管 API 适配器 ----------------
# 定位：自托管 NewsNow（bello96 精简版，CF Pages 部署，无登录 → API 免 JWT）。
# 端点：GET /api/s?id=<source_id> → {"status","id","updatedTime","items":[{id,title,url,mobileUrl,pubDate,extra}]}
# 源：aihot(AI热点)/sspai(少数派)/wallstreetcn(华尔街见闻)/cls(财联社)/coolapk(酷安) 为高信号全收；
#     zhihu/weibo/douyin/toutiao/thepaper/ifeng/tencent 为大众榜 → 由 source.keyword_filter 方向锚点过滤。
def parse_newsnow(content: str, base_url: str, max_items: int = 50, keyword_filter: str | None = None) -> list[dict]:
    import json as _json
    try:
        d = _json.loads(content)
    except Exception:
        return []
    items = d.get("items") or []
    out: list[dict] = []
    for it in items[:max_items]:
        if not isinstance(it, dict):
            continue
        title = (it.get("title") or "").strip()
        url = (it.get("url") or it.get("mobileUrl") or "").strip()
        if not title or not url:
            continue
        pub = it.get("pubDate")
        pubiso = None
        if isinstance(pub, (int, float)) and pub > 0:
            try:
                pubiso = datetime.utcfromtimestamp(pub).strftime("%Y-%m-%dT%H:%M:%SZ")
            except Exception:
                pubiso = None
        elif isinstance(pub, str) and pub:
            pubiso = pub
        extra = it.get("extra") or {}
        desc = (extra.get("hover") or extra.get("info") or "").strip() if isinstance(extra, dict) else ""
        if not desc:
            desc = title  # 无摘要时以标题兜底，保证 raw_content 非空
        # 方向锚点过滤（大众榜用）：命中任一 +词 才留
        if keyword_filter and not _keyword_pass(f"{title} {desc}", keyword_filter):
            continue
        out.append({"title": title[:200], "url": url[:400], "published": pubiso, "summary": desc[:300]})
    return out


# ---------------- 小众高质量源适配器 ----------------
# 定位：突破 L0 公开热榜，接"别人不知道"的一手/小众源。
# GITHUB_COMMITS：free-for-dev / public-apis / awesome-selfhosted 等 awesome 列表，
#   每个非 merge 的 "Add X / New X / Remove X" commit = 一个新增/下线的免费服务（福利信息差）；Update/Move 等维护噪音剔除。
# HF_MODELS：HuggingFace 新发布模型（认知前沿一手信号，过滤测试垃圾）。

def parse_github_commits(content: str, base_url: str, max_items: int = 40) -> list[dict]:
    import json as _json
    try:
        commits = _json.loads(content)
    except Exception:
        return []
    if not isinstance(commits, list):
        return []
    out: list[dict] = []
    for c in commits[:max_items]:
        if not isinstance(c, dict):
            continue
        msg = (c.get("commit") or {}).get("message") or ""
        first = msg.split("\n")[0].strip()
        if not first or first.startswith("Merge"):
            continue
        # 福利信号只认新增/新上/下线：Add / New / Remove（剔除 Update/Move 等维护噪音）
        if not any(first.startswith(p) for p in ("Add", "New", "Remove")):
            continue
        url = c.get("html_url") or ""
        author = (c.get("author") or {}).get("login") if c.get("author") else ""
        date = (c.get("commit") or {}).get("author", {}).get("date") if c.get("commit") else None
        out.append({"title": first[:200], "url": url[:400], "published": date, "summary": f"[awesome 更新] by {author}"})
    return out


def parse_hf_models(content: str, base_url: str, max_items: int = 40, min_downloads: int = 100) -> list[dict]:
    import json as _json
    try:
        models = _json.loads(content)
    except Exception:
        return []
    if not isinstance(models, list):
        return []
    out: list[dict] = []
    for m in models[:max_items]:
        if not isinstance(m, dict):
            continue
        mid = (m.get("id") or "").strip()
        if not mid:
            continue
        dl = m.get("downloads") or 0
        likes = m.get("likes") or 0
        if dl < min_downloads and likes < 1:
            continue
        tag = m.get("pipeline_tag") or ""
        out.append({
            "title": f"HuggingFace 新模型: {mid}"[:200],
            "url": f"https://huggingface.co/{mid}"[:400],
            "published": m.get("createdAt") or m.get("lastModified"),
            "summary": f"[HF新模型] 下载{dl} 赞{likes} {tag}",
        })
    return out


# ---------------- Reddit JSON 解析（L2 跨圈层） ----------------
def parse_reddit_json(content: str, base_url: str, max_items: int = 30) -> list[dict]:
    """REDDIT_JSON 适配器：解析 subreddit 的 .json 端点（https://www.reddit.com/r/X.json）。

    返回结构同 parse_json_api：title/url/summary/object_id/points/comments_url。
    body 摘要截断 selftext + ↑score 💬num_comments，供 t_raw_item.raw_content。
    """
    import json as _json
    try:
        data = _json.loads(content)
    except Exception:
        return []
    children = (data.get("data") or {}).get("children") or []
    out: list[dict] = []
    for ch in children[:max_items]:
        d = (ch.get("data") or {}) if isinstance(ch, dict) else {}
        title = (d.get("title") or "").strip()
        if not title:
            continue
        perma = d.get("permalink") or ""
        url = ("https://www.reddit.com" + perma) if perma else (d.get("url") or "")
        score = d.get("score") or 0
        comments = d.get("num_comments") or 0
        selftext = (d.get("selftext") or "").strip().replace("\n", " ")
        summary = f"[Reddit] ↑{score} 💬{comments}"
        if selftext:
            summary += " — " + selftext[:280]
        out.append({
            "title": title[:200],
            "url": url,
            "published": None,
            "summary": summary,
            "object_id": str(d.get("id") or ""),
            "points": int(score or 0),
            "comments_url": ("https://www.reddit.com" + perma + ".json") if perma else "",
        })
    return out


def parse_v2ex_api(content: str, base_url: str, max_items: int = 40) -> list[dict]:
    """V2EX_API 适配器：解析 V2EX 官方 API（/api/topics/hot.json、/latest.json）。

    返回结构同 parse_feed/parse_json_api：title/url/summary/published。
    url 已是绝对地址（https://www.v2ex.com/t/{id}）；node.title 圈定话题域，
    replies 作为社区热度信号并入 summary；published 由 created 时间戳转 ISO。
    """
    import json as _json
    import datetime as _dt
    try:
        data = _json.loads(content)
    except Exception:
        return []
    if not isinstance(data, list):
        return []
    out: list[dict] = []
    for it in data[:max_items]:
        if not isinstance(it, dict):
            continue
        title = (it.get("title") or "").strip()
        if not title:
            continue
        url = (it.get("url") or "").strip()
        if not url:
            continue
        node_title = ((it.get("node") or {}).get("title") or "")
        replies = int(it.get("replies") or 0)
        content_txt = (it.get("content") or "").strip().replace("\n", " ")
        summary = f"[V2EX·{node_title}] 💬{replies}"
        if content_txt:
            summary += " — " + content_txt[:280]
        created = it.get("created") or it.get("last_modified")
        pub = None
        if isinstance(created, (int, float)):
            try:
                pub = _dt.datetime.utcfromtimestamp(created).strftime("%Y-%m-%dT%H:%M:%SZ")
            except Exception:
                pub = None
        oid = ""
        m = re.search(r"/t/(\d+)", url)
        if m:
            oid = m.group(1)
        out.append({
            "title": title[:200],
            "url": url,
            "published": pub,
            "summary": summary,
            "object_id": oid,
        })
    return out


def fetch_reddit_comments(json_url: str, top_n: int = 3) -> str | None:
    """抓单帖评论 JSON（https://www.reddit.com/r/X/comments/{id}.json → [post, comments]）。

    取第二条 listing 的顶层评论正文，去 HTML 标签后取前 top_n 拼单行。
    SSRF 防护 + 10s 超时；任何异常返回 None（不阻断采集）。
    """
    if not json_url:
        return None
    try:
        text, _, _ = fetch_http(json_url, user_agent=REDDIT_UA)
    except Exception:
        return None
    try:
        data = json.loads(text)
    except Exception:
        return None
    if not isinstance(data, list) or len(data) < 2:
        return None
    children = ((data[1].get("data") or {}).get("children") or []) if isinstance(data[1], dict) else []
    picked: list[str] = []
    for c in children:
        cd = (c.get("data") or {}) if isinstance(c, dict) else {}
        body = (cd.get("body") or "").strip()
        if not body or len(body) < 25:
            continue
        body = _re_kw.sub(r"<[^>]+>", " ", body)
        body = _re_kw.sub(r"\s+", " ", body).strip()
        try:
            import html as _html
            body = _html.unescape(body)
        except Exception:
            pass
        author = (cd.get("author") or "anon").strip()
        picked.append(f"{author}：{body[:160]}")
        if len(picked) >= top_n:
            break
    return " | ".join(picked) if picked else None


# ---------------- 抓取水位线回捞（TG/Discourse，2026-09-28 W3）----------------
# 背景：实际扫描间隔均值 27.9h、最长 322h，TG 只抓单页最新 ~20 帖（parse_telegram_web）、
# Discourse 只取 latest.json 第一页——凡 24h 内滚出页一的线报永久漏掉且不可发现。
# 按源记录 last seen id（t_fetch_watermark），跨度超一页时翻页回捞：上限 3 页/源/次
# （禁无限翻页）；回捞 URL 走 fetch_http（SSRF 防护 + _pace_host 同域节流自然生效）；
# 回捞失败不阻断页一主抓。

TG_BACKFILL_MAX_PAGES = 3
DISCOURSE_BACKFILL_MAX_PAGES = 3
#: Discourse latest.json 单页 topic 数（官方默认 PER_PAGE=30），作回捞触发阈值
DISCOURSE_PAGE_SIZE = 30


def get_watermark(conn, source_id: int) -> int | None:
    """读源水位线（last seen 消息/主题 id）；无记录返 None。"""
    row = conn.execute(
        "SELECT last_seen_id FROM t_fetch_watermark WHERE source_id=?",
        (source_id,),
    ).fetchone()
    return int(row["last_seen_id"]) if row else None


def set_watermark(conn, source_id: int, last_seen_id: int) -> None:
    """推进源水位线（幂等 upsert）。不 commit——与 _store_items 同事务，
    由 run_scan 统一提交（回捞条目与水位线原子落库，断电不丢不虚标）。"""
    conn.execute(
        """
        INSERT INTO t_fetch_watermark (source_id, last_seen_id)
        VALUES (?,?)
        ON CONFLICT(source_id) DO UPDATE SET
            last_seen_id=excluded.last_seen_id,
            updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')
        """,
        (source_id, int(last_seen_id)),
    )


def _tg_msg_num(item: dict) -> int | None:
    """TG 条目永久链接 https://t.me/<ch>/<num> → 帖子 id；解析失败返 None。"""
    m = re.search(r"t\.me/[\w\-]+/(\d+)", item.get("url") or "")
    return int(m.group(1)) if m else None


def _discourse_topic_num(item: dict) -> int | None:
    """Discourse 条目 url .../t/<slug>/<tid> → topic id；解析失败返 None。"""
    m = re.search(r"/t/[^/]+/(\d+)", item.get("url") or "")
    return int(m.group(1)) if m else None


def _append_query_param(url: str, key: str, value) -> str:
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}{key}={value}"


def _advance_watermark(conn, source: dict, items: list[dict], num_fn) -> None:
    """落库成功后把水位线推进到本轮最大 id（无一条可解析时不动，防误标）。"""
    nums = [n for n in (num_fn(it) for it in items) if n is not None]
    if nums:
        set_watermark(conn, source["id"], max(nums))


def telegram_web_backfill(conn, source: dict, base_url: str,
                          page1_items: list[dict], fetch_fn=None) -> list[dict]:
    """TG 水位线回捞：页一最旧帖与水位线之间还有未见的帖子时，用
    t.me/s/<channel>?before=<id> 向前翻页补抓（上限 TG_BACKFILL_MAX_PAGES）。

    首跑无水位线 → 不回捞（避免整段历史灌库），水位线由调用方落库后推进。
    返回回捞到的条目，调用方与页一 items 合并后统一走 _store_items 去重落库。
    """
    if fetch_fn is None:
        fetch_fn = fetch_http  # 调用时解析（默认参数会在定义期捕获，mock.patch 失效）
    wm = get_watermark(conn, source["id"])
    if wm is None:
        return []
    mch = re.search(r"t\.me/s/([\w\-]+)", base_url)
    if not mch:
        return []
    page1_nums = [n for n in (_tg_msg_num(it) for it in page1_items) if n is not None]
    if not page1_nums:
        return []
    cursor = min(page1_nums)
    if cursor - 1 <= wm:
        return []  # 页一已覆盖到水位线，无缺口
    items: list[dict] = []
    for _ in range(TG_BACKFILL_MAX_PAGES):
        page_url = _append_query_param(f"https://t.me/s/{mch.group(1)}", "before", cursor)
        try:
            content, _enc, _status = fetch_fn(page_url)
        except Exception:
            break  # 回捞失败不阻断主抓（页一已到手）
        page_items = parse_telegram_web(content, page_url)
        older = [it for it in page_items
                 if (n := _tg_msg_num(it)) is not None and wm < n < cursor]
        if not older:
            break
        items.extend(older)
        new_min = min(_tg_msg_num(it) for it in older)
        if new_min - 1 <= wm:
            break  # 已追平水位线
        cursor = new_min
    return items


def discourse_json_backfill(conn, source: dict, base_url: str,
                            page1_items: list[dict], fetch_fn=None) -> list[dict]:
    """Discourse 水位线回捞：latest.json 按活跃度排序、topic id 无单调保证，
    用「页一最大 topic id − 水位线 ≥ 一页容量」做保守触发（跨度内 id 消耗满一页，
    必有新 topic 被挤出页一），?page=N 顺序追看（上限 DISCOURSE_BACKFILL_MAX_PAGES）。

    首跑无水位线 → 不回捞；水位线由调用方落库后推进到本轮最大 id。
    """
    if fetch_fn is None:
        fetch_fn = fetch_http  # 调用时解析（默认参数会在定义期捕获，mock.patch 失效）
    wm = get_watermark(conn, source["id"])
    if wm is None:
        return []
    page1_nums = [n for n in (_discourse_topic_num(it) for it in page1_items) if n is not None]
    if not page1_nums or max(page1_nums) - wm < DISCOURSE_PAGE_SIZE:
        return []
    items: list[dict] = []
    seen_urls: set[str] = set()
    for page in range(2, DISCOURSE_BACKFILL_MAX_PAGES + 2):
        page_url = _append_query_param(base_url, "page", page)
        try:
            content, _enc, _status = fetch_fn(page_url)
        except Exception:
            break  # 回捞失败不阻断主抓
        page_items = parse_discourse_json(content, base_url)
        if not page_items:
            break
        fresh = [it for it in page_items
                 if (n := _discourse_topic_num(it)) is not None
                 and n > wm and it.get("url") not in seen_urls]
        if not fresh:
            break  # 本页已全部是存量 topic（追平水位线）
        seen_urls.update(it.get("url") for it in fresh)
        items.extend(fresh)
    return items


# ---------------- 抓取编排 ----------------
def parse_discourse_json(content: str, base_url: str, max_items: int = 40) -> list[dict]:
    """解析 Discourse 论坛的 latest.json / tag.json / category.json。

    取最新创建的 topic（信息差=新的），返回 [{title, url, published, summary, extra}]。
    extra 为 JSON 字符串，含 category_id / like_count / posts_count / reply_count /
    views / tags，供 purify 按「福利羊毛分类=36」识别福利型、按互动数过滤灌水。
    """
    import json as _json
    items: list[dict] = []
    try:
        data = _json.loads(content)
    except Exception:
        return items
    topics = (data.get("topic_list") or {}).get("topics") or []
    if not topics:
        return items

    def _ts(t: dict) -> str:
        return t.get("created_at") or t.get("last_posted_at") or ""

    topics = sorted(topics, key=_ts, reverse=True)
    for t in topics[:max_items]:
        title = (t.get("title") or "").strip()
        slug = t.get("slug") or ""
        tid = t.get("id")
        if not title or not slug or not tid:
            continue
        url = f"{base_url.rsplit('/', 1)[0]}/t/{slug}/{tid}"
        excerpt = (t.get("excerpt") or "").strip()
        meta = {
            "category_id": t.get("category_id"),
            "like_count": t.get("like_count") or 0,
            "posts_count": t.get("posts_count") or 0,
            "reply_count": t.get("reply_count") or 0,
            "views": t.get("views") or 0,
            "tags": t.get("tags") or [],
        }
        items.append({
            "title": title,
            "url": url,
            "published": t.get("created_at"),
            "summary": excerpt,
            "extra": _json.dumps(meta, ensure_ascii=False),
        })
    return items


def parse_github_search(content: str, base_url: str, max_items: int = 20) -> list[dict]:
    """GitHub Search API 适配器（GH_SEARCH）：把"GitHub 调研"机制化为确定性通道。

    biz_url 即查询，形如：
      https://api.github.com/search/repositories?q=awesome+free+llm&sort=updated&per_page=20
    未认证限额 10 次/分钟——只配 daily 低频源（2-3 个查询），勿加频。

    每个命中 = 一个新发现的羊毛相关仓库（免费清单/额度聚合类），
    title=仓库名+描述，url=仓库页；仓库本身也可作为后续 GITHUB_COMMITS 盯梢候选。
    """
    import json as _json
    try:
        data = _json.loads(content)
    except Exception:
        return []
    items_out: list[dict] = []
    for repo in (data.get("items") or [])[:max_items]:
        if not isinstance(repo, dict):
            continue
        name = repo.get("full_name") or ""
        desc = (repo.get("description") or "").strip()
        if not name:
            continue
        pushed = str(repo.get("pushed_at") or "")[:19] or None
        stars = repo.get("stargazers_count")
        title = f"{name}: {desc}" if desc else name
        items_out.append({
            "title": title[:220],
            "url": repo.get("html_url") or f"https://github.com/{name}",
            "published": pushed,
            "summary": f"[GitHub调研⭐{stars}] {desc}"[:600] if desc else f"[GitHub调研⭐{stars}]",
        })
    return items_out


def parse_intel_list(content: str, base_url: str, max_items: int = 60) -> list[dict]:
    """解析 X榜单情报页（xbangdan.com/intel/）——站方用 AI 从 X 推文筛出的羊毛线报流。

    页面为模板渲染的静态 HTML，每条 it-row 自带：
      data-tag（类型标签：免费/送额度/限免/降价/邀请码/涨价/停服/提醒…）、
      data-topics（逗号分隔话题：AI 模型/API 额度/课程学习…）、
      it-ttl（标题+原推链接）、it-sum（摘要，常含领取路径）。

    站方已做第一层筛选，本适配器再做源级二次筛选（2026-09-25 接入标准）：
      ① 类型标签 ∈ {涨价,停服,提醒} 不收——无可领取动作，纯资讯提醒；
      ② 话题含"课程学习"不收——用户口径：课程一律不收；
      ③ 其余照收入库，入库后仍过全局羊毛纯度闸（AI 信号/非AI工具限免/课程硬拒）。
    url 优先取条目内非 X 的领取外链，缺省回退 X 原推（保证出处闸有出处）。
    返回 [{title, url, published, summary}]。
    """
    import re as _re
    import html as _html
    from datetime import datetime as _dt

    _DROP_TAGS = {"涨价", "停服", "提醒"}

    def _clean(s: str) -> str:
        s = _re.sub(r"<[^>]+>", " ", s)
        s = _html.unescape(s)
        return _re.sub(r"\s+", " ", s).strip()

    items: list[dict] = []
    for block in _re.split(r'class="it-row', content)[1:]:
        head = _re.search(r'data-tag="([^"]*)"[^>]*data-topics="([^"]*)"', block)
        if not head:
            continue
        tag, topics = head.group(1), head.group(2)
        if tag in _DROP_TAGS or "课程学习" in topics:
            continue
        tm = _re.search(r'class="it-ttl"[^>]*href="([^"]+)"[^>]*>(.*?)</a>', block, _re.S)
        if not tm:
            continue
        title = _clean(tm.group(2))
        if not title:
            continue
        sm = _re.search(r'class="it-sum"[^>]*>(.*?)</p>', block, _re.S)
        summary = _clean(sm.group(1)) if sm else ""
        # 领取链接：块内第一个非 X/非头像外链；全 X 则回退原推
        claim_url = ""
        for h in _re.findall(r'href="(https?://[^"]+)"', block):
            if "x.com" in h or "/avatars/" in h:
                continue
            claim_url = _html.unescape(h)
            break
        url = claim_url or _html.unescape(tm.group(1))
        # 发布时间："发布 09-24 00:27"（缺年份补当年，UTC+8 → ISO）
        pub = None
        pm = _re.search(r"发布\s*(\d{2})-(\d{2})\s+(\d{2}):(\d{2})", block)
        if pm:
            now = _dt.now()
            try:
                pub = _dt(now.year, int(pm.group(1)), int(pm.group(2)),
                          int(pm.group(3)), int(pm.group(4))).isoformat()
            except ValueError:
                pub = None
        items.append({
            "title": title[:220],
            "url": url,
            "published": pub,
            "summary": f"[{tag}|{topics}] {summary}"[:600],
        })
        if len(items) >= max_items:
            break
    return items


def parse_nav_directory_items(content: str, base_url: str, max_items: int = 200) -> list[dict]:
    """导航站目录页 → raw_item 形态（ADR 0018「导航即信源」，NAV_DIRECTORY 通道）。

    抽取逻辑全部委托 nav_directory.parse_nav_directory（泛化 WebStack/OneNav 系
    导航主题：条目卡 <a data-url=站外直链 title=条目名>，绝不盲抓全页外链——
    详情页「相关推荐」会混入广告店铺）。条目名级风险（成品号/账号售卖）在
    RISK_NAME_RE parse 层即剔除。产出：
      title = 条目名；url = 站外优惠直链（出处闸口径：t_raw_item.url 直指
      真实优惠页）；summary 带 [导航目录|分类] 前缀；extra 带详情页 URL 与
      分类（供后续人工复核溯源）。external_links 由 _crawl_source 分支用同一
      批条目构造 → run_scan 末尾既有 discovery.record_candidate_batch 钩子
      入候选池（锚文本=条目名，供信号词命中）。
    """
    import nav_directory as _nd  # 函数内导入（同 free_registry_crawl 先例），避免 import 环
    items: list[dict] = []
    for e in _nd.parse_nav_directory(content, base_url):
        if _nd.RISK_NAME_RE.search(e.get("name") or ""):
            continue
        items.append({
            "title": (e.get("name") or e["offer_url"])[:220],
            "url": e["offer_url"],
            "published": None,
            "summary": f"[导航目录|{e.get('category') or '未分类'}] 详情页 {e.get('detail_url')}"[:600],
            "extra": json.dumps({"nav_detail_url": e.get("detail_url"),
                                 "nav_category": e.get("category") or "",
                                 "nav_entry": (e.get("name") or "")[:120]},
                                ensure_ascii=False),
        })
        if len(items) >= max_items:
            break
    return items


# ---------------- ADR 0012 阶段 4：结构性扩源适配器 ----------------

#: Bluesky 匿名可用的 host。**必须是 api.bsky.app** —— 2026-09-30 实测
#: public.api.bsky.app 同请求 403、bsky.social 要鉴权；只有这个匿名可用。
BLUESKY_HOST = "https://api.bsky.app"
BLUESKY_SEARCH_PATH = "/xrpc/app.bsky.feed.searchPosts"

ARCTIC_REDDIT_HOST = "https://arctic-shift.photon-reddit.com"


def parse_bluesky_search(content: str, base_url: str, max_items: int = 30) -> list[dict]:
    """解析 Bluesky searchPosts 响应 `{"posts":[{record:{text}, author:{handle}, uri}]}`。

    为什么是它：这是**唯一**能匿名做「服务端关键词过滤」的社交 API——关键词
    在服务端过滤，不需要拉全量 firehose 再本地过滤（那是全网流量，本地扛不住
    也没意义）。海外羊毛/免费额度讨论密度最高的社交面。

    注意 firehose / Jetstream **不支持**自由文本关键词，只有结构化字段匹配，
    所以别去消费它们。query 从 biz_url 的 ?q= 取。
    """
    import json as _json
    import urllib.parse as _up

    q = _up.parse_qs(_up.urlparse(base_url).query).get("q", [""])[0]
    if not q:
        return []
    try:
        data = _json.loads(content or "{}")
    except ValueError:
        return []
    items: list[dict] = []
    for p in (data.get("posts") or [])[:max_items]:
        if not isinstance(p, dict):
            continue
        rec = p.get("record") or {}
        text = (rec.get("text") or "").strip()
        if not text:
            continue
        handle = ((p.get("author") or {}).get("handle")) or "unknown"
        uri = p.get("uri") or ""
        link = f"{BLUESKY_HOST}/profile/{handle}/post/{uri.rsplit('/', 1)[-1]}" if uri else base_url
        items.append({
            "title": text[:220],
            "url": link,
            "published": (p.get("record") or {}).get("createdAt"),
            "summary": f"[Bluesky @{handle}] {text}"[:600],
        })
    return items


def parse_arctic_reddit(content: str, base_url: str, max_items: int = 30) -> list[dict]:
    """解析 arctic-shift Reddit 归档 `{"data":[{title, selftext, author, created_utc}]}`。

    为什么用它替代 reddit.com/*.rss：2026-09-30 实测 Reddit 自身 .rss 限流极狠
    ——连打 4 个 sub 只有第 1 个 200，其余全 429（约 4 req/min/IP），等 15 秒
    才恢复。arctic-shift 免 key、不限流、支持 `after=YYYY-MM-DD` 增量。
    subreddit 从 biz_url 的 path 取（/api/posts/search?subreddit=xxx）。
    """
    import json as _json
    import re as _re
    import urllib.parse as _up
    from datetime import datetime as _dt, timezone as _tz

    sub = _up.parse_qs(_up.urlparse(base_url).query).get("subreddit", [""])[0]
    try:
        data = _json.loads(content or "{}")
    except ValueError:
        return []
    posts = data.get("data") if isinstance(data, dict) else data
    items: list[dict] = []
    for p in (posts or [])[:max_items]:
        if not isinstance(p, dict):
            continue
        title = (p.get("title") or "").strip()
        if not title:
            continue
        body = (p.get("selftext") or "")[:500]
        author = p.get("author") or "unknown"
        permalink = p.get("permalink") or ""
        link = f"https://www.reddit.com{permalink}" if permalink else base_url
        ts = p.get("created_utc")
        pub = None
        if ts:
            try:
                pub = _dt.fromtimestamp(float(ts), _tz.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            except (TypeError, ValueError, OSError):
                pub = None
        items.append({
            "title": title[:220],
            "url": link,
            "published": pub,
            "summary": _re.sub(r"\s+", " ", f"[r/{sub} u/{author}] {body}")[:600],
        })
    return items


def free_registry_crawl(conn, source: dict) -> list[dict]:
    """免费注册表 diff 通道：轮询端点，把新增零价模型落 t_raw_item。

    与其他适配器的两点差异（都要注意）：
      ① 抓取动作本身就是 poll，不经过 fetch_http/parse ——「页面」就是 JSON 端点。
      ② 快照写入**不提交**（commit_snapshots=False），随本次事务一起回滚。
         ADR 0008 的 F1 试抓靠 conn.rollback() 撤销一切；若快照提前落库，
         试抓就把「新增」消费掉了，真实运行再也看不到。

    注册表清单与免费判据见 free_registry 模块（ADR 0012 阶段 4.2 的核心是
    按后缀不按 0 值）。单注册表失败只记 degraded，不中断本轮。
    """
    import free_registry as _fr
    try:
        cfg = json.loads(source.get("extra_config") or "{}")
    except (ValueError, TypeError):
        cfg = {}
    if not isinstance(cfg, dict):
        cfg = {}
    regs = cfg.get("registries")
    if not isinstance(regs, list) or not regs:
        regs = list(_fr.EXTRACTORS)
    regs = [r for r in regs if r in _fr.EXTRACTORS]
    if not regs:
        return [{"_error": f"FreeRegistry: extra_config.registries 无有效项: {regs!r}"}]
    try:
        rep = _fr.poll(conn, registries=tuple(regs), include_self_host=False,
                       emit_baseline=bool(cfg.get("emit_baseline")),
                       commit_snapshots=False)
    except Exception as e:  # noqa: BLE001
        return [{"_error": f"FreeRegistry: {type(e).__name__}: {e}"}]
    # 降级的注册表要留痕（否则「今天没查到」和「端点挂了」无法区分）
    for bad in rep["degraded"]:
        print(f"    [DEGRADED] [{source.get('id')}] {bad['registry']}: {bad['error']}"
              f"（旧快照保持不变）")
    items = _fr.to_items(rep["new"])
    return _store_items(conn, source, source["source_type"], items,
                        "FreeRegistryAdapter", [], None, 200)


def parse_telegram_web(content: str, base_url: str, max_items: int = 30) -> list[dict]:
    """解析 Telegram 公开频道预览页 t.me/s/<channel>。

    每条帖子 = 一条信息差信号。取最新 max_items 条（按页面顺序即时间倒序），
    标题用帖子正文（TG 帖子短，正文即信息），url 指向该帖永久链接。
    返回 [{title, url, published, summary}]。

    注：t.me/s/ 为纯静态 HTML，沙箱可直接直连（不像 Linux.do 需 jina 中继）。
    频道须开启公开预览；若页面无 message 数据（关闭预览/需加群）则返空。
    """
    import re as _re
    import html as _html

    def _clean(s: str) -> str:
        s = _re.sub(r"<[^>]+>", " ", s)
        s = _html.unescape(s)
        s = _re.sub(r"\s+", " ", s).strip()
        return s

    # 频道名（从 URL 或 data-post 推断）
    mch = _re.search(r"t\.me/s/([\w\-]+)", base_url)
    channel = mch.group(1) if mch else (base_url.rstrip("/").split("/")[-1])

    items: list[dict] = []
    # 以每个 data-post="ch/N" 为锚点，向后取该帖文本与时间
    for pm in _re.finditer(r'data-post="([\w\-]+)/(\d+)"', content):
        ch_post, num = pm.group(1), pm.group(2)
        start = pm.end()
        # 文本块：tgme_widget_message_text 后的内容直到 </div>
        tm = _re.search(r'class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>', content[start:], _re.S)
        if not tm:
            continue
        text = _clean(tm.group(1))
        if not text or len(text) < 2:
            continue
        # 跳过服务消息（频道创建/置顶提示等无意义噪点）
        if text in ("Channel created", "Channel photo updated") or text.startswith("📌"):
            continue
        # 时间：该帖内的 <time datetime="...">
        tme = _re.search(r'<time[^>]*datetime="([^"]+)"', content[start:start + 5000])
        pub = tme.group(1) if tme else None
        url = f"https://t.me/{ch_post}/{num}"
        # 标题用正文前 220 字（TG 帖子短，正文即信息；上限提高到 220 以免
        # "online courses" 之类被截成 "online cour" 导致提纯层关键词剔除失效）
        title = text[:220]
        items.append({
            "title": title,
            "url": url,
            "published": pub,
            "summary": text[:600],
        })
        if len(items) >= max_items:
            break
    return items


def parse_rebang(content: str, base_url: str, max_items: int = 30) -> list[dict]:
    """解析 rebang.today 热榜代理接口返回（/api/latest-list，web 源代理）。

    实测可用 GET 请求（POST 返回 405）：
      https://rebang.today/api/latest-list?node_id=<id>&page=1&page_size=20&list_mode=1
    返回 JSON：{"code":200,"data":{"list":[{item_key,title,www_url,desc,img,extra_info}],...}}

    每条榜单条目 = 一条热榜信号（投资/产业/市场动向）。取最新 max_items 条；
    标题用榜单标题，url 指向原站（雪球/东方财富/同花顺等），summary 存 desc（快讯正文）。
    extra 存热度值等元信息，供后续评分/展示。
    """
    import json as _json
    try:
        j = _json.loads(content)
    except Exception:
        return []
    if not isinstance(j, dict) or j.get("code") != 200:
        return []
    data = j.get("data") or {}
    items_raw = data.get("list") or []
    if not isinstance(items_raw, list):
        return []

    # 取快照时间作为条目时间基线（榜单整体刷新时刻）
    snap = data.get("snapshot_id")
    base_meta = {"snapshot_id": snap} if snap else {}

    out: list[dict] = []
    for it in items_raw:
        if not isinstance(it, dict):
            continue
        title = (it.get("title") or "").strip()
        if not title:
            continue
        url = it.get("www_url") or it.get("href") or it.get("mobileHref") or ""
        desc = (it.get("desc") or "").strip()
        # 抽取热度/来源等展示元信息（extra_info.display_text_items）
        meta = dict(base_meta)
        try:
            ditems = (it.get("extra_info") or {}).get("display_text_items") or []
            texts = []
            for d in ditems:
                if isinstance(d, dict):
                    if d.get("text"):
                        texts.append(d["text"])
                    for seg in (d.get("segments") or []):
                        if isinstance(seg, dict) and seg.get("text"):
                            texts.append(seg["text"])
            if texts:
                meta["badges"] = texts
        except Exception:
            pass
        out.append({
            "title": title,
            "url": url,
            "published": None,
            "summary": desc,
            "extra": _json.dumps(meta, ensure_ascii=False),
        })
        if len(out) >= max_items:
            break
    return out


def _node_modules_default() -> str:
    """Playwright node_modules 缺省位置：USERPROFILE 下通配寻找。

    不写死用户名（宪法 §〇.5 最小披露红线）；不同机器可用 NODE_PATH 环境变量覆盖。
    """
    import glob as _glob

    base = os.environ.get("USERPROFILE") or os.path.expanduser("~")
    hits = _glob.glob(os.path.join(base, ".workbuddy", "binaries", "node", "workspace", "node_modules"))
    return hits[0] if hits else ""


def _find_node() -> str:
    """解析 node 可执行文件路径：环境变量 > versions 目录最新版 > PATH。

    写死版本号会随 managed runtime 升级静默失效（2026-09-24 事故：22.22.2-2 → 22.22.2-3），
    故改为动态扫描 C:/Users/<user>/.workbuddy/binaries/node/versions/ 下最高版本目录。
    """
    import glob as _glob

    exe = os.environ.get("NODE_BIN")
    if exe and os.path.isfile(exe):
        return exe
    pattern = r"C:\Users\*\AppData\Roaming\.workbuddy\binaries\node\versions\*\node.exe"
    # WorkBuddy 实际安装在用户主目录下（可能被重定向），两种布局都扫
    candidates = _glob.glob(pattern) or _glob.glob(
        r"C:\Users\*\.workbuddy\binaries\node\versions\*\node.exe"
    )
    if candidates:
        # 版本目录名形如 22.22.2-3，取字典序最大（同主版本时即最新）
        return sorted(candidates)[-1]
    raise RuntimeError("node not found: set NODE_BIN env or check .workbuddy/binaries/node/versions")


def fetch_browser_discourse(source: dict) -> tuple[str, str, int]:
    """浏览器通道：调 browser_probe.js（Playwright 无头 Chromium）过 Cloudflare 抓 Discourse 板块。

    biz_url 形如 https://linux.do/c/welfare/36。滚动 2 轮（≈2 页+）落实福利双规则"板块翻全"。
    返回 (probe_json_str, encoding, status)，供 parse_browser_discourse 解析。
    不走 fetch_http / SSRF 白名单路径：出口域名固定为 browser_probe.js 内置的 linux.do，
    且板块路径从 t_source 登记的 biz_url 提取，不改白名单语义。
    """
    import json as _json
    import subprocess as _sp
    from pathlib import Path as _Path

    biz = source["biz_url"]
    after = biz.split("://", 1)[1] if "://" in biz else biz
    path = "/" + after.split("/", 1)[1] if "/" in after else "/"
    node = _find_node()
    probe = str(_Path(__file__).resolve().parent / "browser_probe.js")
    env = dict(os.environ)
    if not env.get("NODE_PATH"):
        nm = _node_modules_default()
        if nm:
            env["NODE_PATH"] = nm
    try:
        r = _sp.run(
            [node, probe, "list", path, "60", "2"],
            capture_output=True, text=True, timeout=240, encoding="utf-8", errors="replace", env=env,
        )
    except Exception as e:
        raise RuntimeError(f"browser probe spawn failed: {type(e).__name__}: {e}")
    out = (r.stdout or "").strip()
    if not out:
        raise RuntimeError(f"browser probe empty stdout, stderr={(r.stderr or '')[:200]}")
    start = out.find("{")
    if start < 0:
        raise RuntimeError(f"browser probe no JSON in stdout: {out[:200]}")
    data = _json.loads(out[start:])
    if not data.get("ok"):
        raise RuntimeError(f"browser probe not ok: {str(data.get('error'))[:200]}")
    if r.returncode != 0:
        raise RuntimeError(f"browser probe exit {r.returncode}")
    return _json.dumps(data, ensure_ascii=False), "utf-8", 200


def parse_browser_discourse(content: str, base_url: str, max_items: int = 60) -> list[dict]:
    """解析 browser_probe.js list 模式的 JSON 输出，条目结构与 parse_discourse_json 对齐。

    extra 带 category_id（从 biz_url 的 /c/<name>/<id> 提取，福利板=36 供 purify 识别福利型）、
    via=browser 标记浏览器通道来源、topic_id。
    """
    import json as _json
    import re as _re
    try:
        data = _json.loads(content)
    except Exception:
        return []
    m = _re.search(r"/c/[^/]+/(\d+)", base_url)
    cat_id = int(m.group(1)) if m else None
    items: list[dict] = []
    for t in (data.get("items") or [])[:max_items]:
        title = (t.get("title") or "").strip()
        href = t.get("href") or ""
        if not title or "/t/topic/" not in href:
            continue
        tid = href.rstrip("/").rsplit("/", 1)[-1]
        meta = {"category_id": cat_id, "via": "browser", "topic_id": tid}
        items.append({
            "title": title,
            "url": href,
            "published": None,
            "summary": title,  # probe 只给标题；正文可后续按 topic_id 用 post 模式补抓
            "extra": _json.dumps(meta, ensure_ascii=False),
        })
    return items


def fetch_browser_x(source: dict) -> tuple[str, str, int]:
    """X 登录态搜索通道（2026-09-26 ADR 0003）：调 browser_probe.js xsearch 模式。

    搜索词存 t_source.extra_config 的 search_query（缺省回退 source 名）；
    登录态在持久化 profile data/x_profile/（用户 xlogin 一次生成）。
    只读红线：只搜索+滚动，不互动；频率由 crawl_interval ≥720min 控制。
    不走 fetch_http / SSRF 白名单路径：出口域名固定为 browser_probe.js 内置的 x.com。
    """
    import json as _json
    import subprocess as _sp
    from pathlib import Path as _Path

    cfg = {}
    try:
        cfg = _json.loads(source.get("extra_config") or "{}")
    except (ValueError, TypeError):
        pass
    query = (cfg.get("search_query") or "").strip() or source["name"]
    node = _find_node()
    probe = str(_Path(__file__).resolve().parent / "browser_probe.js")
    env = dict(os.environ)
    if not env.get("NODE_PATH"):
        nm = _node_modules_default()
        if nm:
            env["NODE_PATH"] = nm
    try:
        r = _sp.run(
            [node, probe, "xsearch", query, "30"],
            capture_output=True, text=True, timeout=240, encoding="utf-8", errors="replace", env=env,
        )
    except Exception as e:
        raise RuntimeError(f"browser probe xsearch spawn failed: {type(e).__name__}: {e}")
    out = (r.stdout or "").strip()
    if not out:
        raise RuntimeError(f"browser probe empty stdout, stderr={(r.stderr or '')[:200]}")
    start = out.find("{")
    if start < 0:
        raise RuntimeError(f"browser probe no JSON in stdout: {out[:200]}")
    data = _json.loads(out[start:])
    if not data.get("ok"):
        raise RuntimeError(f"browser probe not ok: {str(data.get('error'))[:200]}")
    if r.returncode != 0:
        raise RuntimeError(f"browser probe exit {r.returncode}")
    return _json.dumps(data, ensure_ascii=False), "utf-8", 200


def parse_browser_x(content: str, base_url: str, max_items: int = 30) -> list[dict]:
    """解析 browser_probe.js xsearch 的 JSON 输出。

    条目 = 推文：title=推文正文（probe 截 200 字），url=status 链接（宪法 §〇.3 出处），
    extra 带 via=x_search / author / tweeted_at 供审计与反馈降权。
    X 噪声高，最终由下游羊毛词闸/真值核验过滤。
    """
    import json as _json
    try:
        data = _json.loads(content)
    except Exception:
        return []
    items: list[dict] = []
    for t in (data.get("items") or [])[:max_items]:
        title = (t.get("title") or "").strip()
        href = t.get("href") or ""
        if not title or "/status/" not in href:
            continue
        meta = {"via": "x_search", "author": t.get("author") or "",
                "tweeted_at": t.get("dt") or ""}
        items.append({
            "title": title,
            "url": href,
            "published": t.get("dt") or None,
            "summary": title,
            "extra": _json.dumps(meta, ensure_ascii=False),
        })
    return items


# =====================================================================
# WEB_PAGE_WATCH 官方页盯梢（2026-09-25 P0-B）：覆盖+及时性的主力通道
# 羊毛的源头发布地是厂商活动页/竞赛官网/官方 changelog——确定性最高、零遗漏
# （只要页面清单全）。抓页→规范化指纹→与 t_runtime_config 基线对比→变化即建题。
# 盯梢条目是"报警器"不是羊毛本体：由每日自动化 agent 核查页面、把具体羊毛
# ingest 进库（SKILL.md 契约）。整页指纹粗粒度，不做 DOM diff（官方页变化低频）。
# =====================================================================

_PW_SCRIPT_RE = re.compile(r"<(script|style)[^>]*>.*?</\1\s*>", re.I | re.S)
_PW_TAG_RE = re.compile(r"<[^>]+>")
_PW_TS_RE = re.compile(
    # 绝对日期/时间
    r"\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?|\d{1,2}:\d{2}"
    # 英文日期（Sep 2, 2026 / 2 September 2026）
    r"|(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\w*\.?\s+\d{1,2}(?:st|nd|rd|th)?,?\s*\d{0,4}"
    r"|\d{1,2}\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\w*\.?,?\s*\d{0,4}"
    # 相对时间/倒计时（"2天后/3 days ago/剩余10天/今天19:00"——不抹会天天假报警）
    r"|\d+\s*天[前后]|[剩余距]\s*\d+\s*天|\d+\s*(?:hours?|minutes?|days?|seconds?)\s*ago"
    r"|[今明昨]\s*天|\d+\s*小时[前后]?|\d+\s*分钟前|\d+\s*秒前")
_PW_WS_RE = re.compile(r"\s+")


def page_watch_extract(html_text: str) -> str:
    """HTML → 纯文本（去 script/style/标签/实体，空白折叠）。"""
    import html as _html
    text = _PW_SCRIPT_RE.sub(" ", html_text or "")
    text = _PW_TAG_RE.sub(" ", text)
    return _PW_WS_RE.sub(" ", _html.unescape(text)).strip()


def page_watch_fingerprint(text: str) -> str:
    """规范化指纹：抹空白与日期时间（页脚实时时间会造成假变化）。"""
    squeezed = _PW_WS_RE.sub("", _PW_TS_RE.sub("", text or ""))
    return hashlib.sha256(squeezed.encode("utf-8")).hexdigest()


def _pw_baseline_state(conn, profile_id: str, key: str, fp: str) -> str:
    """基线状态机：'baseline'（首存，不建题）/ 'unchanged' / 'changed'（建题）。

    无论哪种结果都把新指纹写入基线（changed 后基线即最新内容）。
    """
    row = conn.execute(
        "SELECT config_value FROM t_runtime_config WHERE profile_id=? AND config_key=?",
        (profile_id, key),
    ).fetchone()
    old = row[0] if row else None
    set_config(conn, key, fp)
    if old is None:
        return "baseline"
    return "unchanged" if old == fp else "changed"


def _probe_page_text(url: str) -> str:
    """browser_probe.js page 模式 text 子模式：JS 渲染页（SPA）兜底。"""
    import json as _json
    import subprocess as _sp
    from pathlib import Path as _Path
    node = _find_node()
    probe = str(_Path(__file__).resolve().parent / "browser_probe.js")
    env = dict(os.environ)
    if not env.get("NODE_PATH"):
        nm = _node_modules_default()
        if nm:
            env["NODE_PATH"] = nm
    try:
        r = _sp.run(
            [node, probe, "page", url, "text"],
            capture_output=True, text=True, timeout=240, encoding="utf-8", errors="replace", env=env,
        )
    except Exception as e:
        raise RuntimeError(f"probe page spawn failed: {type(e).__name__}: {e}")
    out = (r.stdout or "").strip()
    start = out.find("{")
    if start < 0:
        raise RuntimeError(f"probe page no JSON in stdout: {out[:200]}")
    data = _json.loads(out[start:])
    if not data.get("ok"):
        raise RuntimeError(f"probe page not ok: {str(data.get('error'))[:200]}")
    return str(data.get("text") or "")


def page_watch_crawl(conn, source: dict) -> list[dict]:
    """单页盯梢：返回 _store_items 兼容结构。

    extra_config 含 "browser" → 走 probe（SPA 页）；否则 fetch_http。
    首次运行只存基线不建题；无变化零条目；变化建一条
    【盯梢】<源名>：页面有更新（YYYY-MM-DD）——同页同日二次变化由
    content_hash(title|url) 去重合并。
    """
    url = source["biz_url"]
    use_browser = "browser" in (source.get("extra_config") or "")
    try:
        if use_browser:
            raw_text = _probe_page_text(url)
            enc, status = "utf-8", 200
        else:
            content, enc, status = fetch_http(url)
            raw_text = page_watch_extract(content)
    except Exception as e:
        conn.execute(
            "UPDATE t_source SET consecutive_fail_count = consecutive_fail_count + 1 WHERE id=?",
            (source["id"],),
        )
        return [{"_error": f"PageWatch: {e}"}]
    if len(raw_text) < 200:
        conn.execute(
            "UPDATE t_source SET consecutive_fail_count = consecutive_fail_count + 1 WHERE id=?",
            (source["id"],),
        )
        return [{"_error": f"PageWatch: 页面文本过短({len(raw_text)}字符)，疑似 JS 渲染页——"
                           "extra_config 加 mode=browser 换浏览器通道"}]
    fp = page_watch_fingerprint(raw_text)
    state = _pw_baseline_state(conn, PROFILE_DEFAULT, f"page_watch_baseline_{source['id']}", fp)
    if state == "baseline":
        return [{"inserted": 0, "count": 0, "filtered": 0, "external_links": [],
                 "note": "baseline stored"}]
    if state == "unchanged":
        return [{"inserted": 0, "count": 0, "filtered": 0, "external_links": [],
                 "note": "unchanged"}]
    day = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")
    items = [{
        "title": f"【盯梢】{source['name']}：页面有更新（{day}）",
        "url": url,
        "published": None,
        "summary": raw_text[:400],
        "extra": json.dumps({"page_watch": True, "watch_name": source["name"]},
                            ensure_ascii=False),
    }]
    return _store_items(conn, source, "WEB_PAGE_WATCH", items, "PageWatchAdapter", [], enc, status)


# ============ 结构指纹采样（2026-09-29 ADR 0009 信源死亡熔断） ============
# HTML 系通道抓取成功即采「标签骨架哈希」存 t_source.extra_config；骨架突变
# （改版/换模板/反爬换壳）时间戳记 structure_changed_at，供 source_health 判
# 「结构突变」信号。只采标签不吃正文——正文日更而骨架稳定是常态。
STRUCT_HASH_TYPES = frozenset({
    "HTML_LIST", "GITHUB_TRENDING", "BILIBILI_POPULAR", "TOHUB",
    "REBANG", "TELEGRAM_WEB", "INTEL_LIST", "NAV_DIRECTORY",
})


def structure_signature(html: str) -> str:
    """页面结构指纹：剥脚本/样式/注释/文本节点/属性后的标签骨架哈希前 16 位。

    用 sha256 非 sha1（Mimosa 弱算法硬闸）；此处只做变更检测，不承载安全语义。"""
    s = re.sub(r"(?is)<(script|style|svg|noscript)\b.*?</\1\s*>", " ", html)
    s = re.sub(r"(?s)<!--.*?-->", " ", s)
    s = re.sub(r"(?s)>[^<]*<", "><", s)
    s = re.sub(r"(?i)<([a-z][a-z0-9]*)[^<>]*>", r"<\1>", s)
    return hashlib.sha256(s.encode("utf-8", "ignore")).hexdigest()[:16]


def _update_structure_hash(conn, source_id: int, sig: str) -> None:
    """把本次结构指纹写回 t_source.extra_config（读改写，保留 search_query 等既有键）。

    extra_config 从库现读而非调用方 dict——扫描批内 source dict 可能是入批时的
    陈旧快照，以库内最新值为准才算得出「上一次 vs 这一次」的突变。"""
    row = conn.execute(
        "SELECT extra_config FROM t_source WHERE id=?", (source_id,)).fetchone()
    try:
        cfg = json.loads((row["extra_config"] if row else None) or "{}")
        if not isinstance(cfg, dict):
            cfg = {}
    except (ValueError, TypeError):
        cfg = {}
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    if cfg.get("structure_hash") and cfg["structure_hash"] != sig:
        cfg["structure_changed_at"] = now_iso
    cfg["structure_hash"] = sig
    cfg["structure_hash_at"] = now_iso
    conn.execute(
        "UPDATE t_source SET extra_config=? WHERE id=?",
        (json.dumps(cfg, ensure_ascii=False), source_id),
    )


def crawl_source(conn, source: dict) -> list[dict]:
    """对单条信源执行抓取，返回原始条目列表；抓到即算成功，**无论是否产出新条目**。

    ADR 0012 阶段 2.3 修的缺陷：last_crawl_at 过去只写在 _store_items 里，而
    page_watch_crawl 的 baseline / unchanged 分支会提前 return 绕过它 ——
    「页面没变化」就等于「没抓过」。于是 run_scan 的到期判定
    （`last is None` → 恒真）把这些源判成永远到期，每 3 小时 quick scan 重抓
    一次，仍不变，仍不写戳，死循环。实测 9 个盯梢源的 crawl_interval_minutes
    （15360 分钟 ≈ 10.7 天）完全失效，抓取预算被无谓消耗。

    语义改为「抓到即算成功」：HTTP 层面拿到了页面就是成功，页面内容有没有
    变化是另一回事（那是 structure_hash / 水位线关心的事）。成功同时清零
    consecutive_fail_count——ADR 0009 定的就是「成功一次就清零」，但那个清零
    也只写在 _store_items 里，page_watch 的 baseline/unchanged 分支同样绕过它，
    于是盯梢·火山引擎 常年 fail=7 且永不自愈，S2 死亡信号永久挂着。失败不打戳
    也不清零——抓取失败在本模块内被转成 `[{"_error": ...}]` 返回（不外抛，见各
    适配器的 except 分支）。

    打戳与清零在 _crawl_source 内层之外，因此也覆盖所有提前 return 的分支
    （浏览器通道、盯梢层），而不用逐个改适配器。
    """
    result = _crawl_source(conn, source)
    first = result[0] if result else None
    failed = isinstance(first, dict) and (first.get("_error") or first.get("_skipped"))
    if not failed:
        conn.execute(
            "UPDATE t_source SET last_crawl_at=?, consecutive_fail_count=0 WHERE id=?",
            (datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
             source["id"]),
        )
    return result


def _crawl_source(conn, source: dict) -> list[dict]:
    """单源抓取的原有实现（不含打戳；打戳统一在 crawl_source 外层做）。"""
    url = source["biz_url"]
    stype = source["source_type"]
    # 手动通道（用户报告 / 直播）：fetcher 不自动抓取，仅作人工 ingest 投喂入口
    if stype == "MANUAL":
        return [{"_skipped": "manual source, not auto-crawled"}]
    # 浏览器通道：不走 fetch_http（Cloudflare 挡 urllib），由 browser_probe.js 全托管抓取
    if stype == "BROWSER_DISCOURSE":
        try:
            content, enc, status = fetch_browser_discourse(source)
        except Exception as e:
            conn.execute(
                "UPDATE t_source SET consecutive_fail_count = consecutive_fail_count + 1 WHERE id=?",
                (source["id"],),
            )
            return [{"_error": f"BrowserDiscourse: {e}"}]
        items = parse_browser_discourse(content, url)
        adapter = "BrowserDiscourseAdapter"
        external_links = [{"title": it.get("title"), "url": it["url"]} for it in items if it.get("url")]
        return _store_items(conn, source, stype, items, adapter, external_links, enc, status)
    # X 登录态搜索通道（ADR 0003）：browser_probe.js xsearch，持久化 profile
    if stype == "BROWSER_X":
        try:
            content, enc, status = fetch_browser_x(source)
        except Exception as e:
            conn.execute(
                "UPDATE t_source SET consecutive_fail_count = consecutive_fail_count + 1 WHERE id=?",
                (source["id"],),
            )
            return [{"_error": f"BrowserX: {e}"}]
        items = parse_browser_x(content, url)
        adapter = "BrowserXAdapter"
        external_links = [{"title": it.get("title"), "url": it["url"]} for it in items if it.get("url")]
        return _store_items(conn, source, stype, items, adapter, external_links, enc, status)
    # 官方页盯梢：自有通道（含 SPA 的 probe 兜底），不走下方通用 fetch_http 解析链
    if stype == "WEB_PAGE_WATCH":
        return page_watch_crawl(conn, source)
    # 免费注册表：抓取动作本身就是 poll 端点，没有「页面内容」可解析，
    # 同样不走通用 fetch_http 链（在下方 elif 里会拿到 content=None）。
    if stype == "FREE_REGISTRY":
        return free_registry_crawl(conn, source)
    # Reddit 对 UA 敏感，用专属 UA 提升可达性
    ua = REDDIT_UA if stype == "REDDIT_JSON" else None
    comment_map: dict[str, str] = {}
    try:
        content, enc, status = fetch_http(url, user_agent=ua)
    except Exception as e:
        # 直连失败：Discourse 类源尝试 jina.ai 中转抓取（绕过 Cloudflare 等网关拦截，
        # 沙箱环境直连常被挡；jina 服务端 fetch 能过，返回正文在 "Markdown Content:\n" 之后）
        if stype == "DISCOURSE_JSON":
            try:
                proxy_url = "https://r.jina.ai/" + url
                content, enc, status = fetch_http(proxy_url, user_agent=ua)
                marker = "Markdown Content:\n"
                if marker in content:
                    content = content.split(marker, 1)[1].strip()
            except Exception as e2:
                conn.execute(
                    "UPDATE t_source SET consecutive_fail_count = consecutive_fail_count + 1 WHERE id=?",
                    (source["id"],),
                )
                return [{"_error": f"jina fallback failed: {type(e2).__name__}: {e2}"}]
        else:
            conn.execute(
                "UPDATE t_source SET consecutive_fail_count = consecutive_fail_count + 1 WHERE id=?",
                (source["id"],),
            )
            return [{"_error": f"{type(e).__name__}: {e}"}]
    if not content:
        conn.execute(
            "UPDATE t_source SET consecutive_fail_count = consecutive_fail_count + 1 WHERE id=?",
            (source["id"],),
        )
        return [{"_error": "empty content"}]

    # 结构指纹采样（ADR 0009）：HTML 系通道成功抓到内容就采，解析成功与否都采——
    # 「页面改版导致解析崩」正是要抓的死亡信号。采样失败不影响采集主链路。
    if stype in STRUCT_HASH_TYPES:
        try:
            _update_structure_hash(conn, source["id"], structure_signature(content))
        except Exception:
            pass

    if stype in ("RSS", "ATOM"):
        items = parse_feed(content, url)
        adapter = "RssAdapter"
        # 信源自举：feed 条目的站外链接域名也作为候选信源线索（带标题供信号词命中）
        external_links = [{"title": it.get("title"), "url": it["url"]} for it in items if it.get("url")]
    elif stype == "JSON_API":
        items = parse_json_api(content, url)
        adapter = "JsonApiAdapter"
        # P1 社区信号：HN Algolia 源萃取顶层评论。关键修正——只对"通过预过滤、将实际入库"
        # 的条目抓评论（按 points 排序取前 9），保证社区信号落在留存条目上；
        # 否则高分故事常因 keyword_filter 被砍，评论白抓且留存条目反而没信号。
        host = urllib.parse.urlparse(url).netloc
        comment_map: dict[str, str] = {}
        if "hn.algolia.com" in host:
            survivors = [
                it for it in items
                if _keyword_pass(f"{it.get('title')} {it.get('summary')}", source.get("keyword_filter"))
            ]
            survivors.sort(key=lambda x: x.get("points", 0), reverse=True)
            for it in survivors[:9]:
                oid = it.get("object_id")
                if not oid:
                    continue
                sig = fetch_hn_comments(oid, top_n=3)
                if sig:
                    comment_map[oid] = sig
        external_links = [{"title": it.get("title"), "url": it["url"]} for it in items if it.get("url")]
    elif stype == "GITHUB_TRENDING":
        items = parse_github_trending(content, url)
        adapter = "GithubTrendingAdapter"
        external_links = [{"title": it.get("title"), "url": it["url"]} for it in items if it.get("url")]
    elif stype == "BILIBILI_POPULAR":
        items = parse_bilibili_popular(content, url, keyword_filter=source.get("keyword_filter"))
        adapter = "BilibiliPopularAdapter"
        external_links = [{"title": it.get("title"), "url": it["url"]} for it in items if it.get("url")]
    elif stype == "TOHUB":
        items = parse_tophub(content, url)
        adapter = "TophubAdapter"
        external_links = [{"title": it.get("title"), "url": it["url"]} for it in items if it.get("url")]
    elif stype == "REBANG":
        items = parse_rebang(content, url)
        adapter = "RebangAdapter"
        external_links = [{"title": it.get("title"), "url": it["url"]} for it in items if it.get("url")]
    elif stype == "NEWSNOW_API":
        items = parse_newsnow(content, url, keyword_filter=source.get("keyword_filter"))
        adapter = "NewsnowApiAdapter"
        # 信源自举：NewsNow 条目多为原站链接，作候选信源线索
        external_links = [{"title": it.get("title"), "url": it["url"]} for it in items if it.get("url")]
    elif stype == "GITHUB_COMMITS":
        items = parse_github_commits(content, url)
        adapter = "GithubCommitsAdapter"
        external_links = [{"title": it.get("title"), "url": it["url"]} for it in items if it.get("url")]
    elif stype == "HF_MODELS":
        items = parse_hf_models(content, url)
        adapter = "HfModelsAdapter"
        external_links = [{"title": it.get("title"), "url": it["url"]} for it in items if it.get("url")]
    elif stype == "REDDIT_JSON":
        items = parse_reddit_json(content, url)
        adapter = "RedditJsonAdapter"
        # P1 社区信号：Reddit 顶层评论萃取（与 HN 同构，走 .json 评论端点）
        # 仅对通过预过滤、将实际入库的条目抓评论（按 points 取前 9），保证信号落在留存条目上。
        host = urllib.parse.urlparse(url).netloc
        comment_map: dict[str, str] = {}
        if "reddit.com" in host:
            survivors = [
                it for it in items
                if _keyword_pass(f"{it.get('title')} {it.get('summary')}", source.get("keyword_filter"))
            ]
            survivors.sort(key=lambda x: x.get("points", 0), reverse=True)
            for it in survivors[:9]:
                cu = it.get("comments_url")
                if not cu:
                    continue
                sig = fetch_reddit_comments(cu, top_n=3)
                if sig:
                    comment_map[it.get("object_id")] = sig
        external_links = [{"title": it.get("title"), "url": it["url"]} for it in items if it.get("url")]
    elif stype == "V2EX_API":
        items = parse_v2ex_api(content, url)
        adapter = "V2exApiAdapter"
        external_links = [{"title": it.get("title"), "url": it["url"]} for it in items if it.get("url")]
    elif stype == "DISCOURSE_JSON":
        items = parse_discourse_json(content, url)
        adapter = "DiscourseJsonAdapter"
        # 水位线回捞（2026-09-28 W3）：id 跨度超一页时 ?page=N 追看，捡回滚出页一的新帖
        items = items + discourse_json_backfill(conn, source, url, items)
        external_links = [{"title": it.get("title"), "url": it["url"]} for it in items if it.get("url")]
        stored = _store_items(conn, source, stype, items, adapter, external_links, enc, status)
        _advance_watermark(conn, source, items, _discourse_topic_num)
        return stored
    elif stype == "TELEGRAM_WEB":
        items = parse_telegram_web(content, url)
        adapter = "TelegramWebAdapter"
        # 水位线回捞（2026-09-28 W3）：跨度超一页时 ?before= 向前翻页，捡回滚出页一的线报
        items = items + telegram_web_backfill(conn, source, url, items)
        external_links = [{"title": it.get("title"), "url": it["url"]} for it in items if it.get("url")]
        stored = _store_items(conn, source, stype, items, adapter, external_links, enc, status)
        _advance_watermark(conn, source, items, _tg_msg_num)
        return stored
    elif stype == "INTEL_LIST":
        items = parse_intel_list(content, url)
        adapter = "IntelListAdapter"
        external_links = [{"title": it.get("title"), "url": it["url"]} for it in items if it.get("url")]
    elif stype == "GH_SEARCH":
        items = parse_github_search(content, url)
        adapter = "GithubSearchAdapter"
        external_links = [{"title": it.get("title"), "url": it["url"]} for it in items if it.get("url")]
    elif stype == "NAV_DIRECTORY":
        # ADR 0018「导航即信源」：目录条目带分类落 t_raw_item（出处=站外优惠
        # 直链），external_links 走 run_scan 末尾既有 discovery 钩子入候选池。
        # 抓取点只认 data-url / site-go 主链（nav_directory 模块头：盲抓全页
        # 外链会把详情页广告店铺灌进候选池，实测教训）。本分支内无 commit，
        # 试抓 dry-run 回滚语义保持成立。
        items = parse_nav_directory_items(content, url)
        adapter = "NavDirectoryAdapter"
        external_links = [{"title": it.get("title"), "url": it["url"]} for it in items if it.get("url")]
    elif stype == "BLUESKY_SEARCH":
        # ADR 0012 阶段 4.3：唯一能匿名做「服务端关键词过滤」的社交 API。
        # host 必须是 api.bsky.app —— public.api.bsky.app 实测 403、bsky.social 要鉴权。
        items = parse_bluesky_search(content, url)
        adapter = "BlueskySearchAdapter"
        external_links = []
    elif stype == "ARCTIC_REDDIT":
        # ADR 0012 阶段 4.3：Reddit 自身 .rss 实测约 4 req/min 且不稳，
        # arctic-shift 免 key、不限流、支持 after= 增量。
        items = parse_arctic_reddit(content, url)
        adapter = "ArcticRedditAdapter"
        external_links = []
    elif stype == "FREE_REGISTRY":
        # ADR 0012 阶段 4.1：结构化价格注册表 diff。与其他适配器不同，这里
        # **不需要 content** —— 抓取动作就是 poll 端点；快照写入不提交，
        # 随本次事务一起回滚（否则试抓 dry_run 会消费掉「新增」条目）。
        return free_registry_crawl(conn, source)
    else:  # HTML_LIST / SERP 降级为 HTML 抽取
        items = parse_html(content, url)
        adapter = "HtmlAdapter"
        # 信源自举：same_host_only=False 保留跨域外链 → 候选信源池（带锚文本，供信号词命中）
        external_links = [
            {"title": it.get("title"), "url": it["url"]}
            for it in parse_html(content, url, max_links=60, same_host_only=False)
        ]

    return _store_items(conn, source, stype, items, adapter, external_links, enc, status, comment_map)


def _store_items(conn, source: dict, stype: str, items: list[dict], adapter: str,
                 external_links: list[dict], enc: str | None, status: int | None,
                 comment_map: dict[str, str] | None = None) -> list[dict]:
    """共享落库：更新探活状态 + t_raw_item 去重写入 + 返回外链线索。"""
    comment_map = comment_map or {}
    # 更新信源探活状态
    conn.execute(
        "UPDATE t_source SET last_crawl_at=?, consecutive_fail_count=0 WHERE id=?",
        (datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), source["id"]),
    )

    # 落 t_raw_item（ADR 0019 阶段 2：link_key 幂等主键 + content_fp 编辑检测）
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    inserted = 0
    filtered = 0
    edited = 0
    ecom_noise = 0
    for it in items:
        if it.get("_error"):
            continue
        title = it.get("title") or ""
        link = it.get("url") or ""
        body = it.get("summary") or link
        if not title and not link:
            continue
        # P0-a 采集预过滤：JSON_API / GITHUB_TRENDING / REDDIT_JSON / REBANG 信源按 keyword_filter 砍通用噪音
        if stype in ("JSON_API", "GITHUB_TRENDING", "REDDIT_JSON", "REBANG") and not _keyword_pass(
            f"{title} {body}", source.get("keyword_filter")
        ):
            filtered += 1
            continue
        h = hashlib.sha256(f"{title}|{link}".encode("utf-8")).hexdigest()
        # P1：优先用本条目自带信号；否则用 HN 评论映射（仅对实际入库的条目生效）
        signal = it.get("community_signal") or comment_map.get(it.get("object_id")) or None

        # 编辑检测：本源内同 link_key 再次出现 → 已见过。指纹不同 = 消息被编辑过
        # （改金额/改截止/补领取步骤），更新原行并留痕，**不产生第二条**。
        lk = urlnorm.link_key(link)
        fp = urlnorm.content_fp(title, body)
        if lk:
            seen = conn.execute(
                "SELECT id, content_fp FROM t_raw_item "
                "WHERE source_id=? AND link_key=? ORDER BY id LIMIT 1",
                (source["id"], lk),
            ).fetchone()
            if seen is not None:
                if seen["content_fp"] is None:
                    # 回填老行的基线指纹（不判为编辑：我们无从得知它此前是什么）
                    conn.execute("UPDATE t_raw_item SET content_fp=? WHERE id=?",
                                 (fp, seen["id"]))
                elif seen["content_fp"] != fp:
                    conn.execute(
                        "UPDATE t_raw_item SET title=?, raw_content=?, content_fp=?, "
                        "fetched_at=? WHERE id=?",
                        (title, body, fp, now, seen["id"]),
                    )
                    conn.execute(
                        """INSERT INTO t_audit_log
                               (profile_id, actor, action, target_type, target_id, detail)
                           VALUES (?, 'system', 'raw_item_edit', 'raw_item', ?, ?)""",
                        (PROFILE_DEFAULT, str(seen["id"]),
                         json.dumps({"source_id": source["id"], "url": link[:300],
                                     "old_fp": seen["content_fp"][:12],
                                     "new_fp": fp[:12]}, ensure_ascii=False)),
                    )
                    edited += 1
                continue  # 已见过：完全重复或刚处理过编辑

        # 时效度量回填（2026-10-06 诊断：37.3% 条目无 published_at，整类延迟不可见）。
        # 条目没带时间就回填 published_at=fetched_at，并在 extra 打 published_estimated
        # 标——延迟分布查询必须排除这些行（json_extract(extra,'$.published_estimated')
        # IS NULL），否则热榜/聚合类以 0min 假象拉低统计。这是修测量不是修延迟。
        published = it.get("published")
        extra_raw = it.get("extra")
        if not published:
            published = now
            try:
                cfg = json.loads(extra_raw) if extra_raw else {}
                if not isinstance(cfg, dict):
                    cfg = {}
            except (ValueError, TypeError):
                cfg = {}
            cfg["published_estimated"] = True
            extra_raw = json.dumps(cfg, ensure_ascii=False)

        # 电商价格噪声：入库即终态（2026-10-06）。实测 T0 近 24h 入库 26% 是
        # 「亓/拍下/返现/券后」型返佣垃圾——它们几乎变不成话题，却每条要吃
        # entity 的 3 轮重跑预算（MAX_RELINK_PER_RUN=4000，而真积压 11,013）。
        # 不丢弃（宪法「信息不失踪」）：行仍在库里可审计，只是 processed=2 终态。
        processed = 0
        if stype == "TELEGRAM_WEB" and is_ecom_noise(title):
            processed = 2
            ecom_noise += 1
            try:
                cfg = json.loads(extra_raw) if extra_raw else {}
            except (ValueError, TypeError):
                cfg = {}
            if not isinstance(cfg, dict):
                cfg = {}
            cfg["terminal"] = "ecom_noise"
            extra_raw = json.dumps(cfg, ensure_ascii=False)

        cur = conn.execute(
            """
            INSERT OR IGNORE INTO t_raw_item (
                profile_id, source_id, content_hash, title, raw_content, url,
                published_at, fetched_at, encoding, adapter_name, community_signal, extra,
                link_key, content_fp, processed
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                PROFILE_DEFAULT, source["id"], h, title, body, link,
                published, now, enc, adapter, signal, extra_raw,
                lk, fp, processed,
            ),
        )
        inserted += cur.rowcount
        # 回填：已存在行（content_hash 碰撞）若缺 community_signal 则补上，不覆盖已有
        if signal and cur.rowcount == 0:
            conn.execute(
                "UPDATE t_raw_item SET community_signal=? WHERE content_hash=? AND community_signal IS NULL",
                (signal, h),
            )
    # 返回外链线索（供 run_scan 统一进候选池）
    return [{"inserted": inserted, "count": len(items), "filtered": filtered,
             "edited": edited, "ecom_noise": ecom_noise,
             "external_links": external_links}]


def mark_ecom_terminal(conn, limit: int = 5000, dry_run: bool = False) -> dict:
    """把**存量**电商价格噪声行置终态（2026-10-06）。

    入库时打标只对**新抓的**行生效（`_store_items` 里的 ecom_noise 分支），而库里
    已经躺着每天 180 条×多天的返佣垃圾，它们 processed=0，还在按 3 轮/条的规则
    抢 `entity.MAX_RELINK_PER_RUN=4000` 的重跑预算——而真羊毛的待实体化积压
    上万条，预算才是瓶颈。

    只动 `processed=0` 的行：**已关联上话题的一律不碰**（那说明它侥幸成了话题，
    人工/判定器可能已经认可它）。理由随 `extra.terminal='ecom_noise'` 留痕，
    可按 JSON 条件反查回捞。
    """
    rows = conn.execute(
        "SELECT id, title FROM t_raw_item WHERE processed=0 "
        "ORDER BY id DESC LIMIT ?", (int(limit),)
    ).fetchall()
    marked = 0
    for r in rows:
        if not is_ecom_noise(r["title"]):
            continue
        marked += 1
        if dry_run:
            continue
        conn.execute(
            "UPDATE t_raw_item SET processed=2, extra=json_set("
            "COALESCE(NULLIF(extra,''),'{}'), '$.terminal', 'ecom_noise') WHERE id=?",
            (r["id"],),
        )
    if not dry_run:
        conn.commit()
    remaining = conn.execute(
        "SELECT COUNT(*) c FROM t_raw_item WHERE processed=0").fetchone()["c"]
    return {"scanned": len(rows), "marked": marked, "pending_total": int(remaining),
            "dry": dry_run}


def backfill_identity_keys(conn, limit: int = 5000, dry_run: bool = False) -> dict:
    """回填历史行的 link_key / content_fp（ADR 0019 阶段 2）。

    老行这两列都是 NULL，在回填前它们对去重与编辑检测是**隐形**的：一条被编辑过的
    消息再次被抓到时 link_key 为 NULL、走不到「已见过」分支，会作为新行入库。
    本函数按 id 升序分批回填，批大小可控——真库 3.7 万行，单事务全量回填会和
    3h 心跳/2 分钟 T0 层抢写锁（WAL 下一个写者阻塞全局）。

    不做去重合并：只补键。存量里已经存在的重复行留给话题层聚类处理，
    在这层擅自合并等于替用户做不可逆决定（宪法第三条）。
    """
    rows = conn.execute(
        "SELECT id, title, raw_content, url FROM t_raw_item "
        "WHERE link_key IS NULL AND url IS NOT NULL AND url <> '' "
        "ORDER BY id LIMIT ?",
        (int(limit),),
    ).fetchall()
    filled = 0
    no_url = 0
    for r in rows:
        lk = urlnorm.link_key(r["url"])
        if not lk:
            no_url += 1
            continue
        fp = urlnorm.content_fp(r["title"], r["raw_content"])
        if not dry_run:
            conn.execute("UPDATE t_raw_item SET link_key=?, content_fp=? WHERE id=?",
                         (lk, fp, r["id"]))
        filled += 1
    if not dry_run:
        conn.commit()
    remaining = conn.execute(
        "SELECT COUNT(*) c FROM t_raw_item "
        "WHERE link_key IS NULL AND url IS NOT NULL AND url <> ''").fetchone()["c"]
    return {"scanned": len(rows), "filled": filled, "no_url": no_url,
            "remaining": int(remaining), "dry": dry_run}


def backfill_published_estimates(conn, limit: int = 5000, dry_run: bool = False) -> dict:
    """给历史行的 published_at 空值回填 fetched_at 并打 published_estimated 标
    （2026-10-06 时效诊断：全库 37.3% 条目无 published_at，TOHUB/REBANG/HTML_LIST
    等整类 100% 缺失，延迟分布对这些信源不可见）。

    只补「published_at 为空」的行，绝不覆盖真实时间戳；与入库路径（_store_items）
    同一标记口径，延迟统计查询用 json_extract(extra,'$.published_estimated') 排除。
    按 id 升序分批（真库约 1.5 万行，单事务全量回填会和 3h 心跳 / 2 分钟 T0 层抢
    写锁——WAL 下一个写者阻塞全局），CLI: radar.py published-backfill。
    """
    rows = conn.execute(
        "SELECT id, fetched_at, extra FROM t_raw_item "
        "WHERE published_at IS NULL AND fetched_at IS NOT NULL "
        "ORDER BY id LIMIT ?",
        (int(limit),),
    ).fetchall()
    filled = 0
    skipped = 0
    for r in rows:
        # 历史坏格式 fetched_at（2026-08-09 形态 bug）不回填——把垃圾时间当发布时间
        # 等于制造新脏数据；这些行留给人工清理（诊断确认 2026-10-04 后新增为 0）。
        try:
            datetime.fromisoformat(str(r["fetched_at"]).replace("Z", "+00:00"))
        except ValueError:
            skipped += 1
            continue
        if not dry_run:
            try:
                cfg = json.loads(r["extra"]) if r["extra"] else {}
                if not isinstance(cfg, dict):
                    cfg = {}
            except (ValueError, TypeError):
                cfg = {}
            cfg["published_estimated"] = True
            conn.execute(
                "UPDATE t_raw_item SET published_at=?, extra=? WHERE id=?",
                (r["fetched_at"], json.dumps(cfg, ensure_ascii=False), r["id"]),
            )
        filled += 1
    if not dry_run:
        conn.commit()
    remaining = conn.execute(
        "SELECT COUNT(*) c FROM t_raw_item "
        "WHERE published_at IS NULL AND fetched_at IS NOT NULL").fetchone()["c"]
    return {"scanned": len(rows), "filled": filled, "bad_fetched_skipped": skipped,
            "remaining": int(remaining), "dry": dry_run}


def _parse_iso_safe(s: str | None) -> datetime | None:
    """宽松解析 last_crawl_at（ISO Z 格式），失败返回 None。"""
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def run_scan(conn, limit: int | None = None, source_id: int | None = None, dry_run: bool = False, respect_interval: bool = False, mab_order: bool = False) -> dict:
    """执行一次扫描批次，返回统计。

    respect_interval=True 时（调度器周期调用），仅抓取距上次成功抓取已超过
    crawl_interval_minutes 的信源，实现分层调度降频；pipeline / CLI 默认 False（全量）。
    mab_order=True 时（M7-④），到期信源按 UCB（多臂老虎机）分数排序，
    替代固定 priority 排序——注意力流向最近出高质量话题的信源。
    """
    where = "status='ACTIVE' AND deleted=0 AND source_type <> 'MANUAL'"
    params: list = []
    if source_id:
        where = "id=?"
        params = [source_id]
    sql = f"SELECT id, biz_url, source_type, name, last_crawl_at, crawl_interval_minutes, keyword_filter, extra_config FROM t_source WHERE {where} ORDER BY priority DESC, id"
    if limit and not respect_interval:
        sql += f" LIMIT {int(limit)}"
    rows = conn.execute(sql, params).fetchall()

    # 分层调度：剔除尚未到抓取窗口的信源（显式指定 source_id 时不受限）
    if respect_interval and not source_id:
        now = datetime.now(timezone.utc)
        due = []
        for s in rows:
            s = dict(s)
            last = _parse_iso_safe(s.get("last_crawl_at"))
            iv = int(s.get("crawl_interval_minutes") or 240)
            # 2026-09-25 修复单位 bug：iv 是分钟，之前误用 /3600.0（小时口径）比较，
            # 导致启用分层调度时所有源被判定"未到期"而整批静默跳过。
            if last is None or (now - last).total_seconds() / 60.0 > iv:
                due.append(s)
        if mab_order and due:
            # ADR 0006（2026-09-29 P2）：act 破零前 MAB 排序冻结——act=0 时
            # 奖励分母为零，UCB 只是装饰（默认顺序回退）。
            import db as _db
            if not _db.frozen_no_reward(conn):
                import mab
                due = mab.ucb_rank(conn, due)
        sources = due
        if not sources:
            return {"sources": 0, "success": 0, "fail": 0, "new_items": 0, "skipped_interval": True}
    else:
        sources = [dict(s) for s in rows]

    if dry_run:
        # 试抓（2026-09-29 ADR 0008，AIHOT「试抓一次」内化）：显式 --source-id 时
        # 真实走完 采集→解析→去重→落库 链路，事务末尾 ROLLBACK——t_raw_item/
        # 水位线/探活状态/扫描日志零残留（crawl_source 调用链内部无 commit，
        # 隐式事务可整体回滚）。未指定 source_id 保持旧语义：仅列待抓清单
        # （全量真试抓网络成本高，试抓是单源动作）。
        if not source_id:
            print(f"[fetcher:dry-run] 待抓取信源 {len(sources)} 条（仅列清单；--source-id N 才真试抓）")
            for s in sources:
                print(f"  - [{s['id']}] {s['name']} | {s['biz_url']} | {s['source_type']}")
            return {"sources": len(sources), "dry": True}
        s = sources[0]
        print(f"[fetcher:dry-run] 试抓 [{s['id']}] {s['name']}（真实抓取，结束后回滚不落库）")
        res = crawl_source(conn, dict(s))
        if res and res[0].get("_error"):
            print(f"  [DRY-FAIL] {res[0]['_error']}")
            conn.rollback()
            return {"sources": 1, "success": 0, "fail": 1, "new_items": 0, "dry": True}
        r = res[0] if res else {}
        print(f"  [DRY-OK] 抽取 {r.get('count', 0)} 条 · 去重后新条目 {r.get('inserted', 0)}"
              f" · keyword_filter 预过滤 {r.get('filtered', 0)}")
        for i, it in enumerate(conn.execute(
                "SELECT title, url FROM t_raw_item WHERE source_id=? ORDER BY id DESC LIMIT 10",
                (s["id"],)).fetchall(), 1):
            print(f"    {i}. {str(it['title'] or it['url'] or '')[:66]}")
        conn.rollback()  # 试抓不落库：以上写入全部丢弃
        print("[fetcher:dry-run] 已回滚——库未写入任何行")
        return {"sources": 1, "success": 0 if not r else 1, "fail": 0 if r else 1,
                "new_items": r.get("inserted", 0), "dry": True}

    import uuid
    batch_id = "scan_" + datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S") + uuid.uuid4().hex[:4]
    conn.execute(
        """
        INSERT INTO t_scan_log (profile_id, batch_id, scan_version, trigger_type, status, total_sources)
        VALUES (?,?, 'v1', 'MANUAL', 'RUNNING', ?)
        """,
        (PROFILE_DEFAULT, batch_id, len(sources)),
    )
    success = fail = new_items = 0
    ext_domains: list[str] = []
    fail_notes: list[tuple[int, str, str]] = []
    failed_sources: list[dict] = []
    for s in sources:
        res = crawl_source(conn, dict(s))
        if res and res[0].get("_error"):
            fail += 1
            err = str(res[0]["_error"])
            fail_notes.append((s["id"], s.get("name") or "", err))
            failed_sources.append(s)
            print(f"  [FAIL] [{s['id']}] {s['name']}: {err}")
        elif res:
            success += 1
            ins = res[0].get("inserted", 0)
            new_items += ins
            filt = res[0].get("filtered", 0)
            extra = f", 预过滤 {filt}" if filt else ""
            print(f"  [OK]   [{s['id']}] {s['name']}: 抽取 {res[0].get('count',0)} 条, 新入库 {ins}{extra}")
            ext_domains.extend(res[0].get("external_links") or [])
        else:
            fail += 1
            fail_notes.append((s["id"], s.get("name") or "", "empty result"))
            failed_sources.append(s)

    # 批末定向重试（2026-10-06 时效修复）：2026-10-03 14:30 批 ok=13/fail=72（15%），
    # 该 3h 窗近全漏，只能等 3h 后下一批补回——批内失败原本只记 t_scan_log 无补偿。
    # 只对已失败源原样重抓一次：crawl_source 内部的间隔自适应/熔断/打戳逻辑照常
    # 生效，网络成本仅落在失败子集上，不给成功源加量。
    retried = len(failed_sources)
    recovered = 0
    if failed_sources:
        print(f"  [retry] 批末对 {retried} 个失败源定向重试一次")
        still_failed: list[tuple[int, str, str]] = []
        for s in failed_sources:
            res = crawl_source(conn, dict(s))
            if res and res[0].get("_error"):
                still_failed.append((s["id"], s.get("name") or "", str(res[0]["_error"])))
                print(f"  [FAIL-R] [{s['id']}] {s['name']}: {res[0]['_error']}")
            elif res:
                success += 1
                ins = int(res[0].get("inserted") or 0)
                new_items += ins
                ext_domains.extend(res[0].get("external_links") or [])
                print(f"  [OK-R]   [{s['id']}] {s['name']}: 重试成功, 新入库 {ins}")
            else:
                still_failed.append((s["id"], s.get("name") or "", "empty result"))
        recovered = retried - len(still_failed)
        fail = len(still_failed)
        fail_notes = still_failed
        if recovered:
            print(f"  [retry] 重试翻案 {recovered}/{retried} 个失败源")
        total = success + fail
        if total >= 5 and fail * 2 > total:
            print(f"  [WARN] 批末重试后成功率仍 {success}/{total}（<50%）——疑似代理/网络链路"
                  f"崩塌（对照 2026-10-03 14:30 批），请检查 RADAR_PROXY 与出口连通性")

    # 信源自举钩子（开放世界探索）：抓取页面的跨域外链 → 候选信源池 + 反常检测
    if ext_domains:
        try:
            import discovery
            n_cand = discovery.record_candidate_batch(
                conn, ext_domains, origin={"source_ids": [s["id"] for s in sources], "scan_batch": batch_id}
            )
            print(f"  [discovery] 外链候选记录 {n_cand} 个新域名")
        except Exception as e:
            print(f"  [discovery] 候选记录失败（不影响采集）: {e}")

    conn.execute(
        "UPDATE t_scan_log SET status=?, success_count=?, fail_count=?, new_topics_count=?, scan_notes=?, finished_at=? WHERE batch_id=?",
        (
            "SUCCESS" if fail == 0 else "PARTIAL",
            success, fail, new_items,
            _summarize_fails(fail_notes),
            datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            batch_id,
        ),
    )
    conn.commit()
    return {"batch_id": batch_id, "sources": len(sources), "success": success,
            "fail": fail, "new_items": new_items,
            "retried": retried, "recovered": recovered}


# ============ F2 信号源参与模式（ADR 0008） ============
PARTICIPATION_MODES = ("editorial", "signal_only")


def set_participation_mode(conn, source_ref: str, mode: str) -> dict:
    """设置信源参与模式并留痕。

    editorial（默认）= 全量参与榜单；signal_only = 条目照常采集评分富化，但其
    话题若无任何 editorial 源佐证，主榜准入判负、折叠附录区（digest 侧消费，
    见 digest.signal_only_topic_ids / ledger_pool）。
    """
    if mode not in PARTICIPATION_MODES:
        raise ValueError(f"mode 必须是 {PARTICIPATION_MODES} 之一: {mode!r}")
    if str(source_ref).isdigit():
        row = conn.execute("SELECT id, name, participation_mode FROM t_source WHERE id=?",
                           (int(source_ref),)).fetchone()
    else:
        row = conn.execute("SELECT id, name, participation_mode FROM t_source WHERE name LIKE ?",
                           (f"%{source_ref}%",)).fetchone()
    if not row:
        raise LookupError(f"信源不存在: {source_ref!r}")
    conn.execute("UPDATE t_source SET participation_mode=? WHERE id=?", (mode, row["id"]))
    conn.execute(
        "INSERT INTO t_audit_log (profile_id, actor, action, target_type, target_id, detail) "
        "VALUES (?, 'agent', 'source_participation', 'source', ?, ?)",
        (PROFILE_DEFAULT, str(row["id"]),
         json.dumps({"from": row["participation_mode"], "to": mode}, ensure_ascii=False)))
    conn.commit()
    return {"source_id": row["id"], "name": row["name"],
            "from": row["participation_mode"], "to": mode}


# ============ F3 间隔自适应（ADR 0008） ============
# 每日一次：按近 7 天产出调整 crawl_interval_minutes——高产减半、零产加倍。
# 豁免整类：登录态/基线指纹源（BROWSER_X 合规红线 ≥12h、BROWSER_DISCOURSE、
# WEB_PAGE_WATCH）与 MANUAL；失败源不动（doctor/rent 管辖）；已到天花板的
# 零产源不再动。
TUNE_ACTION = "interval_tune"
_TUNE_SKIP_TYPES = ("BROWSER_X", "BROWSER_DISCOURSE", "WEB_PAGE_WATCH", "MANUAL")
_TUNE_FLOOR = 60          # 提频地板（分钟）
_TUNE_CEIL = 1440         # 降频天花板（一天；再慢交给 rent PAUSE）
_TUNE_HIGH_YIELD = 40     # 近 7 天 raw 条数 ≥ 此值视为高产


def _tune_used_today(conn) -> bool:
    """每日一次守卫：CN 日界零点以来已有 interval_tune 留痕即真。

    2026-09-29 修复：旧 `(now-8h)+T16:00` 拼接在 CN 16:00 后（UTC 08:00 后）
    把阈值推到未来，守卫失效、同日二次调用会重复调参（间隔连续 ×2/÷2）——
    改用 CN 零点转 UTC 的正确口径（同 welfare_enrich._verify_used_today）。"""
    cn_tz = timezone(timedelta(hours=8))
    day_start = datetime.now(cn_tz).replace(hour=0, minute=0, second=0, microsecond=0)
    threshold = day_start.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    row = conn.execute(
        "SELECT COUNT(*) AS c FROM t_audit_log WHERE action=? AND created_at >= ?",
        (TUNE_ACTION, threshold)).fetchone()
    return row["c"] > 0


def tune_intervals(conn, dry_run: bool = False) -> dict:
    """按近 7 天产出自适应抓取间隔（每日一次；dry_run 只算不写）。"""
    if not dry_run and _tune_used_today(conn):
        return {"skipped": "今日已调（每日一次守卫）"}
    since = (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%S")
    rows = conn.execute(
        """SELECT id, name, source_type, crawl_interval_minutes, consecutive_fail_count
           FROM t_source WHERE status='ACTIVE' AND deleted=0 AND source_type <> 'MANUAL'"""
    ).fetchall()
    speedup = slowdown = 0
    changes: list[dict] = []
    for r in rows:
        if (r["source_type"] or "") in _TUNE_SKIP_TYPES:
            continue
        if (r["consecutive_fail_count"] or 0) > 0:
            continue
        cur = int(r["crawl_interval_minutes"] or 240)
        y = conn.execute(
            "SELECT COUNT(*) AS c FROM t_raw_item WHERE source_id=? AND fetched_at >= ?",
            (r["id"], since)).fetchone()["c"]
        if y >= _TUNE_HIGH_YIELD:
            newv = max(_TUNE_FLOOR, cur // 2)
        elif y == 0:
            if cur >= _TUNE_CEIL:
                continue
            newv = min(_TUNE_CEIL, cur * 2)
        else:
            continue
        if newv == cur:
            continue
        changes.append({"source_id": r["id"], "name": r["name"], "yield7": y,
                        "from": cur, "to": newv})
        if newv < cur:
            speedup += 1
        else:
            slowdown += 1
    if changes and not dry_run:
        for c in changes:
            conn.execute("UPDATE t_source SET crawl_interval_minutes=? WHERE id=?",
                         (c["to"], c["source_id"]))
        conn.execute(
            "INSERT INTO t_audit_log (profile_id, actor, action, target_type, target_id, detail) "
            "VALUES (?, 'agent', ?, 'source', NULL, ?)",
            (PROFILE_DEFAULT, TUNE_ACTION,
             json.dumps({"changes": changes}, ensure_ascii=False)))
        conn.commit()
    return {"scanned": len(rows), "speedup": speedup, "slowdown": slowdown,
            "changes": changes, "dry": dry_run}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--source-id", type=int, default=None)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    conn = get_connection()
    try:
        stat = run_scan(conn, limit=args.limit, source_id=args.source_id, dry_run=args.dry_run)
        if not args.dry_run:
            print(f"\n[fetcher] 批次 {stat['batch_id']}: 源 {stat['sources']} | 成功 {stat['success']} | 失败 {stat['fail']} | 新条目 {stat['new_items']}")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
