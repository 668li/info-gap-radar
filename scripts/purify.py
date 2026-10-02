#!/usr/bin/env python3
"""
purify.py — 信息提纯聚合（用户 2026-08-15 需求："开发一个对信息提纯聚合功能"）

把雷达采集的原始信息（raw_item）做两级加工：
1. 提纯（Purify）：按信号强度给每条 raw 打分分级，噪声下沉、高信号浮出。
   - 高信号词（融资/收购/发布/开源/免费/突破/AI/芯片…）+ 领域词 → 加分
   - 噪声词（明星/综艺/八卦/球赛/券后…）→ 降级
   - 来源可信度加权（财联社/华尔街见闻/AI热点 > 大众榜）
   - 近 N 天首现的"新实体" → 加分（信息差 = 别人不知道）
2. 聚合（Aggregate）：按已建话题（t_topic）把 raw 归组，提炼每个主题的
   「核心信息差」+ 信号标签 + 来源与链接；未建话题的高分 raw 作独立信号列出。

输出：reports/信息差提纯聚合_YYYY-MM-DD.md（纯 Markdown，符合用户交付物偏好）
用法：python purify.py [--days 1] [--min-score 30] [--top 30]
零依赖：仅标准库。
"""
from __future__ import annotations

import argparse
import sqlite3
import os
import sys
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from db import DEFAULT_DB_PATH, get_connection, PROFILE_DEFAULT  # noqa: E402
import interaction  # noqa: E402  # L0 可验证奖励层（Verifiability 框架）
import score_core  # noqa: E402  # L1 核心评分纯函数（单点真相，见 score_core.py）
from score_core import score_item, signal_tags  # noqa: E402
import guards  # noqa: E402  # L2 护栏插件层（硬剔除/福利闸门/已知命中，见 guards.py）
from guards import run_guards, ItemCtx  # noqa: E402
import learned_baseline  # noqa: E402  # L3 习得基线（手写先验 + 交互习得，见 learned_baseline.py）

# 闭环反馈信号集（优先复用 feedback_engine 的归一化定义；模块未就绪时本地兜底）。
try:
    from feedback_engine import POSITIVE as FB_POS, NEGATIVE as FB_NEG  # noqa: E402
except Exception:  # pragma: no cover
    FB_POS = {"useful", "有用", "薅到了", "已领取"}
    FB_NEG = {"noise", "无关", "过期", "已失效", "骗局"}

# ---------------- 信号词表 ----------------
# 评分所需的信号词表 / 来源权重 / 已知惩罚 已统一迁移至 score_core.py（L1 单点真相）。
# 此处不再重复定义，purify 通过 score_item() 调用。

# ---------------- 海外源自动翻译（DeepSeek，复用用户 $DEEPSEEK_API_KEY） ----------------
#: 翻译 API 固定端点（模块常量，非用户可控；SSRF 静态审计锚点 2026-09-26）
DEEPSEEK_API_URL = "https://api.deepseek.com/v1/chat/completions"

def _needs_translate(title: str) -> bool:
    """中文占比低（<25%）或纯外文（拉丁/西里尔等）→ 需翻译。"""
    if not title:
        return False
    cn = sum(1 for ch in title if "\u4e00" <= ch <= "\u9fff")
    # 任意字母（含西里尔/拉丁等外文），排除中文
    foreign = sum(1 for ch in title if ch.isalpha() and not ("\u4e00" <= ch <= "\u9fff"))
    if foreign == 0:
        return False  # 无外文，纯中文/符号/数字
    if cn == 0:
        return True  # 纯外文（英文/俄文…）
    # 2026-10-01 修正：占比分母只算字母——空格/数字不稀释中文占比，
    # 「ChatGPT Pro 200 补偿的 62500 Credits 到账了」这类中文为主的混排
    # 标题曾被误判待翻译，白白污染自译队列。
    alpha = foreign + cn
    return cn < 0.25 * alpha

