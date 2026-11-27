"""
info-gap-radar · 开放世界探索 ① 信源自举 + 反常检测 + 自动转正（discovery.py）

目标（从第一性原理打破封闭搜索空间）：
  系统不应只扫"用户登记的信源"，而应能从**自己抓到的东西**里长出新的信源——
  页面外链 → 候选域名池 → 信号词命中 + 相关性达标 → 自动转正进 t_source，
  实现"采集面自扩展"，不再依赖用户喂料。

模块职责：
  - record_candidate_batch : fetcher 每次 scan 后把跨域外链灌入候选池（信源自举）
  - detect_anomaly         : 扫描 t_raw_item 里第一次出现的域名 → 反常信号
  - evaluate_and_promote   : 自动转正评估（次数+信号词+相关性+SSRF+黑名单+可达性）
  - run_discovery          : pipeline 入口（scan 之后调用）

转正规则（用户已确认：自动转正 + 可审）：
  discover_count≥2 ∧ signal_hits≥1 ∧ relevance≥0.15 ∧ is_safe_host
  ∧ 非 AD_BLACKLIST ∧ probe_url 可达 → 入 t_source（channel_type='discovered',
  priority=7, frequency='daily'），每日上限 3 条，全量 t_audit_log 可回溯。
  候选池 status='seen' 表示已评估（无论转正与否不再重复处理）。

零依赖，纯 stdlib。
"""

from __future__ import annotations

import json
import re
import socket
import ssl
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

from db import DEFAULT_DB_PATH, get_connection, PROFILE_DEFAULT
import entity
from fetcher import is_safe_host
import guards          # L2 护栏：候选转正前也要过硬剔除（游戏/课程站不许成为常驻信源）
import score_core      # L1 评分：候选与主线提纯共用同一把可验证尺子

#: 返佣镜像/中转站/灰产域——**事实名单**：条目级第零闸（digest._gate_reject）
#: 与信源准入共用。入名条件（宪法纪律）：真库出示错例后才收，无错例只提形态不设防。
MIRROR_DOMAINS = {
    "yxflow.xyz",       # 返佣镜像站族（chatgpt.yxflow.xyz「GPT/Grok/Cloude国内镜像站」实证入池 id=1500）
    "edumailshop.com",  # edu 邮箱成品号售卖（nav.edumails.cn「邮箱推荐」类；宪法 deny：成品号）
    "edumail.vip",      # 同上
    # 2026-10-06 日报质量轮补录（真库实锤，radar_live.db 只读查询）：
    "laozhang.ai",      # LLM API 中转站博客（已误转正 t_source id=1023 ACTIVE/A，
                        # 09-28 起 77 条 raw 全是 API 充值/报错排障帖；其产 2 条 topic
                        # 1809/1810 均被判 admit=0 止损）。宪法「两不收」：先充值的
                        # 返点类不收。误杀回捞=revive/白名单（拉黑只挡增量）。
}

#: 巨头/统计/备案域——**只用于信源准入硬否决**（这些域不该被自动转正为常驻信源，
#: 防候选池被导航站扫描污染）。2026-10-06 体验式审查实锤：条目级闸若误用本表，
# 会把 news.qq.com/serpapi.github.io/zhuanlan.zhihu.com/cloudflare.com 上的
# 官方公告当返佣镜像杀掉（真库 2074/2091/1413/1420 等 8 条获救）——
# 巨头域在信源准入是"不该成为信源"，在条目层是"官方羊毛的正当出处"。
_GIANT_DOMAINS = {
    "google.com", "googleusercontent.com", "googlesyndication.com", "doubleclick.net",
    "baidu.com", "bdstatic.com", "qq.com", "weixin.qq.com", "weibo.com",
    "163.com", "sina.com.cn", "sohu.com", "toutiao.com", "zhihu.com", "douban.com",
    "taobao.com", "tmall.com", "jd.com", "bing.com", "yahoo.com",
    "facebook.com", "twitter.com", "x.com", "instagram.com", "youtube.com",
    "amazon.com", "amazonaws.com", "cloudflare.com", "cloudflareinsights.com",
    "w3.org", "whatwg.org", "mozilla.org", "github.io", "gitee.io",
    "cnzz.com", "umeng.com", "51.la", "tongji.baidu.com", "hm.baidu.com",
    "beian.miit.gov.cn", "icp.gov.cn", "beian.mps.gov.cn", "beian.gov.cn",
    "aliyuncs.com", "myqcloud.com",
}

