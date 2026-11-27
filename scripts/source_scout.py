"""
info-gap-radar · 信源侦察（source_scout.py）——引擎侧主动觅食（ADR 0015）

解决什么（2026-10-02 用户定调）：
  此前系统的"觅食"缺一半——discovery.py 只从**已抓内容的外链**长候选（雪球式，
  新领域冷启动为零），frontier.py 只会**组合已有词表**生假设，搜索层 runbook 是
  写给 agent 的人工剧本（固定 30 词）。用户必须先知道"该去哪找"，引擎才能动。
  本模块让"找源"本身成为引擎动作：**给一个领域名词，自己搜、自己探、自己落库，
  拿出可验证的抓取证据**。教育信息差（profile 扩展方向）是第一个验收域。

循环五步（每步可独立失败，不炸整体）：
  1 seed   : 领域名词+关键词 → 确定性查询集（聚合站元查询 / feed 订阅查询 /
             github 清单仓库挖掘），中英双份
  2 search : 三通道执行（GitHub API / Bing b_algo+base64url 解码 / DDG-lite），
             通道级隔离——一个通道死不拖垮其余，异常计数进报告
  3 domain : URL → 规范域名，黑名单/已登记注册域/子域归并三重去重
  4 probe  : 复用 discovery.probe_feed（alternate link + 常见路径 + 分类），
             抓 feed 样本 → 领域关键词命中率（relevance）+ 最新条目新鲜度
  5 admit  : 只写 t_source_candidate（origin JSON 留全证据链），**绝不自动
             转正进 t_source**——转正闸门（含羊毛 relevance 口径）不动，
             跨域新源由人拍板 add-source --channel scout（宪法 §八 ToS 审慎）

纪律：
  - 网络一律走 fetcher.fetch_http（SSRF 三重校验/节流/代理/2MB 上限，Mimosa 已审计
    的唯一入口）；本模块零裸 urlopen
  - GitHub 搜索无认证限额 10 次/分 → GH_QUERY_CAP 封顶；README 挖矿单仓 256KB 上限
  - 候选落库幂等：同域重复发现 discover_count+1、origin 证据链追加（尾部 12 条防膨胀）
  - 测试零网络：通道函数与 _http_text 均可 monkeypatch（同 test_wool_shadow 惯例）
"""
from __future__ import annotations

import base64
import json
import re
import urllib.parse
from datetime import datetime, timezone

import db
import discovery
import fetcher
from db import PROFILE_DEFAULT, canonical_domain, registrable_domain

# ---- 吞吐纪律（每轮上限；防单轮刷爆 + 反爬风控）----
GH_QUERY_CAP = 5            # github 搜索无认证 10 次/分，留余量
WEB_QUERY_CAP = 6           # bing/ddg 每通道查询上限
README_MINE_CAP = 3         # 每轮最多挖几个清单仓库的 README
README_MAX_BYTES = 256_000
PROBE_CAP = 8               # 每轮 probe 上限（网络成本控制，同 frontier.SITE_PROBE_CAP 精神）

# ---- 查询模板：找"源的宿主"不找"内容"——聚合站/清单/订阅页才是可持续信源 ----
_QUERY_TEMPLATES_ZH = (
    "{kw} 信息 聚合 网站 汇总",
    "{kw} 资讯 RSS 订阅",
    "{kw} 通知 公告 汇总",
    "{kw} 奖学金 名单",
)
_QUERY_TEMPLATES_EN = (
    "awesome {kw} list",
    "{kw} opportunities newsletter rss",
)
_GH_TEMPLATES = ("awesome {kw}", "{kw} list curated")

_BING_REDIRECT_RE = re.compile(r"<h2[^>]*><a[^>]+href=\"(https?://www\.bing\.com/ck/[^\"]+)\"")
_BING_U_RE = re.compile(r"[?&]u=a1([A-Za-z0-9_-]+)")
_DDG_LINK_RE = re.compile(
    r"<a[^>]*href=\"([^\"]+)\"[^>]*class=\"result-link\"|"
    r"<a[^>]*class=\"result-link\"[^>]*href=\"([^\"]+)\"")
_DDG_WRAP_RE = re.compile(r"[?&]uddg=([^&]+)")
_URL_IN_TEXT_RE = re.compile(r"https?://[^\s\"'<>\\)\]]+")
_OPML_XMLURL_RE = re.compile(r"""xmlUrl=["']([^"']+)["']""")

