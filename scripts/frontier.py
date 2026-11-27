"""
info-gap-radar · 假设前沿引擎（frontier.py）——搜索空间自增殖 + 进化选择

解决什么（第一性原理，2026-09-25 用户定调）：
  此前雷达的三套搜索输入全部是"死"的——sources.json 固定源、watchlist.json
  固定手册、prospect.plan 的剧本/已知基线（旧定位遗留，根子在用户脑子里）。
  用户必须先知道"该去哪找"，系统才能动——这就是以用户为中心的信息茧房。
  本模块让"去哪找"这件事本身自主生长：假设由系统生成、由真实搜索回报喂胖、
  由进化规则淘汰，用户只在结果端出现（榜单）。

四条生成策略（全部不依赖用户输入）：
  S1 cross    : 羊毛本体叉积（references/wool_ontology.json：厂商×福利类型×限定词，
                中英两套）→ 组合空间 ~800 条，每轮限量采样，探索组合盲区
  S2 cooccur  : 数据外推——近 N 天羊毛信号条目里出现的高频品牌/域名 →
                同族查询词（"X 免费"）+ 站点假设（信号域名尚未入库时）
  S3 funeral  : 失败驱动——被 rent PAUSE 的死源 → 同渠道类型"替代源"搜索假设
  S4 meta     : 猎人猎手——"聚合站/清单仓库"类元查询，让系统自己找"找羊毛的地方"

进化选择（ε-greedy，查询层）：
  plan()  40% 探索（从未试过的假设）+ 60% 利用（产过羊毛的假设，7 天到期重搜，
          对齐全景窗口口径：活动还能领就值得再查一次）
  record_result()  真实搜索的羊毛产出喂 EWMA 奖励；连续空手且低奖励 → dead。
                    奖励只来自真实搜索回报，不接受自评——循环验证=自欺（宪法外口径）。

站点假设的归宿（不新增转正路径，全部复用既有闸门）：
  seed_candidates() 对站点假设做实证探测（复用 discovery.probe_url/probe_feed）：
  探到可用 feed 且过 L4 闸门（guards+score_core 同一把尺子）→ discovery._promote
  （channel_type='discovered'，审计留痕）；可达但无 feed → no_feed（榜单上作为
  盯梢建议呈现，**绝不自动改 watchlist.json**——ToS 审慎，人工判断后才进，宪法 §八）。

零第三方依赖，纯 stdlib。probe 类操作超时上限见 discovery._PROBE_TIMEOUT。
"""
from __future__ import annotations

import json
import random
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from db import get_connection, PROFILE_DEFAULT
import discovery
from fetcher import is_safe_host

ROOT = Path(__file__).resolve().parent.parent
ONTOLOGY_FILE = ROOT / "references" / "wool_ontology.json"
WATCHLIST_FILE = ROOT / "references" / "watchlist.json"

# ---- 生成配额（每轮；组合空间大，靠多轮轮换铺开，防单轮刷屏）----
CAP_CROSS_ZH = 5
CAP_CROSS_EN = 3
CAP_COOCCUR = 6
CAP_FUNERAL = 4
CAP_META = 2
#: S1 背压阈值：pending 叉积积压超过此数时暂停 S1 生成（对抗审查 P0-1：
#: 探索消费 ~2.4 条/天，无限生成 = 数据驱动假设在队列里烂掉）
CROSS_BACKPRESSURE = 100

# ---- 进化参数（查询层 ε-greedy）----
EPS_SHARE = 0.4        # 探索份额（生产推荐系统常用 0.2-0.4，茧房风险高故取上限）
REFRESH_DAYS = 7       # 产过羊毛的查询到期重搜间隔（全景窗口口径）
REWARD_KEEP = 0.7      # EWMA：r' = 0.7*r + 0.3*yield
DEAD_MIN_ATTEMPTS = 2  # 空手次数达到该值且 reward 低 → dead
REWARD_FLOOR = 0.5     # dead 判定的奖励线（一次命中 1 条=0.3，两次才 0.51）
SITE_PROBE_CAP = 2     # 每轮站点假设探测上限（网络成本控制）
COOCCUR_WINDOW_DAYS = 14

BRAND_MIN_HITS = 2     # cooccur：品牌词至少出现次数（防单条偶然）
_SITE_RE = re.compile(r"https?://([A-Za-z0-9.-]+)")

