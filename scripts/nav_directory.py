"""
info-gap-radar · 导航站目录抽取器（nav_directory.py）——「导航即信源」通道（ADR 0018）

解决什么（2026-10-03 用户定调）：
  每次扩源都是用户自己找数据源。优惠导航站（学生优惠/羊毛导航类目录站）是
  「发现器的发现器」——一个站就把几十上百个优惠官方入口组织好了。本模块把
  「吃掉一个导航站」变成引擎常备动作：给一个导航站 URL，抽出 [条目名, 详情页
  URL, 分类, 站外优惠域名]，经既有候选池闸门入池（只入池不转正，ADR 0015），
  之后走 ADR 0008 试抓 → 人工复核转正的既有流程。

泛化设计（不写死任何站点）：
  依据 2026-10-03 对 nav.edumails.cn（WordPress + WebStack 系导航主题）实测，
  该形态的模板模式在中文导航站生态广泛复用：
    条目卡   = <a href="站内详情页" data-url="站外优惠直链" title="条目名">
    分类标题 = <h4 class~"tab-title|ax-header">分类名</h4>（后跟该组卡片）
    详情页主链 = <div class~"site-go"><a href="站外直链" title="条目名">
  解析以 data-url / site-go 主链接为唯一抽取点——**绝不盲抓全页外链**：
  详情页侧栏「相关推荐」会混入广告店铺外链（实测 nav.edumails.cn 详情页含
  edumailshop.com 广告），盲抓会把成品号店铺灌进候选池。

纪律：
  - 抓取一律走 fetcher.fetch_http（scheme 白名单 + is_safe_host 解析级 SSRF
    拦截 + 同域节流，Mimosa 已审计唯一入口）；本模块零裸 urlopen
  - 候选入池走 discovery.record_candidate（AD_BLACKLIST / 已登记注册域归并 /
    候选池内注册域归并三重闸），origin 证据链带 导航站域名+分类+详情页URL
  - 只入池不转正；站名级风险条目（成品号/账号售卖类）在 parse 层即剔除
  - 测试零网络：parse/detect 纯函数吃 HTML 字符串；fetch 可 monkeypatch

零依赖：仅标准库（html.parser / re / urllib）。
"""
from __future__ import annotations

import argparse
import json
import re
import urllib.parse
from html import unescape as _html_unescape
from html.parser import HTMLParser

import db
import discovery
import fetcher
from db import canonical_domain, get_connection

# ---- 羊毛/优惠语境词（目录页判定用；泛化词表，不针对单一站点）----
WOOL_CONTEXT_RE = re.compile(
    r"免费|优惠|折扣|学生|教育|羊毛|福利|额度|限免|白嫖|薅|edu|student|"
    r"free|discount|deal|offer|promo|coupon|voucher", re.I)

# ---- 条目名级风险模式（通用：成品号/账号售卖类，parse 层即剔除）----
# 2026-10-03 实测 nav.edumails.cn「邮箱推荐」分类 4 条均为 edu 邮箱成品号店铺
# （高端xx大学edu邮箱【镇店之宝N号】→ edumail.vip / edumailshop.com）。这类
# 条目不是优惠信息源，是灰产商品页，混进候选池会污染转正闸。
RISK_NAME_RE = re.compile(
    r"成品号|镇店之宝|edu\s*(教育)?邮箱|教育邮箱|邮箱.{0,8}(出售|售卖|代注)|"
    r"(出售|售卖|批发).{0,8}邮箱|账号批发|卡密", re.I)

# ---- fetch 纪律 ----
NAV_UA = "info-gap-radar-navdir/1.0 (+directory source discovery)"
_MAX_HTML_BYTES = 2_000_000  # 与 fetcher.fetch_http 内部上限一致（双保险声明用）


def fetch_page(url: str) -> str:
    """安全抓取一个导航页 HTML。

    SSRF 卫生全部委托 fetcher.fetch_http：仅 http/https（fetcher.py:176 scheme
    白名单）+ is_safe_host 拒绝解析到内网/环回/链路本地/保留地址的目标
    （fetcher.py:178）+ 2MB 上限。非 200 抛 RuntimeError。
    """
    text, _enc, status = fetcher.fetch_http(url, user_agent=NAV_UA, retries=0)
    if status != 200:
        raise RuntimeError(f"导航页抓取非 200: {status} {url}")
    return text