#: README 行上下文过滤——只从"机会语境"的行里挖外链。
#: 没有 这层过滤，awesome 仓库 README 前 80 个 URL 全是徽章/CI 图标，
#: 真正的机会链接（奖学金/招募/资助）被工具站淹没（2026-10-02 首轮实测教训）。
#: 注意：**结尾绝不能留 `|`**——正则空交替会匹配一切行，过滤形同虚设。
README_LINE_CTX_RE = re.compile(
    r"scholarship|fellowship|internship|grant|opportunit|deadline|award|funding|"
    r"resource|newsletter|rss|feed|订阅|奖学金|助学金|竞赛|保研|夏令营|交换|"
    r"资助|申报|公告|机会|名单|汇总|导航", re.I)

#: News RSS 条目解析（Google News / Bing News 通用）——**正则不走 ElementTree**：
#: stdlib ET 对不可信 XML 有实体炸弹面（Mimosa 2026-10-02 审计定性），而这里只需要
#: title 与 <source url> 两个槽位，正则足够且攻击面为零。CDATA 与普通文本都收。
_NEWS_ITEM_RE = re.compile(r"<item>(.*?)</item>", re.S)
_NEWS_TITLE_RE = re.compile(
    r"<title>(?:<!\[CDATA\[(.*?)\]\]>|(.*?))</title>", re.S)
_NEWS_SOURCE_RE = re.compile(
    r"<source[^>]*url=\"(https?://[^\"]+)\"[^>]*>(?:<!\[CDATA\[(.*?)\]\]>|(.*?))"
    r"</source>", re.S)

#: 侦察噪声域名模式——徽章/CDN/邀请链接类，永远不是信源（首轮实测：probe 预算
#: 全花在 shields.io/codecov 上）。命中即弃，不进候选池。
SCOUT_NOISE_RE = re.compile(
    r"^(img\d*|badge|badges|cdn|static|assets|s\d?|avatars?|docs\.google\.com/forms)\.|"
    r"(shields\.io|badgen\.net|codecov\.io|coveralls\.io|travis-ci\.org|circleci\.com|"
    r"contrib\.rocks|opencollective\.com|discord\.gg|discord\.com/invite|t\.me/|"
    r"npmjs\.com|pypi\.org|crates\.io|-badge|\.png$|\.svg$|\.gif$)", re.I)

_NOW = lambda: datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


# ============ ① seed：确定性查询生成 ============
def gen_queries(topic: str, keywords: list[str]) -> dict[str, list[str]]:
    """领域名词+关键词 → 按通道分组的查询集（确定性、全局去重、各通道封顶）。"""
    kws = [k.strip() for k in keywords if k.strip()] or [topic.strip()]
    seen: set[str] = set()

    def _take(templates: tuple[str, ...]) -> list[str]:
        out: list[str] = []
        for kw in kws:
            for tpl in templates:
                q = tpl.format(kw=kw)
                if q not in seen:
                    seen.add(q)
                    out.append(q)
        return out

    zh = _take(_QUERY_TEMPLATES_ZH)
    en = _take(_QUERY_TEMPLATES_EN)
    gh = _take(_GH_TEMPLATES)
    # gnews 吃双语（MediaRank 法：结果的源域名=候选池）；bing_news 备份；bing 网页末位
    return {
        "gnews": (zh + en)[:WEB_QUERY_CAP],
        "bing_news": zh[:WEB_QUERY_CAP],
        "bing": zh[:WEB_QUERY_CAP],
        "github": gh[:GH_QUERY_CAP],
    }


# ============ ② search：三通道（通道级故障隔离） ============
def _http_text(url: str) -> str | None:
    """安全 GET 文本——fetcher.fetch_http 薄包装（异常→None，通道尽力而为）。"""
    try:
        text, _enc, status = fetcher.fetch_http(
            url, user_agent="info-gap-radar-scout/1.0 (+source discovery)", retries=0)
        return text if status == 200 else None
    except Exception:
        return None


def _decode_bing_redirect(ck_url: str) -> str | None:
    """bing.com/ck/a?...&u=a1<base64url> → 真实 URL；解不出返回 None。"""
    um = _BING_U_RE.search(ck_url)
    if not um:
        return None
    try:
        real = base64.urlsafe_b64decode(
            um.group(1) + "=" * (-len(um.group(1)) % 4)).decode("utf-8", "ignore")
    except Exception:
        return None
    return real if real.startswith("http") else None


