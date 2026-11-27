"""
scripts/prospect.py — 杠杆化主动搜索层（用户 2026-08-21 指令：主动搜索，突破既有源范围）

核心思想：系统自己出去搜，发现沉淀为**可复用资产**，而不是一次性浏览。
杠杆 = 一次搜索 → 四类资产：
  ① 新话题  → manual.ingest(channel='ai_search', task_id=...) → 自动 complete_task（yield 反馈调方向权重）
  ② 新信源  → 候选池 t_source_candidate 入池（domain 去重），后续校验可抓再转正
  ③ 剧本证据 → scenario.tag_evidence（命中正在养的剧本，confirm/conflict 自动重算权重）
  ④ 方向反馈 → explore.complete_task 的 yield 机制：搜得好的方向自动加量补任务

架构（agent-in-the-loop，stdlib-only）：
  1. plan()    —— 把"该搜什么"整理成计划：explore 待办任务 + 剧本派生词 + 已知基线反向词
  2. [agent]   —— 我（主智能体）执行 WebSearch/WebFetch，产出发现
  3. harvest() —— 发现资产化回填（ingest + scenario tag + 候选源入池 + 任务回填）
  4. record/searched —— 搜索词去重持久化，不重复烧钱、不重复采同一方向

纯 stdlib，零依赖；WebSearch 由 agent 侧执行（脚本不内嵌浏览器/LLM）。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from db import get_connection, PROFILE_DEFAULT

SEARCHED_KEY = "prospect_searched"   # 已勘探搜索词（去重，只增）
CN_TZ = timezone(timedelta(hours=8))

# 已知基线反向挖模板：用户已知 X → 搜"X 的竞品/相邻创新/新玩法"，只挖他不知道的新进展
_KNOWN_REVERSE_TEMPLATES = [
    "{c} 竞品 新工具",
    "{c} 替代 开源",
    "{c} 2026 新功能 更新",
    "{c} 生态 新玩法",
]

# 剧本派生搜索词模板：给正在养的剧本找最新证据（seed 用标题关键词，短而聚焦）
_SCENARIO_QUERY_TEMPLATES = [
    "{seed} 最新进展",
    "{seed} 数据 报告 2026",
]


def _scenario_seed(r: dict) -> str:
    """剧本标题 → 短搜索词：去问句虚词（是否/能不能/会不会），取前 16 字。"""
    title = (r["title"] or "").strip()
    for w in ("是否", "能不能", "会不会", "能不能让", "是否让"):
        title = title.replace(w, "")
    title = title.replace("「", "").replace("」", "").replace("？", "").replace("?", "")
    return title[:16]


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


# ---------- 搜索词去重 ----------

def searched_queries(conn) -> list[str]:
    row = conn.execute(
        "SELECT config_value FROM t_runtime_config WHERE profile_id=? AND config_key=?",
        (PROFILE_DEFAULT, SEARCHED_KEY),
    ).fetchone()
    if not row:
        return []
    try:
        v = json.loads(row[0])
        return list(v) if isinstance(v, list) else []
    except (json.JSONDecodeError, TypeError):
        return []


def record_query(conn, query: str) -> bool:
    """记录已搜词（去重用）。返回是否新词（True=首搜）。"""
    q = (query or "").strip()
    if not q:
        return False
    cur = searched_queries(conn)
    if q in cur:
        return False
    cur.append(q)
    conn.execute(
        """
        INSERT INTO t_runtime_config (profile_id, config_key, config_value)
        VALUES (?,?,?)
        ON CONFLICT(profile_id, config_key)
        DO UPDATE SET config_value=excluded.config_value,
                      updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')
        """,
        (PROFILE_DEFAULT, SEARCHED_KEY, json.dumps(cur, ensure_ascii=False)),
    )
    conn.commit()
    return True


# ---------- 勘探计划（该搜什么） ----------

def _pending_tasks(conn, limit: int) -> list[dict]:
    """explore 生成的待办搜索任务（term/open_domain/anomaly/enrich）——现成的高价值搜索词。"""
    rows = conn.execute(
        """
        SELECT id, task_type, query_text, status, created_at
        FROM t_explore_task
        WHERE profile_id=? AND status IN ('pending','executing')
        ORDER BY id LIMIT ?
        """,
        (PROFILE_DEFAULT, limit),
    ).fetchall()
    return [dict(r) for r in rows]


def _scenario_queries(conn, limit: int) -> list[dict]:
    """正在养的剧本 → 派生搜索词（主动找印证/冲突证据）。"""
    out: list[dict] = []
    rows = conn.execute(
        """
        SELECT id, title, thesis FROM t_scenario
        WHERE profile_id=? AND status='active' ORDER BY weight DESC LIMIT ?
        """,
        (PROFILE_DEFAULT, limit),
    ).fetchall()
    for r in rows:
        seed = _scenario_seed(r)
        if not seed:
            continue
        for tmpl in _SCENARIO_QUERY_TEMPLATES:
            out.append({
                "kind": "scenario",
                "scenario_id": r["id"],
                "query": tmpl.format(seed=seed),
                "why": f"给剧本#{r['id']}「{r['title'][:20]}」找最新证据",
            })
    return out


def _known_reverse_queries(conn, limit: int) -> list[dict]:
    """已知基线反向挖：用户已知 Trae/Cursor/Kimi… → 只挖相邻创新/新玩法/竞品（他不知道的部分）。"""
    out: list[dict] = []
    rows = conn.execute(
        "SELECT concept FROM t_known_baseline WHERE profile_id=? ORDER BY id LIMIT ?",
        (PROFILE_DEFAULT, limit),
    ).fetchall()
    for r in rows:
        c = (r["concept"] or "").strip().split("/")[0].strip()
        if not c:
            continue
        for tmpl in _KNOWN_REVERSE_TEMPLATES:
            out.append({
                "kind": "known_reverse",
                "query": tmpl.format(c=c),
                "why": f"用户已知 {c}，只挖他不知道的相邻创新/竞品/新进展（命中已知即降权不推）",
            })
    return out


def plan(conn, limit_tasks: int = 8, include_known: bool = True) -> list[dict]:
    """勘探计划：假设前沿（优先） + explore 待办任务 + 剧本派生词 + 已知基线反向词。

    假设前沿（frontier.plan）是系统自主生成的搜索假设（本体叉积/数据外推/死源
    葬礼/元查询），排在最前——破茧的主发动机；剧本/已知基线为旧定位遗留，
    仅供兜底，不再作为主要搜索来源。

    返回 [{task_id?, hypothesis_id?, kind, query, why}]。task_id 非空表示这是
    explore 的待办任务，harvest 回填时须用 ingest 的 task_id 参数自动
    complete_task（方向权重反馈）；hypothesis_id 非空表示前沿假设，
    搜索后须用 `radar.py frontier result --id` 回填羊毛产出（ε-greedy 奖励）。

    ADR 0006（2026-09-29 P2）：act 破零前冻结 explore 派单——奖励分母为零时
    派单只是装饰（实证：任务 58% cancelled、五周零完成）。开关见
    db.frozen_no_reward；harvest 回填（喂奖励）不受冻结影响。
    """
    import db
    if db.frozen_no_reward(conn):
        print("[prospect] ADR 0006 冻结中（act 破零前不派 explore 任务）")
        return []
    items: list[dict] = []
    # 假设前沿优先：系统自主生成的搜索假设（去哪找不再依赖用户先知道）
    try:
        import frontier
        for h in frontier.plan(conn, n=6):
            items.append({
                "kind": "frontier", "hypothesis_id": h["id"],
                "query": h["text"],
                "why": f"假设前沿[{h['origin']}] {h.get('why', '')}".strip(),
            })
    except Exception as e:  # 前沿不可用不阻断既有计划
        print(f"[prospect] 假设前沿不可用（跳过）: {type(e).__name__}: {e}")
    for t in _pending_tasks(conn, limit_tasks):
        items.append({
            "task_id": t["id"], "kind": f"explore:{t['task_type']}",
            "query": t["query_text"],
            "why": f"explore 生成的{t['task_type']}方向待办任务",
        })
    items.extend(_scenario_queries(conn, 3))
    if include_known:
        items.extend(_known_reverse_queries(conn, 4))
    return items


# ---------- 资产化回填（发现 → 系统资产） ----------

def _upsert_candidate(conn, domain: str, name: str | None = None, origin: str = "prospect") -> int:
    """新发现域名入候选池（domain 显式查重，幂等）。返回 candidate id 或 0（已存在）。"""
    domain = (domain or "").strip().lower()
    if not domain or " " in domain:
        return 0
    # 黑名单硬否决：与 discovery.record_candidate 同一口径（导航/广告/巨头站不入池）
    import discovery
    if discovery.in_ad_blacklist(domain):
        return 0
    try:
        exists = conn.execute(
            "SELECT id FROM t_source_candidate WHERE profile_id=? AND domain=?",
            (PROFILE_DEFAULT, domain),
        ).fetchone()
        if exists:
            return 0
        cur = conn.execute(
            """
            INSERT INTO t_source_candidate
              (profile_id, domain, name, discover_count, signal_hits, relevance_score,
               status, origin, first_seen, last_seen)
            VALUES (?,?,?, 1, 1, 1.0, 'pending', ?, ?, ?)
            """,
            (PROFILE_DEFAULT, domain, (name or domain)[:60], origin, _now_iso(), _now_iso()),
        )
        conn.commit()
        return int(cur.lastrowid)
    except Exception as e:
        print(f"[prospect] 候选源入池失败 {domain}: {e}")
        return 0


def harvest(conn, findings: list[dict]) -> dict:
    """把 agent 搜索发现资产化回填。

    findings 每项：
      {title, url?, summary?, task_id?, scenario_id?, branch_id?, verdict?,
       new_source_domain?, new_source_name?}

    返回统计。每条发现独立 try/except——单条失败不阻断整批。
    """
    import manual
    import scenario as scenario_mod

    stat = {"ingested": 0, "scenario_tagged": 0, "candidates": 0, "errors": 0, "tasks_done": 0}
    for f in findings:
        try:
            title = (f.get("title") or "").strip()
            if not title:
                stat["errors"] += 1
                continue
            # 出处闸前移（对抗审查 P1-7）：纯羊毛发现必须带 url；
            # 剧本贴标是另一条路（旧定位兼容），不做此强制。
            if not (f.get("url") or "").strip() and not f.get("scenario_id"):
                stat["errors"] += 1
                print(f"[prospect] harvest 拒绝无出处发现（宪法 §〇.3）: {title[:40]}")
                continue
            summary = (f.get("summary") or "").strip()
            text = summary or title
            res = manual.ingest(
                conn, text, url=f.get("url"), channel="ai_search",
                title=title, process=False, task_id=f.get("task_id"),
            )
            stat["ingested"] += 1
            if res.get("task"):
                stat["tasks_done"] += 1
            # 剧本证据：命中正在养的剧本 → 贴标（confirm/conflict/neutral）
            sid = f.get("scenario_id")
            if sid:
                verdict = f.get("verdict") or "confirm"
                try:
                    scenario_mod.tag_evidence(
                        conn, int(sid), verdict,
                        branch_id=int(f["branch_id"]) if f.get("branch_id") else None,
                        ref_kind="topic", ref_id=str(res["topic_id"]),
                        signal_text=text[:80],
                    )
                    stat["scenario_tagged"] += 1
                except (ValueError, Exception) as e:  # noqa: BLE001
                    print(f"[prospect] 剧本贴标失败: {e}")
            # 新信源：发现的新域名入候选池（去重）
            dom = f.get("new_source_domain")
            if dom:
                if _upsert_candidate(conn, dom, f.get("new_source_name")):
                    stat["candidates"] += 1
        except Exception as e:  # noqa: BLE001
            stat["errors"] += 1
            print(f"[prospect] harvest 单条失败: {type(e).__name__}: {e}")
    return stat


def register_domain_only(conn, domain: str, name: str | None = None,
                         via: str = "agent_search") -> dict:
    """只登记新信源域名，不 ingest 任何条目（2026-09-26 回测补的正路）。

    背景：搜索中发现"这是个新站但目前没有可领羊毛"时，此前唯一入口是
    harvest——它会把发现当羊毛 ingest 进 ai_search 渠道，造成渠道语义污染
    （真实事故：9 个聚合站导航页以"羊毛"名义入库，topic 池被污染）。
    本函数走 discovery.record_candidate 同一条入池路（黑名单/查重/计数一致），
    并写审计。返回 {registered, id?, reason?}。
    """
    import discovery
    domain = (domain or "").strip().lower()
    if not domain or " " in domain or "." not in domain:
        return {"registered": False, "reason": "invalid_domain"}
    if discovery.in_ad_blacklist(domain):
        return {"registered": False, "reason": "blacklisted"}
    cid = _upsert_candidate(conn, domain, name, origin=via)
    if cid:
        conn.execute(
            """
            INSERT INTO t_audit_log (profile_id, actor, action, target_type, target_id, detail)
            VALUES (?, 'system', 'domain_registered', 'source_candidate', ?, ?)
            """,
            (PROFILE_DEFAULT, str(cid),
             json.dumps({"domain": domain, "via": via, "name": (name or "")[:80]},
                        ensure_ascii=False)),
        )
        conn.commit()
        return {"registered": True, "id": cid}
    return {"registered": False, "reason": "exists_or_filtered"}


def status(conn) -> dict:
    """勘探健康度：待办任务 / 已搜词数 / 候选池 / 剧本数 / 最近勘探。"""
    pending = conn.execute(
        "SELECT COUNT(*) n FROM t_explore_task WHERE profile_id=? AND status IN ('pending','executing')",
        (PROFILE_DEFAULT,),
    ).fetchone()["n"]
    cand = conn.execute(
        "SELECT COUNT(*) n FROM t_source_candidate WHERE profile_id=? AND status='pending'",
        (PROFILE_DEFAULT,),
    ).fetchone()["n"]
    scn = conn.execute(
        "SELECT COUNT(*) n FROM t_scenario WHERE profile_id=? AND status='active'",
        (PROFILE_DEFAULT,),
    ).fetchone()["n"]
    return {
        "pending_tasks": pending,
        "searched": len(searched_queries(conn)),
        "candidates_pending": cand,
        "scenarios_active": scn,
    }