def _translate_chunk(key: str, texts: list, timeout: int = 60) -> dict:
    """翻译单个小批次（≤CHUNK 条），返回 {src: 简体中文}。失败返回空 dict。"""
    import json, ssl, urllib.request
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    payload = json.dumps({
        "model": "deepseek-chat",
        "messages": [{"role": "user", "content":
            "将以下英文内容逐条翻译为简体中文。以 JSON 数组返回，元素顺序与输入一致，"
            "每个元素为对应译文，不要任何额外文字或解释。\n输入：" +
            json.dumps(texts, ensure_ascii=False)}],
        "temperature": 0.3,
        "max_tokens": max(500, sum(len(t) // 2 + 30 for t in texts) + 200),
    }).encode()
    _u = urllib.parse.urlparse(DEEPSEEK_API_URL)
    if _u.scheme != "https" or _u.hostname != "api.deepseek.com":
        raise ValueError(f"翻译 API 端点被篡改: {DEEPSEEK_API_URL!r}")
    req = urllib.request.Request(
        DEEPSEEK_API_URL, data=payload,
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        method="POST",
    )
    last_err = None
    for _ in range(2):  # 重试一次
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
                j = json.loads(r.read())
            ans = j["choices"][0]["message"]["content"].strip()
            arr = json.loads(ans)
            if isinstance(arr, list) and len(arr) == len(texts):
                return {s: (d or s) for s, d in zip(texts, arr)}
            last_err = f"返回长度不符({len(arr)}!={len(texts)})"
        except Exception as e:
            last_err = f"{type(e).__name__}: {e}"
    print(f"[purify] 翻译批次失败: {last_err}")
    return {}

def _translate_via_deepseek(key: str, texts: list) -> dict:
    """批量翻译：输入英文列表 → {src: 简体中文}。内部按 CHUNK 切片，失败返回空 dict。"""
    if not texts:
        return {}
    CHUNK = 15
    out: dict = {}
    for i in range(0, len(texts), CHUNK):
        out.update(_translate_chunk(key, texts[i:i + CHUNK]))
    return out

def build_translation(conn, titles: list) -> tuple:
    """查缓存 + 批量翻译。返回 (cache{原文:译文}, untranslated{需译但未译的集合})。

    降级不致命（对抗式分析第 4 刀）：无 key / 超时 / API 异常 → 该批外文进 untranslated，
    报告照常生成并标「🌐未译」，绝不中断其余信息差产出。
    """
    key = os.environ.get("DEEPSEEK_API_KEY")
    uniq = list(dict.fromkeys(t for t in titles if t and _needs_translate(t)))
    if not uniq:
        return {}, set()
    cache: dict = {}
    try:
        rows = conn.execute(
            "SELECT src, dst FROM t_translation WHERE src IN ({})".format(",".join("?" * len(uniq))),
            uniq,
        ).fetchall()
        for s, d in rows:
            cache[s] = d
    except Exception:
        pass
    todo = [t for t in uniq if t not in cache]
    if todo and key:
        try:
            got = _translate_via_deepseek(key, todo)
            for s, d in got.items():
                cache[s] = d
            if got:
                try:
                    conn.executemany(
                        "INSERT OR IGNORE INTO t_translation(src, dst) VALUES(?, ?)",
                        [(s, d) for s, d in got.items()],
                    )
                    conn.commit()
                except Exception:
                    pass
        except Exception as e:  # 翻译整批失败也只降级，不致命
            print(f"[purify] 翻译调用失败，降级为原文：{type(e).__name__}: {e}")
    untranslated = set(uniq) - set(cache.keys())
    return cache, untranslated

def _disp(zh, orig, limit: int = 90, untranslated: bool = False) -> str:
    """渲染：中文为主，原文小字。无译文则原样。

    untranslated=True 表示该标题本需翻译但翻译层不可用（无 key/超时/异常）→
    明确标「🌐未译」，让勇谚区分"系统决定不译"与"翻译挂了没译"（第 4 刀·降级不致命）。
    """
    zh = (zh or "").strip()
    orig = (orig or "").strip()
    if untranslated and not zh:
        return f"🌐未译：{orig[:limit]}"
    if zh and zh != orig:
        return f"**{zh[:limit]}**　_{orig}_"
    return orig[:limit]


def _known_tag(it: dict) -> str:
    """命中「勇谚已知」基线 → 渲染「⚠️你可能已知」标注（降权+标注双管齐下）。"""
    return "　⚠️你可能已知" if it.get("known") else ""


def _compute_eff(base: float, useful_n: int, noise_n: int, impressions: int) -> float:
    """闭环有效分（对抗式分析第 2 刀）：先验分 + 显式反馈 − 噪声 − 曝光衰减。

    - 你标过"有用" → 加权上浮（最多 +24），好东西留住。
    - 你标过"无效/过期" → 加权下压（最多 −40），垃圾沉底。
    - 见过多轮(≥3)却从没标有用 → 注意力贬值系数（0.6，≥5 轮降到 0.35）：
      反复出现但你从不感兴趣，说明它不配占认知跃迁位。
    """
    adj = base + min(useful_n * 6, 24) - min(noise_n * 20, 40)
    if impressions >= 5 and useful_n == 0 and noise_n == 0:
        factor = 0.35
    elif impressions >= 3 and useful_n == 0 and noise_n == 0:
        factor = 0.6
    else:
        factor = 1.0
    return max(0.0, adj) * factor


def _fb_tag(card: dict) -> str:
    """渲染话题级闭环标记：你曾标有用/无效、或长期曝光未互动→衰减。"""
    u = card.get("fb_useful", 0)
    no = card.get("fb_noise", 0)
    imp = card.get("impressions", 0)
    tags = []
    if u:
        tags.append(f"✅你标过有用×{u}")
    if no:
        tags.append(f"🚫你标过无效×{no}")
    if imp >= 3 and u == 0 and no == 0:
        tags.append(f"🔁已见{imp}次·衰减")
    return ("　" + "　".join(tags)) if tags else ""

# 来源可信度权重（SOURCE_HIGH / SOURCE_MID / ENTERTAIN_SOURCES）已迁移至 score_core.py。

# 福利型来源 / 福利闸门相关常量与函数（WELFARE_* / COURSE_NOISE / WELFARE_OFFTOPIC /
# _is_welfare / _welfare_eligible）已统一迁移至 guards.py（L2 护栏插件层）。

# 「勇谚已知」基线命中惩罚（KNOWN_PENALTY）已迁移至 score_core.py，在 score_item() 内施加。

# 源交租金宽限期（天）：连续这么久未产出 福利/S/A 的信源 → radar.py rent 可自动 PAUSE。
RENT_GRACE_DAYS = 14


def _parse_extra(extra: str | None) -> tuple:
    """解析 t_raw_item.extra(JSON 字符串) → (category_id, like_count, posts_count, tags)。"""
    if not extra:
        return (None, 0, 0, [])
    try:
        import json as _json
        m = _json.loads(extra)
        return (m.get("category_id"), m.get("like_count") or 0, m.get("posts_count") or 0, m.get("tags") or [])
    except Exception:
        return (None, 0, 0, [])


def _welfare_type_for_title(title: str) -> str:
    """依据标题归类福利类型（兼容别名）：归类逻辑统一在 guards.welfare_type_for_title
    （2026-09-30 起三路径同尺，内测/公测/beta 族归「内测名额」）。"""
    return guards.welfare_type_for_title(title) or "免费额度"


def tag_welfare_topics(conn, source_id: int = 750, default_type: str = "免费额度") -> int:
    """把浏览器福利通道(linux.do 羊毛板 cat=36)抓回、但 ai_vendor_welfare_type 仍为空的话题
    补打福利类型。

    根因：entity.py 建话题时只按「标题关键词(免费/额度…)」判福利，忽略了 raw_item.extra
    里浏览器通道已带上的 category_id=36 元数据；purify 的 is_welfare 判定(guards 识别
    cat=36)结果此前也从未回写话题。本函数补全回写，使 digest/report/query 能识别这些福利。
    幂等：仅当 ai_vendor_welfare_type 为空才写。返回打标数量。
    """
    cur = conn.cursor()
    rows = cur.execute(
        """
        SELECT DISTINCT t.id, t.title
        FROM t_topic t
        JOIN t_topic_source_rel rel ON rel.topic_id = t.id
        JOIN t_raw_item ri ON ri.id = rel.raw_item_id
        WHERE rel.source_id = ? AND t.deleted = 0
          AND (t.ai_vendor_welfare_type IS NULL OR t.ai_vendor_welfare_type = '')
          AND ri.extra LIKE '%"category_id": 36%'
        """,
        (source_id,),
    ).fetchall()
    n = 0
    for r in rows:
        wtype = _welfare_type_for_title(r["title"] or "")
        cur.execute(
            "UPDATE t_topic SET ai_vendor_welfare_type = ? WHERE id = ?",
            (wtype, r["id"]),
        )
        n += 1
    if n:
        conn.commit()
    return n


def tag_welfare_by_title(conn, source_ids: list[int]) -> int:
    """按标题强福利词给指定源的未打标话题补 ai_vendor_welfare_type（2026-09-25 P0-A）。

    tag_welfare_topics 只认浏览器通道 cat=36 元数据，TG 线报/free-* 类源永远打不上
    标——这是 wool-audit 里"线报源零羊毛转化"的标注瓶颈根因。本函数补通用路径：
    guards 强福利词命中（含娱乐叙事否决）→ _welfare_type_for_title 定类型。
    幂等：仅当 ai_vendor_welfare_type 为空才写。返回打标数量。
    """
    if not source_ids:
        return 0
    placeholders = ",".join("?" * len(source_ids))
    rows = conn.execute(
        f"""
        SELECT DISTINCT t.id, t.title
        FROM t_topic t
        JOIN t_topic_source_rel rel ON rel.topic_id = t.id
        WHERE rel.source_id IN ({placeholders}) AND t.deleted = 0
          AND (t.ai_vendor_welfare_type IS NULL OR t.ai_vendor_welfare_type = '')
        """,
        tuple(int(s) for s in source_ids),
    ).fetchall()
    n = 0
    for r in rows:
        title = r["title"] or ""
        if not guards._welfare_type_candidate(title):
            continue
        wtype = _welfare_type_for_title(title)
        if not wtype:
            continue
        conn.execute(
            "UPDATE t_topic SET ai_vendor_welfare_type = ? WHERE id = ?",
            (wtype, r["id"]),
        )
        n += 1
    if n:
        conn.commit()
    return n


def _score_raw(title: str, source_name: str, is_new_entity: bool, is_welfare: bool) -> int:
    """提纯打分：0-100 信号强度（已委托 score_core.score_item，仅保留兼容壳）。

    L1 重构后评分逻辑统一在 score_core.py；此函数仅作向后兼容壳，
    不含已知/论坛惩罚（run() 通过 score_item 一次性传入）。
    """
    return score_core.score_item(
        title, source_name, is_new=is_new_entity, is_welfare=is_welfare,
    )


def _signal_tags(title: str) -> list[str]:
    """提取信号标签（命中哪些强信号词）。委托 score_core.signal_tags。"""
    return score_core.signal_tags(title)


def _new_entity_cache(conn: sqlite3.Connection, days: int = 3) -> set[str]:
    """近 days 天出现过的标题词集合（用于"首现"判断）。"""
    cut = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = conn.execute(
        "SELECT title FROM t_raw_item WHERE fetched_at>=? AND processed=1", (cut,)
    ).fetchall()
    return set((r[0] or "").strip() for r in rows)


def _load_known(conn: sqlite3.Connection) -> list[tuple]:
    """加载「勇谚已知」基线 → [(alias_lower, concept), ...]。表不存在/空则返回 []。"""
    try:
        rows = conn.execute(
            "SELECT concept, aliases FROM t_known_baseline WHERE profile_id=?",
            (PROFILE_DEFAULT,),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    out = []
    try:
        import json as _json
        for concept, aliases in rows:
            for a in _json.loads(aliases or "[]"):
                a = (a or "").strip().lower()
                if a:
                    out.append((a, concept))
    except Exception:
        return out
    return out


def _load_feedback(conn: sqlite3.Connection) -> dict:
    """加载话题反馈聚合 → {topic_id: (useful_n, noise_n)}。复用 t_feedback（CLI/digest 共用）。

    ADR 0010 L3（2026-09-30）：排除机器核验行（reason 带 verify: 前缀）——
    auto-verify「可领→有用」是机器自评，计入 eff 会伪装成用户认可。"""
    try:
        rows = conn.execute(
            "SELECT topic_id, feedback, COUNT(*) FROM t_feedback "
            "WHERE profile_id=? AND (reason IS NULL OR reason NOT LIKE 'verify:%') "
            "GROUP BY topic_id, feedback",
            (PROFILE_DEFAULT,),
        ).fetchall()
    except sqlite3.OperationalError:
        return {}
    out: dict[int, tuple] = {}
    for tid, fb, n in rows:
        if tid is None:
            continue
        u, no = out.get(tid, (0, 0))
        if fb in FB_POS:
            u += n
        elif fb in FB_NEG:
            no += n
        out[tid] = (u, no)
    return out


def _load_impressions(conn: sqlite3.Connection) -> dict:
    """加载话题曝光次数 → {topic_id: n}。表/列不存在则返回 {}。"""
    try:
        rows = conn.execute(
            "SELECT id, impressions FROM t_topic WHERE profile_id=?", (PROFILE_DEFAULT,)
        ).fetchall()
    except sqlite3.OperationalError:
        return {}
    return {r[0]: (r[1] or 0) for r in rows}


# 全局硬剔除（游戏/课程，用户 2026-08-17 立场）已迁移至 guards.py（L2 护栏插件层）。


def run(days: int = 1, min_score: int = 30, top: int = 30) -> Path:
    conn = get_connection()
    try:
        cut_dt = datetime.now(timezone.utc) - timedelta(days=days)
        cut = cut_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        # 当日 raw（processed）；仅取 ACTIVE 且未删除信源的条目——
        # PAUSED/已删信源的"历史残留"条目不再进入提纯（pause 不仅停未来抓取，也清退存量噪音）。
        raws = conn.execute(
            """SELECT r.id, r.title, r.url, r.published_at, r.source_id, s.name, r.extra
               FROM t_raw_item r JOIN t_source s ON s.id=r.source_id
               WHERE r.fetched_at>=? AND (r.fraud_flag IS NULL OR r.fraud_flag=0)
                 AND s.status='ACTIVE' AND (s.deleted=0 OR s.deleted IS NULL)
               ORDER BY r.id""",
            (cut,),
        ).fetchall()
        # 近 3 天标题集合（首现判断）
        recent_titles = _new_entity_cache(conn, days=3)
        # 话题关联：topic -> [raw_id...]
        rel = conn.execute(
            """SELECT topic_id, raw_item_id FROM t_topic_source_rel
               WHERE raw_item_id IN (SELECT id FROM t_raw_item WHERE fetched_at>=?)""",
            (cut,),
        ).fetchall()
        topic2raw: dict[int, list[int]] = defaultdict(list)
        raw2topic: dict[int, int] = {}
        for tid, rid in rel:
            topic2raw[tid].append(rid)
            raw2topic[rid] = tid
        # 话题信息
        topic_info = {}
        for t in conn.execute(
            """SELECT id, title, info_gap_degree, comprehensive_score, novelty_score, identity_fit
               FROM t_topic WHERE (deleted=0 OR deleted IS NULL)"""
        ).fetchall():
            topic_info[t[0]] = t

        # ---- 提纯：逐条打分 ----
        scored: list[dict] = []
        noise_cnt = 0
        KNOWN = learned_baseline.merged_known(conn)  # 「勇谚已知」基线（L3：手写先验 + 交互习得）
        FB = _load_feedback(conn)      # 闭环反馈聚合：{topic_id: (useful_n, noise_n)}
        IMP = _load_impressions(conn)  # 话题曝光次数：{topic_id: n}
        for rid, title, url, pub, sid, sname, extra in raws:
            if not title:
                continue
            cat_id, likes, posts, forum_tags = _parse_extra(extra)
            is_new = title.strip() not in recent_titles
            # L2：护栏插件链（硬剔除 / 福利闸门 / 已知命中），命中 drop 即沉底不出报告
            ctx = ItemCtx(title=title, sname=sname, cat_id=cat_id, is_new=is_new)
            run_guards(ctx, KNOWN)
            if ctx.drop:
                noise_cnt += 1
                continue
            is_welfare = ctx.is_welfare
            is_known = ctx.is_known
            known_concepts = ctx.known_concepts
            # 论坛灌水下沉：非福利 + 低互动（likes<2 且 posts<3）→ 判噪声
            forum_low = (not is_welfare and cat_id is not None and likes < 2 and posts < 3)
            # L1：核心评分交给 score_core.score_item（单点真相，含已知/论坛惩罚，行为零偏差）
            s = score_item(
                title, sname, is_new=is_new, is_welfare=is_welfare,
                is_known=is_known, forum_low=forum_low,
            )
            if s < 30:
                noise_cnt += 1
                continue  # 噪声/低值，直接下沉不展示
            tags = signal_tags(title)
            tid = raw2topic.get(rid)
            scored.append(dict(
                rid=rid, title=title, url=url, pub=pub, src=sname, sid=sid,
                score=s, tags=tags, tid=tid, is_new=is_new, welfare=is_welfare,
                known=is_known, known_concepts=known_concepts,
                cat=cat_id, likes=likes, posts=posts, forum_tags=forum_tags,
            ))

        # 福利型信息差单独成区（用户占比要多 → 报告置顶）
        welfare_items = sorted(
            [it for it in scored if it["welfare"]], key=lambda it: it["score"], reverse=True,
        )

        # ---- 聚合：按话题归组 ----
        groups: dict[int, dict] = {}
        standalone: list[dict] = []
        for it in scored:
            if it["tid"] and it["tid"] in topic_info:
                g = groups.setdefault(it["tid"], dict(items=[], best=it, scores=[]))
                g["items"].append(it)
                g["scores"].append(it["score"])
                if it["score"] > g["best"]["score"]:
                    g["best"] = it
            else:
                standalone.append(it)

        # 主题卡片（按组内最高分排序）
        cards = []
        for tid, g in groups.items():
            ti = topic_info[tid]
            best = g["best"]
            tags = list(dict.fromkeys(t for it in g["items"] for t in it["tags"]))[:4]
            cards.append(dict(
                tid=tid,
                title=(ti[1] or best["title"])[:120],
                best=best,
                n=len(g["items"]),
                max_score=max(g["scores"]),
                tags=tags,
                info_gap=ti[2] or 0,
                novelty=ti[4] or 0,
            ))
        cards.sort(key=lambda c: (c["max_score"], c["novelty"]), reverse=True)

        # 闭环（第 2 刀）：把显式反馈 + 曝光次数折算为有效分，并附标记
        for c in cards:
            tid = c["tid"]
            u, no = FB.get(tid, (0, 0))
            c["fb_useful"] = u
            c["fb_noise"] = no
            c["impressions"] = IMP.get(tid, 0)
            c["eff"] = _compute_eff(c["max_score"], u, no, c["impressions"])
        cards.sort(key=lambda c: (c["eff"], c["novelty"]), reverse=True)
        standalone.sort(key=lambda it: it["score"], reverse=True)

        # L0 可验证奖励：被动记录 impression 事件（分母），供未来奖励率闭环。
        # 仅记 topic 级曝光（卡片），不动报告、不阻塞生成；失败仅告警。
        try:
            _imp_items = [(c["tid"], None) for c in cards]
            _n_imp = interaction.log_impressions(conn, _imp_items)
        except Exception as e:  # pragma: no cover
            _n_imp = 0
            print(f"[purify] 印象事件记录失败(不影响报告): {type(e).__name__}: {e}")

        # ---- 翻译：海外源英文标题 → 简体中文（自动，复用 DeepSeek key，命中缓存不重复调）----
        # 第 4 刀·降级不致命：任何翻译异常都只降级为原文+标「未译」，绝不中断报告生成。
        try:
            _tmap, UNTR = build_translation(conn, [it["title"] for it in scored] + [c["title"] for c in cards])
        except Exception as e:
            print(f"[purify] 翻译层异常，整体降级为原文：{type(e).__name__}: {e}")
            _tmap, UNTR = {}, set()
        for it in scored:
            it["title_zh"] = _tmap.get(it["title"])
            it["untranslated"] = it["title"] in UNTR
        for c in cards:
            c["title_zh"] = _tmap.get(c["title"])
            c["untranslated"] = c["title"] in UNTR
        untranslated_cnt = len(UNTR)

        # ---- 输出 Markdown ----
        today = date.today().isoformat()
        out_dir = Path(__file__).resolve().parent.parent / "reports"
        out_dir.mkdir(exist_ok=True)
        out = out_dir / f"信息差提纯聚合_{today}.md"
        total = len(raws)
        kept = len(scored)
        s_cnt = sum(1 for it in scored if it["score"] >= 75)
        a_cnt = sum(1 for it in scored if 55 <= it["score"] < 75)
        b_cnt = sum(1 for it in scored if 30 <= it["score"] < 55)
        known_cnt = sum(1 for it in scored if it.get("known"))
        # 「勇谚已知」降级：已知项绝不进 S 级（认知跃迁）；无强信号的已知项也不进 A 级（重要位置）。
        # 已知且有强信号（发布/融资/开源…）→ 允许进 A 级但渲染标注「你可能已知」。
        _best_known = lambda c: bool(c["best"].get("known"))
        _best_signal = lambda c: bool(c["best"].get("tags"))
        # 闭环（第 2 刀）：用有效分 eff 而非原始 max_score 做 S/A 门禁 → 反馈/衰减生效
        cards_s = [c for c in cards if c["eff"] >= 75 and not _best_known(c)]
        cards_a = [c for c in cards if 55 <= c["eff"] < 75
                   and not (_best_known(c) and not _best_signal(c))]
        fb_marked = sum(1 for c in cards if c.get("fb_useful") or c.get("fb_noise"))

        L: list[str] = []
        L.append(f"# 信息差提纯聚合 · {today}")
        L.append("")
        L.append(f"> 原始信息 **{total}** 条 → 提纯保留 **{kept}** 条（去噪率 {100 - round(kept * 100 / max(total, 1))}%）"
                 f"｜ 🎁 福利 {len(welfare_items)}｜S 级 {s_cnt}｜A 级 {a_cnt}｜B 级 {b_cnt}｜已知降权 {known_cnt}｜闭环标记 {fb_marked}｜未译 {untranslated_cnt}｜印象 {_n_imp}")
        L.append("")

        # 🎁 福利型信息差（用户占比要多 → 置顶）
        L.append("## 🎁 今日福利快报（免费资源/新服务 · 别人不知道的，占比最多）")
        L.append("")
        if welfare_items:
            # 按来源分组展示，确保每个福利源都出现（用户要福利占比多，不按 score 截断挤掉新源）
            w_by_src: dict[str, list] = {}
            for it in welfare_items:
                w_by_src.setdefault(it["src"], []).append(it)
            for sname, items in w_by_src.items():
                L.append(f"### 🔹 {sname}（{len(items)} 条）")
                for it in items[:12]:
                    if it["title"].startswith(("Add ", "New ")):
                        tag_w = "🆕新增"
                    elif it.get("cat") == 36:
                        tag_w = "🐑羊毛"
                    else:
                        tag_w = "🔄更新"
                    L.append(f"- **{tag_w}** {_disp(it.get('title_zh'), it['title'], untranslated=it.get('untranslated'))} ｜[{it['src']}]({it['url']}){_known_tag(it)}")
                if len(items) > 12:
                    L.append(f"  - …（其余 {len(items) - 12} 条略）")
        else:
            L.append("（今日无新增免费资源条目）")
        L.append("")

        L.append("## 📡 S 级 · 强信号主题（信息差浓度最高，优先读）")
        L.append("")
        shown_s = cards_s if top == 0 else cards_s[:top]
        if shown_s:
            for c in shown_s:
                b = c["best"]
                tag_s = " ".join(f"`{t}`" for t in c["tags"]) or "—"
                L.append(f"### {_disp(c.get('title_zh'), c['title'], limit=70, untranslated=c.get('untranslated'))}{_fb_tag(c)}")
                L.append(f"- **核心信息差**：{_disp(b.get('title_zh'), b['title'], limit=80, untranslated=b.get('untranslated'))}（{b['src']} 首现={'是' if b['is_new'] else '否'}）{_known_tag(b)}")
                L.append(f"- **信号**：{tag_s}｜来源 {c['n']} 条｜信息差度 {c['info_gap']}｜新奇 {c['novelty']:.2f}")
                L.append(f"- **链接**：{b['url']}")
                L.append("")
        else:
            L.append("（今日暂无 S 级强信号主题）")
            L.append("")
        L.append("## 🅰️ A 级 · 有价值主题")
        L.append("")
        shown_a = cards_a if top == 0 else cards_a[:top]
        if shown_a:
            for c in shown_a:
                b = c["best"]
                L.append(f"- {_disp(c.get('title_zh'), c['title'], limit=70, untranslated=c.get('untranslated'))} ｜{b['src']}｜{b['url']}{_known_tag(b)}{_fb_tag(c)}")
        else:
            L.append("（今日无 A 级主题）")
            L.append("")
        L.append(f"## 🅱️ B 级 · 独立信号（每源前 3 条，避免高量源淹没小众源 · 共 {len(standalone)} 条未聚合）")
        L.append("")
        # 按来源分组，每源展示前 3 条：保证 TG/小众策展源可见（用户原则：全量不精选、不要丢）
        by_src: dict[str, list] = defaultdict(list)
        for it in standalone:
            by_src[it["src"]].append(it)
        shown = 0
        for sname in sorted(by_src, key=lambda s: -max(x["score"] for x in by_src[s])):
            for it in by_src[sname][:3]:
                if it.get("welfare"):
                    continue  # 已置顶在 🎁 福利区，B 级不重复列
                L.append(f"- [{it['score']}] {_disp(it.get('title_zh'), it['title'], limit=60, untranslated=it.get('untranslated'))} ｜{it['src']}｜{it['url']}{_known_tag(it)}")
                shown += 1
                if shown >= 150:
                    break
            if shown >= 150:
                break
        if not shown:
            L.append("（今日无独立信号）")
        L.append("")
        L.append("---")
        L.append("")
        L.append(f"*提纯规则：信号词（融资/发布/开源/免费/突破…）+领域词（AI/芯片/创业/认知…）+来源可信度 + 近3天首现加分；"
                 f"噪声词（明星/综艺/八卦/球赛/券后…）下沉。共处理 {total} 条，噪声/低值剔除 {noise_cnt} 条。*")

        # 闭环（第 2 刀）：记录本轮实际曝光的话题（驱动后续衰减）
        shown_ids = [c["tid"] for c in (shown_s + shown_a) if c.get("tid")]
        if shown_ids:
            conn.execute(
                "UPDATE t_topic SET impressions = impressions + 1 WHERE id IN ({})".format(
                    ",".join("?" * len(shown_ids))),
                shown_ids,
            )
            conn.commit()
        L.append(f"*闭环反馈（第 2 刀）：本批记录曝光 **{len(shown_ids)}** 个话题；其中 **{fb_marked}** 个你已有显式标记"
                 f"（有用/无效），实时驱动重排与「见过多轮未标有用→衰减」。"
                 f"喂养回路：`python radar.py feedback <话题id> useful|noise` 或 `python radar.py digest --ack/--skip`。*")

        # 源交租金（第 3 刀·被动跟踪）：记录本轮"交租"信源（不直接 PAUSE，PAUSE 由 radar.py rent 执行）
        rent_sids = {it["sid"] for it in scored if it.get("welfare") or it.get("tid")}
        if rent_sids:
            conn.execute(
                "UPDATE t_source SET last_rent_paid=? WHERE id IN ({})".format(
                    ",".join("?" * len(rent_sids))),
                [today, *rent_sids],
            )
            conn.commit()
        L.append(f"*源交租金（第 3 刀·跟踪）：本轮 **{len(rent_sids)}** 个信源交付了福利/S/A 租金（已记录 last_rent_paid）。"
                 f"连续 {RENT_GRACE_DAYS} 天未交租将自动 PAUSE（执行 `python radar.py rent [--apply]`）。*")

        # 第 4 刀·翻译降级不致命：明确告知哪些外文因翻译层不可用而未译，报告照常生成
        if untranslated_cnt:
            L.append(f"*🌐 翻译降级：本批 **{untranslated_cnt}** 条外文因翻译层不可用（无 key / 超时 / 异常）未译，"
                     f"已标「🌐未译」继续出报告，其余信息差不受影响。恢复 $DEEPSEEK_API_KEY 后下轮自动补译。*")

        out.write_text("\n".join(L), encoding="utf-8")
        # 福利回写（根因修复）：浏览器羊毛板(cat=36)话题此前从未被标 ai_vendor_welfare_type，
        # 导致 digest/report/query 看不到。purify 已用 guards 正确识别 is_welfare，这里补写回话题。
        try:
            _n_tag = tag_welfare_topics(conn)
            if _n_tag:
                print(f"[purify] 福利回写：{_n_tag} 个话题补打 ai_vendor_welfare_type")
        except Exception as e:  # 回写失败绝不拖垮报告生成（降级不致命）
            print(f"[purify] 福利回写跳过(不影响报告): {type(e).__name__}: {e}")
        # 控制台摘要
        print(f"[purify] 原始 {total} → 保留 {kept}（S{s_cnt}/A{a_cnt}/B{b_cnt}）｜去噪 {noise_cnt}")
        print(f"[purify] 报告：{out}")
        for c in cards_s[:5]:
            print(f"  [S] {c['title'][:50]}  {c['max_score']}")
        return out
    finally:
        conn.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="信息提纯聚合：raw → 分级 + 主题，输出 Markdown 报告")
    ap.add_argument("--days", type=int, default=1, help="统计最近 N 天（默认 1）")
    ap.add_argument("--min-score", type=int, default=30, help="保留最低分（默认 30，低于即噪声）")
    ap.add_argument("--top", type=int, default=30, help="每级最多展示条数")
    a = ap.parse_args()
    run(days=a.days, min_score=a.min_score, top=a.top)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