class _NavCardParser(HTMLParser):
    """WebStack/OneNav 系导航主题通用卡片解析（见模块头泛化依据）。

    产出条目：
      name        条目名（<a title> 优先，锚文本兜底）
      detail_url  站内详情页 URL（绝对化）
      offer_url   站外优惠直链（data-url / site-go 主链，已 unescape + 过滤）
      category    所属分类（最近一个分类标题的文本；调用方可整体覆盖）
    """

    def __init__(self, base_url: str, category_override: str | None = None):
        super().__init__(convert_charrefs=True)
        self.base = base_url
        self.category_override = category_override
        self.entries: list[dict] = []
        self.category: str | None = None      # 最近分类标题文本
        self._cap_text: str | None = None     # 分类标题收集缓冲
        self._cap_depth = 0
        self._in_site_go = False              # 详情页 site-go 主链模式

    # -- 工具 --
    @staticmethod
    def _classes(d: dict) -> list[str]:
        return ((d.get("class") or "")).split()

    def _abs(self, href: str) -> str:
        return urllib.parse.urljoin(self.base, href.strip())

    def _accept_offer(self, raw: str) -> str | None:
        """优惠直链清洗：unescape → 仅 http(s) → 拒 IP 字面量/localhost（SSRF 卫生
        第一道：字符串级；DNS 解析级由 fetch 层 is_safe_host 兜住）。脏值如实
        跳过不猜测性修复（实测本站存在 'ttps://...' 缺 h 脏数据）。"""
        u = _html_unescape(raw or "").strip()
        if not u.lower().startswith(("http://", "https://")):
            return None
        if canonical_domain(u) is None:   # 拒 IP 直连 / localhost / 无主机
            return None
        return u

    # -- 解析 --
    def handle_starttag(self, tag, attrs):
        d = dict(attrs)
        cls = self._classes(d)
        # ① 分类标题：<h2-h4 class~(tab-title|ax-header|panel-title)>
        if tag in ("h2", "h3", "h4") and any(
                c in ("tab-title", "ax-header", "panel-title", "cat-title") for c in cls):
            self._cap_text = ""
            self._cap_depth = 1
            return
        if self._cap_depth:
            self._cap_depth += 1  # 标题内的 <i> 等子元素
            return
        # ② 详情页 site-go 容器
        if tag == "div" and "site-go" in cls:
            self._in_site_go = True
            return
        # ③ 条目卡：<a data-url=...>（列表页形态）
        if tag == "a":
            offer = d.get("data-url")
            if offer:
                self._flush_entry(offer_raw=offer, detail=d.get("href"),
                                  name=d.get("title"))
                return
            # 详情页 site-go 主链形态：<a href=站外直链 title=条目名>
            if self._in_site_go and d.get("href"):
                self._flush_entry(offer_raw=d["href"], detail=None,
                                  name=d.get("title"))
                return

    def handle_endtag(self, tag):
        if self._cap_depth:
            if tag in ("h2", "h3", "h4"):
                cap = re.sub(r"\s+", " ", self._cap_text or "").strip()
                if cap:
                    self.category = cap
                self._cap_text, self._cap_depth = None, 0
            else:
                self._cap_depth -= 1
            return
        if tag == "div" and self._in_site_go:
            self._in_site_go = False
            return

    def handle_data(self, data):
        if self._cap_text is not None:
            self._cap_text += data

    # -- 条目落账 --
    def _flush_entry(self, offer_raw: str, detail: str | None,
                     name: str | None) -> None:
        offer = self._accept_offer(offer_raw)
        if not offer:
            return
        # 站外直链与宿主同域 → 不是优惠外链（导航站偶尔把 data-url 指回自己）
        try:
            if urllib.parse.urlparse(offer).hostname == urllib.parse.urlparse(self.base).hostname:
                return
        except ValueError:
            return
        title = re.sub(r"\s+", " ", (name or anchor or "").strip())
        self.entries.append({
            "name": title,
            "detail_url": self._abs(detail) if detail else self.base,
            "offer_url": offer,
            "category": self.category_override or self.category or "",
        })


def parse_nav_directory(html: str, base_url: str,
                        category: str | None = None) -> list[dict]:
    """导航页 HTML → [条目]（去重：同一 offer_url 只留一条，先到先得）。"""
    p = _NavCardParser(base_url, category_override=category)
    try:
        p.feed(html)
        p.close()
    except Exception:
        pass  # 坏 HTML 尽力而为：已解析出的条目仍有效
    seen: set[str] = set()
    out: list[dict] = []
    for e in p.entries:
        if e["offer_url"] in seen:
            continue
        seen.add(e["offer_url"])
        out.append(e)
    return out