#: 信源准入黑名单（原语义不变：自动转正硬否决 + 候选池拦截）。
AD_BLACKLIST = _GIANT_DOMAINS | MIRROR_DOMAINS

#: 发现窗口：detect_anomaly 只看最近 N 天的 raw_item
ANOMALY_WINDOW_DAYS = 7
#: 转正门槛
PROMOTE_MIN_DISCOVER = 2      # 至少被发现次数
PROMOTE_MIN_SIGNAL = 1        # 至少命中信号词数
PROMOTE_MIN_RELEVANCE = 0.15  # 与存量话题相关性下限
DAILY_PROMOTE_CAP = 3         # 每日转正上限（防污染）
CANDIDATE_ARCHIVE_DAYS = 30   # 30 天未转正自动 seen 归档

_PROBE_TIMEOUT = 8


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


# 域名规范化工具已上移到 db.py（数据层公共工具，避免与 entity 形成导入环）。
# 此处从 db 导入，保持 discovery.canonical_domain / discovery.registrable_domain 对外可用（backtest 依赖）。
from db import canonical_domain, registrable_domain


def in_ad_blacklist(domain: str) -> bool:
    """黑名单命中判定：精确域或其注册域（子域同罪）。

    2026-10-03 核验教训：原为精确匹配，chatgpt.yxflow.xyz 绕过 yxflow.xyz 条目
    经导航站扫描入池（t_source_candidate id=1500）。所有黑名单判定统一走本函数。
    """
    d = canonical_domain(domain or "")
    if not d:
        return False
    return d in AD_BLACKLIST or registrable_domain(d) in AD_BLACKLIST


def in_entry_killed(domain: str) -> bool:
    """条目级第零闸专用（digest._gate_reject）：只认真镜像/中转域。

    与 in_ad_blacklist 分表的原因：巨头域（qq.com/zhihu.com/github.io/
    cloudflare.com…）在信源准入是"不该被自动转正为信源"，在条目层却是
    "官方羊毛的正当出处"——一张表两套语义会把腾讯新闻稿/SerpApi 官方页
    当返佣镜像误杀（2026-10-06 体验式审查判决：修复方向反了，当日纠偏）。
    """
    d = canonical_domain(domain or "")
    if not d:
        return False
    return d in MIRROR_DOMAINS or registrable_domain(d) in MIRROR_DOMAINS


def _existing_source_domains(conn) -> set[str]:
    """t_source 中已登记的域名集合（含手动哨兵，如 manual:// 无域名则跳过）。"""
    out: set[str] = set()
    for r in conn.execute(
        "SELECT biz_url FROM t_source WHERE profile_id=? AND deleted=0",
        (PROFILE_DEFAULT,),
    ):
        d = canonical_domain(r["biz_url"])
        if d:
            out.add(d)
    return out


def _existing_source_regs(conn) -> set[str]:
    """t_source 中已登记的注册域集合（子域归并去重用）。"""
    regs: set[str] = set()
    for d in _existing_source_domains(conn):
        regs.add(registrable_domain(d))
    return regs


def _domain_to_url(domain: str) -> str:
    return "https://" + domain


def _signal_hits(text: str | None) -> int:
    """统计文本命中福利信号词的次数（复用 entity._SIGNAL_WORDS）。"""
    if not text:
        return 0
    return sum(1 for w in entity._SIGNAL_WORDS if w in text)