def search_bing(queries: list[str]) -> list[dict]:
    """Bing b_algo 结果 → 真实 URL。中文查询主通道。"""
    hits: list[dict] = []
    for q in queries:
        html = _http_text("https://www.bing.com/search?q=" + urllib.parse.quote(q))
        if not html:
            continue
        for m in _BING_REDIRECT_RE.finditer(html):
            real = _decode_bing_redirect(m.group(1))
            if real:
                hits.append({"title": q, "url": real, "snippet": "",
                             "channel": "bing", "query": q})
    return hits


def _news_items(xml_text: str) -> list[tuple[str, str, str]]:
    """News RSS → [(条目标题, 源站URL, 源站名)]。坏块跳过不炸。

    Google News 的 <link> 全是 news.google.com 跳转链——真域名在 <source url>
    属性里。这正是 MediaRank（KDD 2019）源发现法的核心一步：**搜索结果的
    源域名 = 候选池**。取不到 <source> 的条目（部分 Bing News 条目）返回
    link 兜底，交由上层 canonical_domain 归一。
    """
    out: list[tuple[str, str, str]] = []
    for im in _NEWS_ITEM_RE.finditer(xml_text):
        block = im.group(1)
        tm = _NEWS_TITLE_RE.search(block)
        title = ((tm.group(1) or tm.group(2)) if tm else "").strip()
        sm = _NEWS_SOURCE_RE.search(block)
        if sm:
            s_url = sm.group(1)
            s_name = (sm.group(2) or sm.group(3) or "").strip()
        else:
            lm = re.search(r"<link>([^<]+)</link>", block)
            s_url, s_name = (lm.group(1) if lm else ""), ""
        if title and s_url.startswith("http"):
            out.append((title, s_url, s_name))
    return out


_GNEWS_URL = ("https://news.google.com/rss/search?q={q}"
              "&hl={hl}&gl={gl}&ceid={ceid}")
_GNEWS_LOCALE = {"zh": ("zh-CN", "CN", "CN:zh-Hans"), "en": ("en-US", "US", "US:en")}
_BING_NEWS_URL = "https://www.bing.com/news/search?q={q}&format=rss"


def search_gnews(queries: list[str]) -> list[dict]:
    """Google News RSS（2026-10-02 实测 200 OK，标准 RSS）→ 原始站点域名池。

    主通道：返回的每条带 <source url=原站>，直接给出"谁在报道这个领域"，
    比网页版搜索刮 HTML 稳定一个量级。查询按语言选 locale（中/英两套）。
    """
    hits: list[dict] = []
    for q in queries:
        lang = "en" if all(ord(c) < 128 for c in q) else "zh"
        hl, gl, ceid = _GNEWS_LOCALE[lang]
        xml_text = _http_text(_GNEWS_URL.format(
            q=urllib.parse.quote(q), hl=hl, gl=gl, ceid=ceid))
        if not xml_text:
            continue
        for title, s_url, s_name in _news_items(xml_text):
            hits.append({"title": title, "url": s_url, "snippet": s_name,
                         "channel": "gnews", "query": q})
    return hits


def search_bing_news(queries: list[str]) -> list[dict]:
    """Bing News RSS（format=rss，实测 200）——gnews 的降级备份通道。"""
    hits: list[dict] = []
    for q in queries:
        xml_text = _http_text(_BING_NEWS_URL.format(q=urllib.parse.quote(q)))
        if not xml_text:
            continue
        for title, s_url, s_name in _news_items(xml_text):
            hits.append({"title": title, "url": s_url, "snippet": s_name,
                         "channel": "bing_news", "query": q})
    return hits


