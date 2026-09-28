"""
info-gap-radar · M7 主动探索层 ④ 探索调度（mab.py，UCB1 多臂老虎机）

把"每个信源"当老虎机的臂，把"该源产出话题的质量"当奖励：

  reward_i = 该源关联话题的平均 personal_score（无关联 → 2.5 中性）
  pulls_i  = 该源被抓取过的次数（t_raw_item 计数近似）
  UCB_i    = reward_i + exploration_scale × sqrt(2·ln(N) / pulls_i)

直觉：
  - 从未抓过（pulls=0）→ 给 +1.0 探索加成，新矿点值得赌一把（exploration）
  - 高 reward + 多 pulls → UCB 高，老矿点稳定出矿（exploitation）
  - 低 reward → UCB 低，自然降频被淘汰（不再平均主义）

scheduler 周期调用时用 mab_order=True，把"到期信源"按 UCB 排序抓取，
替代原来的固定 priority 排序。零依赖，纯 stdlib。
"""

from __future__ import annotations

import math

from db import PROFILE_DEFAULT

EXPLORATION_SCALE = 0.5
NEW_SOURCE_BONUS = 1.0


def _reward_pulls(conn) -> tuple[dict, dict]:
    """每源：reward（关联话题平均 personal_score）、pulls（抓取次数近似）。"""
    rows = conn.execute(
        """
        SELECT s.id AS sid,
               AVG(t.personal_score) AS reward,
               COUNT(DISTINCT r.raw_item_id) AS pulls
        FROM t_source s
        LEFT JOIN t_topic_source_rel r ON r.source_id = s.id
        LEFT JOIN t_topic t ON t.id = r.topic_id AND t.deleted = 0
        WHERE s.profile_id=?
        GROUP BY s.id
        """,
        (PROFILE_DEFAULT,),
    ).fetchall()
    reward = {r["sid"]: r["reward"] for r in rows}
    pulls = {r["sid"]: int(r["pulls"] or 0) for r in rows}
    return reward, pulls


def ucb_rank(conn, sources: list[dict]) -> list[dict]:
    """把信源列表按 UCB 分降序排序，附 reward/pulls/ucb。sources 需含 id。"""
    reward, pulls = _reward_pulls(conn)
    n = max(len(sources), 2)
    ln_n = math.log(n)
    scored = []
    for s in sources:
        sid = s["id"]
        r = reward.get(sid)
        rv = round(float(r), 2) if r is not None else 2.5
        p = pulls.get(sid, 0)
        if p > 0:
            ucb = rv + EXPLORATION_SCALE * math.sqrt(2 * ln_n / p)
        else:
            ucb = rv + NEW_SOURCE_BONUS  # 从未抓过：探索加成
        scored.append({**s, "reward": rv, "pulls": p, "ucb": round(ucb, 3)})
    scored.sort(key=lambda x: -x["ucb"])
    return scored


def rank_all(conn, top: int | None = None) -> list[dict]:
    """全量信源 UCB 排名（CLI 展示用）。"""
    rows = conn.execute(
        """
        SELECT id, name, priority, category_code, quality_tier, last_crawl_at
        FROM t_source
        WHERE profile_id=? AND deleted=0 AND status='ACTIVE' AND source_type<>'MANUAL'
        """,
        (PROFILE_DEFAULT,),
    ).fetchall()
    ranked = ucb_rank(conn, [dict(r) for r in rows])
    return ranked[:top] if top else ranked