def extract_external_links(raw_item: dict) -> list[str]:
    """从 raw_item（raw_content/url）提取站外链接（备用：正文为完整 HTML 时用）。"""
    urls: list[str] = []
    for key in ("url", "raw_content"):
        v = raw_item.get(key)
        if not v:
            continue
        for m in re.finditer(r"https?://[^\s\"'<>()\[\]]+", v):
            urls.append(m.group())
    return urls


def record_candidate(conn, url_or_domain: str, origin: dict | None = None,
                     name: str | None = None, _src_regs: set[str] | None = None) -> bool:
    """写入/累加一个候选信源。返回 True 表示首次记录（新候选）。

    注意：反常信号（t_anomaly_signal）只由 detect_anomaly 产生（raw_item 自己的
    域名首次出现）——外链候选是"潜在信源"，不是"反常平台"，写进去会污染
    反常信号表（大量 CDN/登录/备案站噪音，且会让 digest 误报"312 个新平台"）。

    子域归并：候选注册域与存量信源注册域相同（如 minimaxi.com vs
    platform.minimaxi.com）→ 视为已有，不再入候选池。
    """
    domain = canonical_domain(url_or_domain)
    if not domain:
        return False
    if _src_regs is None:
        _src_regs = _existing_source_regs(conn)
    reg = registrable_domain(domain)
    if reg in _src_regs or in_ad_blacklist(domain):
        return False
    now = _now_iso()
    hits = _signal_hits(name)
    # 候选池内同注册域归并：找到已有候选（domain 相同或注册域相同）则累加
    row = conn.execute(
        "SELECT id, origin, name, domain FROM t_source_candidate WHERE domain=?",
        (domain,),
    ).fetchone()
    if not row:
        # 注册域归并：chat.deepseek.com 与 api.deepseek.com 视为同一候选
        for r2 in conn.execute(
            "SELECT id, domain, origin, name FROM t_source_candidate"
        ):
            if registrable_domain(r2["domain"]) == reg:
                row = r2
                break
    if row:
        # 累加发现次数与信号命中；补 name；保留注册域主入口（最小域名优先）
        origins = []
        try:
            origins = json.loads(row["origin"] or "[]")
        except (json.JSONDecodeError, TypeError):
            origins = []
        # 容错：历史/异常写入可能是 dict（非 list），统一转 list
        if not isinstance(origins, list):
            origins = [origins] if isinstance(origins, dict) else []
        if origin:
            origins.append(origin)
        conn.execute(
            """
            UPDATE t_source_candidate
               SET discover_count = discover_count + 1,
                   signal_hits = signal_hits + ?,
                   name = COALESCE(NULLIF(name, ''), ?),
                   origin = ?, last_seen = ?
             WHERE id = ?
            """,
            (hits, name, json.dumps(origins[-30:], ensure_ascii=False), now, row["id"]),
        )
        return False
    conn.execute(
        """
        INSERT INTO t_source_candidate
          (profile_id, domain, name, discover_count, signal_hits, relevance_score,
           status, origin, first_seen, last_seen)
        VALUES (?,?,?,1,?,0,'pending',?,?,?)
        """,
        (PROFILE_DEFAULT, domain, (name or "")[:120], hits,
         json.dumps([origin] if origin else [], ensure_ascii=False), now, now),
    )
    return True


def record_candidate_batch(conn, urls: list, origin: dict | None = None) -> int:
    """批量灌入外链 → 候选池。返回新增候选数。

    元素支持两种形态（兼容）：
      - str        : 纯 URL（无锚文本 → 信号词无从命中，转正门槛难达）
      - dict       : {"title": 锚文本, "url": URL}（fetcher 钩子真实形态，标题供信号词命中）
    """
    new_count = 0
    seen: set[str] = set()
    src_regs = _existing_source_regs(conn)  # 一次性预加载，避免每域名查一次
    for u in urls:
        if isinstance(u, dict):
            title, u = u.get("title"), u.get("url")
        else:
            title = None
        d = canonical_domain(u)
        if not d or d in seen:
            continue
        seen.add(d)
        if record_candidate(conn, d, origin=origin, name=title, _src_regs=src_regs):
            new_count += 1
    conn.commit()
    return new_count


