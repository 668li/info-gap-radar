"""
info-gap-radar · 实体化层（M2）

将采集到的 t_raw_item 与存量 t_topic 关联起来（证据归并），落 t_topic_source_rel。
这是 MVP 阶段"raw_item 入库但未与 topic 关联"缺口的填补。

关联策略（零依赖、可解释）：
  - 对每条 ACTIVE/EXPIRED 话题，用标题+摘要构建签名（token 集合：英文词 / 数字串 / 中文二元文法）。
  - 对每条未处理的 raw_item，构建其 token 集合，与候选话题做重叠度（coverage）匹配，
    取重叠最高者；命中阈值则写入证据关联，并标记 raw_item.processed=1。
  - 标题直接包含（双向子串）给强置信加成，避免长标题被 bigram 稀释。

M7 补充 · 未匹配条目 → 自动聚合建新话题（新圈层内容浮出水面的唯一通道）：
  - 跨圈层信源（医疗/法律/电商/科研）抓回的条目与存量话题（全为 AI/开发者语料）
    天然匹配不上，旧逻辑把未匹配条目一律 processed=1 丢弃 → 新圈层永远进不了报告。
  - 现在：未匹配条目先按 token 相似度贪心聚类，簇内 ≥2 条 或 标题含福利信号词
    即自动创建新话题（继承信源类目、discovery_channel='auto_aggregate'），
    并关联证据。质量门槛 + max_new 上限防话题爆炸。

IC-02 在实体层落地：MERGED / DISCARDED 话题不进入候选集，其信源线索不会被关联进输出。

去重：t_topic_source_rel 有 UNIQUE(topic_id, raw_item_id)，同一证据不会重复关联；
      raw_item.content_hash 在采集端已去重，这里只保证"处理过即不再处理"。

2026-09-25 串写根治：匹配需 ≥MIN_INTER 个非数字 token 共现（_match_score，run_link 与
      --prune 复核共用一把尺子）。历史脏关联用 `python entity.py --prune` 清理。

用法：
  python entity.py              # 关联全部未处理 raw_item
  python entity.py --reset      # 清空关联 + 重置 processed 后重跑
  python entity.py --prune      # 复核并清理存量关联（历史串写修复）
  python entity.py --threshold 0.15
  python entity.py --no-create  # 关闭"未匹配自动建话题"（仅关联）
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

from db import DEFAULT_DB_PATH, get_connection, PROFILE_DEFAULT, canonical_domain, registrable_domain
from guards import _welfare_type_candidate  # 2026-09-06 福利粗判根治：单字"送"不再算福利
import persona  # 2026-09-10 受众画像关键词兜底（信源未给 profiles 时）

ROOT = Path(__file__).resolve().parent.parent

# token 化：英文/数字词（≥2）、中文二元文法
_ASCII = re.compile(r"[a-z0-9]{2,}")
_CJK = re.compile(r"[一-鿿]+")

# 通用噪声词：几乎所有 AI 信源/话题都含 'ai'，会污染重叠度，必须剔除
STOP_TOKENS = {
    "ai", "app", "com", "cn", "https", "http", "www", "url", "api", "net",
    "org", "io", "web", "site", "blog", "news", "chat", "tool", "free", "pro",
    "max", "new", "vip", "open", "dev", "git", "hub", "id", "am", "pm",
    # 2026-09-25 串写根治：分辨率/媒体后缀/URL 扩展名（#162 影视帖靠 '4k'、
    # muchong 导航页靠 'php' 串进可灵话题）
    "4k", "8k", "1080p", "720p", "2160p", "480p", "hdr", "dolby",
    "php", "html", "htm", "aspx", "jsp",
}

DEFAULT_THRESHOLD = 0.20  # coverage 阈值（stoplist 已剔除 'ai' 等噪声词）

#: 非数字 token 的最小绝对交集（2026-09-25 串写根治）。
#: 老规则只看 coverage 比例，年份('2026')/序号('10','14')/单个通用词('group','flash')
#: 命中一次就能把别人的内容挂成证据（#175 挂上 aicrowd/Simon Willison、#162 挂上影视帖）。
#: 数字（年份/数量/序号）不作身份 token；至少 2 个非数字 token 共现才可建关联。
MIN_INTER = 2

#: 福利/信息差信号词——未匹配条目标题含其一即视为"值得建话题"（即使单条孤立）。
#: 2026-09-25 根治：词表原为纯中文，TG 线报的英文羊毛（FREE for a limited time /
#: giveaway / 100% off）100% 静默丢弃（raw 抓到了、话题建不出）——补英文词，
#: 匹配改为大小写不敏感。
_SIGNAL_WORDS = (
    "免费", "送", "优惠", "折扣", "额度", "补贴", "返现", "红包", "立减",
    "领取", "报名", "申请", "内测", "限时", "上新", "发布", "上线", "开放",
    "福利", "奖励", "白嫖", "羊毛", "注册送", "试用", "公测", "首发", "限量",
    "开源", "工具", "平台", "模型", "额度", "抽奖", "活动", "奖品",
    # 英文（匹配时对标题 lower()，此处全小写）
    "free", "giveaway", "100% off", "coupon", "voucher", "promo code",
    "limited time", "redeem", "claim", "beta", "trial", "student",
)

#: 福利信号匹配（大小写不敏感；中文词不受 lower 影响）
def _has_signal_word(title: str) -> bool:
    t = (title or "").lower()
    return any(sig in t for sig in _SIGNAL_WORDS)

#: 聚类相似度阈值（token Jaccard）
CLUSTER_SIM = 0.35
#: 单轮最多自动新建话题数（防话题爆炸）。P1 抬高：HN + L1.5 博客两类高信号源
#: 各占优先簇，cap 过低会被 HN 独占、博客浓度进不了话题。
MAX_NEW_TOPICS = 40


def tokenize(text: str | None) -> set[str]:
    if not text:
        return set()
    text = text.lower()
    toks: set[str] = set()
    for m in _ASCII.finditer(text):
        tok = m.group()
        if tok not in STOP_TOKENS:
            toks.add(tok)
    for m in _CJK.finditer(text):
        s = m.group()
        for i in range(len(s) - 1):
            toks.add(s[i : i + 2])
    return toks


def build_topic_index(conn) -> dict[int, set[str]]:
    """构建候选话题签名。排除 MERGED / DISCARDED（IC-02）。"""
    rows = conn.execute(
        """
        SELECT id, title, summary
        FROM t_topic
        WHERE profile_id=? AND deleted=0
          AND status NOT IN ('MERGED', 'DISCARDED')
        """,
        (PROFILE_DEFAULT,),
    ).fetchall()
    idx: dict[int, set[str]] = {}
    for r in rows:
        sig = tokenize((r["title"] or "") + " " + (r["summary"] or ""))
        if sig:
            idx[r["id"]] = sig
    return idx


def _coverage(raw_toks: set[str], topic_toks: set[str]) -> float:
    """raw 的 token 中有多少比例也出现在话题签名中（0-1）。

    配合 STOP_TOKENS 剔除 'ai' 等超通用词后，单品牌词（如 kimi）命中即可给到合理覆盖率，
    而 'ai' 这类万能源词不再造成跨话题误关联。
    """
    if not raw_toks or not topic_toks:
        return 0.0
    inter = len(raw_toks & topic_toks)
    if inter == 0:
        return 0.0
    return inter / len(raw_toks)


def _match_score(raw_toks: set[str], topic_toks: set[str]) -> float | None:
    """候选匹配分 = coverage；非数字 token 交集 < MIN_INTER → None（视为不匹配）。

    run_link（建关联）与 prune_rels（复核存量）共用本函数，保证"当初怎么建、
    复核就怎么判"。2026-09-25 根治 #175/#162 串写：数字 token（年份/数量/序号）
    不算身份证据，单通用词命中不再通过。
    """
    inter = raw_toks & topic_toks
    if sum(1 for t in inter if not t.isdigit()) < MIN_INTER:
        return None
    return _coverage(raw_toks, topic_toks)


def _cluster(items: list[dict], sim_threshold: float = CLUSTER_SIM) -> list[list[dict]]:
    """贪心聚类：每条与现有簇的 token 并集比 Jaccard，≥阈值并入，否则新开簇。"""
    clusters: list[dict] = []
    for it in items:
        toks: set[str] = it["toks"]
        target = None
        for c in clusters:
            union = c["toks"] | toks
            inter = len(c["toks"] & toks)
            if union and inter / len(union) >= sim_threshold:
                target = c
                break
        if target:
            target["items"].append(it)
            target["toks"] |= toks
        else:
            clusters.append({"items": [it], "toks": set(toks)})
    return [c["items"] for c in clusters]


def _is_url_title(title: str) -> bool:
    """标题是否为纯 URL / 域名（HTML_LIST 抓取到的无价值链接，不建话题）。"""
    t = title.strip().lower()
    if t.startswith(("http://", "https://", "www.", "ftp://")):
        return True
    # 域名形式：xxx.com / xxx.cn / xxx.html / xxx.aspx（无空格无中文）
    import re as _re
    if _re.fullmatch(r"[a-z0-9.\-/_:]{6,}", t) and ("." in t):
        return True
    return False


def _create_topic_from_cluster(conn, cluster: list[dict], source_url: dict | None = None,
                               source_profiles: dict | None = None) -> dict | None:
    """从相似条目簇创建话题。返回 {topic_id, title, circle_code} 或 None。"""
    if not cluster:
        return None
    # 质量门槛：簇 ≥2 条，或单条标题含福利信号词
    titles = [(c.get("title") or "").strip() for c in cluster]
    non_empty = [t for t in titles if t]
    if not non_empty:
        return None
    # 标题为纯 URL 的条目是 HTML_LIST 噪声，剔除
    meaningful = [t for t in non_empty if not _is_url_title(t)]
    if not meaningful:
        return None
    # P1：HN(JSON_API)/L1.5 博客(RSS) 等高信号条目独立成篇（"我做了 X"/深度方法文），
    # 单条即有价值，放宽质量门槛让其独立成话题（同时带 community_signal 社区评论流进 digest）。
    # L2：Reddit 系（reddit_signal）英文全球构建者/创业帖同样单条即有价值，纳入高信号放宽。
    has_hn = any(it.get("category_code") in ("dev_entrepreneur_signal", "high_signal_blog", "global_entrepreneur", "zh_community")
                 for it in cluster)
    if len(meaningful) < 2 and not _has_signal_word(" ".join(meaningful)) and not has_hn:
        return None
    # 标题取信息最全（最长）的；summary 合并其余
    title = max(non_empty, key=len)[:200]
    others = [t for t in non_empty if t != title]
    summary = "；".join(others)[:500] or None
    # 圈层：簇内多数信源的 category_code（来源属性）
    from collections import Counter
    cat_counts: Counter = Counter()
    for c in cluster:
        cat = c.get("category_code")
        if cat:
            cat_counts[cat] += 1
    circle = cat_counts.most_common(1)[0][0] if cat_counts else "general"
    # P0-b 首现加成：主源注册域（用于追踪与首现判断）
    origin = ""
    for c in cluster:
        u = (source_url or {}).get(c.get("source_id"))
        if u:
            d = registrable_domain(canonical_domain(u) or "")
            if d:
                origin = d
                break
    # 受众画像继承：取主导圈层信源的 applicable_profiles（来自 sources.json 的 profiles 字段，
    # 经 migrate 写入 t_source.extra_config）。这是跨圈层席(identity_fit<0.5)落地的关键开关——
    # Reddit/中文社区受众若不含 developer/ai_user，则新话题身份契合天然低，落入陌生视界。
    profiles = ""
    if source_profiles:
        dom_items = [it for it in cluster if it.get("category_code") == circle]
        for it in dom_items:
            p = source_profiles.get(it.get("source_id"))
            if p:
                profiles = p
                break
    # 信源没给受众画像时的兜底：按标题关键词推断（2026-09-10）。
    # 否则新话题画像为空 → identity_fit 走 0.5 中性，本专业信号（PCB/MATLAB/FPGA）
    # 无处落脚，只能靠陌生视界席捞——那正是"和你画像无关"误标的来源。
    if not profiles:
        _inf = persona.infer_profiles((title or "") + " " + (summary or "")[:300])
        if _inf:
            profiles = json.dumps(_inf, ensure_ascii=False)
    # 福利类型粗判：统一走 guards._welfare_type_candidate（2026-09-06 用户怒点根治）——
    # 单字「送」不再算福利信号，须命中强福利词（免费/额度/白嫖/限免/兑换码…），
    # 娱乐/家庭叙事一票否决。策略集中在 L2 护栏层，entity 只消费。
    wt = "免费额度" if _welfare_type_candidate(title) else None
    cur = conn.execute(
        """
        INSERT INTO t_topic (
            profile_id, title, summary, circle_code, status,
            discovery_channel, ai_vendor_welfare_type, source_count, origin_domain,
            applicable_profiles
        ) VALUES (?,?,?,?, 'NEW', 'auto_aggregate', ?, 0, ?, ?)
        """,
        (PROFILE_DEFAULT, title, summary, circle, wt, origin or None, profiles or None),
    )
    return {"topic_id": cur.lastrowid, "title": title, "circle_code": circle}


def run_link(conn, threshold: float = DEFAULT_THRESHOLD, create_new: bool = True) -> dict:
    """对未处理 raw_item 执行证据归并。返回统计。"""
    topic_idx = build_topic_index(conn)
    if not topic_idx:
        return {"total": 0, "linked": 0, "unmatched": 0, "rel_inserted": 0, "note": "无候选话题"}

    rows = conn.execute(
        """
        SELECT r.id, r.source_id, r.title, r.raw_content
        FROM t_raw_item r
        WHERE r.profile_id=? AND r.processed=0
        """,
        (PROFILE_DEFAULT,),
    ).fetchall()

    stats = {"total": 0, "linked": 0, "unmatched": 0, "rel_inserted": 0,
             "new_topics": 0, "clusters": 0}
    # 未匹配条目暂存（供聚类建话题）；含 source 的 category_code 用于圈层继承
    _source_cat = {
        s["id"]: s["category_code"]
        for s in conn.execute(
            "SELECT id, category_code FROM t_source WHERE profile_id=?", (PROFILE_DEFAULT,)
        )
    }
    # 信源受众画像（Reddit/中文社区等跨圈层源在 sources.json 的 profiles 字段，
    # 经 migrate 写入 t_source.extra_config.applicable_profiles）→ 继承到新话题。
    _source_profiles: dict[int, str] = {}
    for s in conn.execute("SELECT id, extra_config FROM t_source WHERE profile_id=?", (PROFILE_DEFAULT,)):
        ec = s["extra_config"]
        if not ec:
            continue
        try:
            d = json.loads(ec) if isinstance(ec, str) else ec
        except (json.JSONDecodeError, TypeError):
            d = {}
        p = (d or {}).get("applicable_profiles")
        if p:
            _source_profiles[int(s["id"])] = str(p)
    # P0-b：source_id → biz_url（建话题时推导 origin_domain 用）
    _source_url = {
        s["id"]: s["biz_url"]
        for s in conn.execute(
            "SELECT id, biz_url FROM t_source WHERE profile_id=?", (PROFILE_DEFAULT,)
        )
    }
    unmatched_items: list[dict] = []
    for r in rows:
        stats["total"] += 1
        raw_toks = tokenize((r["title"] or "") + " " + (r["raw_content"] or "")[:400])
        if not raw_toks:
            conn.execute("UPDATE t_raw_item SET processed=1 WHERE id=?", (r["id"],))
            stats["unmatched"] += 1
            continue

        best_tid, best_score = None, 0.0
        for tid, ttoks in topic_idx.items():
            sc = _match_score(raw_toks, ttoks)
            if sc is None:
                continue
            if sc > best_score:
                best_score, best_tid = sc, tid

        # 标题双向子串加成：强置信信号（如 raw 标题含话题标题片段）
        if best_tid is not None:
            bt = conn.execute("SELECT title FROM t_topic WHERE id=?", (best_tid,)).fetchone()
            if bt and bt["title"]:
                bt_title = (bt["title"] or "").lower()
                rt = (r["title"] or "").lower()
                if bt_title and rt and (bt_title in rt or rt in bt_title):
                    best_score = max(best_score, 0.5)

        if best_tid is not None and best_score >= threshold:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO t_topic_source_rel (topic_id, raw_item_id, source_id, relation_type)
                VALUES (?,?,?, 'evidence')
                """,
                (best_tid, r["id"], r["source_id"]),
            )
            stats["rel_inserted"] += cur.rowcount
            stats["linked"] += 1
        else:
            stats["unmatched"] += 1
            if create_new:
                unmatched_items.append({
                    "raw_id": r["id"],
                    "source_id": r["source_id"],
                    "category_code": _source_cat.get(r["source_id"], "general"),
                    "title": r["title"],
                    "raw_content": r["raw_content"],
                    "toks": raw_toks,
                })
        conn.execute("UPDATE t_raw_item SET processed=1 WHERE id=?", (r["id"],))

    # —— M7：未匹配条目 → 聚类自动建新话题（新圈层浮出水面的唯一通道）——
    if create_new and unmatched_items:
        clusters = _cluster(unmatched_items)
        stats["clusters"] = len(clusters)
        # P1：含 HN(JSON_API)/L1.5 博客(RSS) 高信号条目的簇优先建话题，
        # 让认知/工程浓度与 HN 顶层评论（community_signal）流到 digest。「社群优先」簇在前。
        # L2：全球创业者/中文社区系（global_entrepreneur/zh_community）同样优先，保证跨圈层视角流进 digest。
        def _is_high_signal(cl: list[dict]) -> bool:
            return any(it.get("category_code") in ("dev_entrepreneur_signal", "high_signal_blog", "global_entrepreneur", "zh_community")
                       for it in cl)
        clusters.sort(key=lambda c: (not _is_high_signal(c),))
        for cluster in clusters:
            if stats["new_topics"] >= MAX_NEW_TOPICS:
                break
            created = _create_topic_from_cluster(conn, cluster, _source_url, _source_profiles)
            if not created:
                continue
            # 簇内条目全部关联到新话题
            for it in cluster:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO t_topic_source_rel (topic_id, raw_item_id, source_id, relation_type)
                    VALUES (?,?,?, 'evidence')
                    """,
                    (created["topic_id"], it["raw_id"], it["source_id"]),
                )
            conn.execute(
                "UPDATE t_topic SET source_count=? WHERE id=?",
                (len(cluster), created["topic_id"]),
            )
            conn.execute(
                "INSERT INTO t_audit_log (profile_id, actor, action, target_type, target_id, detail)"
                " VALUES (?, 'system', 'entity_auto_topic', 'topic', ?, ?)",
                (PROFILE_DEFAULT, str(created["topic_id"]),
                 json.dumps({"cluster_size": len(cluster), "circle": created["circle_code"],
                             "source": "auto_aggregate"}, ensure_ascii=False)),
            )
            stats["new_topics"] += 1

    # P0-b 首现加成：回填 origin_domain（幂等，仅补证据齐备但缺源域名的话题）
    _backfill_origin_domains(conn)
    # P1 社区信号：从关联 raw_item 回填 community_signal（HN 顶层评论萃取结果）
    _backfill_community_signals(conn)

    conn.commit()
    return stats


def prune_rels(conn) -> dict:
    """按现行匹配规则复核存量 t_topic_source_rel，删除不合格关联（幂等）。

    2026-09-25 清理历史串写：#175 曾挂 aicrowd/Simon Willison、#162 曾挂影视帖，
    全是单通用词/年份命中写进去的。删完后对受影响话题重算 origin_domain
    （旧主源域名可能来自被删的错误证据，置空后走既有回填）。
    """
    idx = build_topic_index(conn)
    rows = conn.execute(
        """
        SELECT rel.topic_id AS tid, rel.raw_item_id AS rid, ri.title, ri.raw_content
        FROM t_topic_source_rel rel JOIN t_raw_item ri ON ri.id = rel.raw_item_id
        """
    ).fetchall()
    lost: set[int] = set()
    removed = 0
    for r in rows:
        ttoks = idx.get(r["tid"])
        ok = False
        if ttoks:
            rtoks = tokenize((r["title"] or "") + " " + (r["raw_content"] or "")[:400])
            ok = _match_score(rtoks, ttoks) is not None
        if not ok:
            conn.execute(
                "DELETE FROM t_topic_source_rel WHERE topic_id=? AND raw_item_id=?",
                (r["tid"], r["rid"]),
            )
            lost.add(r["tid"])
            removed += 1
    # 主源域名必须仍被证据支撑；丢了证据的话题置空，由既有回填按剩余证据重算
    for tid in lost:
        conn.execute("UPDATE t_topic SET origin_domain=NULL WHERE id=?", (tid,))
    origin_fixed = _backfill_origin_domains(conn)
    conn.commit()
    return {"checked": len(rows), "removed": removed, "topics_hit": len(lost),
            "origin_fixed": origin_fixed}


def _backfill_origin_domains(conn) -> int:
    """为 origin_domain 为空且有证据关联的话题补主源注册域。幂等，可重复调用。"""
    rows = conn.execute(
        """
        SELECT t.id AS tid, ri.source_id AS sid
        FROM t_topic t
        JOIN t_topic_source_rel rel ON rel.topic_id = t.id
        JOIN t_raw_item ri ON ri.id = rel.raw_item_id
        WHERE t.origin_domain IS NULL AND t.deleted = 0
        GROUP BY t.id
        """
    ).fetchall()
    if not rows:
        return 0
    src_urls = {
        s["id"]: s["biz_url"]
        for s in conn.execute("SELECT id, biz_url FROM t_source WHERE profile_id=?", (PROFILE_DEFAULT,))
    }
    n = 0
    for r in rows:
        u = src_urls.get(r["sid"])
        if not u:
            continue
        d = registrable_domain(canonical_domain(u) or "")
        if d:
            conn.execute("UPDATE t_topic SET origin_domain=? WHERE id=?", (d, r["tid"]))
            n += 1
    return n


def _backfill_community_signals(conn) -> int:
    """P1：为 community_signal 为空的话题，从关联 raw_item 回填社区信号。幂等。

    仅 HN 类 raw_item 带 community_signal（fetcher 萃取顶层评论）。一个话题可能关联
    多条证据，取最长（信息最丰富）的一条作为代表，避免拼接过长。已有非空值不被覆盖。
    """
    rows = conn.execute(
        """
        SELECT t.id AS tid, ri.community_signal AS sig
        FROM t_topic t
        JOIN t_topic_source_rel rel ON rel.topic_id = t.id
        JOIN t_raw_item ri ON ri.id = rel.raw_item_id
        WHERE ri.community_signal IS NOT NULL AND ri.community_signal <> ''
          AND t.deleted = 0
        """
    ).fetchall()
    best: dict[int, str] = {}
    for r in rows:
        tid, sig = r["tid"], r["sig"]
        if not sig:
            continue
        if tid not in best or len(sig) > len(best[tid]):
            best[tid] = sig
    n = 0
    for tid, sig in best.items():
        row = conn.execute(
            "SELECT community_signal FROM t_topic WHERE id=?", (tid,)
        ).fetchone()
        if row and (row["community_signal"] is None or row["community_signal"] == ""):
            conn.execute("UPDATE t_topic SET community_signal=? WHERE id=?", (sig, tid))
            n += 1
    return n


def reset_entity(conn):
    """清空证据关联并重置 raw_item.processed，便于重跑。"""
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("DELETE FROM t_topic_source_rel")
    conn.execute("UPDATE t_raw_item SET processed=0")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.commit()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--reset", action="store_true", help="清空关联并重跑")
    ap.add_argument("--prune", action="store_true",
                    help="按现行匹配规则复核并清理存量关联（不建新关联）")
    ap.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD)
    ap.add_argument("--no-create", action="store_true", help="关闭未匹配自动建话题（仅关联）")
    args = ap.parse_args()
    conn = get_connection()
    try:
        if args.reset:
            reset_entity(conn)
            print("[entity] 已重置关联与 processed 标记")
        if args.prune:
            p = prune_rels(conn)
            print(f"[entity] prune: 复核 {p['checked']} | 清理 {p['removed']} 条脏关联"
                  f"（波及 {p['topics_hit']} 话题）| origin_domain 重算 {p['origin_fixed']}")
            if not args.reset:
                return
        stat = run_link(conn, threshold=args.threshold, create_new=not args.no_create)
        rel_total = conn.execute("SELECT COUNT(*) n FROM t_topic_source_rel").fetchone()["n"]
        print(f"[entity] 处理 {stat['total']} | 关联 {stat['linked']} | 未匹配 {stat['unmatched']}"
              f" | 自动建话题 {stat['new_topics']}（{stat['clusters']} 簇）"
              f" | 本轮新写关联 {stat['rel_inserted']} | 关联表总量 {rel_total}")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
