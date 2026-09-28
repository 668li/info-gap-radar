"""
info-gap-radar · 开放世界探索 ② 探索任务生成 + 跨圈层执行器（explore.py）

目标：系统主动向外扩张四个集合（信源/术语/圈子/入口），打破"用户登记啥就扫啥"
的封闭搜索空间。本模块是**探索任务的生成器 + AI 编排契约**：

  系统产出任务（explore run）→ AI 消费（explore list）→ AI 回填（ingest --task-id）
  → 系统收尾（complete_task 按 yield 调整方向权重）。

任务类型：
  - term        : 术语循环——新实体/新词 → 探索任务（AI 去搜它的免费/福利动态）
  - anomaly     : 反常信号——首次出现的域名/平台 → 验证是什么、有没有可薅的
  - blindspot   : 盲区逆转——channels 无源渠道 → 去发现该渠道的信源
  - open_domain : 跨圈层轮换——sources.json cross_circle 执行器（真正消费嵌套结构）
  - domain      : 最远邻居探测——与指定话题最不像的话题 → 探测
  - enrich      : 背景补全(P2-A②)——缺"对你有何用"的高价值话题 → AI 写 actionable 洞察

方向权重（yield 反馈闭环）：
  complete_task 时按产出评分调整——yield≥4 → 该方向加量（再生成同类 2 个）；
  yield<2 → 降权（该方向本轮不再生成）。权重存 t_runtime_config('explore_weights')。

自适应探索强度（Search Intensity Scaling）：
  compute_intensity 按近 7 天探索产出均分 + 队列积压，给出 expand/hold/contract 三档
  （mult 1.6/1.0/0.5），动态缩放 term/enrich 任务量。状态存 t_runtime_config('explore_intensity')。

防积压：budget 限制 + 7 天 TTL 自动 cancelled + pending 上限 20。
零依赖，纯 stdlib。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from db import get_connection, PROFILE_DEFAULT
import channels
import entity
import novelty
import score_core  # L1 核心评分纯函数（L4：探索候选经同一可验证评分入池）

ROOT = Path(__file__).resolve().parent.parent
SOURCES_FILE = ROOT / "references" / "sources.json"

WEIGHTS_KEY = "explore_weights"
ROTATION_KEY = "cross_circle_rotation"
INTENSITY_KEY = "explore_intensity"   # Search Intensity Scaling 状态（digest 透明显示）
PENDING_CAP = 20
TTL_DAYS = 7
YIELD_UP = 4.0    # yield ≥ 4 → 加量
YIELD_DOWN = 2.0  # yield < 2 → 降权
WEIGHT_FLOOR = 0.3
WEIGHT_CEIL = 2.0

# L4 · L0→L4 奖励桥阈值（真实正交互 save/act 驱动探索强度）
POSITIVE_EXPAND = 3   # 近 7 天 ≥3 次强正交互 → 探索确实有用，扩量
POSITIVE_HOLD = 1     # 有真实正交互 → 不因 yield 自评偏低而收缩（队列积压仍收缩）

# 周更轮换：距上次执行 ≥ 6 天 或从未执行才算"该轮换"（防 pipeline 每日触发）
ROTATION_MIN_GAP_DAYS = 6


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


# ---------------- L4：探索候选经 L1 可验证评分入池 ----------------
# 单点真相在 score_core（L1）；此处仅 re-export，供探索路径直接调用。
# discovery.evaluate_and_promote 也调同一函数——探索与转正共用一把尺子。
score_candidate = score_core.score_candidate


def _recent_positive_interactions(conn, days: int = 7) -> int:
    """L0 可验证奖励桥：近 days 天用户对话题的强正交互（save/act）条数。

    这是「勇谚真实觉得有用」的客观证据——探索系统据此自我强化。

    注：时间戳格式对齐 SQLite `strftime('%Y-%m-%dT%H:%M:%fZ')`（其 %f = SS.SSS），
    Python 侧必须写 `%S.%f` 才可做字符串比较（Python 的 %f 单指微秒、不含秒）。
    """
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    try:
        row = conn.execute(
            """SELECT COUNT(*) n FROM t_interaction i
               WHERE i.profile_id=? AND i.event_type IN ('save','act')
                 AND i.created_at > ?""",
            (PROFILE_DEFAULT, since),
        ).fetchone()
        return int(row["n"]) if row else 0
    except sqlite3.OperationalError:
        return 0


# ---------------- 方向权重 ----------------
def _load_weights(conn) -> dict:
    row = conn.execute(
        "SELECT config_value FROM t_runtime_config WHERE profile_id=? AND config_key=?",
        (PROFILE_DEFAULT, WEIGHTS_KEY),
    ).fetchone()
    if not row:
        return {}
    try:
        d = json.loads(row[0])
        return d if isinstance(d, dict) else {}
    except (json.JSONDecodeError, TypeError):
        return {}


def _save_weights(conn, w: dict) -> None:
    conn.execute(
        """
        INSERT INTO t_runtime_config (profile_id, config_key, config_value)
        VALUES (?,?,?)
        ON CONFLICT(profile_id, config_key)
        DO UPDATE SET config_value=excluded.config_value,
                      updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')
        """,
        (PROFILE_DEFAULT, WEIGHTS_KEY, json.dumps(w, ensure_ascii=False)),
    )


def _weight_of(weights: dict, task_type: str) -> float:
    return float((weights.get(task_type) or {}).get("weight", 1.0))


# ---------------- 自适应探索强度（Search Intensity Scaling）----------------
def compute_intensity(conn) -> dict:
    """按近 7 天探索任务产出质量 + 队列积压 + **真实正交互**，动态给出探索强度。

    两层信号（Karpathy Verifiability：优先信「可验证的真实奖励」）：
      ① yield_score —— AI/系统对探索产出的自评（主观、可能自我欺骗）
      ② save/act 交互 —— 勇谚真实收藏/行动（客观事实，L0 奖励层）

    决策（先按 yield 定基线，再让 L0 真实奖励修正）：
      expand   : 均分 ≥ YIELD_UP 且队列未积压 → 多挖（mult 1.6）
      contract : 均分 < YIELD_DOWN 或队列接近上限 → 收缩省力（mult 0.5）
      hold     : 其余维持（mult 1.0）；无历史数据（首轮）→ hold
      L0 修正  : 近 7 天正交互 ≥ POSITIVE_EXPAND → 直接 expand（真实有用胜过自评）；
                 若基线判 contract 但确有正交互且队列不积压 → 救回 hold（别掐掉在起效的探索）。
                 正交互为 0（如 L0 刚上线、用户还没标记）→ 完全不干预，行为等同旧算法。
    结果持久化到 t_runtime_config(explore_intensity)，供 digest「🛰 探索」透明显示。
    """
    since = (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    rows = conn.execute(
        "SELECT yield_score FROM t_explore_task WHERE profile_id=? AND status='done' "
        "AND done_at > ? AND yield_score IS NOT NULL",
        (PROFILE_DEFAULT, since),
    ).fetchall()
    yields = [float(r["yield_score"]) for r in rows if r["yield_score"] is not None]
    avg = (sum(yields) / len(yields)) if yields else 0.0
    pending = _pending_count(conn)
    positive = _recent_positive_interactions(conn)  # L0 真实正交互（save/act）

    # ── ① 基线：按 yield 自评 + 队列积压 ──
    if not yields:
        level, mult = "hold", 1.0
    elif avg >= YIELD_UP and pending < PENDING_CAP * 0.7:
        level, mult = "expand", 1.6
    elif avg < YIELD_DOWN or pending >= PENDING_CAP * 0.9:
        level, mult = "contract", 0.5
    else:
        level, mult = "hold", 1.0

    if level == "expand":
        reason = f"近 7 天探索产出高（均分 {avg:.1f}≥{YIELD_UP}），扩量多挖"
    elif level == "contract":
        reason = f"产出偏低（均分 {avg:.1f}<{YIELD_DOWN}）或队列积压（{pending}/{PENDING_CAP}），收缩省力"
    else:
        reason = f"产出平稳（均分 {avg:.1f}），维持当前强度"

    # ── ② L0 真实奖励修正：客观事实胜过自评（仅当确有正交互才干预）──
    congested = pending >= PENDING_CAP * 0.9  # 队列真积压时，正交互也不硬扩，避免灌爆
    if positive >= POSITIVE_EXPAND and not congested:
        if level != "expand":
            level, mult = "expand", 1.6
            reason = (f"近 7 天勇谚真实正交互 {positive} 次（save/act≥{POSITIVE_EXPAND}），"
                      f"探索确有价值，扩量（自评均分 {avg:.1f}）")
    elif positive >= POSITIVE_HOLD and level == "contract" and not congested:
        level, mult = "hold", 1.0
        reason = (f"自评偏低（均分 {avg:.1f}）但勇谚真实正交互 {positive} 次，"
                  "探索在起效，救回 hold 不收缩")

    info = {"level": level, "mult": mult, "avg_yield": round(avg, 2),
            "done_7d": len(yields), "pending": pending,
            "positive_7d": positive, "reason": reason}
    conn.execute(
        """
        INSERT INTO t_runtime_config (profile_id, config_key, config_value)
        VALUES (?,?,?)
        ON CONFLICT(profile_id, config_key)
        DO UPDATE SET config_value=excluded.config_value,
                      updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')
        """,
        (PROFILE_DEFAULT, INTENSITY_KEY, json.dumps(info, ensure_ascii=False)),
    )
    conn.commit()
    return info


# ---------------- 任务入队 ----------------
def _pending_count(conn) -> int:
    return int(conn.execute(
        "SELECT COUNT(*) n FROM t_explore_task WHERE profile_id=? AND status IN ('pending','executing')",
        (PROFILE_DEFAULT,),
    ).fetchone()["n"])


def _dup_check(conn, task_type: str, query_text: str) -> bool:
    """同类型同指令的任务存在（pending/executing）则返回 True（不去重入队）。"""
    row = conn.execute(
        "SELECT 1 FROM t_explore_task WHERE profile_id=? AND task_type=? AND query_text=? AND status IN ('pending','executing')",
        (PROFILE_DEFAULT, task_type, query_text),
    ).fetchone()
    return row is not None


def _enqueue(conn, task_type: str, query_text: str, budget: int = 3) -> bool:
    """入队一条探索任务。受 pending 上限 / 方向权重 / 重复三重约束。"""
    weights = _load_weights(conn)
    if _weight_of(weights, task_type) < 0.5:
        return False  # 该方向已被 yield 反馈降权
    if _pending_count(conn) >= PENDING_CAP:
        return False
    if _dup_check(conn, task_type, query_text):
        return False
    now = _now_iso()
    expires = (datetime.now(timezone.utc) + timedelta(days=TTL_DAYS)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    conn.execute(
        """
        INSERT INTO t_explore_task
          (profile_id, task_type, query_text, status, budget, created_at, expires_at)
        VALUES (?,?,?, 'pending', ?, ?, ?)
        """,
        (PROFILE_DEFAULT, task_type, query_text, budget, now, expires),
    )
    return True


def expire_stale(conn) -> int:
    """TTL 过期：pending/executing 且 expires_at < now → cancelled。返回取消数。"""
    cur = conn.execute(
        "UPDATE t_explore_task SET status='cancelled', done_at=? WHERE profile_id=? AND status IN ('pending','executing') AND expires_at < ?",
        (_now_iso(), PROFILE_DEFAULT, _now_iso()),
    )
    return cur.rowcount


# ---------------- 任务生成器 ----------------

# 探索方向锚点：符合用户画像「认知上一个台阶(主) + 赚钱渠道(次) + 免费福利(辅)」。
# 所有任务模板统一挂这个方向短语，避免生成器批量生产"薅型"任务。
_HIGH_VALUE_DIR = ("AI 时代的新能力/新玩法/新机会、新变现路径/副业/需求缺口、"
                   "新思维/新工作方式，以及值得白嫖的免费资源")


def generate_term_tasks(conn, top_n: int = 5) -> int:
    """术语循环：新实体（出现且未入词典/入词典不久）→ term 探索任务。"""
    lex = novelty.load_lexicon(conn)
    terms: list[str] = []
    if lex:
        # 刚入词典（count 小）的实体 = 最近浮出水面的新词
        terms = sorted(
            [e for e, c in lex.items() if c <= 3],
            key=lambda e: lex[e],
        )[:top_n]
    if not terms:
        # 词典为空（首轮）：从最近 7 天新建话题提取实体
        rows = conn.execute(
            """
            SELECT title FROM t_topic
            WHERE profile_id=? AND deleted=0 AND discovery_channel='auto_aggregate'
              AND created_at > ?
            ORDER BY id DESC LIMIT 30
            """,
            (PROFILE_DEFAULT,
             (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")),
        ).fetchall()
        seen: set[str] = set()
        for r in rows:
            for e in novelty.extract_entities(r["title"]):
                if e not in seen:
                    seen.add(e)
                    terms.append(e)
        terms = terms[:top_n]
    n = 0
    for t in terms:
        q = (f"【探索任务·新词】围绕「{t}」，全网搜索它背后值得关注的新动态："
             f"{_HIGH_VALUE_DIR}，找出别人还不知道的可用资源，"
             "返回至少 2 条带链接的具体条目。")
        if _enqueue(conn, "term", q, budget=3):
            n += 1
    conn.commit()
    return n


def generate_anomaly_tasks(conn) -> int:
    """反常信号：status='new' 的域名/平台 → anomaly 探索任务，并标 evaluated。"""
    rows = conn.execute(
        """
        SELECT id, signal_type, signal_value, first_seen_in FROM t_anomaly_signal
        WHERE profile_id=? AND status='new' ORDER BY id LIMIT 10
        """,
        (PROFILE_DEFAULT,),
    ).fetchall()
    n = 0
    for r in rows:
        q = (f"【探索任务·新平台】平台/站点「{r['signal_value']}」（线索：{r['first_seen_in'][:60]}）"
             "首次出现在雷达视野中。去验证它是什么、有没有值得关注的新机会、新玩法"
             "或可薅的免费资源，返回至少 2 条带链接的具体条目。")
        if _enqueue(conn, "anomaly", q, budget=3):
            n += 1
        conn.execute("UPDATE t_anomaly_signal SET status='evaluated' WHERE id=?", (r["id"],))
    conn.commit()
    return n


def generate_blindspot_tasks(conn) -> int:
    """盲区逆转：channels 无源渠道 → blindspot 任务（去发现该渠道的信源）。"""
    cov = channels.channel_coverage(conn)
    n = 0
    for ch, desc in channels.CHANNEL_TAXONOMY.items():
        if "[无源]" not in desc:
            continue
        if cov.get(ch, 0) > 0:
            continue
        q = (f"【探索任务·盲区】渠道「{ch}」（{desc}）雷达目前没有任何信源。"
             f"去发现该渠道下值得追踪的高价值信息源（{_HIGH_VALUE_DIR}，"
             "具体频道/账号/社区/页面链接，如 t.me/s/xxx 这类可直接抓取的公开页），"
             "返回至少 2 个带链接的信源。")
        if _enqueue(conn, "blindspot", q, budget=3):
            n += 1
    conn.commit()
    return n


def run_open_domain_rotation(conn) -> int:
    """跨圈层轮换真正执行器：消费 sources.json `sources.cross_circle` 嵌套结构。

    每 ROTATION_MIN_GAP_DAYS 天轮换到下一个圈子，用该圈子的 search_terms + entries
    生成 open_domain 探索任务（AI 去搜圈外信息，而非直接抓 URL——搜索 URL 多为
    登录墙/SERP，交给 AI 搜索更现实）。轮换游标持久化于 t_runtime_config。
    """
    if not SOURCES_FILE.exists():
        return 0
    cfg = json.loads(SOURCES_FILE.read_text(encoding="utf-8"))
    cc = (cfg.get("sources") or {}).get("cross_circle")
    if not cc or not isinstance(cc, dict):
        return 0
    rotation = cc.get("rotation") or []
    circles = cc.get("circles") or {}
    if not rotation or not circles:
        return 0

    # 轮换游标 + 周更闸门
    state = {}
    row = conn.execute(
        "SELECT config_value FROM t_runtime_config WHERE profile_id=? AND config_key=?",
        (PROFILE_DEFAULT, ROTATION_KEY),
    ).fetchone()
    if row:
        try:
            state = json.loads(row[0])
        except (json.JSONDecodeError, TypeError):
            state = {}
    last_run = state.get("last_run")
    if last_run:
        try:
            gap = (datetime.now(timezone.utc) - datetime.fromisoformat(last_run.replace("Z", "+00:00")))
            if gap.days < ROTATION_MIN_GAP_DAYS:
                return 0  # 未到周更窗口
        except (ValueError, TypeError):
            pass

    idx = int(state.get("idx", 0)) % len(rotation)
    circle_name = rotation[idx]
    circle = circles.get(circle_name) or {}
    terms = circle.get("search_terms") or []
    entries = circle.get("entries") or []
    n = 0
    for t in terms:
        q = (f"【探索任务·跨圈层】圈子「{circle_name}」：搜索「{t}」相关的"
             f"{_HIGH_VALUE_DIR}（该圈层特有的、圈外人不知道的玩法/工具/渠道），"
             "返回至少 2 条带链接的具体条目。")
        if _enqueue(conn, "open_domain", q, budget=3):
            n += 1
    for e in entries[:4]:
        q = (f"【探索任务·跨圈层】圈子「{circle_name}」：站点「{e.get('name','')}」"
             f"（{e.get('url','')}）是圈内入口，去发现上面最近值得关注的"
             f"{_HIGH_VALUE_DIR}，返回至少 2 条带链接的具体条目。")
        if _enqueue(conn, "open_domain", q, budget=3):
            n += 1
    # 推进游标
    state["idx"] = (idx + 1) % len(rotation)
    state["last_run"] = _now_iso()
    conn.execute(
        """
        INSERT INTO t_runtime_config (profile_id, config_key, config_value)
        VALUES (?,?,?)
        ON CONFLICT(profile_id, config_key)
        DO UPDATE SET config_value=excluded.config_value,
                      updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')
        """,
        (PROFILE_DEFAULT, ROTATION_KEY, json.dumps(state, ensure_ascii=False)),
    )
    conn.commit()
    return n


def pick_far_neighbor(conn, topic_id: int) -> int | None:
    """开放域游走：找与指定话题 Jaccard 距离最远的话题 → 生成探测任务。返回任务 id。"""
    topic = conn.execute(
        "SELECT id, title FROM t_topic WHERE id=? AND profile_id=? AND deleted=0",
        (topic_id, PROFILE_DEFAULT),
    ).fetchone()
    if not topic:
        return None
    base = entity.tokenize(topic["title"])
    if not base:
        return None
    rows = conn.execute(
        "SELECT id, title FROM t_topic WHERE profile_id=? AND deleted=0 AND id<>?",
        (PROFILE_DEFAULT, topic_id),
    ).fetchall()
    far, far_dist = None, 0.0
    for r in rows:
        toks = entity.tokenize(r["title"])
        if not toks:
            continue
        union = base | toks
        jacc = len(base & toks) / len(union) if union else 1.0
        dist = 1.0 - jacc
        if dist > far_dist:
            far, far_dist = r["id"], dist
    if far is None or far_dist < 0.6:
        return None
    far_row = conn.execute(
        "SELECT title FROM t_topic WHERE id=?", (far,)
    ).fetchone()
    q = (f"【探索任务·远邻】当前关注「{topic['title'][:40]}」，但系统里距离最远的话题是"
         f"「{far_row['title'][:40]}」（相似距离 {far_dist:.2f}）。去搜索这个话题方向的"
         f"{_HIGH_VALUE_DIR}，看看是否存在系统视野之外的新矿点，返回至少 2 条带链接的具体条目。")
    ok = _enqueue(conn, "domain", q, budget=3)
    conn.commit()
    if not ok:
        return None
    row = conn.execute(
        "SELECT id FROM t_explore_task WHERE query_text=? ORDER BY id DESC LIMIT 1", (q,)
    ).fetchone()
    return int(row["id"]) if row else None


def generate_all(conn) -> dict:
    """explore run 入口：过期清理 + 五个方向生成器（含强度自适应）。返回统计。"""
    expire_stale(conn)
    intensity = compute_intensity(conn)
    mult = intensity["mult"]
    n = {
        "term": generate_term_tasks(conn, top_n=max(1, round(5 * mult))),
        "anomaly": generate_anomaly_tasks(conn),
        "blindspot": generate_blindspot_tasks(conn),
        "open_domain": run_open_domain_rotation(conn),
        "enrich": _generate_enrich(conn, mult),
    }
    n["pending"] = _pending_count(conn)
    n["intensity"] = intensity["level"]
    return n


def _generate_enrich(conn, mult: float) -> int:
    """背景补全探索任务（P2-A②）：委托 enrich 模块生成，避免 import 环。"""
    try:
        import enrich
        return enrich.generate_enrich_tasks(conn, top_n=max(1, round(4 * mult)), mult=mult)
    except ImportError:
        return 0


# ---------------- AI 编排接口 ----------------
def list_pending(conn, status: str = "pending", limit: int = 30) -> list[dict]:
    """列出探索任务（AI 消费入口）。默认只列 pending。"""
    rows = conn.execute(
        """
        SELECT id, task_type, query_text, status, budget, created_at, expires_at, yield_score
        FROM t_explore_task
        WHERE profile_id=? AND status=?
        ORDER BY id LIMIT ?
        """,
        (PROFILE_DEFAULT, status, limit),
    ).fetchall()
    return [dict(r) for r in rows]


def complete_task(conn, task_id: int, result_ref: str | None = None,
                  yield_score: float | None = None, auto_topup: bool = True) -> dict:
    """完成一条探索任务（AI 回填后调用）。

    按 yield 调整方向权重：
      yield ≥ YIELD_UP   → 该方向加量（weight×1.3，cap WEIGHT_CEIL；立即再补 2 条同类）
      yield < YIELD_DOWN → 该方向降权（weight×0.6，floor WEIGHT_FLOOR）
    """
    row = conn.execute(
        "SELECT * FROM t_explore_task WHERE id=? AND profile_id=?",
        (task_id, PROFILE_DEFAULT),
    ).fetchone()
    if not row:
        raise ValueError(f"探索任务不存在: {task_id}")
    task = dict(row)
    if task["status"] in ("done", "cancelled"):
        return {"task": task_id, "already": task["status"]}
    # 自动算 yield：默认 2.5（中位）——可由 AI 回填时显式传值覆盖
    if yield_score is None:
        yield_score = 2.5
    conn.execute(
        "UPDATE t_explore_task SET status='done', result_ref=?, yield_score=?, done_at=? WHERE id=?",
        (result_ref, yield_score, _now_iso(), task_id),
    )
    # 权重调整
    weights = _load_weights(conn)
    tt = task["task_type"]
    entry = weights.setdefault(tt, {"weight": 1.0, "yield_sum": 0.0, "count": 0})
    entry["yield_sum"] = float(entry.get("yield_sum", 0)) + float(yield_score)
    entry["count"] = int(entry.get("count", 0)) + 1
    action = "neutral"
    if yield_score >= YIELD_UP:
        entry["weight"] = min(float(entry.get("weight", 1.0)) * 1.3, WEIGHT_CEIL)
        action = "boost"
        if auto_topup and _pending_count(conn) < PENDING_CAP:
            # 加量：同类任务再补 2 条（指令加序号后缀，避免 dup_check 误拦）
            base_q = task["query_text"]
            for k in range(1, 3):
                q = f"{base_q}（加量第 {k} 轮，方向产出已获高评分）"
                _enqueue(conn, tt, q, budget=3)
    elif yield_score < YIELD_DOWN:
        entry["weight"] = max(float(entry.get("weight", 1.0)) * 0.6, WEIGHT_FLOOR)
        action = "cut"
    _save_weights(conn, weights)
    conn.execute(
        """
        INSERT INTO t_audit_log (profile_id, actor, action, target_type, target_id, detail)
        VALUES (?, 'system', 'explore_complete', 'explore_task', ?, ?)
        """,
        (PROFILE_DEFAULT, str(task_id),
         json.dumps({"task_type": tt, "yield": yield_score, "action": action,
                     "result_ref": result_ref}, ensure_ascii=False)),
    )
    conn.commit()
    return {"task": task_id, "task_type": tt, "yield": yield_score, "action": action,
            "weight": entry["weight"]}


def main():
    conn = get_connection()
    try:
        s = generate_all(conn)
        print("[explore] 任务生成: " + " | ".join(f"{k}={v}" for k, v in s.items()))
    finally:
        conn.close()


if __name__ == "__main__":
    main()