def detect_anomaly(conn) -> list[dict]:
    """扫描最近 ANOMALY_WINDOW_DAYS 天的 raw_item，找第一次出现的域名 → t_anomaly_signal。

    与 record_candidate 的差异：record_candidate 记录的是"抓取页面的外链"（潜在信源），
    本函数记录的是"raw_item 自己的 URL 域名"（已在信源清单外的出现）。
    两者互补：一个看外链，一个看条目。按注册域归并（子域不算新域名）。
    """
    known = _existing_source_domains(conn)
    known_cand = {r["domain"] for r in conn.execute("SELECT domain FROM t_source_candidate")}
    known.update(known_cand)
    known_regs = {registrable_domain(d) for d in known}
    since = (datetime.now(timezone.utc) - timedelta(days=ANOMALY_WINDOW_DAYS)).strftime(
        "%Y-%m-%dT%H:%M:%S.%fZ"
    )
    rows = conn.execute(
        """
        SELECT id, title, url, source_id FROM t_raw_item
        WHERE profile_id=? AND url IS NOT NULL AND url != '' AND fetched_at > ?
        ORDER BY id DESC LIMIT 300
        """,
        (PROFILE_DEFAULT, since),
    ).fetchall()
    found: list[dict] = []
    for r in rows:
        d = canonical_domain(r["url"])
        if not d:
            continue
        reg = registrable_domain(d)
        if reg in known_regs:
            continue
        known_regs.add(reg)
        exists = conn.execute(
            "SELECT id FROM t_anomaly_signal WHERE profile_id=? AND signal_type='domain' AND signal_value=?",
            (PROFILE_DEFAULT, d),
        ).fetchone()
        if exists:
            conn.execute(
                "UPDATE t_anomaly_signal SET discover_count=discover_count+1 WHERE id=?",
                (exists["id"],),
            )
        else:
            conn.execute(
                """
                INSERT INTO t_anomaly_signal
                  (profile_id, signal_type, signal_value, first_seen_in, discover_count, status)
                VALUES (?, 'domain', ?, ?, 1, 'new')
                """,
                (PROFILE_DEFAULT, d, (r["title"] or d)[:200]),
            )
            found.append({"domain": d, "first_seen_in": (r["title"] or d)[:100]})
    conn.commit()
    return found


#: 常见 feed 路径（首页 <link rel=alternate> 未声明时的兜底盲试）。
#  刻意只留 5 条最高命中率的：现代站点有 feed 基本都会在首页声明，
#  盲试是兜底而非主力——每条 8s 超时，路径越多转正越慢（daily_cap=3 时最坏 ~2min）。
_FEED_PATHS = ("/feed", "/rss.xml", "/atom.xml", "/index.xml", "/feed.xml")
_FEED_LINK_RE = re.compile(
    r"""<link[^>]+type=["']application/(?:rss|atom)\+xml["'][^>]*>""", re.I)
_HREF_RE = re.compile(r"""href=["']([^"']+)["']""", re.I)


def _fetch_text(url: str, limit: int = 200_000) -> str | None:
    """安全 GET 一段文本（用于 feed 探测）。抓取失败返回 None；非法目标抛 ValueError。

    SSRF 三重校验（2026-09-26 commit 闸）：scheme 白名单 + 目标主机/解析 IP
    边界（is_safe_host，拒私网/回环/链路本地/保留/组播地址）——raise 式守卫
    （与 fetcher._fetch 同形，静态可审计）。"""
    u = urllib.parse.urlparse(url or "")
    if u.scheme not in ("http", "https") or not u.hostname:
        raise ValueError(f"非 http(s) 协议或无主机，拒绝探测: {url!r}")
    if not is_safe_host(url):
        raise ValueError(f"SSRF 拦截：目标域名解析到非公网地址: {url!r}")
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    try:
        req = urllib.request.Request(
            url, headers={"User-Agent": "info-gap-radar/discovery"}, method="GET")
        with urllib.request.urlopen(req, timeout=_PROBE_TIMEOUT, context=ctx) as resp:
            if resp.status != 200:
                return None
            return resp.read(limit).decode("utf-8", "ignore")
    except Exception:
        return None