def search_github(queries: list[str]) -> list[dict]:
    """GitHub 仓库搜索 + 机会语境 README 挖矿 + OPML xmlUrl 挖矿（awesome=富矿）。

    三类 hit：仓库本身 / README 语境行外链（证据带出处仓库名）/ OPML feed 直出。
    """
    hits: list[dict] = []
    mined = 0
    for q in queries:
        api = ("https://api.github.com/search/repositories?q="
               + urllib.parse.quote(q) + "&sort=stars&per_page=5")
        text = _http_text(api)
        if not text:
            continue
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            continue
        for it in data.get("items", []):
            full = it.get("full_name") or ""
            if not full:
                continue
            desc = (it.get("description") or "")[:200]
            hits.append({"title": full, "url": f"https://github.com/{full}",
                         "snippet": desc, "channel": "github", "query": q})
            # 清单仓库挖矿（限额防失控）
            if mined < README_MINE_CAP and re.search(
                    r"awesome|清单|列表|opml|feeds?", full + " " + desc, re.I):
                mined += 1
                branch = it.get("default_branch") or "main"
                raw = _http_text(
                    f"https://raw.githubusercontent.com/{full}/{branch}/README.md")
                if not raw:
                    continue
                # OPML 直出 feed（零反爬源目录；researcher 实测 awesome-rss-feeds 类
                # 仓库按分类组织 xmlUrl，抓来即可 probe）
                if "<opml" in raw[:2000].lower() or "xmlUrl=" in raw:
                    for m in list(_OPML_XMLURL_RE.finditer(raw))[:40]:
                        hits.append({"title": f"{full}·opml", "url": m.group(1),
                                     "snippet": "", "channel": "github_opml",
                                     "query": q})
                    continue
                # 机会语境行挖矿：只取语境行的外链（首轮实测：不过滤=徽章淹没机会）
                for line in raw.splitlines():
                    if not README_LINE_CTX_RE.search(line):
                        continue
                    for um in list(_URL_IN_TEXT_RE.finditer(line))[:3]:
                        u = um.group().rstrip(".,;)")
                        if "github.com" in u or "githubusercontent" in u:
                            continue
                        hits.append({"title": f"{full}·README", "url": u,
                                     "snippet": line.strip()[:160],
                                     "channel": "github_readme", "query": q})
    return hits


CHANNELS = {"gnews": search_gnews, "bing_news": search_bing_news,
            "bing": search_bing, "github": search_github}
# DDG 已弃用：2026-10-02 实测 html/lite 双双 202 反爬质询（open-news 同样置其末层）。


# ============ ③ domain：域名聚合层评分 + 三重过滤 ============
def extract_domains(hits: list[dict], existing_regs: set[str],
                    keywords: list[str],
                    skip_domains: set[str] | None = None) -> list[dict]:
    """hits → 候选域名（**聚合层评分**）。

    kw_hits = 该域名所有命中结果里领域词命中的条数；n_hits = 被引条数。
    排序键 (kw_hits, n_hits)——教育语境命中多的域名优先花 probe 预算。
    首轮实测教训：命中不能在单条 hit 层算——徽章域名被引次数高但命中 0，
    会在 DB 排序缺数据时（干跑）退化成字母序，probe 预算全喂垃圾。

    剔除三重：SCOUT_NOISE_RE 噪声域 / discovery.AD_BLACKLIST / 已登记注册域；
    注册域归并去重（chat.x.com 与 www.x.com 一个候选）。

    2026-10-06 日报质量轮：黑名单判定从「精确 d in skip」升级为
    discovery.in_ad_blacklist（注册域匹配，子域同罪）——chatgpt.yxflow.xyz
    曾以子域形态绕过 {"yxflow.xyz"} 精确集经本函数入池（id=1500 事故在
    record_candidate 侧已修，本函数是 scout 自有 upsert_candidate 直写路的
    唯一前置闸，同款洞必须同款堵）。caller 传入的 skip_domains 仍叠加生效。
    """
    skip = set(skip_domains) if skip_domains is not None else set()
    kws = [k.lower() for k in keywords if k.strip()]
    agg: dict[str, dict] = {}
    for h in hits:
        d = canonical_domain(h.get("url") or "")
        if (not d or d in skip or discovery.in_ad_blacklist(d)
                or SCOUT_NOISE_RE.search(d)):
            continue
        reg = registrable_domain(d)
        if not reg or reg in existing_regs:
            continue
        a = agg.setdefault(reg, {"domain": d, "n_hits": 0, "kw_hits": 0,
                                 "titles": [], "best_hit": h})
        a["n_hits"] += 1
        blob = f"{h.get('title') or ''} {h.get('snippet') or ''}".lower()
        if any(k in blob for k in kws):
            a["kw_hits"] += 1
            if len(a["titles"]) < 3:
                a["titles"].append((h.get("title") or "")[:60])
        if len(a["best_hit"].get("title") or "") < len(h.get("title") or ""):
            a["best_hit"] = h          # 证据链取信息量最大的那条
    out = []
    for a in agg.values():
        a["evidence_titles"] = a.pop("titles")
        out.append(a)
    out.sort(key=lambda a: (a["kw_hits"], a["n_hits"]), reverse=True)
    return out


