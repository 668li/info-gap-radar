"""
info-gap-radar · M7 主动探索层 ① 新奇度奖励（novelty.py）

核心思想（RL 内在奖励 intrinsic reward）：
    一个系统如果只奖励"已知形态"，就会永远停在既有模式里——这正是上一版
    "固定信号正则"的病灶。主动探索 = 对"没见过的东西"天然好奇：
    - 话题与历史越不像 → 越可能是新矿脉（相似度新奇）
    - 标题里出现从未见过的厂商/产品实体 → 越可能是新矿点（实体新奇）
    - 话题来自新接入的信源 → 越可能是刚被发现的开采点（信源新奇）

novelty_score ∈ [0,1] = 0.5×sim + 0.3×entity + 0.2×source
    进评分时映射到 1-5 同量纲：novelty_dim = 1 + 4×novelty_score。

实体词典持久化：t_runtime_config(config_key='entity_lexicon') = {entity: count}
    score.py 每轮评分先"建词典"（把全量标题实体并入），下一轮起，
    新话题里出现的新实体才算"新"——存量话题自然收敛到低新奇，新话题脱颖而出。

零依赖，纯 stdlib。复用 entity.tokenize 做标题相似度。
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone

import entity
from db import PROFILE_DEFAULT

CONFIG_KEY_LEXICON = "entity_lexicon"

# 英文实体：首字母大写的 CamelCase / 全大写缩写（品牌/产品名）
_ENT = re.compile(r"[A-Z][A-Za-z0-9]{1,15}")
# 中文品牌/产品词（无法靠大小写识别，预置常见词表）
_CN_BRANDS = [
    "千问", "豆包", "可灵", "智谱", "硅基流动", "阶跃星辰", "文心一言", "讯飞星火",
    "火山引擎", "腾讯混元", "华为云", "天工", "月之暗面", "深度求索", "通义", "智果",
    "混元", "龙猫", "长亭", "云智", "星火", "快手", "美团", "百度", "阿里", "腾讯",
    "字节", "京东", "华为", "小米", "民生", "招行", "浦发", "平安", "农行", "招商银行",
]
# 通用词排除（首字母大写但无实体意义）
_ENT_STOP = {
    "App", "New", "Max", "Pro", "Open", "Free", "Vip", "Beta", "Api", "Web",
    "Net", "Site", "News", "Chat", "Tool", "Git", "Hub", "Student", "Plan",
    "Token", "Tokens", "Tier", "Flash", "Lite", "Standard", "Plus", "Prime",
    "Daily", "Monthly", "Weekly", "Official", "V4", "V5", "K3", "3d", "2d",
}


def extract_entities(title: str | None) -> set[str]:
    """从标题提取品牌/产品实体（英文 CamelCase + 预置中文词表）。"""
    if not title:
        return set()
    out: set[str] = set()
    for m in _ENT.finditer(title):
        w = m.group()
        if w not in _ENT_STOP and w.lower() not in entity.STOP_TOKENS:
            out.add(w)
    for b in _CN_BRANDS:
        if b in title:
            out.add(b)
    return out


def load_lexicon(conn) -> dict:
    """读实体词典（entity → 出现次数）。"""
    row = conn.execute(
        "SELECT config_value FROM t_runtime_config WHERE profile_id=? AND config_key=?",
        (PROFILE_DEFAULT, CONFIG_KEY_LEXICON),
    ).fetchone()
    if not row:
        return {}
    try:
        d = json.loads(row[0])
        return d if isinstance(d, dict) else {}
    except (json.JSONDecodeError, TypeError):
        return {}


def save_lexicon(conn, lex: dict) -> None:
    """写实体词典。"""
    conn.execute(
        """
        INSERT INTO t_runtime_config (profile_id, config_key, config_value)
        VALUES (?,?,?)
        ON CONFLICT(profile_id, config_key)
        DO UPDATE SET config_value=excluded.config_value,
                      updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')
        """,
        (PROFILE_DEFAULT, CONFIG_KEY_LEXICON, json.dumps(lex, ensure_ascii=False)),
    )
    conn.commit()


def update_lexicon(conn, titles: list[str]) -> dict:
    """把全量标题的实体并入词典（count++），返回新实体列表。

    score.py 每轮调用：先算分（旧词典判新奇）→ 最后并入本轮标题实体，
    保证下一轮"新话题的新实体"才算新。
    """
    lex = load_lexicon(conn)
    new: list[str] = []
    for t in titles:
        for e in extract_entities(t):
            if e not in lex:
                new.append(e)
            lex[e] = lex.get(e, 0) + 1
    if lex:
        save_lexicon(conn, lex)
    return {"lexicon_size": len(lex), "new_entities": sorted(set(new))}


def _jaccard(a: set, b: set) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def sim_novelty(title: str | None, history_titles: list[str]) -> float:
    """相似度新奇 = 1 - 与历史标题的最大 Jaccard。无历史 → 1.0（全新）。"""
    ta = entity.tokenize(title)
    if not ta or not history_titles:
        return 1.0
    best = 0.0
    for h in history_titles:
        tb = entity.tokenize(h)
        best = max(best, _jaccard(ta, tb))
    return round(1.0 - best, 3)


def entity_novelty(title: str | None, lexicon: dict) -> float:
    """实体新奇 = 标题实体中"不在词典"的比例。无实体 → 0.5 中性。"""
    ents = extract_entities(title)
    if not ents:
        return 0.5
    new = [e for e in ents if e not in lexicon]
    return round(len(new) / len(ents), 3)


def source_novelty(conn, topic_id: int) -> float:
    """信源新奇：话题关联信源 created_at 距今 <7天=1.0 / <30天=0.6 / 更老=0.2 / 无关联=0.5。"""
    row = conn.execute(
        """
        SELECT s.created_at FROM t_topic_source_rel r
        JOIN t_source s ON s.id = r.source_id
        WHERE r.topic_id=? ORDER BY s.created_at DESC LIMIT 1
        """,
        (topic_id,),
    ).fetchone()
    if not row or not row[0]:
        return 0.5
    try:
        dt = datetime.fromisoformat(str(row[0]).replace("Z", "+00:00"))
    except ValueError:
        return 0.5
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    days = (datetime.now(timezone.utc) - dt).total_seconds() / 86400.0
    if days < 7:
        return 1.0
    if days < 30:
        return 0.6
    return 0.2


def compute_novelty(conn, topic_id: int, title: str | None,
                    history_titles: list[str], lexicon: dict) -> float:
    """合成新奇度 ∈ [0,1]。"""
    s = sim_novelty(title, history_titles)
    e = entity_novelty(title, lexicon)
    c = source_novelty(conn, topic_id)
    return round(0.5 * s + 0.3 * e + 0.2 * c, 3)