def _classify_feed(text: str) -> str | None:
    """判定一段文本是否为可用 feed，返回 'ATOM'/'RSS'，否则 None。

    要求既有根标签也有条目标签——只有壳没条目的 feed 抓来是空的（等于死源）。
    """
    if not text:
        return None
    head = text[:4000].lower()
    body = text.lower()
    if "<feed" in head and "<entry" in body:
        return "ATOM"
    if ("<rss" in head or "<rdf" in head or "<channel" in head) and "<item" in body:
        return "RSS"
    return None


def probe_feed(domain: str) -> tuple[str | None, str | None]:
    """探测候选域名是否有**可用的** RSS/Atom feed。返回 (source_type, feed_url)。

    为什么这是转正的必要条件（有实证）：_promote 原先硬编码 source_type='HTML_LIST'，
    而本环境下 HTML_LIST 整类 0 产出——历史自动转正的 2 个源全部沦为死源并被 PAUSE。
    也就是说"转正"这个自动化动作过去只在批量制造负债。改为「先证明能抓到东西，
    再放它进生产」：探到 feed 才转正，探不到就归档，理由入审计。
    这正是 Karpathy 的 Verifiability——自动化只做可验证的事。
    """
    base = _domain_to_url(domain)

    def _safe_fetch(u: str) -> str | None:
        # 守卫拒绝（非法 scheme/私网地址）按「抓不到」处理，行为与旧版 return None 等价
        try:
            return _fetch_text(u)
        except ValueError:
            return None

    # ① 首页声明的 alternate feed（最标准、最准）
    home = _safe_fetch(base)
    if home:
        for tag in _FEED_LINK_RE.findall(home):
            m = _HREF_RE.search(tag)
            if not m:
                continue
            href = urllib.parse.urljoin(base, m.group(1).strip())
            st = _classify_feed(_safe_fetch(href) or "")
            if st:
                return st, href
    # ② 兜底：盲试常见路径
    for path in _FEED_PATHS:
        href = urllib.parse.urljoin(base, path)
        st = _classify_feed(_safe_fetch(href) or "")
        if st:
            return st, href
    return None, None


def probe_url(domain: str) -> bool:
    """转正前探测：域名解析安全 + HTTP(s) 可达（HEAD，失败回退 GET）。

    SSRF 三重校验（2026-09-26 commit 闸）：scheme 白名单 + is_safe_host IP 边界，
    raise 式守卫与 fetcher._fetch 同形。"""
    url = _domain_to_url(domain)
    u = urllib.parse.urlparse(url or "")
    if u.scheme not in ("http", "https") or not u.hostname:
        raise ValueError(f"非 http(s) 协议或无主机，拒绝探测: {url!r}")
    if not is_safe_host(url):
        raise ValueError(f"SSRF 拦截：目标域名解析到非公网地址: {url!r}")
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    for method in ("HEAD", "GET"):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "info-gap-radar/discovery"},
                                         method=method)
            with urllib.request.urlopen(req, timeout=_PROBE_TIMEOUT, context=ctx) as resp:
                return 200 <= resp.status < 500
        except Exception:
            continue
    return False


def _ensure_name(conn, cand: dict) -> str:
    """候选 name 为空时，用 t_raw_item 中该域名条目的标题补齐（供相关性计算）。"""
    if cand.get("name"):
        return cand["name"]
    row = conn.execute(
        "SELECT title FROM t_raw_item WHERE url LIKE ? LIMIT 1",
        (f"%{cand['domain']}%",),
    ).fetchone()
    name = (row["title"] if row else cand["domain"])[:120]
    conn.execute("UPDATE t_source_candidate SET name=? WHERE id=?", (name, cand["id"]))
    return name


def _relevance_score(conn, name: str) -> float:
    """候选（名称）与存量话题签名的最大 token 覆盖率（0-1）。"""
    toks = entity.tokenize(name)
    if not toks:
        return 0.0
    best = 0.0
    for tid, t_toks in entity.build_topic_index(conn).items():
        cov = entity._coverage(toks, t_toks)
        if cov > best:
            best = cov
    return round(best, 3)