def detect_directory_page(html: str, base_url: str,
                          min_domains: int = 20) -> dict | None:
    """目录页判定（source_scout probe 钩子用，ADR 0018 决策④）。

    条件：页面解析出的**跨域优惠域名数 ≥ min_domains** 且页面命中羊毛/优惠
    语境词（WOOL_CONTEXT_RE）。命中返回证据 dict，否则 None（普通文章页/
    噪声页）。
    """
    entries = parse_nav_directory(html, base_url)
    domains = {canonical_domain(e["offer_url"]) for e in entries}
    domains.discard(None)
    if len(domains) < min_domains:
        return None
    text = re.sub(r"<[^>]+>", " ", html[:200_000])
    if not WOOL_CONTEXT_RE.search(text):
        return None
    return {"external_domains": len(domains), "entries": len(entries),
            "sample": [e["name"] or e["offer_url"] for e in entries[:5]],
            "offer_domains": sorted(d for d in domains if d)[:20],
            "offer_links": [{"title": (e.get("name") or e["offer_url"])[:80],
                             "url": e["offer_url"]} for e in entries[:60]]}


# ---- 站点级排除（调用方按站点侦察结论传入）----
def ingest_entries(conn, entries: list[dict], site: str,
                   exclude_domains: set[str] | None = None,
                   exclude_categories: set[str] | None = None,
                   write: bool = True) -> dict:
    """条目 → 候选池（discovery.record_candidate，逐条带证据 origin）。

    三层排除（按序）：
      ① exclude_domains ∪ 全仓域级 kill-list（discovery.in_ad_blacklist，注册域
         匹配子域同罪）——2026-10-06 起两层名单并成一张：站级手工 --exclude-domain
         与 record_candidate 的 AD_BLACKLIST 此前各管各的，yxflow 在导航侧被排除
         17 分钟后又被扫描提案复活（audit 3194 vs 候选 id=1500），故 ingest 统计层
         直接消费同一张名单，domain_skipped 可审计「谁被哪层拦下」
      ② exclude_categories 整类拉黑（实测「邮箱推荐」分类全为成品号售卖）
      ③ RISK_NAME_RE      条目名级风险模式（parse 层已滤一层，此处兜底）
    已登记注册域 / 候选池内归并由 record_candidate 自理。
    origin 证据：{"via": "nav_directory", "site", "category", "detail_url",
    "entry"}——满足「evidence 标注来源=导航目录+分类」。

    write=False 干跑（只统计不落库）。返回完整统计供报告与 t_audit_log 留痕。
    """
    exclude_domains = {d.lower() for d in (exclude_domains or set())}
    exclude_categories = {c for c in (exclude_categories or set())}
    stats = {"site": site, "seen_entries": 0, "risk_skipped": [],
             "domain_skipped": [], "category_skipped": [],
             "domains_proposed": 0, "new": 0, "dup": 0, "domains": []}
    proposed: dict[str, dict] = {}   # reg_domain → 最优条目（供逐域入池）
    for e in entries:
        stats["seen_entries"] += 1
        d = canonical_domain(e["offer_url"])
        if not d:
            continue
        reg = db.registrable_domain(d)
        if reg in exclude_domains or d in exclude_domains or discovery.in_ad_blacklist(d):
            stats["domain_skipped"].append({"domain": d, "name": e["name"][:60]})
            continue
        if e.get("category") and e["category"] in exclude_categories:
            stats["category_skipped"].append(
                {"domain": d, "category": e["category"], "name": e["name"][:60]})
            continue
        if RISK_NAME_RE.search(e.get("name") or ""):
            stats["risk_skipped"].append({"domain": d, "name": e["name"][:60]})
            continue
        # 同注册域归并取首个（chatgpt.com 与 www.chatgpt.com 一个候选）
        if reg not in proposed:
            proposed[reg] = {"domain": d, "entry": e}
    stats["domains_proposed"] = len(proposed)
    if write:
        for reg, item in proposed.items():
            d, e = item["domain"], item["entry"]
            origin = {"via": "nav_directory", "site": site,
                      "category": e.get("category") or "",
                      "detail_url": e.get("detail_url") or "",
                      "entry": (e.get("name") or "")[:80]}
            if discovery.record_candidate(conn, d, origin=origin,
                                          name=e.get("name") or d):
                stats["new"] += 1
            else:
                stats["dup"] += 1
            stats["domains"].append(d)
        conn.commit()
    else:
        stats["domains"] = [v["domain"] for v in proposed.values()]
    return stats