_NOW = lambda: datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _norm(text: str) -> str:
    """归一化去重键：压空白 + lower（中文不受影响）。"""
    return " ".join((text or "").split()).lower()


def _load_ontology() -> dict:
    with open(ONTOLOGY_FILE, encoding="utf-8") as f:
        return json.load(f)


# ---------------- 去重边界 ----------------

def _existing_texts(conn) -> set[str]:
    """前沿表已登记的归一化假设（含 dead——死假设不复活，避免生成-死-再生循环）。"""
    return {
        _norm(r["text"])
        for r in conn.execute(
            "SELECT text FROM t_frontier_hypothesis WHERE profile_id=?", (PROFILE_DEFAULT,)
        )
    }


def _manual_texts() -> tuple[set[str], set[str]]:
    """watchlist.json 人工手册已覆盖的查询词与盯梢页域名（生成时跳过，不重复登记）。"""
    queries: set[str] = set()
    domains: set[str] = set()
    try:
        wl = json.loads(WATCHLIST_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return queries, domains
    for terms in (wl.get("search_playbook") or {}).values():
        if isinstance(terms, list):
            queries.update(_norm(t) for t in terms)
    for p in wl.get("watch_pages") or []:
        d = discovery.canonical_domain(p.get("url", ""))
        if d:
            domains.add(d)
            domains.add(discovery.registrable_domain(d))
    return queries, domains


def _searched_texts(conn) -> set[str]:
    """prospect 已搜词基线（同款词不再生成——防重复烧钱口径，与 prospect 共用一份）。"""
    import prospect
    return {_norm(q) for q in prospect.searched_queries(conn)}


def _insert(conn, kind: str, text: str, origin: str, parent: str = "",
            note: str = "") -> bool:
    """登记一条假设（幂等）。返回是否新增。"""
    cur = conn.execute(
        """
        INSERT OR IGNORE INTO t_frontier_hypothesis
          (profile_id, kind, text, origin, parent, status, created_at)
        VALUES (?,?,?,?,?, 'pending', ?)
        """,
        (PROFILE_DEFAULT, kind, text, origin, parent[:200], _NOW()),
    )
    return cur.rowcount > 0


# ---------------- S1 本体叉积 ----------------

def _gen_cross(conn, ont: dict, rng: random.Random, taken: set[str]) -> int:
    """厂商×福利类型（×限定词轮换）采样。中英分池，kind 区分（英文走英文羊毛管线）。

    taken = 前沿表存量 ∪ prospect 已搜词 ∪ 人工手册——插入前查重，
    防"已搜词照样再生"（对抗审查 P1-3）；行级幂等另由唯一索引兜底。
    """
    n = 0
    for kind, vendors, types, quals, cap in (
        ("query", ont.get("vendors_zh") or [], ont.get("types_zh") or [],
         ont.get("qualifiers_zh") or [], CAP_CROSS_ZH),
        ("query_en", ont.get("vendors_en") or [], ont.get("types_en") or [],
         ont.get("qualifiers_en") or [], CAP_CROSS_EN),
    ):
        if not vendors or not types:
            continue
        space = [f"{v} {t}" for v in vendors for t in types]
        for q in rng.sample(space, min(cap, len(space))):
            # 限定词掷骰放在去重判断之前：每轮对 rng 的消费次数固定，
            # 同种子两次 generate 采样序列一致（幂等可测）。
            qual = rng.choice(quals) if (quals and rng.random() < 0.5) else None
            if qual:
                # 变体决定一旦做出就到顶：插成插不成都不许回落到基础版——
                # 否则"变体已在库"的组合会在下一轮把基础版当新行插入（幂等破坏）。
                q2 = f"{q} {qual}"
                if _norm(q2) not in taken and _insert(conn, kind, q2, "cross"):
                    taken.add(_norm(q2))
                    n += 1
                continue
            if _norm(q) not in taken and _insert(conn, kind, q, "cross"):
                taken.add(_norm(q))
                n += 1
    return n


# ---------------- S2 数据外推（共现挖掘） ----------------

_COOCUR_STOP = {
    # EN 标题高频非品牌词（首字母大写形式），已知厂商与这些词不该被当成"新品牌"
    "the", "a", "an", "this", "that", "new", "free", "get", "how", "why", "what",
    "best", "top", "ai", "llm", "api", "gpu", "cpu", "app", "pro", "max", "plus",
    "beta", "vip", "official", "guide", "review", "tutorial", "vs", "with", "for",
    "and", "show", "hn", "i", "you", "we", "it", "is", "are", "do", "does", "my",
    "your", "one", "two", "first", "open", "source", "model", "models", "token",
    "tokens", "credits", "trial", "tier", "cloud", "chat", "update", "launch",
    "jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec",
    "rss", "url", "ceo", "usd", "rmb", "github", "reddit", "twitter", "youtube",
}
_EN_BRAND_RE = re.compile(r"\b[A-Z][A-Za-z0-9]{1,24}\b")
_UNKNOWN_BRAND_MIN_HITS = 2


def _gen_cooccur(conn, ont: dict, taken: set[str]) -> int:
    """羊毛信号条目 → 高频品牌词的同族查询 + 未入库信号域名 → 站点假设。

    与 discovery.detect_anomaly 的分工：anomaly 记录"任何"首次出现域名（噪而全），
    这里只收"羊毛信号条目里"的域名（稀而准）——信号加权的站点假设。

    对抗审查 P0-2 修复：除本体厂商计数外，还做**已知集差集**的新品牌抽取
    （EN 词边界匹配，防 'Poe' 命中 poem / 'v0' 命中版本串）——本体外的厂商
    首次获得进入搜索空间的通道，命中者写 ontology_suggestion 审计提请人工补本体。
    """
    import entity
    known_regs = discovery._existing_source_regs(conn)
    cand_regs = {
        discovery.registrable_domain(r["domain"])
        for r in conn.execute("SELECT domain FROM t_source_candidate")
        if r["domain"]
    }
    since = (datetime.now(timezone.utc) - timedelta(days=COOCCUR_WINDOW_DAYS)).strftime(
        "%Y-%m-%dT%H:%M:%S.%fZ"
    )
    rows = conn.execute(
        """
        SELECT title, url FROM t_raw_item
        WHERE profile_id=? AND fetched_at > ? AND (title IS NOT NULL AND title != '')
        ORDER BY id DESC LIMIT 500
        """,
        (PROFILE_DEFAULT, since),
    ).fetchall()

    all_vendors = (ont.get("vendors_zh") or []) + (ont.get("vendors_en") or [])
    zh_vendors = [v for v in all_vendors if not v.isascii()]
    en_vendors = [v for v in all_vendors if v.isascii()]
    zh_hits: dict[str, int] = {v: 0 for v in zh_vendors}
    en_hits: dict[str, int] = {v.lower(): 0 for v in en_vendors}
    unknown_hits: dict[str, int] = {}
    site_titles: dict[str, str] = {}
    for r in rows:
        t = (r["title"] or "")
        if not entity._has_signal_word(t):
            continue
        low = t.lower()
        for v in zh_hits:
            if v in t:
                zh_hits[v] += 1
        for v in en_hits:
            if re.search(r"\b" + re.escape(v) + r"\b", low):
                en_hits[v] += 1
        for m in _EN_BRAND_RE.finditer(t):
            tok = m.group()
            if tok.lower() in _COOCUR_STOP or tok.lower() in en_hits:
                continue
            unknown_hits[tok] = unknown_hits.get(tok, 0) + 1
        # 站点假设来源：羊毛条目的 url + 标题里出现的链接（url 指向的新站才是真发现）
        for m in _SITE_RE.finditer((r["url"] or "") + " " + t):
            site_titles.setdefault(m.group(1), t[:100])

    n = 0
    # 同族查询：真实条目里命中 ≥2 次的厂商 → 生成"它没被试过的"查询
    # （守卫串与插入串必须一致——对抗审查 P1-5）
    existing_q = {r["text"] for r in conn.execute(
        "SELECT text FROM t_frontier_hypothesis WHERE profile_id=? AND kind LIKE 'query%'",
        (PROFILE_DEFAULT,),
    )}
    hot = [v for v, c in list(zh_hits.items()) + list(en_hits.items())
           if c >= BRAND_MIN_HITS and v not in existing_q]
    for v in hot:
        q = f"{v} 免费 额度"
        if _norm(q) in taken:
            continue
        if _insert(conn, "query", q, "cooccur",
                   parent=f"近{COOCCUR_WINDOW_DAYS}天羊毛条目高频品牌"):
            n += 1
    # 已知集差集：本体外新品牌 → 同族查询 + 本体补充建议（人工审定后才进本体）
    for tok, c in sorted(unknown_hits.items(), key=lambda kv: -kv[1])[:CAP_COOCCUR]:
        if c < _UNKNOWN_BRAND_MIN_HITS:
            break
        q = f"{tok} free credits"
        if _norm(q) in taken:
            continue
        if _insert(conn, "query_en", q, "cooccur",
                   parent=f"本体外新品牌（{c}次），建议人工补 wool_ontology.json"):
            conn.execute(
                """
                INSERT INTO t_audit_log (profile_id, actor, action, target_type, target_id, detail)
                VALUES (?, 'system', 'ontology_suggestion', 'frontier_hypothesis', ?, ?)
                """,
                (PROFILE_DEFAULT, tok,
                 json.dumps({"token": tok, "hits": c}, ensure_ascii=False)),
            )
            n += 1
    # 站点假设：羊毛信号条目 URL 的域名，尚未是信源/候选/黑名单
    for dom, title in site_titles.items():
        reg = discovery.registrable_domain(dom)
        if reg in known_regs or reg in cand_regs or discovery.in_ad_blacklist(dom):
            continue
        key = _norm(dom)
        if key in taken:
            continue
        if _insert(conn, "site", dom, "cooccur", parent=title):
            n += 1
    return n


# ---------------- S3 失败驱动（死源葬礼） ----------------

def _gen_funeral(conn, taken: set[str]) -> int:
    """被 rent PAUSE 的源 → 同渠道"替代源"搜索假设。死一个矿点，生成找新矿点的假设。"""
    rows = conn.execute(
        """
        SELECT name, channel_type FROM t_source
        WHERE profile_id=? AND status='PAUSED' AND deleted=0
        ORDER BY id DESC LIMIT 20
        """,
        (PROFILE_DEFAULT,),
    ).fetchall()
    n = 0
    seen_names = set()
    for r in rows:
        name = (r["name"] or "").strip()
        if not name or name in seen_names:
            continue
        seen_names.add(name)
        ch = r["channel_type"] or ""
        q = f"{name} 替代 社区 频道" if ch not in ("ai_search", "user_reported") \
            else f"{name} 类似 信源"
        if _norm(q) in taken:
            continue
        if _insert(conn, "query", q, "funeral", parent=f"PAUSED源: {name[:60]}"):
            n += 1
        if n >= CAP_FUNERAL:
            break
    return n


# ---------------- S4 元查询（猎人猎手） ----------------

def _gen_meta(conn, ont: dict, taken: set[str]) -> int:
    # 不做切片截断（对抗审查 P1-6：切片让后段元查询永久不可达）；
    # 幂等去重自限——首次全量入池，之后自然 0 新增。
    n = 0
    for q in (ont.get("meta_queries_zh") or []):
        if _norm(q) not in taken and _insert(conn, "query", q, "meta",
                                             parent="聚合站元查询"):
            n += 1
    for q in (ont.get("meta_queries_en") or []):
        if _norm(q) not in taken and _insert(conn, "query_en", q, "meta",
                                             parent="aggregator meta query"):
            n += 1
    return n


def generate(conn, rng: random.Random | None = None) -> dict:
    """跑全部生成策略（每轮限量，幂等去重）。返回各策略新增数。

    S1 背压（对抗审查 P0-1）：pending 叉积积压超阈值时暂停叉积生成——
    探索消费预算远小于生成预算，无限生成只会让数据驱动假设（cooccur/funeral）
    在 FIFO 队列里过期；叉积让路，新鲜假设先被搜。
    """
    rng = rng or random.Random()
    taken = _existing_texts(conn)
    manual_q, _ = _manual_texts()
    taken |= manual_q
    taken |= _searched_texts(conn)
    ont = _load_ontology()
    pending_cross = conn.execute(
        """
        SELECT COUNT(*) n FROM t_frontier_hypothesis
        WHERE profile_id=? AND status='pending' AND attempts=0 AND origin='cross'
        """,
        (PROFILE_DEFAULT,),
    ).fetchone()["n"]
    stats = {
        "cross": _gen_cross(conn, ont, rng, taken) if pending_cross < CROSS_BACKPRESSURE else 0,
        "cooccur": _gen_cooccur(conn, ont, taken),
        "funeral": _gen_funeral(conn, taken),
        "meta": _gen_meta(conn, ont, taken),
    }
    stats["total"] = sum(stats.values())
    conn.commit()
    return stats


# ---------------- 进化选择（plan / record_result） ----------------

def plan(conn, n: int = 6) -> list[dict]:
    """ε-greedy 选 n 条待搜假设。

    探索侧：attempts=0 的 pending（先来先搜）；
    利用侧：reward≥0.3 且 last_run 距今 ≥REFRESH_DAYS（到期重搜，全景窗口）。
    任一侧不足时另一侧回填。返回 [{id, kind, text, origin, parent, reward, why}]。
    """
    n = max(1, int(n))
    exp_n = max(1, round(n * EPS_SHARE))
    due = (datetime.now(timezone.utc) - timedelta(days=REFRESH_DAYS)).strftime(
        "%Y-%m-%dT%H:%M:%S.%fZ"
    )
    # site 假设不进搜索计划：它由 seed_candidates 实证探测消费，搜索员搜域名是浪费。
    # 探索侧按 origin 优先级排序（对抗审查 P0-1）：cooccur/funeral 是数据驱动的
    # 新鲜假设，时效强，必须排在机械叉积前面——FIFO 会让它们在队列里过期。
    explore = conn.execute(
        """
        SELECT id, kind, text, origin, parent, reward FROM t_frontier_hypothesis
        WHERE profile_id=? AND status='pending' AND attempts=0 AND kind != 'site'
        ORDER BY CASE origin WHEN 'cooccur' THEN 0 WHEN 'funeral' THEN 1
                             WHEN 'meta' THEN 2 ELSE 3 END, id ASC LIMIT ?
        """,
        (PROFILE_DEFAULT, exp_n),
    ).fetchall()
    exploit = conn.execute(
        """
        SELECT id, kind, text, origin, parent, reward FROM t_frontier_hypothesis
        WHERE profile_id=? AND status='pending' AND attempts>0
          AND reward>=0.3 AND (last_run IS NULL OR last_run <= ?) AND kind != 'site'
        ORDER BY reward DESC, last_run ASC LIMIT ?
        """,
        (PROFILE_DEFAULT, due, n),
    ).fetchall()
    picked = {r["id"] for r in explore}
    out = [dict(r) for r in explore]
    for r in exploit:
        if r["id"] not in picked and len(out) < n:
            out.append(dict(r))
            picked.add(r["id"])
    # 不足回填：探索侧继续取（Python 侧过滤已挑过的，避免动态拼 SQL）
    if len(out) < n:
        more = conn.execute(
            """
            SELECT id, kind, text, origin, parent, reward FROM t_frontier_hypothesis
            WHERE profile_id=? AND status='pending' AND attempts=0 AND kind != 'site'
            ORDER BY CASE origin WHEN 'cooccur' THEN 0 WHEN 'funeral' THEN 1
                                 WHEN 'meta' THEN 2 ELSE 3 END, id ASC LIMIT ?
            """,
            (PROFILE_DEFAULT, n * 2),
        ).fetchall()
        for r in more:
            if r["id"] not in picked and len(out) < n:
                out.append(dict(r))
                picked.add(r["id"])
    for h in out:
        h["why"] = f"[{h['origin']}]{(' 奖励' + str(h['reward'])) if h['reward'] else ''} {h['parent'] or ''}".strip()
    return out


def record_result(conn, hyp_id: int, wool_count: int, evidence: str = "") -> dict:
    """回填真实搜索结果：EWMA 奖励 + 空手淘汰。evidence=羊毛出处（URL/标题，出处闸）。

    守卫（对抗审查 P2-9/P2-10）：site 假设不走本函数（它由 seed_candidates 实证
    探测消费）；wool>0 必须带 evidence——宪法 §〇.3 出处闸不许空转。

    峰值免死（对抗审查 P1-4）：EWMA 只会衰减，"曾产过毛"的方向 dead 掉等于
    把促销到期误判为方向死亡——有 peak_reward≥0.5（历史产出过 ≥2 条）的假设
    永不自动判死，只随 reward 衰减自然休眠（利用侧 reward≥0.3 才会被再挑）。
    """
    row = conn.execute(
        "SELECT * FROM t_frontier_hypothesis WHERE profile_id=? AND id=?",
        (PROFILE_DEFAULT, hyp_id),
    ).fetchone()
    if not row:
        raise ValueError(f"假设不存在: {hyp_id}")
    if row["kind"] == "site":
        raise ValueError("site 假设不走 result 回填（由 frontier seed 实证探测消费）")
    wool = max(0, int(wool_count))
    if wool > 0 and not (evidence or "").strip():
        raise ValueError("wool>0 必须附 evidence 出处（宪法 §〇.3 出处闸）")
    reward = round(REWARD_KEEP * float(row["reward"] or 0) + 0.3 * wool, 3)
    peak = max(float(row["peak_reward"] or 0), reward)
    attempts = int(row["attempts"] or 0) + 1
    status = row["status"]
    if wool == 0 and attempts >= DEAD_MIN_ATTEMPTS and reward < REWARD_FLOOR \
            and peak < REWARD_FLOOR:
        status = "dead"
    conn.execute(
        """
        UPDATE t_frontier_hypothesis
           SET reward=?, peak_reward=?, attempts=?, last_run=?, status=?, note=?
         WHERE id=?
        """,
        (reward, peak, attempts, _NOW(), status,
         (evidence or "")[:300], hyp_id),
    )
    if wool > 0:
        conn.execute(
            """
            INSERT INTO t_audit_log (profile_id, actor, action, target_type, target_id, detail)
            VALUES (?, 'system', 'frontier_hit', 'frontier_hypothesis', ?, ?)
            """,
            (PROFILE_DEFAULT, str(hyp_id),
             json.dumps({"text": row["text"], "wool": wool, "evidence": (evidence or "")[:200],
                         "reward": reward}, ensure_ascii=False)),
        )
    conn.commit()
    return {"id": hyp_id, "reward": reward, "attempts": attempts, "status": status}


# ---------------- 站点假设：实证播种（复用既有闸门，不新增转正路径） ----------------

def seed_candidates(conn, cap: int = SITE_PROBE_CAP) -> dict:
    """对站点假设做实证探测：有 feed 且过 L4 闸门 → discovery._promote；
    无 feed → no_feed（人工判断是否进 watchlist，绝不自动改配置）；
    不可达 → 计次数，2 次判 dead。返回统计。"""
    stats = {"checked": 0, "promoted": 0, "no_feed": 0, "gated": 0, "dead": 0}
    rows = conn.execute(
        """
        SELECT id, text, parent, attempts FROM t_frontier_hypothesis
        WHERE profile_id=? AND kind='site' AND status='pending'
        ORDER BY id ASC LIMIT ?
        """,
        (PROFILE_DEFAULT, cap),
    ).fetchall()
    src_regs = discovery._existing_source_regs(conn)
    for r in rows:
        r = dict(r)
        stats["checked"] += 1
        dom = (r["text"] or "").strip().lower()
        url = "https://" + dom
        if discovery.in_ad_blacklist(dom) or not is_safe_host(url) \
                or discovery.registrable_domain(dom) in src_regs:
            conn.execute("UPDATE t_frontier_hypothesis SET status='dead', note=? WHERE id=?",
                         ("黑名单/不安全/已覆盖", r["id"]))
            stats["dead"] += 1
            continue
        name = r["parent"] or dom
        # L4 闸门前移：与 discovery.evaluate_and_promote 同一把尺子
        ok, why, _sc = discovery.candidate_gate(name)
        if not ok:
            conn.execute("UPDATE t_frontier_hypothesis SET status='gated', note=? WHERE id=?",
                         (why[:200], r["id"]))
            stats["gated"] += 1
            continue
        if not discovery.probe_url(dom):
            # Python 侧算好再写：SQLite 的 SET 子句自左向右求值，
            # 后列引用前列会拿到新值（attempts=attempts+1 会污染同句 CASE）。
            new_attempts = int(r["attempts"] or 0) + 1
            new_status = "dead" if new_attempts >= DEAD_MIN_ATTEMPTS else "pending"
            conn.execute(
                "UPDATE t_frontier_hypothesis SET attempts=?, status=?, last_run=? WHERE id=?",
                (new_attempts, new_status, _NOW(), r["id"]),
            )
            if new_status == "dead":
                stats["dead"] += 1
            continue
        st, feed_url = discovery.probe_feed(dom)
        if not st:
            conn.execute("UPDATE t_frontier_hypothesis SET status='no_feed', note=? WHERE id=?",
                         ("可达但无可用 feed——人工判断是否进 watchlist 盯梢", r["id"]))
            stats["no_feed"] += 1
            continue
        # L4 闸输入补强（对抗审查 P2-12）：发现时标题 ≠ 站点质量——
        # 用 feed 实文标题与 parent 共同过闸，拦"站名无关但 feed 灌垃圾"的漏网
        feed_text = discovery._fetch_text(feed_url, limit=20_000) or ""
        feed_titles = " ".join(re.findall(r"<title[^>]*>(.*?)</title>", feed_text, re.S | re.I))[:500]
        ok2, why2, _sc2 = discovery.candidate_gate(f"{name} {feed_titles} {dom}")
        if not ok2:
            conn.execute("UPDATE t_frontier_hypothesis SET status='gated', note=? WHERE id=?",
                         (f"feed实文未过闸: {why2[:150]}", r["id"]))
            stats["gated"] += 1
            continue
        cand = {"id": r["id"], "domain": dom, "discover_count": 2, "signal_hits": 1,
                "relevance_score": 1.0,
                "origin": [{"via": "frontier", "hyp_id": r["id"], "parent": r["parent"]}]}
        discovery._promote(conn, cand, name, source_type=st, feed_url=feed_url)
        conn.execute("UPDATE t_frontier_hypothesis SET status='promoted', last_run=? WHERE id=?",
                     (_NOW(), r["id"]))
        conn.execute(
            """
            INSERT INTO t_audit_log (profile_id, actor, action, target_type, target_id, detail)
            VALUES (?, 'system', 'frontier_site_promoted', 'frontier_hypothesis', ?, ?)
            """,
            (PROFILE_DEFAULT, str(r["id"]),
             json.dumps({"domain": dom, "feed": feed_url, "source_type": st},
                        ensure_ascii=False)),
        )
        stats["promoted"] += 1
    conn.commit()
    return stats


# ---------------- 状态与 pipeline 入口 ----------------

def status(conn) -> dict:
    """前沿健康度：按状态/类型计数 + 待办样例 + 高奖励榜 + 盯梢建议。"""
    by_status = {r["status"]: r["n"] for r in conn.execute(
        "SELECT status, COUNT(*) n FROM t_frontier_hypothesis WHERE profile_id=? GROUP BY status",
        (PROFILE_DEFAULT,),
    )}
    by_kind = {r["kind"]: r["n"] for r in conn.execute(
        "SELECT kind, COUNT(*) n FROM t_frontier_hypothesis WHERE profile_id=? GROUP BY kind",
        (PROFILE_DEFAULT,),
    )}
    top = [dict(r) for r in conn.execute(
        """
        SELECT id, text, reward, attempts FROM t_frontier_hypothesis
        WHERE profile_id=? AND attempts>0 ORDER BY reward DESC LIMIT 5
        """,
        (PROFILE_DEFAULT,),
    )]
    suggest_watch = [dict(r) for r in conn.execute(
        """
        SELECT id, text, parent FROM t_frontier_hypothesis
        WHERE profile_id=? AND status='no_feed' ORDER BY id DESC LIMIT 10
        """,
        (PROFILE_DEFAULT,),
    )]
    return {"by_status": by_status, "by_kind": by_kind,
            "top_reward": top, "suggest_watch": suggest_watch}


def run_pipeline_phase(conn) -> dict:
    """pipeline 挂载点：生成（纯本地）+ 站点播种（少量网络探测）。

    ADR 0006（2026-09-29 P2）：act 破零前冻结——奖励分母为零时生成/播种
    只是装饰（实证：假设 95% 永久 pending）。开关见 db.frozen_no_reward，
    默认冻结，显式写 adr0006_freeze_no_reward=off 才解冻（用户批准）。
    """
    import db
    if db.frozen_no_reward(conn):
        print("[frontier] ADR 0006 冻结中（act 破零前不生成/不播种）")
        return {"frozen": True, "generate": {"total": 0}, "seed": {"checked": 0, "promoted": 0}}
    g = generate(conn)
    s = seed_candidates(conn)
    return {"generate": g, "seed": s}


def main():
    conn = get_connection()
    try:
        r = run_pipeline_phase(conn)
        print(f"[frontier] 生成 {r['generate']} | 播种 {r['seed']}")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