def _promote(conn, cand: dict, name: str,
             source_type: str = "RSS", feed_url: str | None = None) -> None:
    """转正：入 t_source（channel_type='discovered'）+ 状态更新 + 审计。

    source_type / feed_url 来自 probe_feed 的**实证**结果——不再硬编码
    HTML_LIST（该类型在本环境 0 产出，等于制造死源）。
    """
    url = feed_url or _domain_to_url(cand["domain"])
    conn.execute(
        """
        INSERT INTO t_source
          (profile_id, name, biz_url, source_type, circle_code, category_code,
           frequency, crawl_interval_minutes, priority, keyword_filter,
           channel_type, extra_config)
        VALUES (?,?,?, ?, 'general', 'discovered',
                'daily', 240, 7, ?, 'discovered', ?)
        """,
        (
            PROFILE_DEFAULT,
            # 2026-09-25 修复：源名用域名（可读名用 _ensure_name 的标题会产出
            # "源名=某条新闻标题"的垃圾行，如 756/811）；标题仅存 extra_config 留证。
            f"discovered·{cand['domain']}"[:120],
            url,
            source_type,
            _signal_hits(name),
            json.dumps({"notes": f"自动转正候选 #{cand['id']}（发现名：{name[:80]}）",
                        "origin": cand["origin"],
                        "feed_probed": bool(feed_url), "domain": cand["domain"]},
                       ensure_ascii=False),
        ),
    )
    conn.execute(
        "UPDATE t_source_candidate SET status='promoted' WHERE id=?",
        (cand["id"],),
    )
    conn.execute(
        """
        INSERT INTO t_audit_log (profile_id, actor, action, target_type, target_id, detail)
        VALUES (?, 'system', 'candidate_promote', 'source', ?, ?)
        """,
        (
            PROFILE_DEFAULT,
            str(cand["id"]),
            json.dumps({"domain": cand["domain"], "discover_count": cand["discover_count"],
                        "signal_hits": cand["signal_hits"], "relevance": cand["relevance_score"]},
                       ensure_ascii=False),
        ),
    )
    # 反常信号同步 promoted
    conn.execute(
        "UPDATE t_anomaly_signal SET status='promoted' WHERE signal_value=? AND signal_type='domain'",
        (cand["domain"],),
    )


def candidate_gate(name: str) -> tuple[bool, str, int]:
    """L4 转正闸门：候选成为**常驻信源**前，过与主线提纯完全相同的护栏 + 评分。

    为什么必须有这道门（真实漏洞）：自动转正只看 discover_count / signal_hits /
    relevance，一个课程站或游戏站只要被外链两次就能变成常驻信源，此后每天持续
    灌垃圾——而用户已明确「游戏和课程都不要」。提纯层的硬剔除只能事后逐条沉底，
    治不了源头。这里把 L2 护栏 + L1 评分前移到入口。

    纯函数（无 DB 依赖），便于回归测试逐例锁定。返回 (是否放行, 原因, 候选得分)。
    """
    ctx = guards.ItemCtx(title=name, sname=name, cat_id=None, is_new=True)
    guards.run_guards(ctx, [])   # known 传空：已知基线针对条目，不针对信源
    if ctx.drop:
        return False, ctx.drop_reason or "hard_drop", 0
    sc = score_core.score_candidate(name, name, is_welfare=ctx.is_welfare)
    if sc < score_core.CANDIDATE_MIN_SCORE:
        return False, f"low_score:{sc}<{score_core.CANDIDATE_MIN_SCORE}", sc
    return True, "", sc


