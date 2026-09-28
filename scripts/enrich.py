"""
info-gap-radar · 背景补全（P2-A 双轨）

把"别人不知道、我知道、对我成长有用"的原始信号，翻译成**对你本人有何用**——
锚定用户画像：① 认知跃迁（主）② 赚钱/省钱渠道（次）。

双轨：
  ① 启发式（零依赖）：usefulness_tag / heuristic_usefulness 用话题既有字段
     （圈层 / 身份标签 / 薅型标签 / 福利类型 / 客观分 / 社区信号）实时生成
     "对你有何用"提示，立即可在 digest 看到，无需外部 AI。
  ② AI 任务编排：generate_enrich_tasks 把缺 usefulness_note 的高价值话题
     打包成 `enrich` 探索任务（走现有 explore→AI→manual.apply_enrich 闭环），
     由外部 AI 写更深的"对你有何用"，落库到 t_topic.usefulness_note。

渲染：digest 优先显示 usefulness_note（AI 深度），缺省回退 heuristic_usefulness。

零依赖，纯 stdlib。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

from db import PROFILE_DEFAULT
import persona

#: 认知跃迁相关身份（命中即归为"帮你往上走一步"）
_COG_PROFILES = {"developer", "ai_user", "hardware", "researcher", "content_creator", "entrepreneur"}


def usefulness_tag(topic: dict) -> str:
    """紧凑人格镜头标签（≤6 字），用于简报表格「🎯」列一眼看清对"你"的价值维度。"""
    tags = [x.strip() for x in (topic.get("farm_tags") or "").split(",") if x.strip()]
    profiles = persona.parse_profiles(topic.get("applicable_profiles"))
    welfare = topic.get("ai_vendor_welfare_type") or ""
    fit = topic.get("identity_fit")
    nov = topic.get("novelty_score") or 0

    # 优先级：专业相关性 > 主赛道 > 免费资源 > 认知 > 跨圈 > 新奇 > 综合。
    # 「本专业」放最前是刻意的：身份特异性比泛化的"省钱/认知"更能回答"这条跟我有什么关系"。
    # 2026-09-10 事故：Altium/MATLAB/COMSOL 曾因缺这一支被判"🔎综合"，甚至"👽跨圈·和你画像无关"。
    if "hardware" in profiles:
        return "🔧本专业"
    # 赚钱/省钱 向（薅型主赛道 / 福利白嫖）
    if any(x in ("可多号", "可循环") for x in tags):
        return "💰省钱·副业"
    if welfare:
        return "🪙免费资源"
    # 认知跃迁向
    if set(profiles) & _COG_PROFILES:
        return "🧠认知↑"
    # 跨圈层新矿点
    if fit is not None and float(fit) < 0.5:
        return "👽跨圈"
    # 视野拓展
    if nov and nov >= 0.7:
        return "🧭拓视野"
    return "🔎综合"


def heuristic_usefulness(topic: dict) -> str:
    """启发式「对你有何用」一句式（零依赖），从既有字段推导。

    维度判定优先级：省钱主赛道 > 福利白嫖 > 认知跃迁 > 跨圈新矿 > 视野拓展 > 综合。
    并附：命中身份、价值强度、社区热度佐证。
    """
    tags = [x.strip() for x in (topic.get("farm_tags") or "").split(",") if x.strip()]
    profiles = persona.parse_profiles(topic.get("applicable_profiles"))
    welfare = topic.get("ai_vendor_welfare_type") or ""
    fit = topic.get("identity_fit")
    nov = topic.get("novelty_score") or 0
    comp = topic.get("comprehensive_score")
    igd = topic.get("info_gap_degree")
    cs = topic.get("community_signal")

    # 维度判定（与 usefulness_tag 同序：专业相关性 > 主赛道 > 免费 > 认知 > 跨圈 > 新奇）
    if "hardware" in profiles:
        dim = "本专业硬资产（微电子/EDA 工具链，直接补你的专业底盘）"
    elif any(x in ("可多号", "可循环") for x in tags):
        dim = "省钱/副业现金流（你的主赛道：多号+循环，能反复薅）"
    elif welfare:
        dim = "福利/免费资源（白嫖也是信息差，攒着省的是钱）"
    elif set(profiles) & _COG_PROFILES:
        dim = "认知跃迁（补你 AI 时代的新能力/新思维/新玩法）"
    elif fit is not None and float(fit) < 0.5:
        dim = "跨圈层新机会（和你画像无关，但可能是别人不知道的矿点）"
    elif nov and nov >= 0.7:
        dim = "视野拓展（认知地图上没有的新坐标）"
    else:
        dim = "综合信息差信号"

    # 身份命中描述
    hit_names = [persona.IDENTITY_LABELS.get(p, p) for p in profiles if p in _COG_PROFILES]
    idn = f"，精准命中你的「{'、'.join(hit_names)}」身份" if hit_names else ""

    # 价值强度
    if igd is not None:
        strength = f"；信息差度 {float(igd):.1f}/5"
    elif comp is not None:
        strength = f"；客观分 {float(comp):.2f}/5"
    else:
        strength = ""

    # 社区热度佐证
    comm = "；社区已在热议（热度验证）" if cs else ""
    return f"{dim}{idn}{strength}{comm}。"


def display_usefulness(topic: dict) -> str:
    """渲染用：优先 AI 深度 note，缺省回退启发式。"""
    ai = topic.get("usefulness_note")
    if ai and ai.strip():
        return ai.strip()
    return heuristic_usefulness(topic)


# ---------------- AI 任务编排（探索闭环的补全分支）----------------

def generate_enrich_tasks(conn, top_n: int = 4, mult: float = 1.0) -> int:
    """把缺 usefulness_note 的高价值话题打包成 `enrich` 探索任务。

    外部 AI 经 `explore list` 读取 → `python radar.py enrich --topic-id <id> --note "..." --task-id <tid>`
    回填，走 manual.apply_enrich 落库并 complete_task（按 yield 调方向权重）。
    mult 来自 Search Intensity Scaling：产出高则多挖，低则少挖。
    """
    import explore
    n_target = max(1, round(top_n * mult))
    rows = conn.execute(
        """
        SELECT id, title, circle_code FROM t_topic
        WHERE profile_id=? AND deleted=0 AND status NOT IN ('MERGED','DISCARDED')
          AND usefulness_note IS NULL
          AND comprehensive_score IS NOT NULL
        ORDER BY comprehensive_score DESC LIMIT ?
        """,
        (PROFILE_DEFAULT, n_target * 3),
    ).fetchall()
    n = 0
    for r in rows:
        if n >= n_target:
            break
        if explore._pending_count(conn) >= explore.PENDING_CAP:
            break
        q = (f"【背景补全·对你有何用】话题「{r['title'][:50]}」(id={r['id']}, 圈层={r['circle_code']})。"
             f"用一句中文写清它**对你本人**（认知跃迁为主、赚钱/省钱渠道为辅）具体有什么用、"
             f"为什么值得你花时间，给 actionable 洞察，≤80 字。只输出这句中文，不要解释。")
        if explore._enqueue(conn, "enrich", q, budget=2):
            n += 1
    conn.commit()
    return n


def apply_enrich(conn, topic_id: int, note: str, task_id: int | None = None) -> dict:
    """AI 回填「对你有何用」：落库 t_topic.usefulness_note；可选 complete_task 调方向权重。"""
    note = (note or "").strip()
    if not note:
        raise ValueError("background note 不能为空")
    row = conn.execute(
        "SELECT id FROM t_topic WHERE id=? AND profile_id=?",
        (topic_id, PROFILE_DEFAULT),
    ).fetchone()
    if not row:
        raise ValueError(f"话题不存在: {topic_id}")
    conn.execute(
        "UPDATE t_topic SET usefulness_note=? WHERE id=?",
        (note, topic_id),
    )
    conn.commit()
    result = {"topic_id": topic_id, "set": True, "note": note}
    if task_id:
        try:
            import explore
            res = explore.complete_task(
                conn, task_id, result_ref=f"topic:{topic_id}",
                yield_score=min(5.0, 3.0 + (0.5 if len(note) >= 10 else 0.0)),
            )
            result["task"] = res
        except (ImportError, ValueError) as e:
            result["task_error"] = str(e)
    return result


if __name__ == "__main__":
    from db import get_connection
    c = get_connection()
    try:
        n = generate_enrich_tasks(c, top_n=4)
        print(f"[enrich] 生成背景补全探索任务: {n} 条")
    finally:
        c.close()