def existing_registrable_domains(conn) -> set[str]:
    """t_source 已登记信源的注册域集合（含软删——复活的死源不再重复入池）。"""
    out: set[str] = set()
    for r in conn.execute("SELECT biz_url FROM t_source WHERE profile_id=?",
                          (PROFILE_DEFAULT,)):
        d = canonical_domain(r["biz_url"] or "")
        if d:
            out.add(registrable_domain(d))
    return out


# ============ ④ probe：feed 发现 + 样本评分 ============
def _probe_domain(domain: str, keywords: list[str]) -> dict:
    """域名 → 探测结果。任何一步失败都返回结构化结果不抛——证据收集尽力而为。

    relevance = 样本(标题+摘要)命中领域关键词的条目占比 0-1；
    freshness_days = 最新条目距今天数（无法判= None）。
    """
    out: dict = {"domain": domain, "feed_url": None, "source_type": None,
                 "relevance": None, "freshness_days": None, "sample": [],
                 "error": None}
    try:
        st, feed_url = discovery.probe_feed(domain)
    except Exception as exc:
        out["error"] = f"probe:{type(exc).__name__}"
        return out
    if not feed_url:
        out["error"] = "no_feed"
        # ADR 0018 目录页探测钩子：无 feed 的域名可能是导航目录站（「元信源」
        # ——发现器的发现器）。跨域优惠域名数≥20 且命中羊毛语境 → 标记
        # directory_page，交 run_scout 决定是否批量入池（元信源注册仍留人工）。
        import nav_directory as _nd
        home = f"https://{domain}/"
        html = _http_text(home)
        if html:
            hit = _nd.detect_directory_page(html, home)
            if hit:
                out["directory_page"] = hit
        return out
    out["feed_url"], out["source_type"] = feed_url, st
    text = _http_text(feed_url)
    if text is None:
        out["error"] = "feed_fetch_failed"
        return out
    items = fetcher.parse_feed(text, feed_url, max_items=20)
    out["sample"] = [it["title"] for it in items[:5] if it.get("title")]
    if not items:
        out["error"] = "feed_empty"
        return out
    kws = [k.lower() for k in keywords if k.strip()]
    hit_n = sum(1 for it in items
                if any(k in f"{it.get('title') or ''} {it.get('summary') or ''}".lower()
                       for k in kws))
    out["relevance"] = round(hit_n / len(items), 3)
    newest = _newest_pub(items)
    if newest:
        out["freshness_days"] = max(0, (datetime.now(timezone.utc) - newest).days)
    return out


_PUB_FORMATS = ("%a, %d %b %Y %H:%M:%S %z", "%a, %d %b %Y %H:%M:%S %Z",
                "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%d")


def _newest_pub(items: list[dict]) -> datetime | None:
    """样本条目里最新的发布时间（多格式解析，全失败返回 None 不炸）。"""
    import email.utils
    best: datetime | None = None
    for it in items:
        raw = (it.get("published") or "").strip()
        if not raw:
            continue
        dt = None
        for fmt in _PUB_FORMATS:
            try:
                dt = datetime.strptime(raw, fmt)
                break
            except ValueError:
                continue
        if dt is None:
            try:
                dt = email.utils.parsedate_to_datetime(raw)
            except Exception:
                continue
        if dt and dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        if dt and (best is None or dt > best):
            best = dt
    return best


# ============ ⑤ admit：候选落库（幂等，只入池不转正） ============
def _origin_append(prev: str | None, ev: dict) -> str:
    """origin JSON 证据链追加（尾部 12 条防膨胀；坏值重建不炸）。"""
    try:
        chain = json.loads(prev) if prev else []
        if not isinstance(chain, list):
            chain = []
    except (json.JSONDecodeError, TypeError):
        chain = []
    chain.append(ev)
    return json.dumps(chain[-12:], ensure_ascii=False)


def _evidence(hit: dict) -> dict:
    now = _NOW()
    return {"channel": hit.get("channel"), "query": hit.get("query"),
            "url": hit.get("url"), "title": (hit.get("title") or "")[:80], "at": now}