def evaluate_and_promote(conn, daily_cap: int = DAILY_PROMOTE_CAP) -> dict:
    """自动转正评估（计划 §5）。返回统计。"""
    stats = {"checked": 0, "promoted": 0, "skipped": 0, "seen": 0,
             "gated": 0, "no_feed": 0}
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    promoted_today = conn.execute(
        """
        SELECT COUNT(*) n FROM t_audit_log
        WHERE actor='system' AND action='candidate_promote' AND created_at LIKE ?
        """,
        (today + "%",),
    ).fetchone()["n"]

    # 30 天未转正归档
    conn.execute(
        """
        UPDATE t_source_candidate SET status='seen'
        WHERE status='pending' AND last_seen < ?
        """,
        ((datetime.now(timezone.utc) - timedelta(days=CANDIDATE_ARCHIVE_DAYS)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),),
    )

    cands = conn.execute(
        "SELECT * FROM t_source_candidate WHERE status='pending' AND discover_count>=? ORDER BY discover_count DESC, signal_hits DESC",
        (PROMOTE_MIN_DISCOVER,),
    ).fetchall()
    src_regs = _existing_source_regs(conn)
    for c in cands:
        if stats["promoted"] + promoted_today >= daily_cap:
            break  # 每日上限
        stats["checked"] += 1
        c = dict(c)
        # 注册域防重：存量信源已有同注册域 → 视为已覆盖，不再转正
        if registrable_domain(c["domain"]) in src_regs:
            stats["skipped"] += 1
            conn.execute("UPDATE t_source_candidate SET status='seen' WHERE id=?", (c["id"],))
            continue
        name = _ensure_name(conn, c)
        # 信号词门槛
        if c["signal_hits"] < PROMOTE_MIN_SIGNAL:
            c["signal_hits"] = _signal_hits(name)
            if c["signal_hits"] < PROMOTE_MIN_SIGNAL:
                stats["skipped"] += 1
                conn.execute("UPDATE t_source_candidate SET status='seen' WHERE id=?", (c["id"],))
                continue
        # L4 闸门：护栏硬剔除 + L1 同尺子评分（拦住课程/游戏/噪声站变成常驻信源）
        ok, why, cand_score = candidate_gate(name)
        if not ok:
            stats["skipped"] += 1
            stats["gated"] += 1
            conn.execute("UPDATE t_source_candidate SET status='seen' WHERE id=?", (c["id"],))
            conn.execute(
                """
                INSERT INTO t_audit_log (profile_id, actor, action, target_type, target_id, detail)
                VALUES (?, 'system', 'candidate_gated', 'source_candidate', ?, ?)
                """,
                (PROFILE_DEFAULT, str(c["id"]),
                 json.dumps({"domain": c["domain"], "name": name[:80],
                             "reason": why, "score": cand_score}, ensure_ascii=False)),
            )
            print(f"  [discovery] 闸门拦截候选 #{c['id']}: {c['domain']} ({why})")
            continue
        # 相关性（算一次并缓存）
        rel = c["relevance_score"] or _relevance_score(conn, name)
        conn.execute("UPDATE t_source_candidate SET relevance_score=? WHERE id=?", (rel, c["id"]))
        c["relevance_score"] = rel  # 同步到内存 dict，供 _promote 审计用
        if rel < PROMOTE_MIN_RELEVANCE:
            stats["skipped"] += 1
            conn.execute("UPDATE t_source_candidate SET status='seen' WHERE id=?", (c["id"],))
            continue
        # 安全与黑名单
        if in_ad_blacklist(c["domain"]) or not is_safe_host(_domain_to_url(c["domain"])):
            stats["skipped"] += 1
            conn.execute("UPDATE t_source_candidate SET status='seen' WHERE id=?", (c["id"],))
            continue
        # 可达性（守卫拒绝 = 不可达，含非法 scheme/私网地址 SSRF 拦截）
        try:
            reachable = probe_url(c["domain"])
        except ValueError:
            reachable = False
        if not reachable:
            stats["skipped"] += 1
            conn.execute("UPDATE t_source_candidate SET status='seen' WHERE id=?", (c["id"],))
            continue
        # 可抓性（实证）：探到可用 RSS/Atom feed 才转正。探不到就归档——
        # 否则转正出来的必是 HTML_LIST 死源（本环境该类型 0 产出，有史可证）。
        st, feed_url = probe_feed(c["domain"])
        if not st:
            stats["skipped"] += 1
            stats["no_feed"] += 1
            conn.execute("UPDATE t_source_candidate SET status='seen' WHERE id=?", (c["id"],))
            conn.execute(
                """
                INSERT INTO t_audit_log (profile_id, actor, action, target_type, target_id, detail)
                VALUES (?, 'system', 'candidate_no_feed', 'source_candidate', ?, ?)
                """,
                (PROFILE_DEFAULT, str(c["id"]),
                 json.dumps({"domain": c["domain"], "name": name[:80],
                             "reason": "no usable rss/atom feed"}, ensure_ascii=False)),
            )
            print(f"  [discovery] 无可用 feed，归档候选 #{c['id']}: {c['domain']}")
            continue
        _promote(conn, c, name, source_type=st, feed_url=feed_url)
        stats["promoted"] += 1
        print(f"  [discovery] 转正候选 #{c['id']}: {c['domain']} → {st} {feed_url} "
              f"(discover={c['discover_count']}, signal={c['signal_hits']}, rel={rel}, score={cand_score})")
    stats["seen"] = conn.execute(
        "SELECT COUNT(*) n FROM t_source_candidate WHERE status='seen'"
    ).fetchone()["n"]
    conn.commit()
    return stats


