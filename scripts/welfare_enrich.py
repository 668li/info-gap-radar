"""
info-gap-radar · 福利正文富化（welfare_enrich）

把浏览器通道抓回的 linux.do 福利帖**正文**结构化，补上"怎么领"这一关键信息差。
当前浏览器通道只抓了话题标题列表，领取链接 / 兑换码 / 有效期 / 限制条件全在正文里，
用户拿到简报还得自己点进去——这一步把正文抓回来并抽取成可渲染字段。

设计要点（项目铁律：零第三方依赖，仅标准库）：
  - 新增列全部走 db.py 的 _ADD_COLUMNS 幂等 ALTER（不在此文件里手改表结构）。
  - 幂等：welfare_enriched_at 非空即视为已抓，跳过（可重跑不重复抓、不覆盖）。
  - 单帖失败（挑战没过 / 超时 / 正文空）不中断整批，记原因继续。
  - 节奏红线：每帖间隔 ≥3s，连发会 429 / 触发挑战。
  - 不改 purify.py / digest.py / score*.py 的评分与选席逻辑。

CLI:
  python welfare_enrich.py --limit N [--source-id 750|0] [--dry-run]
    --limit     本轮最多处理多少条（按 est_value/综合分降序取前 N 未抓取话题）
    --source-id 福利源 id，默认 750（Linux.do 福利板·浏览器通道）；
                0 = 跨源模式（2026-09-26）：全库选带出处 URL 的未富化话题，
                抓取链 = 批量预取 → probe 单帖（重试1次）→ r.jina.ai 公开页兜底
    --dry-run   仍真实抓取+抽取+打印，但不写库（先看抽取效果）

抓取链兜底（2026-09-26 富化增强）：
  probe 挑战没过时（实测成功率 ~1/5），回退 r.jina.ai 中转抓公开页正文
  （fetcher DISCOURSE_JSON 同款方案）。只抓公开可读 URL、不携带任何登录态
  cookie 给第三方（宪法 §〇.5：jina 匿名抓 = 等同人工浏览公开页）。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time

import guards
from datetime import datetime, timezone
from pathlib import Path

# ---- 路径与二进制（绝对路径，避免依赖 PATH）----
SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_DB = SCRIPT_DIR.parent / "data" / "radar_live.db"

# 让脚本无论从哪个目录调用都能 import 同目录的 db.py
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

def _default_node() -> str:
    """动态解析 node：环境变量 > versions 目录最新版（写死版本号会随 runtime 升级失效）。"""
    import glob as _glob

    candidates = _glob.glob(r"C:\Users\*\.workbuddy\binaries\node\versions\*\node.exe")
    if candidates:
        return sorted(candidates)[-1]
    return "node"


def _default_node_modules() -> str:
    """Playwright node_modules 缺省位置：USERPROFILE 下通配寻找（不写死用户名——宪法 §〇.5）。"""
    import glob as _glob

    base = os.environ.get("USERPROFILE") or os.path.expanduser("~")
    hits = _glob.glob(os.path.join(base, ".workbuddy", "binaries", "node", "workspace", "node_modules"))
    return hits[0] if hits else ""


# 这些路径可被环境变量覆盖，便于不同机器复用
NODE_BIN = os.environ.get(
    "NODE_BIN",
    _default_node(),
)
NODE_PATH = os.environ.get(
    "NODE_PATH",
    _default_node_modules(),
)
PROBE_JS = SCRIPT_DIR / "browser_probe.js"

# 单帖浏览器抓取子进程超时（browser_probe 自身有 180s 看门狗，这里留余量）
PROBE_TIMEOUT = int(os.environ.get("PROBE_TIMEOUT", "200"))
# 每帖间隔（毫秒红线 ≥3s）
INTER_POST_GAP = float(os.environ.get("WELFARE_GAP", "3.5"))
# 写入的真实库（绝不碰 data/radar.db 只读归档）
DB_PATH = os.environ.get("DB_PATH", str(DEFAULT_DB))

from db import get_connection, PROFILE_DEFAULT  # noqa: E402


# =====================================================================
# 纯函数：正文结构化抽取（可单测、不联网）
# =====================================================================

URL_RE = re.compile(r"https?://[^\s，。；）)、】\]\}<>\"']+", re.I)
# 无协议裸域名（如 cdk.linux.do）：图片帖常只贴裸域名，补抓"怎么领"线索
BARE_DOMAIN_RE = re.compile(
    r"\b(?:[a-z0-9-]+\.)+(?:linux\.do|com|cn|net|org|io|ai|top|xyz|gov\.cn|com\.cn|co)\b",
    re.I,
)
CODE_LABEL_RE = re.compile(
    r"(?:兑换码|邀请码|口令|激活码|券码|优惠码|兑换券|兑换口令|code|Code|CODE)\s*[:：]?\s*([A-Za-z0-9_\-\.]{4,40})"
)

# 有效期：绝对日期 / 相对日期 / 关键词+日期 / N天
# 注意：不可加「裸小数」模式（\d{1,2}\.\d{1,2}）——会把图片尺寸(66.8 KB)、
# 模型版本号(gemini-3.8-flash)误判成有效期。有效期必须带「月/日」或「截止/至」等语境。
_EXPIRY_ALT = [
    r"\d{4}[-年/]\d{1,2}[-月/]\d{1,2}日?",
    r"\d{1,2}月\d{1,2}日",
    r"(?:有效期|截止|截至|到|至|过期|活动结束|限时|领完为止|送完为止)\D{0,8}?\d{4}[-年/]\d{1,2}[-月/]\d{1,2}日?",
    r"(?:有效期|截止|截至|到|至|过期|活动结束|限时)\D{0,8}?\d{1,2}月\d{1,2}日",
    r"\d+天(?:内|有效|后|为止)?",
    r"\d{1,2}月\d{1,2}日\s*前",
]
EXPIRY_RE = re.compile("|".join(_EXPIRY_ALT))

# 限制条件关键词
LIMIT_WORDS = [
    "限量", "名额", "仅限", "仅限中国", "仅限大陆", "中国大陆", "地区限制", "地区仅限",
    "每人一次", "每人限", "一人一次", "一人限", "每个账号", "每个用户", "每个账户",
    "每天限", "每日限", "每天一次", "每日一次", "新用户", "老用户", "首充", "首单",
    "先到先得", "抢完", "送完", "0元", "限时", "免费领取", "需注册", "需邀请", "限量发放",
    "每个手机号", "每账号", "不可叠加", "仅限受邀", "限制地区", "限制国家", "限地区", "限国家",
]

# 是否已领完（命中即标 welfare_status=已领完）
CLAIMED_OUT_WORDS = [
    "已无", "已领完", "领完", "已发完", "发完", "已结束", "已抢光", "抢光", "售罄",
    "无货", "名额已满", "已送完", "已抢完", "抢完为止", "已售罄", "送完为止", "领完为止",
    "已截止", "已过期", "已抢空", "抢空", "已抢完", "发放完毕", "已发放完毕",
]

# 动作词：用于从正文挑出"怎么领"的句子
ACTION_WORDS = [
    "领取", "领", "兑换", "点击", "打开", "关注", "注册", "申请", "激活", "输入",
    "复制", "扫码", "下载", "前往", "访问", "使用", "参与", "报名", "领取链接",
    "领取方式", "私信", "回复", "留下", "填", "绑定", "登录",
]


def split_sentences(text: str) -> list[str]:
    """按中英文句末标点切句，保留语义完整。"""
    if not text:
        return []
    parts = re.split(r"([。！？\n；;!?])", text)
    out: list[str] = []
    buf = ""
    for p in parts:
        buf += p
        if p in "。！？\n；;!?":
            s = buf.strip()
            if s:
                out.append(s)
            buf = ""
    if buf.strip():
        out.append(buf.strip())
    return out


#: 媒体/图片扩展名链接——配图不是领取页（2026-09-28 第七轮：#990 新闻配图
# 被「领取链接」引用、#203 howto 全是图片链接）。`!720` 等尺寸后缀同杀。
_MEDIA_LINK_RE = re.compile(
    r"\.(png|jpe?g|gif|webp|svg|bmp|ico|mp4|webm|mov|mp3|pdf)(?:[?#!]|$)", re.I)


def _is_media_link(u: str) -> bool:
    return bool(_MEDIA_LINK_RE.search(u or ""))


def extract_links(body: str) -> list[str]:
    if not body:
        return []
    seen: list[str] = []
    for m in URL_RE.finditer(body):
        u = m.group(0).rstrip(".,;:)")
        if u not in seen:
            seen.append(u)
    # 补抓裸域名（不在已识别 URL 子串内）
    for m in BARE_DOMAIN_RE.finditer(body):
        d = m.group(0).strip().lower()
        if d not in seen and not any(d in u for u in seen):
            seen.append(d)
    return [u for u in seen if not _is_media_link(u)]


def extract_codes(body: str) -> list[str]:
    """抽取兑换码 / 邀请码（带标签的优先，降低误报）。"""
    if not body:
        return []
    out: list[str] = []
    for m in CODE_LABEL_RE.finditer(body):
        code = m.group(1).strip().rstrip(".,;:")
        if code and code not in out:
            out.append(code)
    return out


def extract_expiry(body: str) -> str | None:
    if not body:
        return None
    hits = []
    seen = set()
    for m in EXPIRY_RE.finditer(body):
        s = m.group(0).strip()
        if not s or s in seen:
            continue
        # 排除图片尺寸（如 "66.8 KB"）：匹配后紧跟 KB/MB（不区分大小写）即视为文件体积，跳过
        after = body[m.end():m.end() + 3].lower()
        if after.startswith(("kb", "mb")):
            continue
        seen.add(s)
        hits.append(s)
    if not hits:
        return None
    # 优先返回含"截止/至/有效期/过期"等明确边界的；否则取第一个
    for h in hits:
        if re.search(r"有效期|截止|截至|过期|到|至|活动结束|领完为止|送完为止", h):
            return h
    return hits[0]


def extract_limitations(body: str) -> list[str]:
    if not body:
        return []
    out: list[str] = []
    for w in LIMIT_WORDS:
        if w in body and w not in out:
            out.append(w)
    return out


def detect_claimed_out(body: str) -> tuple[bool, list[str]]:
    if not body:
        return False, []
    hit = [w for w in CLAIMED_OUT_WORDS if w in body]
    return (len(hit) > 0, hit)


def build_howto(body: str, links: list[str], codes: list[str]) -> str | None:
    """拼接"怎么领"：动作句 + 链接 + 兑换码。"""
    if not body:
        return None
    sents = split_sentences(body)
    action_sents = [s for s in sents if any(w in s for w in ACTION_WORDS)]
    # 去重、限制长度，避免把全文塞进来
    seen = set()
    picked: list[str] = []
    for s in action_sents:
        if s not in seen and len(s) >= 4:
            seen.add(s)
            picked.append(s)
        if len(picked) >= 4:
            break
    parts: list[str] = []
    if picked:
        parts.append(" ".join(picked))
    if links:
        parts.append("领取链接: " + " ".join(links[:3]))
    if codes:
        parts.append("兑换码/邀请码: " + " ".join(codes[:5]))
    text = "\n".join(parts).strip()
    return text[:600] if text else None


#: 窄口径领取动词（2026-09-28 第七轮）：判定 has_claim_path 用——宽口径
# ACTION_WORDS（使用/参与/点击）在新闻正文里太常见，会把新闻句当动作句。
_CLAIM_PATH_WORDS = (
    "领取", "申领", "兑换", "注册送", "注册即送", "口令", "绑卡", "首购",
    "开通即送", "扫码", "私信", "回复", "免费领", "白嫖", "立减", "优惠券",
)


def extract_welfare(body: str) -> dict:
    """对外主函数：从正文抽取结构化福利信息。纯函数、不联网。"""
    links = extract_links(body)
    codes = extract_codes(body)
    expiry = extract_expiry(body)
    limitations = extract_limitations(body)
    claimed_out, claimed_phrases = detect_claimed_out(body)
    howto = build_howto(body, links, codes)
    has_valid = bool(links or codes or expiry or limitations or howto)
    # has_claim_path（2026-09-28 第七轮）：窄口径福利动词 或 兑换码才算领取路径——
    # 新闻页必有链接且常有「使用/参与/点击」等泛动作词，「页面里有链接」≠「能领」
    # （8/15 假可领事故）。宽口径 ACTION_WORDS 仍用于拼 howto 正文（上下文有用）。
    # 注意剥掉「领取链接:」样板前缀——它自己含「领取」字样。
    first_line = (howto or "").split("\n", 1)[0]
    action_part = "" if first_line.startswith("领取链接:") else first_line
    has_claim_path = bool(codes) or any(w in action_part for w in _CLAIM_PATH_WORDS)
    return {
        "links": links,
        "codes": codes,
        "expiry": expiry,
        "limitations": limitations,
        "claimed_out": claimed_out,
        "claimed_out_phrases": claimed_phrases,
        "howto": howto,
        "has_valid_info": has_valid,
        "has_claim_path": has_claim_path,
    }


def _decide_status(ex: dict) -> str:
    """三态判定（2026-09-28 收紧）：可领必须有真实领取路径。

    已领完 > 可领（动作句或兑换码）> 信息不足；纯链接/有效期/限制不算路径。"""
    if ex.get("claimed_out"):
        return "已领完"
    if ex.get("has_claim_path"):
        return "可领"
    return "信息不足"


# =====================================================================
# 数据库交互
# =====================================================================

def select_welfare_topics(conn, source_id: int, limit: int) -> list[dict]:
    """选取尚未抓取正文的话题，按价值降序。

    source_id>0：单福利源（如 750=linux.do 福利板）。
    source_id=0：跨源模式——凡带出处 URL、未富化、未被反馈杀死的全库话题，
    按 est_value_cny > comprehensive_score 降序（2026-09-26 富化前移）。
    """
    if source_id > 0:
        rows = conn.execute(
            """
            SELECT t.id, t.title, t.comprehensive_score
            FROM t_topic t
            JOIN t_topic_source_rel rel ON rel.topic_id = t.id
            WHERE rel.source_id = ? AND t.deleted = 0
              AND t.welfare_enriched_at IS NULL
              AND (t.welfare_status IS NULL OR t.welfare_status NOT LIKE '%失效%')
            GROUP BY t.id
            ORDER BY (t.comprehensive_score IS NULL), t.comprehensive_score DESC
            LIMIT ?
            """,
            (source_id, limit),
        ).fetchall()
    else:
        # 2026-09-26 spec R12（审查 P1-2）：不确定集优先——①影子为正且现行词面闸
        # 未命中（影子新召回，判定不一致）②影子中段 uncertain ③其余按原价值序。
        # 未影子化（无 ws 行）归 ③，不因影子缺数据而插队。
        rows = conn.execute(
            """
            SELECT t.id, t.title, t.comprehensive_score, t.est_value_cny
            FROM t_topic t
            JOIN t_topic_source_rel rel ON rel.topic_id = t.id
            JOIN t_raw_item ri ON ri.id = rel.raw_item_id
            LEFT JOIN t_wool_shadow ws ON ws.profile_id = t.profile_id AND ws.topic_id = t.id
                 AND ws.id = (SELECT MAX(ws2.id) FROM t_wool_shadow ws2
                              WHERE ws2.profile_id = t.profile_id AND ws2.topic_id = t.id)
            WHERE t.deleted = 0
              AND t.welfare_enriched_at IS NULL
              AND (t.welfare_status IS NULL OR t.welfare_status NOT LIKE '%失效%')
              AND ri.url IS NOT NULL
            GROUP BY t.id
            ORDER BY CASE
                       WHEN ws.band IN ('pass', 'uncertain') AND COALESCE(ws.gate_wool, 1) = 0 THEN 0
                       WHEN ws.band = 'uncertain' THEN 1
                       ELSE 2
                     END,
                     (t.est_value_cny IS NULL), t.est_value_cny DESC,
                     (t.comprehensive_score IS NULL), t.comprehensive_score DESC
            LIMIT ?
            """,
            (limit * 3,),
        ).fetchall()
    return _filter_offtopic([dict(r) for r in rows], limit)


#: 富化选取专用 deny（2026-09-28）：只拦比赛类预算杀手。刻意不用整张
# WELFARE_OFFTOPIC——「中转」等词会误杀 LinkAGI 这类真 API 中转羊毛
# （首轮实测整表过滤把 30 候选杀到 9）；课程硬拒由 digest 闸负责。
_ENRICH_DENY_WORDS = ("大赛", "挑战赛", "竞赛", "奖金池")


def _offtopic_hit(title: str | None) -> bool:
    """富化选取的 deny 过滤：比赛类不占 R-12 tier① 优先位吃预算。"""
    t = (title or "").lower()
    return any(w in t for w in _ENRICH_DENY_WORDS)


def _filter_offtopic(rows: list[dict], limit: int) -> list[dict]:
    out = [r for r in rows if not _offtopic_hit(r.get("title"))]
    return out[:limit]


def resolve_topic_url(conn, topic_id: int) -> str | None:
    """取话题任一出处 URL（jina 兜底用，公开页）。"""
    for r in conn.execute(
        """
        SELECT ri.url FROM t_topic_source_rel rel
        JOIN t_raw_item ri ON ri.id = rel.raw_item_id
        WHERE rel.topic_id = ? AND ri.url IS NOT NULL
        ORDER BY ri.id LIMIT 1
        """,
        (topic_id,),
    ):
        return r["url"]
    return None


def resolve_topic_id(conn, topic_id: int) -> str | None:
    """从话题关联的 raw_item 取 linux.do topic_id（优先 extra.topic_id，回退 url）。"""
    cur = conn.cursor()
    for r in cur.execute(
        """
        SELECT ri.url, ri.extra FROM t_topic_source_rel rel
        JOIN t_raw_item ri ON ri.id = rel.raw_item_id
        WHERE rel.topic_id = ?
        """,
        (topic_id,),
    ):
        if r["extra"]:
            try:
                d = json.loads(r["extra"])
                tid = d.get("topic_id")
                if tid:
                    return str(tid)
            except (ValueError, TypeError):
                pass
        if r["url"]:
            m = re.search(r"/t/topic/(\d+)", r["url"] or "")
            if m:
                return m.group(1)
    return None


# =====================================================================
# 浏览器抓取
# =====================================================================

def fetch_body(topic_id: str) -> tuple[bool, str, dict | None]:
    """调 browser_probe.js post 抓正文。返回 (ok, reason, payload)。"""
    if not PROBE_JS.exists():
        return False, f"找不到 {PROBE_JS}", None
    env = dict(os.environ)
    env["NODE_PATH"] = NODE_PATH
    try:
        proc = subprocess.run(
            [NODE_BIN, str(PROBE_JS), "post", topic_id],
            capture_output=True, text=True, timeout=PROBE_TIMEOUT,
            env=env, cwd=str(SCRIPT_DIR),
        )
    except subprocess.TimeoutExpired:
        return False, f"子进程超时 {PROBE_TIMEOUT}s", None
    except FileNotFoundError:
        return False, f"找不到 node: {NODE_BIN}", None

    payload = _parse_probe_stdout(proc.stdout)
    if payload is None:
        return False, f"stdout 非 JSON（stderr: {proc.stderr[:120]}）", None
    if not payload.get("ok"):
        return False, f"probe 失败: {payload.get('error', 'unknown')}", payload
    body = (payload.get("body") or "").strip()
    if not body:
        return False, "正文为空（挑战没过或帖子无正文）", payload
    return True, "", payload


BATCH_SIZE = 25  # 每批上限（probe 看门狗随批量放大，批太大单次失败重付成本高）

JINA_MARKER = "Markdown Content:\n"


def _jina_fetch(url: str, timeout: int = 45) -> tuple[bool, str]:
    """r.jina.ai 匿名中转抓公开页正文（fetcher DISCOURSE_JSON 同款方案）。

    只发 URL 本身给第三方，不带任何本地 cookie/登录态（宪法 §〇.5：
    jina 匿名抓公开页 = 等同人工浏览；登录墙内内容抓不到就如实失败）。
    """
    import urllib.request

    target = "https://r.jina.ai/" + url
    proxy = (os.environ.get("RADAR_PROXY") or os.environ.get("HTTPS_PROXY")
             or os.environ.get("HTTP_PROXY") or "")
    try:
        handlers = [urllib.request.ProxyHandler({"http": proxy, "https": proxy})] if proxy else []
        opener = urllib.request.build_opener(*handlers)
        req = urllib.request.Request(target, headers={"User-Agent": "Mozilla/5.0"})
        with opener.open(req, timeout=timeout) as resp:
            content = resp.read().decode("utf-8", errors="replace")
    except Exception as e:
        return False, f"jina 失败: {type(e).__name__}: {e}"
    if JINA_MARKER in content:
        content = content.split(JINA_MARKER, 1)[1]
    content = content.strip()
    if not content:
        return False, "jina 正文为空"
    return True, content


def fetch_bodies(ltks: list[str]) -> dict[str, dict]:
    """批量抓正文（2026-09-25 P1-A）：一次浏览器会话顺序抓多帖，省每帖冷启动。

    分批调 probe 的 postbatch 模式；任一批失败只丢弃该批（调用方回退单帖模式）。
    返回 {ltk: payload}，仅含成功且正文非空的条目。
    """
    out: dict[str, dict] = {}
    if not PROBE_JS.exists():
        return out
    for i in range(0, len(ltks), BATCH_SIZE):
        chunk = [str(x) for x in ltks[i:i + BATCH_SIZE]]
        env = dict(os.environ)
        env["NODE_PATH"] = NODE_PATH
        # 看门狗随批量放大：每帖预算 ~20s（导航+挑战+3s 间隔），另留 60s 启动余量
        env["PROBE_WATCHDOG_MS"] = str((60 + 20 * len(chunk)) * 1000)
        try:
            proc = subprocess.run(
                [NODE_BIN, str(PROBE_JS), "postbatch", ",".join(chunk)],
                capture_output=True, text=True,
                timeout=(90 + 25 * len(chunk)), env=env, cwd=str(SCRIPT_DIR),
            )
        except (subprocess.TimeoutExpired, FileNotFoundError):
            continue
        payload = _parse_probe_stdout(proc.stdout)
        if not payload or not payload.get("ok"):
            continue
        for r in payload.get("results") or []:
            body = (r.get("body") or "").strip()
            if r.get("id") and body:
                out[str(r["id"])] = {"body": body, "title": r.get("title") or ""}
    return out


def _parse_probe_stdout(stdout: str):
    if not stdout:
        return None
    s = stdout.strip()
    idx = s.find("{")
    if idx < 0:
        return None
    end = s.rfind("}")
    if end < idx:
        return None
    chunk = s[idx:end + 1]
    try:
        return json.loads(chunk)
    except ValueError:
        return None


# =====================================================================
# 主流程
# =====================================================================

def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _log_stats(conn, stats: dict, source_id: int, limit: int) -> None:
    """富化 stats 落 t_audit_log（2026-09-26 第二轮审查 D 前置）。

    此前 stats 只打 stdout：RADAR_ENRICH_LIMIT 提额实测（spec Q3）没有失败率
    基线，A-02「失败率升高即回退」无分母。每轮落一行，fail_rate 可跨轮对比。
    """
    total = stats.get("total", 0)
    fail = stats.get("fail", 0)
    conn.execute(
        "INSERT INTO t_audit_log (profile_id, actor, action, target_type, target_id, detail)"
        " VALUES (?, 'agent', 'welfare_enrich_stats', 'source', ?, ?)",
        (PROFILE_DEFAULT, str(source_id), json.dumps({
            **stats, "limit": limit,
            "fail_rate": (round(fail / total, 4) if total else None),
        }, ensure_ascii=False)))
    conn.commit()


def run(source_id: int, limit: int, dry_run: bool) -> dict:
    conn = get_connection(DB_PATH)
    stats = {"total": 0, "ok": 0, "fail": 0, "hit": 0, "claimed_out": 0,
             "batch_hit": 0, "jina_hit": 0, "jina_fail": 0}
    try:
        topics = select_welfare_topics(conn, source_id, limit)
        stats["total"] = len(topics)
        stats["batch_hit"] = 0
        print(f"[welfare_enrich] 候选 {len(topics)} 条（source_id={source_id}, dry_run={dry_run}）")

        # P1-A 批量预取：一次浏览器会话抓全部 linux.do 帖正文，省每帖冷启动；
        # 批量没覆盖到的（解析失败/超时）回退单帖 fetch_body。
        ltk_map: dict[int, str] = {}
        for t in topics:
            ltk = resolve_topic_id(conn, t["id"])
            if ltk:
                ltk_map[t["id"]] = ltk
        bodies = fetch_bodies(list(dict.fromkeys(ltk_map.values()))) if ltk_map else {}
        print(f"[welfare_enrich] 批量预取命中 {len(bodies)}/{len(set(ltk_map.values()))} 帖")

        results = []
        for i, t in enumerate(topics):
            tid = t["id"]
            title = t["title"] or ""
            print(f"\n--- [{i+1}/{len(topics)}] topic {tid} cs={t['comprehensive_score']} | {title[:40]}")

            ltk = ltk_map.get(tid)
            cached = bodies.get(ltk) if ltk else None
            if cached:
                ok, reason, payload = True, "", {"body": cached["body"], "title": cached["title"]}
                stats["batch_hit"] += 1
            elif ltk:
                ok, reason, payload = fetch_body(ltk)
                if not ok:
                    # 挑战偶发首航不放行：重试 1 次（节奏红线间隔照守）
                    time.sleep(INTER_POST_GAP)
                    ok, reason, payload = fetch_body(ltk)
            else:
                ok, reason, payload = False, "无 linux.do topic_id", None
            if not ok:
                # jina 兜底（2026-09-26 富化增强）：公开 URL 匿名中转抓正文；
                # 跨源条目（V2EX/TG 等无 linux.do topic_id）直接从这里进
                url = resolve_topic_url(conn, tid)
                jok, jbody = _jina_fetch(url) if url else (False, "无出处 URL")
                if jok:
                    ok, reason, payload = True, "", {"body": jbody, "title": title}
                    stats["jina_hit"] = stats.get("jina_hit", 0) + 1
                else:
                    reason = f"{reason}; {jbody}"
            if not ok:
                stats["fail"] += 1
                stats["jina_fail"] = stats.get("jina_fail", 0) + 1
                print(f"  ✗ 抓取失败: {reason}")
                results.append({"topic_id": tid, "lk_topic": ltk, "ok": False, "reason": reason})
                time.sleep(INTER_POST_GAP)
                continue

            body = (payload.get("body") or "").strip()
            ex = extract_welfare(body)

            # 打印证据
            print(f"  正文片段: {body[:160]}{'…' if len(body) > 160 else ''}")
            print(f"  链接: {ex['links'][:3]}")
            print(f"  兑换码: {ex['codes']}")
            print(f"  有效期: {ex['expiry']}")
            print(f"  限制: {ex['limitations']}")
            print(f"  已领完: {ex['claimed_out']} {ex['claimed_out_phrases']}")
            print(f"  怎么领: {ex['howto']}")

            if ex["has_valid_info"]:
                stats["hit"] += 1
            if ex["claimed_out"]:
                stats["claimed_out"] += 1

            if not dry_run:
                status = _decide_status(ex)
                conn.execute(
                    """
                    UPDATE t_topic SET
                      welfare_raw_body = ?, welfare_howto = ?, welfare_expiry = ?,
                      welfare_status = ?, welfare_struct = ?, welfare_enriched_at = ?
                    WHERE id = ?
                    """,
                    (
                        body, ex["howto"], ex["expiry"], status,
                        json.dumps(ex, ensure_ascii=False), _now_iso(), tid,
                    ),
                )
                conn.commit()
                print(f"  ✓ 已写库 status={status}")
            else:
                print("  (dry-run 不写库)")

            stats["ok"] += 1
            results.append({"topic_id": tid, "lk_topic": ltk, "ok": True, "extracted": ex})

            # 节奏红线：每帖间隔 ≥3s
            if i < len(topics) - 1:
                time.sleep(INTER_POST_GAP)

        if not dry_run:
            _log_stats(conn, stats, source_id, limit)
        return {"stats": stats, "results": results}
    finally:
        conn.close()


def build_arg_parser() -> argparse.ArgumentParser:
    """CLI 参数（2026-09-28 默认改跨源）：source_id=0 走 R-12 不确定集漏斗；
    旧默认 750 单源使自动化心跳从未吃到漏斗（实测候选 6 vs 30）。"""
    ap = argparse.ArgumentParser(description="福利帖正文富化")
    ap.add_argument("--limit", type=int, required=True, help="本轮最多处理话题数")
    ap.add_argument("--source-id", type=int, default=0,
                    help="福利源 id（默认 0=跨源 R-12 不确定集优先；750=仅 Linux.do 福利板）")
    ap.add_argument("--dry-run", action="store_true", help="抓取+抽取+打印，但不写库")
    return ap


def main(argv=None) -> int:
    ap = build_arg_parser()
    args = ap.parse_args(argv)

    res = run(args.source_id, args.limit, args.dry_run)
    s = res["stats"]
    print("\n" + "=" * 56)
    print(f"[welfare_enrich] 完成  候选={s['total']} 成功={s['ok']} 失败={s['fail']}")
    print(f"  抽取命中(有效怎么领信息)={s['hit']}/{s['ok'] or 0}  已领完={s['claimed_out']}")
    if s["ok"]:
        rate = 100.0 * s["hit"] / s["ok"]
        print(f"  命中率={rate:.0f}%")
    print(f"  {'[DRY-RUN 未写库]' if args.dry_run else '已写入 radar_live.db'}")
    return 0


# ============ 真值核验差分回填（spec 2026-09-26 R10/R11，2026-09-26 审查 P1-1/P1-4 落地）============
VERIFY_FIELDS = ("welfare_status", "welfare_expiry", "est_value_cny", "welfare_howto")
VERIFY_STATUS_ENUM = ("可领", "已领完", "信息不足")  # 与 extract_welfare 写入口径一致（welfare_enrich 既有枚举）


def apply_verification(conn, topic_id: int, observed: dict | None,
                       note: str | None = None) -> dict:
    """真值核验差分回填：agent 外部实地核验后，与存储值逐字段对比，变化才写库。

    spec R10/R11 契约：
    - observed 为空或 {"unverified": True} = 核验不了：不写任何福利字段、不动
      last_verified_at、不许凭空打标（SKILL.md 真值核验契约③）；仅 t_audit_log 留痕。
    - 有核验结论：只有变化的字段才 UPDATE + 留痕（差分核验，防重复写库）；
      无变化只更新 last_verified_at（核验动作本身即真值锚）。
    - 结论同时走 feedback_engine.apply_feedback 映射入库（审查 P1-1：核验结论
      必须进反馈飞轮，触发信源提权/降权/条目沉底），feedback 枚举用引擎接受的中文值。
    - welfare_status 只接受 VERIFY_STATUS_ENUM 枚举；非法值拒绝（防自由文本破坏
      select_welfare_topics 的 '%失效%' 过滤口径）。
    返回 {"ok", "changed", "unverified", "feedback"}。
    """
    row = conn.execute(
        "SELECT id, welfare_status, welfare_expiry, est_value_cny, welfare_howto "
        "FROM t_topic WHERE id = ?",
        (topic_id,),
    ).fetchone()
    if row is None:
        return {"ok": False, "changed": [], "unverified": False, "feedback": None}

    observed = observed or {}
    if observed.get("unverified") or not any(observed.get(f) is not None for f in VERIFY_FIELDS):
        conn.execute(
            "INSERT INTO t_audit_log (profile_id, actor, action, target_type, target_id, detail) "
            "VALUES (?, 'agent', 'verify_unverified', 'topic', ?, ?)",
            (PROFILE_DEFAULT, str(topic_id), note or ""),
        )
        conn.commit()
        return {"ok": True, "changed": [], "unverified": True, "feedback": None}

    status = observed.get("welfare_status")
    if status is not None and status not in VERIFY_STATUS_ENUM:
        return {"ok": False, "changed": [], "unverified": False,
                "feedback": None, "reason": f"status 非法枚举: {status}"}

    changed: list[str] = []
    for f in VERIFY_FIELDS:  # 固定常量元组，无注入面
        v = observed.get(f)
        if v is None:
            continue
        if f == "est_value_cny":
            try:
                v = float(v)
            except (TypeError, ValueError):
                continue
        if v != row[f]:
            conn.execute(f"UPDATE t_topic SET {f} = ? WHERE id = ?", (v, topic_id))
            changed.append(f)

    from datetime import datetime, timezone
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn.execute("UPDATE t_topic SET last_verified_at = ? WHERE id = ?", (now_iso, topic_id))
    conn.execute(
        "INSERT INTO t_audit_log (profile_id, actor, action, target_type, target_id, detail) "
        "VALUES (?, 'agent', 'verify_diff', 'topic', ?, ?)",
        (PROFILE_DEFAULT, str(topic_id),
         json.dumps({"changed": changed, "note": note or "", "observed": {
             f: observed.get(f) for f in VERIFY_FIELDS if observed.get(f) is not None}},
             ensure_ascii=False)),
    )

    # 核验结论映射 feedback（SKILL.md 真值核验契约③：无关/已失效/有用——
    # feedback_engine 接受中文枚举；"dead" 不在引擎枚举内，会静默回落 useful，故用中文值）
    feedback_val = None
    if status == "已领完":
        feedback_val = "已失效"
    elif status == "可领":
        feedback_val = "有用"
    elif status == "信息不足":
        feedback_val = "无关"
    fb_result = None
    if feedback_val:
        import feedback_engine
        try:
            fb_result = feedback_engine.apply_feedback(conn, topic_id, feedback_val,
                                                       reason=f"verify: {note or ''}")
        except ValueError:
            fb_result = None

    conn.commit()
    return {"ok": True, "changed": changed, "unverified": False, "feedback": feedback_val}


if __name__ == "__main__":
    raise SystemExit(main())