def upsert_candidate(conn, domain: str, hit: dict, keywords: list[str],
                     kw_hits: int = 0) -> bool:
    """写候选（幂等）。返回 True=首次入池。signal_hits=领域词聚合命中数。

    2026-10-06：本函数是 scout 直写 t_source_candidate 的路径（不经
    discovery.record_candidate 的黑名单闸），故在写入口补同一道
    in_ad_blacklist（注册域匹配）——提取层过滤（extract_domains）与写入层
    守卫双保险，任何新调用点都绕不过黑名单。
    """
    if discovery.in_ad_blacklist(domain):
        return False
    now = _NOW()
    row = conn.execute(
        "SELECT id, origin FROM t_source_candidate WHERE domain=?", (domain,)).fetchone()
    ev = _evidence(hit)
    if row:
        conn.execute(
            "UPDATE t_source_candidate SET discover_count=discover_count+1,"
            " signal_hits=signal_hits+?, last_seen=?, origin=? WHERE id=?",
            (kw_hits, now, _origin_append(row["origin"], ev), row["id"]))
        return False
    conn.execute(
        "INSERT INTO t_source_candidate"
        " (profile_id, domain, name, discover_count, signal_hits, relevance_score,"
        "  status, origin, first_seen, last_seen)"
        " VALUES (?,?,?,?,?,NULL,'pending',?,?,?)",
        (PROFILE_DEFAULT, domain, (hit.get("title") or domain)[:60],
         1, kw_hits, json.dumps([ev], ensure_ascii=False), now, now))
    return True


def save_probe(conn, domain: str, probe: dict) -> None:
    """探测结果回写候选行：relevance_score + feed 名 + origin 证据追加。"""
    row = conn.execute(
        "SELECT id, name, origin FROM t_source_candidate WHERE domain=?",
        (domain,)).fetchone()
    if not row:
        return
    ev = {"probe": {k: probe.get(k) for k in
                    ("feed_url", "source_type", "relevance", "freshness_days",
                     "sample", "error")},
          "at": _NOW()}
    if probe.get("directory_page"):
        # 目录页证据入链（只存判定摘要，不存 offer_links 全量防膨胀）
        dp = probe["directory_page"]
        ev["directory_page"] = {"external_domains": dp.get("external_domains"),
                                "entries": dp.get("entries"),
                                "sample": dp.get("sample")}
    new_name = row["name"]
    if probe.get("feed_url") and (not new_name or new_name == domain):
        new_name = ((probe.get("sample") or [domain])[0] or domain)[:60]
    conn.execute(
        "UPDATE t_source_candidate SET relevance_score=?, name=?, origin=? WHERE id=?",
        (probe.get("relevance") if probe.get("relevance") is not None
         and probe.get("relevance") > 0 else None,
         new_name, _origin_append(row["origin"], ev), row["id"]))


# ============ 主入口 ============
def run_scout(topic: str, keywords: list[str], conn=None,
              channels: dict | None = None, probe_limit: int = PROBE_CAP,
              do_probe: bool = True, write: bool = True) -> dict:
    """领域名词 → 搜索 → 去重 → 落库 → probe。返回全程可审计摘要。

    channels 供测试注入 mock；write=False 干跑（不落库，报告仍完整）。
    """
    conn = conn or db.get_connection()
    chans = channels or CHANNELS
    report: dict = {"topic": topic, "keywords": keywords, "queries": {},
                    "channel_errors": {}, "raw_hits": 0, "new_domains": [],
                    "registered": 0, "probed": [], "feeds_found": 0, "write": write}

    # ① seed
    queries = gen_queries(topic, keywords)
    report["queries"] = queries

    # ② search（通道级隔离）
    hits: list[dict] = []
    for name, fn in chans.items():
        try:
            got = fn(queries.get(name) or [])
            report["raw_hits"] += len(got)
            hits.extend(got)
        except Exception as exc:
            report["channel_errors"][name] = f"{type(exc).__name__}: {exc}"[:120]

    # ③ 域名聚合层评分 + 三重过滤
    regs = existing_registrable_domains(conn)
    cands = extract_domains(hits, regs, keywords)
    report["new_domains"] = [{"domain": c["domain"], "kw_hits": c["kw_hits"],
                              "n_hits": c["n_hits"]} for c in cands]

    # ⑤a 候选落库（probe 前先入池——probe 全灭证据链也在）
    if write:
        firsts = 0
        for c in cands:
            if upsert_candidate(conn, c["domain"], c["best_hit"], keywords,
                                kw_hits=c["kw_hits"]):
                firsts += 1
        conn.commit()
        report["registered"] = firsts

    # ④ probe（按候选自身的聚合证据排序——不依赖 DB，干跑同样正确花预算）
    if do_probe:
        report["directory_pages_found"] = 0
        report["directory_pool_new"] = 0
        for c in cands[:probe_limit]:
            p = _probe_domain(c["domain"], keywords)
            report["probed"].append(p)
            if p.get("feed_url"):
                report["feeds_found"] += 1
            dp = p.get("directory_page")
            if dp:
                # ADR 0018：probe 遇导航目录页 → 目录外链批量入候选池
                #（元信源本身仍只提示不自动注册——ADR 0015 只入池不转正不动）
                report["directory_pages_found"] += 1
                if write:
                    report["directory_pool_new"] += discovery.record_candidate_batch(
                        conn, dp.get("offer_links") or [],
                        origin={"via": "scout_directory_page", "domain": c["domain"]})
            if write:
                save_probe(conn, c["domain"], p)
        if write:
            conn.commit()
    return report