def run_discovery(conn) -> dict:
    """pipeline 入口：反常检测 + 自动转正评估。返回统计。"""
    anomalies = detect_anomaly(conn)
    stats = evaluate_and_promote(conn)
    stats["anomalies"] = len(anomalies)
    if anomalies:
        print(f"  [discovery] 反常信号 {len(anomalies)} 个新域名: "
              + ", ".join(a["domain"] for a in anomalies[:8]))
    return stats


def manual_promote(conn, candidate_id: int) -> dict:
    """人工转正（可审）：绕过自动门槛直接入 t_source。"""
    c = conn.execute(
        "SELECT * FROM t_source_candidate WHERE id=?",
        (candidate_id,),
    ).fetchone()
    if not c:
        raise ValueError(f"候选不存在: {candidate_id}")
    c = dict(c)
    if c["status"] == "promoted":
        return {"id": candidate_id, "status": "already_promoted"}
    name = _ensure_name(conn, c)
    _promote(conn, c, name)
    conn.execute(
        """
        INSERT INTO t_audit_log (profile_id, actor, action, target_type, target_id, detail)
        VALUES (?, 'user', 'candidate_manual_promote', 'source_candidate', ?, ?)
        """,
        (PROFILE_DEFAULT, str(candidate_id),
         json.dumps({"domain": c["domain"]}, ensure_ascii=False)),
    )
    conn.commit()
    return {"id": candidate_id, "domain": c["domain"], "status": "promoted"}


def manual_reject(conn, candidate_id: int) -> dict:
    """人工否决：状态置 rejected（不再参与自动转正）。"""
    cur = conn.execute(
        "UPDATE t_source_candidate SET status='rejected' WHERE id=? AND status != 'promoted'",
        (candidate_id,),
    )
    if cur.rowcount == 0:
        raise ValueError(f"候选不存在或已转正: {candidate_id}")
    c = conn.execute("SELECT domain FROM t_source_candidate WHERE id=?", (candidate_id,)).fetchone()
    conn.execute(
        """
        INSERT INTO t_audit_log (profile_id, actor, action, target_type, target_id, detail)
        VALUES (?, 'user', 'candidate_reject', 'source_candidate', ?, ?)
        """,
        (PROFILE_DEFAULT, str(candidate_id),
         json.dumps({"domain": c["domain"] if c else None}, ensure_ascii=False)),
    )
    conn.commit()
    return {"id": candidate_id, "status": "rejected"}


def main():
    conn = get_connection()
    try:
        s = run_discovery(conn)
        print(f"[discovery] 反常 {s['anomalies']} | 评估 {s['checked']} | 转正 {s['promoted']} | 跳过 {s['skipped']}")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