def crawl_nav(url: str, category_pages: list[tuple[str, str]] | None = None,
              fetch=None, max_pages: int = 10) -> tuple[list[dict], dict]:
    """抓导航站首页（+可选分类页序列）→ 去重条目列表 + 统计。

    category_pages = [(category_name, page_url), ...]；分类页条目带显式
    category（不依赖页面内标题节点，跨主题更稳）。fetch 参数供测试注入。

    翻页：分类页按 WordPress 通用模式 /page/N/ 逐页跟进（2026-10-03 实测
    nav.edumails.cn 单页只露部分条目：首页 165 < 全站 187，分类第一页合计
    167 < 187）。某页解析 0 条目或抓取失败即视为该分类翻到底——404 在
    WordPress 是「没有下一页」的常态表达，不计入 pages_failed。
    """
    fetch = fetch or fetch_page
    all_entries: list[dict] = []
    seen: set[str] = set()
    pages_fetched = 0
    pages_failed: list[str] = []

    def _absorb(cat: str | None, purl: str, html: str) -> int:
        nonlocal pages_fetched
        pages_fetched += 1
        got = 0
        for e in parse_nav_directory(html, purl, category=cat):
            if e["offer_url"] in seen:
                continue
            seen.add(e["offer_url"])
            all_entries.append(e)
            got += 1
        return got

    plan: list[tuple[str | None, str]] = [(None, url)] + [
        (name, purl) for name, purl in (category_pages or [])]
    for cat, purl in plan:
        try:
            html = fetch(purl)
        except Exception:
            pages_failed.append(purl)
            continue
        _absorb(cat, purl, html)
        if cat is None:
            continue  # 首页不翻页（首页是聚合视图，分类页才是全量单位）
        base = purl.split("#")[0].rstrip("/") + "/"
        for n in range(2, max_pages + 1):
            page_url = f"{base}page/{n}/"
            try:
                page_html = fetch(page_url)
            except Exception:
                break  # 翻到底（404/拒连=没有下一页）
            if _absorb(cat, page_url, page_html) == 0:
                break
    report = {"site": url, "pages_fetched": pages_fetched,
              "pages_failed": pages_failed, "entries": len(all_entries),
              "categories": sorted({e["category"] for e in all_entries if e["category"]})}
    return all_entries, report


def main():
    db.force_utf8_stdio()
    ap = argparse.ArgumentParser(
        description="导航站目录抽取器（ADR 0018 导航即信源）：导航站 → [条目名, 详情页URL, 分类, 优惠域名] → 候选池")
    ap.add_argument("--url", required=True, help="导航站首页 URL")
    ap.add_argument("--category-url", action="append", default=[],
                    help="分类页，可重复：'分类名=URL' 或纯 URL（页面内标题定分类）")
    ap.add_argument("--ingest", action="store_true",
                    help="条目优惠域名经 discovery 闸门入候选池（缺省只解析打印）")
    ap.add_argument("--exclude-domain", action="append", default=[],
                    help="排除域名（站点侦察风险条目），可重复")
    ap.add_argument("--exclude-category", action="append", default=[],
                    help="整类排除（如 邮箱推荐），可重复")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    args = ap.parse_args()

    cat_pages: list[tuple[str | None, str]] = []
    for spec in args.category_url:
        if "=" in spec:
            name, u = spec.split("=", 1)
            cat_pages.append((name.strip(), u.strip()))
        else:
            cat_pages.append((None, spec.strip()))

    entries, report = crawl_nav(args.url, cat_pages)
    ingest_stats = None
    if args.ingest:
        conn = get_connection()
        try:
            ingest_stats = ingest_entries(
                conn, entries, site=canonical_domain(args.url) or args.url,
                exclude_domains=set(args.exclude_domain),
                exclude_categories=set(args.exclude_category))
        finally:
            conn.close()
    if args.json:
        print(json.dumps({"report": report, "ingest": ingest_stats,
                          "entries": entries[:50]},
                         ensure_ascii=False, indent=1))
    else:
        print(f"[navdir] 站点 {report['site']} · 抓取页 {report['pages_fetched']}"
              f"（失败 {len(report['pages_failed'])}）· 条目 {report['entries']}"
              f" · 分类 {len(report['categories'])}")
        cats: dict[str, int] = {}
        for e in entries:
            cats[e["category"] or "(未分类)"] = cats.get(e["category"] or "(未分类)", 0) + 1
        for c, n in sorted(cats.items(), key=lambda kv: -kv[1]):
            print(f"    {c}: {n}")
        if ingest_stats:
            s = ingest_stats
            print(f"[navdir] 入池：拟入 {s['domains_proposed']} 域 → 新 {s['new']}"
                  f" / 重复 {s['dup']}；风险剔除 条目级 {len(s['risk_skipped'])}"
                  f" · 域名级 {len(s['domain_skipped'])} · 整类 {len(s['category_skipped'])}")
            for bad in (s["risk_skipped"] + s["domain_skipped"])[:10]:
                print(f"    [剔除] {bad['domain']}: {bad['name']}")
        if not args.ingest:
            print("[navdir] 干跑（未入池）。确认后加 --ingest 真实入池。")


if __name__ == "__main__":
    main()
