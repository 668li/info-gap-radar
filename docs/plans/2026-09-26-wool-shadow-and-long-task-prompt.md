# 羊毛影子筛选层 + 长任务提示词 实施计划

> **Goal:** 落地已批准 spec（`.sdlc-skills/specs/2026-09-26-long-iteration-prompt-and-screening-rebuild.md`）：D1 产出 `docs/long-task-prompt.md`（R01-R06），D2 实现影子筛选层/真值锚/富化选取（R07-R13）。

**Architecture:** 影子层 = 新模块 `scripts/wool_shadow.py`（纯 stdlib BM25 + 分位数三段路由），写新表 `t_wool_shadow`，经 `radar.py shadow-run/shadow-report` 暴露，pipeline 挂 try/except 非阻断钩子；真值锚 = `t_topic.last_verified_at`（增量加列）+ `welfare_enrich.apply_verification` 差分回填 + `radar.py verify`；富化选取 = `select_welfare_topics` 跨源分支 ORDER BY 不确定集优先。

**Tech Stack:** Python 3 stdlib-only、sqlite3、unittest。

**本计划与 writing-plans 模板的三处偏差（项目约束，优先级更高）：**
1. **无 commit 步骤**：仓库 0 commit，首次 commit/push 待用户指令（README P3 + spec 范围外）。每任务以「真库实测数字 + 状态文件留痕」替代 commit。
2. **unittest 而非 pytest**：全项目 `python -m unittest discover -s tests`。
3. **代码改动必须走 Write/Edit 工具**：Mimosa 钩子拦截 Bash 直写 scripts/*.py。

**测试导入范式**（仿 `tests/test_guards.py:14-23`）：`sys.path.insert(0, str(ROOT / "scripts"))` 后 import。

---

### Task 0: 基线三件套 + 长跑状态文件

**Objective:** 记录开工基线数字（R-06），建立断点续跑状态文件（R-05）。

**Files:**
- Create: `reports/long-run/2026-09-26/state.md`（reports/ 不入 git，个人数据）

**Steps:**
1. `python -m unittest discover -s tests 2>&1 | tail -3` → 记录"Ran N tests / OK"数字
2. `python scripts/radar.py doctor 2>&1 | tail -20` → 记录 CRIT 清单（CRIT 非零先处置）
3. `git status --short | head` → 记录未跟踪基线
4. 写 state.md：基线数字 + 本轮任务清单（Task 1-10）+ 代理状态

**Expected:** 测试全绿（2026-09-25 基线 199）；doctor CRIT=0 或已处置。

---

### Task 1: 对抗式审查（R-13，阻塞闸）

**Objective:** 非唯一作者的审查者对 spec+计划挑缺陷，实施前修掉。

**Steps:**
1. 派 general-purpose 代理（注入审查纪律，因自定义子代理 provider 不可用——memory: subagent-fallback-pattern），输入 = spec 路径 + 本计划路径 + 宪法五条，要求输出 P0/P1/P2 缺陷清单（file:line 证据）。
2. P0 缺陷 → 修计划/代码后再进 Task 3；P1/P2 记录进 state.md 待批/待办。

**Expected:** 审查记录落 `reports/long-run/2026-09-26/review.md`。

---

### Task 2: D1 长任务提示词 `docs/long-task-prompt.md`

**Objective:** 产出九段结构提示词（R01-R06），供用户发起任意 4h+ 自驱会话。

**Files:**
- Create: `docs/long-task-prompt.md`

**验收（自检 rubric）:**
- R-01 九段齐全：①焦点插槽②授权禁止③开工三件套④45min 节拍⑤反自欺闸⑥时间盒⑦收尾⑧交付模板⑨状态落盘
- R-02 无易变数值（grep 不含"87 源/15 条/¥0.1"类 references 抄数），只写落点路径
- R-03 禁止事项含：新功能默认拒绝/无 Web UI/不反向改 README/不碰 data 登录态/无 commit 指令不 commit/不删 frozen
- R-04 反自欺闸：「验证通过必须附外部对照」成文
- R-05 状态落盘 `reports/long-run/<日期>/state.md` + 断点续跑协议
- R-06 mtime/size 基线核对成文

**内容骨架（全文以此落盘）：**

```markdown
# info-gap-radar 长任务自驱迭代任务书（v1 · 2026-09-26）
> 用法：全文作为长会话首条提示词，填好 §① 即可发车。本文件是工具不是宪法，
> 与 README §〇 冲突时以宪法为准；产品判据一律以 README 为准，本文件不复述。

## ① 本轮焦点（启动前填写）
- 焦点：____（候选见 §②；默认=筛选机制重构，spec 见 .sdlc-skills/specs/2026-09-26-long-iteration-prompt-and-screening-rebuild.md）
- 授权范围：仅焦点条目及其直接依赖
- 时间盒：4 小时，检查点见 §⑥

## ② 焦点菜单（与验证倒挂修复序一致：真值→富化→扩源）
1. 筛选机制重构（影子层/富化选取/词表降级）  2. 真值核验密度（SKILL.md 真值核验契约 + verify 回填）
3. 富化吞吐与频控边界  4. TG/X 扩源  5. 全流程巡检（doctor 全项+wool-audit+测试补漏）

## ③ 授权与禁止（红线，违反=本轮失败）
禁止：新功能立项（宪法 §〇.4，焦点外新表/新命令/新模块=越权）· Web UI/云端/多租户 ·
反向改 README/CONTEXT 迁就代码 · 碰 data/ 登录态与 secrets · git commit/push（待用户指令，README P3）·
删改 frozen 归档（ADR 0001）· AskUserQuestion（用户不在线，决策进待批清单）。
授权：改代码/测试/references/垫片文档；跑 pipeline/doctor/scan/digest/verify 真库命令；
ingest 与 feedback 回填（SKILL.md 契约内）。

## ④ 开工基线三件套（T+0，结果写状态文件）
unittest 全绿数字 → doctor CRIT 清单（先处置）→ git status + 将改文件 mtime/size 核对
（README §六.7 互踩防护）。代理前置：Clash + RADAR_PROXY（SKILL.md）；不在线降级离线项。

## ⑤ 工作循环（45 分钟一节拍，每节拍留痕）
证据先行（grep→Read→动手；对抗审查先行）→ 最小手术（先写失败测试）→
真库实测（变更后 5 分钟内报数字）→ 留痕（state.md 追加 + 行为变更写 t_audit_log）→
锁定（修复必配测试；词表/阈值变更落 references/ 不硬编码）。
**反自欺闸**：任何「验证通过」必须附外部对照（真库查询数字/外部页面实抓/既有测试断言）；
按自己的假设算一遍再宣布符合=自欺，发现即 CRIT 上报。

## ⑥ 时间盒检查点
T+0.5 基线报告（三件套数字+任务清单+风险）· T+2 中期复盘（偏差>50% 砍范围不砍验收）·
T+3.5 收尾（tests 全绿+doctor 无新增 CRIT+逐项对账）· T+4 交付报告后停手。
**宁可一个做完的小改动，不要十个半成品。**

## ⑦ 状态落盘与断点续跑
状态文件 reports/long-run/<日期>/state.md 每节拍更新；新会话先读它→重跑三件套→从未完成项继续；
临时脚本放 reports/long-run/<日期>/tmp/ 收尾清理；Windows 临时输出用 /dev/null 不用 nul。

## ⑧ 交付物模板（T+4 → reports/long-run/<日期>/final.md）
①数字对比表（开工 vs 收尾，以 doctor/真库查询为准）②改动清单（文件:行+一句话+证据）③
待批决策清单（决策+推荐+理由）④未完成与原因 ⑤下轮焦点建议。

## ⑨ 产品判据（全程对照防漂移）
每条上榜自查：「错过它，我会少薅到真金白银吗？」——口径以 README §〇~§三 为准。
```

---

### Task 3: db 层——`t_wool_shadow` 表 + `t_topic.last_verified_at`

**Objective:** 影子层存储与真值锚字段的增量迁移（R07/R10），幂等不破坏存量库。

**Files:**
- Modify: `scripts/db.py`（SCHEMA_STATEMENTS 末尾 ~line 530 前追加建表；`_ADD_COLUMNS` 的 t_topic 列表 ~line 558-575 追加一列）
- Test: `tests/test_wool_shadow.py`（新建）

**Step 1 先写失败测试**（新建 tests/test_wool_shadow.py，含内存库 fixture）：

```python
def _mem_conn():
    import db
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    db.init_db(":memory:")
    return conn

class TestSchema(unittest.TestCase):
    def test_wool_shadow_table_and_last_verified_column(self):
        conn = _mem_conn()
        cols = {r[1] for r in conn.execute("PRAGMA table_info(t_wool_shadow)")}
        self.assertIn("band", cols)
        tcols = {r[1] for r in conn.execute("PRAGMA table_info(t_topic)")}
        self.assertIn("last_verified_at", tcols)
```

**Step 2 跑测试确认 FAIL**（no such table）。**Step 3 实现**：SCHEMA_STATEMENTS 追加：

```python
    # ============ 羊毛影子筛选层（spec 2026-09-26 R07）——影子模式，不投递 ============
    """
    CREATE TABLE IF NOT EXISTS t_wool_shadow (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      topic_id INTEGER NOT NULL REFERENCES t_topic(id),
      run_date TEXT NOT NULL,
      shadow_score REAL DEFAULT NULL,
      band TEXT NOT NULL DEFAULT 'uncertain',
      gate_wool INTEGER DEFAULT NULL,
      computed_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_wool_shadow_topic ON t_wool_shadow (topic_id, run_date)",
```

`_ADD_COLUMNS["t_topic"]` 列表末尾追加 `("last_verified_at", "TEXT DEFAULT NULL"),`（真值锚：最近一次外部核验时间，spec R10；区别于既有 T07 t_shadow_score——那是影子权重试算，从未被读写，保持冻结不动）。

**Step 4 测试 PASS + 全量 unittest 全绿。**

---

### Task 4: `scripts/wool_shadow.py` 影子筛选层（R07-R09 核心）

**Objective:** 纯 stdlib BM25 + 分位数三段路由，影子落库，附已知样本召回证据。

**Files:**
- Create: `scripts/wool_shadow.py`
- Test: `tests/test_wool_shadow.py`（扩写）

**Step 1 失败测试**（关键断言）：
- tokenize：空串→[]；纯数字 "123 456"→[]；英文 "Free GPU credits"→含 "free/gpu/credits"；中文 "免费额度"→bigram {"免费","费额","额度"}
- 排序单调性：KNOWN_SAMPLES 中羊毛样本分 > 噪声样本分（英文羊毛 "Free $200 GPU credits on Google Cloud" > "如何提高英语口语水平？"）
- band：语料<5 条全部 uncertain（不静默丢弃）；分布路由 top=pass/bottom=discard
- run_shadow：同 topic 幂等（二次 run 不重复插行）；gate_wool 快照写入
- 边界：deleted=1 与 MERGED/DISCARDED/EXPIRED 不进语料

**Step 2 确认 FAIL → Step 3 实现**（完整模块）：

```python
#!/usr/bin/env python3
"""
wool_shadow.py — 羊毛影子筛选层（spec 2026-09-26 R07-R09）

影子模式：只记录、不投递。对入库条目给出与现行词面闸门（guards._welfare_type_candidate）
独立的可计算排序分，落库 t_wool_shadow 供 shadow-report 对比。观察期 ≥7 天后由用户拍板
是否转正（spec Q1），在此之前本模块无任何投递路径。

- 分词：ASCII 词 + CJK bigram（与 digest._title_tokens 同思路，独立实现避免循环导入）
- 排序：BM25（k1=1.5 b=0.75 教科书常数），查询=种子词集（复用 guards 词表常量，不另造词表）
- 三段路由按当日语料分位数自校准：前 P_PASS=pass、后 P_DROP=discard、中间=uncertain；
  语料过小或全零分 → 全部 uncertain（不静默丢弃，防"英文羊毛静默丢弃半年"重演）
纯 stdlib；LLM 不进本模块（spec A-04）。
"""
from __future__ import annotations

import math
import re
from collections import Counter
from datetime import datetime, timedelta, timezone

import guards
from db import PROFILE_DEFAULT

K1, B = 1.5, 0.75
P_PASS, P_DROP = 0.80, 0.50
MIN_CORPUS = 5
CN_TZ = timezone(timedelta(hours=8))

_TOKEN_ASCII = re.compile(r"[a-z][a-z0-9]+")
_TOKEN_CJK = re.compile(r"[\u4e00-\u9fff]+")

# 已知样本（R-08 召回证据）：中英混合。(标题, is_wool)
KNOWN_SAMPLES = [
    ("DeepSeek 新用户 500 万免费 Token（无需绑卡）", True),
    ("Free $200 GPU credits on Google Cloud for AI startups", True),
    ("Gemini API free tier doubled for students, 1M tokens/day", True),
    ("阿里云云工开物学生算力券免费领取", True),
    ("JetBrains IDE 100% off promo code for students", True),
    ("Cura LulzBot 限免 Pro 版 7 天", True),
    ("如何提高英语口语水平？", False),
    ("某明星演唱会门票 giveaways 抽奖", False),
]


def tokenize(text: str | None) -> list[str]:
    """ASCII 词 + CJK bigram（单字段落单字）；BM25 需要词频，返回 list 非集合。"""
    low = (text or "").lower()
    toks = _TOKEN_ASCII.findall(low)
    for seg in _TOKEN_CJK.findall(low):
        if len(seg) >= 2:
            toks.extend(seg[i:i + 2] for i in range(len(seg) - 1))
        else:
            toks.append(seg)
    return toks


def _seed_query_tokens() -> list[str]:
    seeds: list[str] = []
    for w in guards.WELFARE_STRONG + guards._AI_ASCII + guards._AI_CJK + guards.WELFARE_RELEVANT:
        seeds.extend(tokenize(w))
    return sorted(set(seeds))


def bm25_scores(query: list[str], docs: list[list[str]]) -> list[float]:
    """标准 BM25：idf = ln(1 + (N-df+0.5)/(df+0.5))；query 词与 doc 词有交集才计分。"""
    n = len(docs)
    if n == 0:
        return []
    tf_list = [Counter(d) for d in docs]
    df = Counter()
    for tf in tf_list:
        df.update(tf.keys())
    avg_len = sum(len(d) for d in docs) / n or 1.0
    out = []
    for tf, d in zip(tf_list, docs):
        s = 0.0
        for q in set(query):
            f = tf.get(q)
            if not f:
                continue
            idf = math.log(1 + (n - df[q] + 0.5) / (df[q] + 0.5))
            s += idf * (f * (K1 + 1)) / (f + K1 * (1 - B + B * len(d) / avg_len))
        out.append(s)
    return out


def assign_bands(scores: list[float]) -> list[str]:
    """分位数三段路由；语料过小/全零 → 全 uncertain（安全默认：不静默丢弃）。"""
    n = len(scores)
    if n < MIN_CORPUS or max(scores, default=0.0) <= 0.0:
        return ["uncertain"] * n
    ranked = sorted(scores)
    hi, lo = ranked[int(P_PASS * (n - 1))], ranked[int(P_DROP * (n - 1))]
    return ["pass" if s >= hi else ("discard" if s <= lo else "uncertain") for s in scores]


def run_shadow(conn, days: int = 3) -> dict:
    """对近 N 天未影子的条目算分落库（幂等：已有影子记录的 topic 跳过）。"""
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S")
    rows = conn.execute(
        """
        SELECT t.id, t.title, t.summary, t.status, t.deleted
        FROM t_topic t
        WHERE t.created_at >= ? AND t.deleted = 0
          AND t.status NOT IN ('MERGED', 'DISCARDED', 'EXPIRED')
          AND t.id NOT IN (SELECT topic_id FROM t_wool_shadow)
        ORDER BY t.id
        """,
        (since,),
    ).fetchall()
    if not rows:
        return {"total": 0, "inserted": 0}
    docs = [tokenize((r["title"] or "") + " " + (r["summary"] or "")[:300]) for r in rows]
    scores = bm25_scores(_seed_query_tokens(), docs)
    bands = assign_bands(scores)
    run_date = datetime.now(CN_TZ).strftime("%Y-%m-%d")
    inserted = 0
    for r, s, b in zip(rows, scores, bands):
        conn.execute(
            "INSERT INTO t_wool_shadow (topic_id, run_date, shadow_score, band, gate_wool) VALUES (?,?,?,?,?)",
            (r["id"], run_date, s, b, int(guards._welfare_type_candidate(r["title"]))),
        )
        inserted += 1
    conn.commit()
    return {"total": len(rows), "inserted": inserted,
            "pass": bands.count("pass"), "uncertain": bands.count("uncertain"),
            "discard": bands.count("discard")}
```

（`shadow_report(conn, date_str=None)` 与样本召回段在 Task 5 与 CLI 一起落——保持本任务最小。）

**Step 4 测试 PASS + 全量绿。**

---

### Task 5: CLI `shadow-run`/`shadow-report` + pipeline 挂载（R08）

**Files:**
- Modify: `scripts/radar.py`（argparse 区 ~line 130 附近加两个 subparser；dispatch 区加 elif；pipeline 步骤 5 之后挂 5.6 try/except 非阻断）
- Create: `scripts/wool_shadow.py` 内 `shadow_report()`

**shadow_report 规格:** 取 t_wool_shadow 当日最新行 per topic；live 重算 `guards._welfare_type_candidate` 标漂移；输出 `reports/shadow_<date>.md`：①三段分布数字②影子新召回清单（band∈{pass,uncertain} 且 gate_wool=0，英文标题单独标 EN）③现行命中影子丢弃清单④KNOWN_SAMPLES 召回表（R-08 证据）⑤标定参数。写 t_audit_log（action='shadow_report'）。真库实跑一次留数字。

---

### Task 6: 真值锚差分核验 `apply_verification` + `radar.py verify`（R10/R11）

**Files:**
- Modify: `scripts/welfare_enrich.py`（模块尾追加）
- Modify: `scripts/radar.py`（verify subparser + dispatch）
- Test: `tests/test_welfare_enrich_verify.py`（新建，内存库 fixture 仿 Task 3）

```python
VERIFY_FIELDS = ("welfare_status", "welfare_expiry", "est_value_cny", "welfare_howto")

def apply_verification(conn, topic_id: int, observed: dict | None, note: str | None = None) -> dict:
    """真值核验差分回填（spec R10/R11）。observed 键 ∈ VERIFY_FIELDS。
    - observed 空或 {"unverified": True} = 核验不了：不写福利字段、不动 last_verified_at、
      不许凭空打标（SKILL.md 真值核验契约③）；仅 t_audit_log 留痕 verify_unverified。
    - 有结论：变化字段才 UPDATE + 留痕 verify_diff；无变化只更新 last_verified_at
      （核验动作本身即真值锚， welfare 字段零写入）。
    """
    row = conn.execute(
        "SELECT welfare_status, welfare_expiry, est_value_cny, welfare_howto FROM t_topic WHERE id=?",
        (topic_id,)).fetchone()
    if row is None:
        return {"ok": False, "changed": [], "unverified": False}
    if not observed or observed.get("unverified"):
        conn.execute(
            "INSERT INTO t_audit_log (profile_id, actor, action, target_type, target_id, detail) "
            "VALUES (?, 'agent', 'verify_unverified', 'topic', ?, ?)",
            (PROFILE_DEFAULT, str(topic_id), note or ""))
        conn.commit()
        return {"ok": True, "changed": [], "unverified": True}
    changed = []
    for f in VERIFY_FIELDS:  # 常量元组，无注入面
        v = observed.get(f)
        if v is not None and v != row[f]:
            conn.execute(f"UPDATE t_topic SET {f} = ? WHERE id = ?", (v, topic_id))
            changed.append(f)
    conn.execute("UPDATE t_topic SET last_verified_at=? WHERE id=?", (_now_iso(), topic_id))
    conn.execute(
        "INSERT INTO t_audit_log (profile_id, actor, action, target_type, target_id, detail) "
        "VALUES (?, 'agent', 'verify_diff', 'topic', ?, ?)",
        (PROFILE_DEFAULT, str(topic_id),
         json.dumps({"changed": changed, "note": note or ""}, ensure_ascii=False)))
    conn.commit()
    return {"ok": True, "changed": changed, "unverified": False}
```

**测试三态**（spec R-11 验收）：无变化→welfare 字段不动+last_verified_at 更新；有变化→字段更新+留痕；unverified→零写入。CLI：`radar.py verify --topic-id N [--status S] [--expiry E] [--value-cny X] [--howto H] [--note N] [--unverified]`。

---

### Task 7: 富化候选不确定集优先（R12）

**Files:**
- Modify: `scripts/welfare_enrich.py:301-318`（跨源分支）
- Test: `tests/test_welfare_enrich_select.py`（扩写，仿既有 fixture）

跨源 SELECT 加影子最新行 LEFT JOIN，ORDER BY 首键改为 `CASE WHEN ws.band='uncertain' THEN 0 ELSE 1 END`（未影子=NULL 归 1），其余排序键不变；默认 limit 不变（radar.py:929 的 15 不动）。测试：同分值下 uncertain 排在 pass 前。

---

### Task 8: 文档垫片（术语 + 契约两行）

**Files:**
- Modify: `CONTEXT.md`（流程术语加「影子层」「真值锚」两条；三态标注 ⏳ 行补"last_verified_at 为空=未经外部核验"）
- Modify: `SKILL.md`（真值核验段第③步后补 verify 用法一行；快速扫行补 shadow-run 一行）

不动 README（无新不变式，宪法 §〇.2）。

---

### Task 9: 全量验收门（spec §6）

1. `python -m unittest discover -s tests` 全绿，记录数字对比
2. `python scripts/radar.py doctor` 无新增 CRIT
3. 真库实跑 `shadow-run` + `shadow-report` → reports/shadow_*.md 落盘（R-08 验收）
4. `docs/long-task-prompt.md` 过 R-01~R-06 rubric
5. state.md + final.md 收尾（数字前后对比、待批清单、下轮建议）