def render_report(r: dict) -> str:
    """人读版报告。"""
    lines = [f"# 信源侦察报告 · {r['topic']}", "",
             f"- 关键词：{', '.join(r['keywords'])}",
             "- 查询：" + " · ".join(f"{ch}:{len(qs)}" for ch, qs in r["queries"].items()),
             f"- 原始命中 {r['raw_hits']} → 新域名 {len(r['new_domains'])}"
             f" → 入池 {r['registered']} → probe {len(r['probed'])}"
             f" → 带 feed {r['feeds_found']}（落库={r['write']}）"]
    if r["channel_errors"]:
        lines.append("- 通道异常：" + "; ".join(
            f"{ch}: {e}" for ch, e in r["channel_errors"].items()))
    lines += ["", "## 新域名（按领域命中降序，前 12）", "",
              "| 域名 | 领域命中 | 被引 | 证据标题 |", "|---|---|---|---|"]
    for c in r["new_domains"][:12]:
        lines.append(f"| {c['domain']} | {c['kw_hits']} | {c['n_hits']} | — |")
    lines += ["", "## probe 结论（按相关性降序）", "",
              "| 域名 | feed | 类型 | 相关性 | 新鲜度(天) | 样本首条/败因 |",
              "|---|---|---|---|---|---|"]
    probed = sorted(r["probed"],
                    key=lambda p: (p.get("relevance") is not None,
                                   p.get("relevance") or 0), reverse=True)
    for p in probed[:15]:
        tail = (p.get("sample") or [p.get("error") or ""])[0][:42]
        feed_cell = "✅" if p.get("feed_url") else ("🧭目录页" if p.get("directory_page") else "—")
        lines.append(
            f"| {p['domain']} | {feed_cell}"
            f" | {p.get('source_type') or '—'}"
            f" | {p.get('relevance') if p.get('relevance') is not None else '—'}"
            f" | {p.get('freshness_days') if p.get('freshness_days') is not None else '—'}"
            f" | {tail} |")
    lines += ["", "下一步：`candidates list` 复核 → 有价值的"
              "`add-source --channel scout`（signal_only 起步）人工拍板。"
              "侦察只入池，不自动转正。"]
    return "\n".join(lines)


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="信源侦察（ADR 0015）：领域名词→自寻源")
    ap.add_argument("--topic", required=True, help="领域名词，如：教育信息差")
    ap.add_argument("--keywords", default="",
                    help="逗号分隔领域关键词（缺省=用 topic）")
    ap.add_argument("--probe-limit", type=int, default=PROBE_CAP)
    ap.add_argument("--no-probe", action="store_true", help="只搜索入池，不探测")
    ap.add_argument("--no-write", action="store_true", help="干跑，不落库")
    a = ap.parse_args()
    kws = [k for k in a.keywords.split(",") if k.strip()] or [a.topic]
    rep = run_scout(a.topic, kws, probe_limit=a.probe_limit,
                    do_probe=not a.no_probe, write=not a.no_write)
    print(render_report(rep))
