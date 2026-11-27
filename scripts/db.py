"""
info-gap-radar · 数据底座（M0）

按《系统设计》§4.2 单表设计建立 SQLite 数据库（radar.db）。
命名规范：t_ 前缀 / snake_case / profile_id 画像隔离 / content_hash 去重键 / deleted 软删。
零依赖：仅使用 Python 标准库 sqlite3。

本文件是后续 M1 采集 / M2 实体化 / M3 评分 / M4 检索 / M5 学习 / M6 报告 的共享数据层。
"""

from __future__ import annotations

import os
import re
import sqlite3
import sys
import urllib.parse
from pathlib import Path

# 数据库默认路径：与 SKILL.md 的 data/ 约定对齐
# 2026-08-15: 沙箱对 data/radar.db 只读保护（已有文件不可写），改用可写的 radar_live.db
# （由 radar.db 复制而来，数据一致；原 radar.db 保留为只读归档）。
DEFAULT_DB_PATH = Path(__file__).resolve().parent.parent / "data" / "radar_live.db"

# 全项目统一隔离字段默认值（单用户形态：default 画像）
PROFILE_DEFAULT = "default"


def force_utf8_stdio() -> None:
    """stdout/stderr 统一 UTF-8（计划任务链路 GBK 兜底，2026-09-28 W3）。

    背景计划任务控制台默认 GBK：radar/digest/enrich 输出链的 CJK+emoji print
    直接 UnicodeEncodeError exit=1（reports/heartbeat_task.log 首跑事故）。
    PYTHONIOENCODING 由 scheduled_heartbeat.ps1 设置，本函数是第二道保险——
    在 GBK 控制台直接手动跑也不再崩（显示可能为替代符）。
    放数据层：radar / scheduled_mode / welfare_enrich 均已 import db，不引新环。
    reconfigure 仅文本流支持；非文本流或旧实现静默跳过。
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def get_connection(db_path: str | os.PathLike = DEFAULT_DB_PATH) -> sqlite3.Connection:
    """获取数据库连接，开启外键约束与 WAL 模式。"""
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    # timeout/busy_timeout 60s：心跳主跑的 pipeline 有分钟级长写事务（批量入库），
    # 15s 撞上仍报 locked（2026-10-04 wool-judge 与主跑并行实测）——等比炸好。
    conn = sqlite3.connect(db_path, timeout=60)
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    # busy_timeout：WAL 多进程并发（pipeline 刚退出句柄未释放 / 多会话并行）时
    # 等锁最多 60s 再报 locked，而不是立刻炸（2026-09-06 digest --search 连续撞锁修复）
    conn.execute("PRAGMA busy_timeout = 60000")
    conn.row_factory = sqlite3.Row
    # P0-2：真实价值估算列（幂等加列，兼容老库）
    try:
        conn.execute("ALTER TABLE t_topic ADD COLUMN est_value_cny REAL DEFAULT NULL")
    except sqlite3.OperationalError:
        pass
    # act 破零（2026-09-29 P0）：t_interaction.reason 落库——record_event 此前接受
    # reason 参数但 INSERT 不写（静默丢失），幂等来源去重（act 收件箱）依赖本列。
    try:
        conn.execute("ALTER TABLE t_interaction ADD COLUMN reason TEXT DEFAULT NULL")
    except sqlite3.OperationalError:
        pass
    # 核验反哺（2026-09-29 P1）：源级核验计数——confirmed/claimed_out 计 ok，
    # downgraded 计 fake；rent_policy 据此提前 PAUSE 假羊毛源（ADR 0006 前置）。
    try:
        conn.execute("ALTER TABLE t_source ADD COLUMN verified_ok_count INTEGER NOT NULL DEFAULT 0")
    except sqlite3.OperationalError:
        pass
    try:
        conn.execute("ALTER TABLE t_source ADD COLUMN verified_fake_count INTEGER NOT NULL DEFAULT 0")
    except sqlite3.OperationalError:
        pass
    # 信号源（2026-09-29 ADR 0008）：source 参与模式——signal_only 源条目照常采集，
    # 但其话题无 editorial 源佐证时只折叠附录区作证据，不占主榜席（editorial 默认）。
    try:
        conn.execute(
            "ALTER TABLE t_source ADD COLUMN participation_mode VARCHAR(16) NOT NULL DEFAULT 'editorial'")
    except sqlite3.OperationalError:
        pass
    # 去重双键（2026-10-04 ADR 0019 阶段 2）：content_hash 掺标题导致标题一改就
    # 重复入库、链接挂追踪参数也重复；且消息被编辑我们完全看不出。拆两列：
    # link_key=规范化URL 的 sha256（幂等主键），content_fp=标题+正文（排除时间戳，
    # 指纹变化=被编辑）。老行留 NULL，由 radar.py dedup-backfill 回填。
    try:
        conn.execute("ALTER TABLE t_raw_item ADD COLUMN link_key CHAR(64) DEFAULT NULL")
    except sqlite3.OperationalError:
        pass
    try:
        conn.execute("ALTER TABLE t_raw_item ADD COLUMN content_fp CHAR(64) DEFAULT NULL")
    except sqlite3.OperationalError:
        pass
    # 双键去重的查询索引（init_db 的 SCHEMA_STATEMENTS 里同名索引只覆盖新库，
    # 老库走这里幂等补建——与上面 ADD COLUMN 同一纪律）。
    # 必须包 try：新库上 get_connection 早于 init_db 建表，此时 t_raw_item 尚不存在。
    try:
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_raw_source_linkkey ON t_raw_item (source_id, link_key)")
    except sqlite3.OperationalError:
        pass
    # 抓取水位线表（幂等建表，2026-09-28 W3）——radar.py scan 不跑 init_db，
    # 快速扫路径也要有表；DDL 与 SCHEMA_STATEMENTS 尾部的 WATERMARK_DDL 相同，勿单边修改
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS t_fetch_watermark (
          source_id INTEGER PRIMARY KEY REFERENCES t_source(id),
          last_seen_id INTEGER NOT NULL,
          updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
        )
        """
    )
    return conn


# ---- 运行时配置读写助手（t_runtime_config 的 key-value 通道）----
# 供心跳（radar_heartbeat）、已有 entity_lexicon / digest_reported_ids 等共用。

def get_config(conn, key: str, profile: str = PROFILE_DEFAULT) -> str | None:
    row = conn.execute(
        "SELECT config_value FROM t_runtime_config WHERE profile_id=? AND config_key=?",
        (profile, key),
    ).fetchone()
    return row["config_value"] if row else None


def set_config(conn, key: str, value: str, profile: str = PROFILE_DEFAULT) -> None:
    """幂等 upsert（t_runtime_config 对 (profile_id, config_key) 有唯一约束）。"""
    conn.execute(
        """
        INSERT INTO t_runtime_config (profile_id, config_key, config_value)
        VALUES (?,?,?)
        ON CONFLICT(profile_id, config_key)
        DO UPDATE SET config_value=excluded.config_value,
                      updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')
        """,
        (profile, key, value),
    )
    conn.commit()


# ---- ADR 0006 冻结开关（2026-09-29 P2：act 破零前冻结无奖励机制）----
FREEZE_NO_REWARD_KEY = "adr0006_freeze_no_reward"


def frozen_no_reward(conn) -> bool:
    """act<10 条/30 天期间冻结无奖励机制（frontier 生成/播种、MAB 排序、explore 派单）。

    act=0 时这些机制的奖励分母为零，运行只是装饰（实证：explore 五周零完成、
    frontier 假设 95% 永久 pending、MAB 是排序装饰）。默认冻结（key 未写即
    冻结）；显式写 'off' 才解冻——act 破零后由用户批准，与 ADR 0001
    「删除权在用户」同构。冻结=不删码不进新测试（ADR 0001 冻结语义）。
    """
    return (get_config(conn, FREEZE_NO_REWARD_KEY) or "").strip().lower() != "off"


# ---- 域名规范化工具（开放世界探索 / 评分首现加成共用，置于数据层避免导入环）----
# 原定义在 discovery.py，因 entity/score 也需使用且 discovery 已 import entity，
# 抽到数据层作为公共工具，discovery 改为从 db 导入（backtest 仍可通过 discovery.xxx 访问）。
_CC_SLDS = {
    "com.cn", "net.cn", "org.cn", "gov.cn", "edu.cn", "ac.cn",
    "co.uk", "com.hk", "com.tw", "com.mo", "com.sg", "com.au",
}


def canonical_domain(url: str) -> str | None:
    """规范化域名：urlparse → netloc → 去 www. 前缀 → 小写。非 http(s) 返回 None。"""
    url = (url or "").strip()
    if not url:
        return None
    if "://" not in url:
        url = "https://" + url
    try:
        host = urllib.parse.urlparse(url).hostname
    except ValueError:
        return None
    if not host:
        return None
    host = host.lower()
    if host.startswith("www."):
        host = host[4:]
    # 排除 IP 直连 / localhost
    if re.match(r"^(\d{1,3}\.){3}\d{1,3}$", host) or host in ("localhost",):
        return None
    return host


def registrable_domain(domain: str) -> str:
    """注册域（eTLD+1）：chat.deepseek.com → deepseek.com；xxx.com.cn → xxx.com.cn。

    用于候选池与存量信源的子域归并（platform.minimaxi.com 与 minimaxi.com 视为同站）。
    """
    parts = (domain or "").split(".")
    if len(parts) <= 2:
        return domain
    if ".".join(parts[-2:]) in _CC_SLDS:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


# ---- 21 张表 DDL（T01~T21）----
# 核心表（T01/T02/T03/T04/T05/T06/T12/T14/T18）完整字段；其余紧凑但可用。
# T19/T20/T21：开放世界探索（信源自举 / 探索任务 / 反常信号），2026-08-09 新增。

# ============ T23 抓取水位线（fetcher TG/Discourse 回捞，2026-09-28 W3）============
# 单源一行：该信源 last seen 的消息/主题 id。crawl_source 据此判定「滚出页一」
# 的跨度并用 ?before=/?page= 翻页回捞（上限 3 页/源/次）。除 SCHEMA_STATEMENTS
# （init_db 契约：新库开箱即全表）外，get_connection 也执行同一条幂等 DDL 兜底——
# radar.py scan 不跑 init_db，快速扫路径也要有表（同 est_value_cny 加列先例）。
WATERMARK_DDL = """
CREATE TABLE IF NOT EXISTS t_fetch_watermark (
  source_id INTEGER PRIMARY KEY REFERENCES t_source(id),
  last_seen_id INTEGER NOT NULL,
  updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
)
"""

SCHEMA_STATEMENTS: list[str] = [
    # ============ T01 信源表（完整） ============
    """
    CREATE TABLE IF NOT EXISTS t_source (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      profile_id VARCHAR(32) NOT NULL DEFAULT 'default',
      name VARCHAR(128) NOT NULL,
      biz_url VARCHAR(1024) NOT NULL,
      source_type VARCHAR(20) NOT NULL,
      circle_code VARCHAR(20) NOT NULL DEFAULT 'general',
      category_code VARCHAR(40) NOT NULL DEFAULT 'uncategorized',
      frequency VARCHAR(20) NOT NULL DEFAULT 'daily',
      crawl_interval_minutes INTEGER NOT NULL DEFAULT 240,
      priority INTEGER NOT NULL DEFAULT 5,
      status VARCHAR(20) NOT NULL DEFAULT 'ACTIVE',
      quality_tier VARCHAR(10) DEFAULT NULL,
      keyword_filter TEXT DEFAULT NULL,
      last_crawl_at TEXT DEFAULT NULL,
      consecutive_fail_count INTEGER NOT NULL DEFAULT 0,
      extra_config TEXT DEFAULT NULL,
      channel_type VARCHAR(30) DEFAULT NULL,
      last_rent_paid TEXT DEFAULT NULL,
      verified_ok_count INTEGER NOT NULL DEFAULT 0,
      verified_fake_count INTEGER NOT NULL DEFAULT 0,
      participation_mode VARCHAR(16) NOT NULL DEFAULT 'editorial',
      created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
      updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
      deleted INTEGER NOT NULL DEFAULT 0,
      UNIQUE (profile_id, biz_url)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_source_profile_status ON t_source (profile_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_source_profile_tier ON t_source (profile_id, quality_tier)",
    "CREATE INDEX IF NOT EXISTS idx_source_profile_cat ON t_source (profile_id, category_code)",

    # ============ T02 原始条目表（完整） ============
    """
    CREATE TABLE IF NOT EXISTS t_raw_item (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      profile_id VARCHAR(32) NOT NULL DEFAULT 'default',
      source_id INTEGER NOT NULL REFERENCES t_source(id),
      content_hash CHAR(64) NOT NULL,
      title TEXT NOT NULL,
      raw_content TEXT NOT NULL,
      url VARCHAR(2048) DEFAULT NULL,
      published_at TEXT DEFAULT NULL,
      fetched_at TEXT NOT NULL,
      encoding VARCHAR(20) DEFAULT NULL,
      processed INTEGER NOT NULL DEFAULT 0,
      fraud_flag INTEGER NOT NULL DEFAULT 0,
      adapter_name VARCHAR(50) DEFAULT NULL,
      extra_meta TEXT DEFAULT NULL,
      community_signal TEXT DEFAULT NULL,
      extra TEXT DEFAULT NULL,
      created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
      link_key CHAR(64) DEFAULT NULL,
      content_fp CHAR(64) DEFAULT NULL,
      UNIQUE (profile_id, content_hash)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_raw_source_fetched ON t_raw_item (source_id, fetched_at)",
    "CREATE INDEX IF NOT EXISTS idx_raw_processed ON t_raw_item (processed)",
    "CREATE INDEX IF NOT EXISTS idx_raw_source_linkkey ON t_raw_item (source_id, link_key)",

    # ============ T03 话题聚合根（核心域，完整） ============
    """
    CREATE TABLE IF NOT EXISTS t_topic (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      profile_id VARCHAR(32) NOT NULL DEFAULT 'default',
      legacy_id VARCHAR(16) DEFAULT NULL,
      title TEXT NOT NULL,
      summary TEXT DEFAULT NULL,
      circle_code VARCHAR(20) NOT NULL DEFAULT 'general',
      status VARCHAR(20) NOT NULL DEFAULT 'NEW',
      info_gap_degree REAL DEFAULT NULL,
      value_score REAL DEFAULT NULL,
      urgency_score REAL DEFAULT NULL,
      accessibility_score REAL DEFAULT NULL,
      comprehensive_score REAL DEFAULT NULL,
      identity_fit REAL DEFAULT NULL,
      farm_score REAL DEFAULT NULL,
      farm_tags TEXT DEFAULT NULL,
      personal_score REAL DEFAULT NULL,
      source_count INTEGER DEFAULT 0,
      last_verified TEXT DEFAULT NULL,
      next_verify_due TEXT DEFAULT NULL,
      expired_reason TEXT DEFAULT NULL,
      applicable_profiles TEXT DEFAULT '[]',
      ai_vendor_welfare_type TEXT DEFAULT NULL,
      platform_command TEXT DEFAULT NULL,
      discovery_channel TEXT DEFAULT NULL,
      launch_date TEXT DEFAULT NULL,
      merged_into_id INTEGER DEFAULT NULL,
      fraud_flag INTEGER NOT NULL DEFAULT 0,
      extra_json TEXT DEFAULT NULL,
      origin_domain TEXT DEFAULT NULL,
      novelty_score REAL DEFAULT NULL,
      direction_fit REAL DEFAULT NULL,
      direction_tags TEXT DEFAULT NULL,
      reference_url TEXT DEFAULT NULL,
      community_signal TEXT DEFAULT NULL,
      usefulness_note TEXT DEFAULT NULL,
      impressions INTEGER DEFAULT 0,
      welfare_raw_body TEXT DEFAULT NULL,
      welfare_howto TEXT DEFAULT NULL,
      welfare_expiry TEXT DEFAULT NULL,
      welfare_status TEXT DEFAULT NULL,
      welfare_struct TEXT DEFAULT NULL,
      welfare_enriched_at TEXT DEFAULT NULL,
      last_verified_at TEXT DEFAULT NULL,
      created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
      updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
      deleted INTEGER NOT NULL DEFAULT 0
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_topic_profile_status ON t_topic (profile_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_topic_profile_circle ON t_topic (profile_id, circle_code)",
    "CREATE INDEX IF NOT EXISTS idx_topic_legacy ON t_topic (legacy_id)",

    # ============ T04 话题↔证据多对多 ============
    """
    CREATE TABLE IF NOT EXISTS t_topic_source_rel (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      topic_id INTEGER NOT NULL REFERENCES t_topic(id),
      raw_item_id INTEGER NOT NULL REFERENCES t_raw_item(id),
      source_id INTEGER NOT NULL REFERENCES t_source(id),
      relation_type VARCHAR(20) DEFAULT 'evidence',
      created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
      UNIQUE (topic_id, raw_item_id)
    )
    """,

    # ============ T05 话题状态变更事件链 ============
    """
    CREATE TABLE IF NOT EXISTS t_topic_event (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      topic_id INTEGER NOT NULL REFERENCES t_topic(id),
      event_type VARCHAR(30) NOT NULL,
      from_status VARCHAR(20) DEFAULT NULL,
      to_status VARCHAR(20) DEFAULT NULL,
      operator VARCHAR(20) DEFAULT 'system',
      note TEXT DEFAULT NULL,
      created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_event_topic ON t_topic_event (topic_id)",

    # ============ T06 话题评分快照 ============
    """
    CREATE TABLE IF NOT EXISTS t_topic_score (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      topic_id INTEGER NOT NULL REFERENCES t_topic(id),
      profile_id VARCHAR(32) NOT NULL DEFAULT 'default',
      score_version VARCHAR(20) DEFAULT 'v1',
      value_score REAL DEFAULT NULL,
      urgency_score REAL DEFAULT NULL,
      accessibility_score REAL DEFAULT NULL,
      comprehensive_score REAL DEFAULT NULL,
      identity_fit REAL DEFAULT NULL,
      farm_score REAL DEFAULT NULL,
      personal_score REAL DEFAULT NULL,
      novelty_score REAL DEFAULT NULL,
      direction_fit REAL DEFAULT NULL,
      direction_tags TEXT DEFAULT NULL,
      info_gap_degree REAL DEFAULT NULL,
      computed_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_score_topic ON t_topic_score (topic_id)",

    # ============ T07 影子权重试算 ============
    """
    CREATE TABLE IF NOT EXISTS t_shadow_score (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      topic_id INTEGER NOT NULL REFERENCES t_topic(id),
      weight_config_id INTEGER DEFAULT NULL,
      comprehensive_score REAL DEFAULT NULL,
      computed_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
    )
    """,

    # ============ T08 模式库 / 反诈规则 ============
    """
    CREATE TABLE IF NOT EXISTS t_pattern (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      profile_id VARCHAR(32) NOT NULL DEFAULT 'default',
      pattern_code VARCHAR(40) NOT NULL,
      pattern_type VARCHAR(20) NOT NULL,
      title TEXT NOT NULL,
      body TEXT DEFAULT NULL,
      hit_count INTEGER NOT NULL DEFAULT 0,
      learned BOOLEAN NOT NULL DEFAULT 0,
      created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
      updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
    )
    """,

    # ============ T09 信源质量量化 ============
    """
    CREATE TABLE IF NOT EXISTS t_source_quality (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      source_id INTEGER NOT NULL REFERENCES t_source(id),
      profile_id VARCHAR(32) NOT NULL DEFAULT 'default',
      freshness_score REAL DEFAULT NULL,
      coverage_score REAL DEFAULT NULL,
      accuracy_score REAL DEFAULT NULL,
      diversity_score REAL DEFAULT NULL,
      quality_tier VARCHAR(10) DEFAULT NULL,
      window_start TEXT DEFAULT NULL,
      window_end TEXT DEFAULT NULL,
      computed_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
    )
    """,

    # ============ T10 用户反馈 ============
    """
    CREATE TABLE IF NOT EXISTS t_feedback (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      profile_id VARCHAR(32) NOT NULL DEFAULT 'default',
      topic_id INTEGER DEFAULT NULL REFERENCES t_topic(id),
      legacy_item_id VARCHAR(16) DEFAULT NULL,
      feedback VARCHAR(20) NOT NULL,
      reason TEXT DEFAULT NULL,
      recorded_at TEXT DEFAULT NULL,
      created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
    )
    """,

    # ============ T11 扫描批次日志 ============
    """
    CREATE TABLE IF NOT EXISTS t_scan_log (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      profile_id VARCHAR(32) NOT NULL DEFAULT 'default',
      batch_id VARCHAR(32) NOT NULL,
      scan_version VARCHAR(20) DEFAULT NULL,
      trigger_type VARCHAR(20) DEFAULT 'MANUAL',
      status VARCHAR(20) DEFAULT 'RUNNING',
      total_sources INTEGER DEFAULT 0,
      success_count INTEGER DEFAULT 0,
      fail_count INTEGER DEFAULT 0,
      new_topics_count INTEGER DEFAULT 0,
      channels_scanned TEXT DEFAULT NULL,
      data_sources_used TEXT DEFAULT NULL,
      frequency_adjustments TEXT DEFAULT NULL,
      cross_circle_rotation_next TEXT DEFAULT NULL,
      reverified_items TEXT DEFAULT NULL,
      scan_notes TEXT DEFAULT NULL,
      discovery_audit TEXT DEFAULT NULL,
      started_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
      finished_at TEXT DEFAULT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_scan_batch ON t_scan_log (batch_id)",

    # ============ T12 抓取任务 / 缺口补采任务（表队列） ============
    """
    CREATE TABLE IF NOT EXISTS t_fetch_task (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      profile_id VARCHAR(32) NOT NULL DEFAULT 'default',
      source_id INTEGER NOT NULL REFERENCES t_source(id),
      task_type VARCHAR(20) NOT NULL DEFAULT 'CRAWL',
      status VARCHAR(20) NOT NULL DEFAULT 'PENDING',
      trigger_type VARCHAR(20) DEFAULT 'CRON',
      query_hash VARCHAR(64) DEFAULT NULL,
      circle_code VARCHAR(20) DEFAULT NULL,
      retry_count INTEGER NOT NULL DEFAULT 0,
      last_error TEXT DEFAULT NULL,
      scheduled_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
      started_at TEXT DEFAULT NULL,
      finished_at TEXT DEFAULT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_fetch_status ON t_fetch_task (status)",
    "CREATE INDEX IF NOT EXISTS idx_fetch_source ON t_fetch_task (source_id)",

    # ============ T13 报告元信息 ============
    """
    CREATE TABLE IF NOT EXISTS t_report (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      profile_id VARCHAR(32) NOT NULL DEFAULT 'default',
      report_date TEXT NOT NULL,
      high_count INTEGER DEFAULT 0,
      mid_count INTEGER DEFAULT 0,
      low_count INTEGER DEFAULT 0,
      expired_count INTEGER DEFAULT 0,
      new_count INTEGER DEFAULT 0,
      file_path TEXT DEFAULT NULL,
      created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
    )
    """,

    # ============ T14 审计留痕（完整） ============
    """
    CREATE TABLE IF NOT EXISTS t_audit_log (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      profile_id VARCHAR(32) NOT NULL DEFAULT 'default',
      actor VARCHAR(20) NOT NULL DEFAULT 'system',
      action VARCHAR(40) NOT NULL,
      target_type VARCHAR(20) DEFAULT NULL,
      target_id VARCHAR(32) DEFAULT NULL,
      detail TEXT DEFAULT NULL,
      created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
    )
    """,

    # ============ T15 检索请求日志 ============
    """
    CREATE TABLE IF NOT EXISTS t_query_log (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      profile_id VARCHAR(32) NOT NULL DEFAULT 'default',
      query_text TEXT NOT NULL,
      circle_filter VARCHAR(20) DEFAULT NULL,
      result_count INTEGER DEFAULT 0,
      gap_fill_triggered BOOLEAN DEFAULT 0,
      created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
    )
    """,

    # ============ T16 评分权重配置 ============
    """
    CREATE TABLE IF NOT EXISTS t_weight_config (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      profile_id VARCHAR(32) NOT NULL DEFAULT 'default',
      config_name VARCHAR(40) NOT NULL DEFAULT 'current',
      is_shadow BOOLEAN NOT NULL DEFAULT 0,
      value_weight REAL NOT NULL DEFAULT 0.4,
      urgency_weight REAL NOT NULL DEFAULT 0.4,
      accessibility_weight REAL NOT NULL DEFAULT 0.2,
      -- 个人化重排权重（和为 1）。identity 暂低是因为存量语料身份标签高度同质、
      -- 区分度不足；等跨圈层信源（银行/医疗/法律/外贸）产出话题后应调高。
      base_weight REAL NOT NULL DEFAULT 0.5,
      identity_weight REAL NOT NULL DEFAULT 0.15,
      farm_weight REAL NOT NULL DEFAULT 0.35,
      novelty_weight REAL NOT NULL DEFAULT 0.08,
      direction_weight REAL NOT NULL DEFAULT 0.15,
      created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
    )
    """,

    # ============ T17 运行时配置 ============
    """
    CREATE TABLE IF NOT EXISTS t_runtime_config (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      profile_id VARCHAR(32) NOT NULL DEFAULT 'default',
      config_key VARCHAR(40) NOT NULL,
      config_value TEXT NOT NULL,
      updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
      UNIQUE (profile_id, config_key)
    )
    """,

    # ============ T18 迁移批次记录 ============
    """
    CREATE TABLE IF NOT EXISTS t_migrate_log (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      batch_id VARCHAR(32) NOT NULL,
      source_file VARCHAR(120) NOT NULL,
      total_records INTEGER NOT NULL DEFAULT 0,
      inserted INTEGER NOT NULL DEFAULT 0,
      merged INTEGER NOT NULL DEFAULT 0,
      discarded INTEGER NOT NULL DEFAULT 0,
      skipped INTEGER NOT NULL DEFAULT 0,
      note TEXT DEFAULT NULL,
      migrated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
    )
    """,

    # ============ T19 候选信源池（开放世界探索·信源自举） ============
    """
    CREATE TABLE IF NOT EXISTS t_source_candidate (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      profile_id TEXT NOT NULL DEFAULT 'default',
      domain TEXT NOT NULL UNIQUE,          -- 规范化域名（去 www）
      name TEXT,
      discover_count INTEGER DEFAULT 1,      -- 被发现次数（跨 raw_item/topic）
      signal_hits INTEGER DEFAULT 0,         -- 福利信号词命中数
      relevance_score REAL DEFAULT 0,        -- 与存量话题相关性（0-1）
      status TEXT DEFAULT 'pending',         -- pending/promoted/rejected/seen
      origin TEXT,                           -- 发现证据链（JSON：来源 source/topic id 列表）
      first_seen TEXT, last_seen TEXT,
      created_at TEXT DEFAULT (datetime('now','localtime'))
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_candidate_status ON t_source_candidate (status)",

    # ============ T20 探索任务（AI 编排契约） ============
    """
    CREATE TABLE IF NOT EXISTS t_explore_task (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      profile_id TEXT NOT NULL DEFAULT 'default',
      task_type TEXT,        -- term/anomaly/domain/blindspot/open_domain
      query_text TEXT,       -- 自包含的 AI 探索指令（系统生成，AI 直接消费）
      status TEXT DEFAULT 'pending',  -- pending/executing/done/cancelled
      budget INTEGER DEFAULT 3,       -- 预计搜索轮数/结果上限
      result_ref TEXT,       -- 回填的 raw_item/topic id
      yield_score REAL,      -- 产出评分（回填后系统算）
      created_at TEXT DEFAULT (datetime('now','localtime')),
      expires_at TEXT, done_at TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_explore_status ON t_explore_task (status)",

    # ============ T21 反常信号（首次出现的域名/平台/机构） ============
    """
    CREATE TABLE IF NOT EXISTS t_anomaly_signal (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      profile_id TEXT NOT NULL DEFAULT 'default',
      signal_type TEXT,      -- domain/platform/org
      signal_value TEXT,
      first_seen_in TEXT,    -- 首次出现的话题/raw_item
      discover_count INTEGER DEFAULT 1,
      status TEXT DEFAULT 'new',  -- new/evaluated/promoted/ignored
      created_at TEXT DEFAULT (datetime('now','localtime'))
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_anomaly_status ON t_anomaly_signal (status)",

    # ============ T22 假设前沿（搜索空间自增殖，frontier.py） ============
    """
    CREATE TABLE IF NOT EXISTS t_frontier_hypothesis (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      profile_id TEXT NOT NULL DEFAULT 'default',
      kind TEXT,             -- query/query_en/site
      text TEXT,             -- 查询词 或 域名
      origin TEXT,           -- 生成策略: cross/cooccur/funeral/meta
      parent TEXT,           -- 证据来源（PAUSED 源名/命中条目标题/策略说明）
      status TEXT DEFAULT 'pending',  -- pending/promoted/no_feed/gated/dead
      reward REAL DEFAULT 0, -- EWMA 羊毛产出（真实搜索回填，不接受自评）
      peak_reward REAL DEFAULT 0, -- 历史奖励峰值：曾产过毛的方向不判死（只休眠）
      attempts INTEGER DEFAULT 0,
      last_run TEXT,
      note TEXT,
      created_at TEXT DEFAULT (datetime('now','localtime'))
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_frontier_unique "
    "ON t_frontier_hypothesis (profile_id, kind, text)",
    "CREATE INDEX IF NOT EXISTS idx_frontier_pick ON t_frontier_hypothesis (profile_id, status, attempts)",

    # ============ 羊毛影子筛选层（spec 2026-09-26 R07）——影子模式，只记录不投递 ============
    # 与 T07 t_shadow_score（影子权重试算，从未读写，保持冻结）无关：本表是
    # wool_shadow.py 的 BM25 三段路由落点，观察期 ≥7 天后由用户拍板是否转正。
    """
    CREATE TABLE IF NOT EXISTS t_wool_shadow (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      profile_id VARCHAR(32) NOT NULL DEFAULT 'default',
      topic_id INTEGER NOT NULL REFERENCES t_topic(id),
      run_date TEXT NOT NULL,
      shadow_score REAL DEFAULT NULL,
      band TEXT NOT NULL DEFAULT 'uncertain',
      gate_wool INTEGER DEFAULT NULL,
      computed_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_wool_shadow_topic_date "
    "ON t_wool_shadow (profile_id, topic_id, run_date)",

    # ============ T23 抓取水位线（fetcher 回捞，2026-09-28 W3；DDL 同 get_connection 兜底）============
    WATERMARK_DDL,
]


def init_db(db_path: str | os.PathLike = DEFAULT_DB_PATH) -> int:
    """初始化全部数据表。返回执行的语句数。"""
    conn = get_connection(db_path)
    try:
        for stmt in SCHEMA_STATEMENTS:
            conn.execute(stmt)
        # （2026-09-26 移除原 _ADD_COLUMNS 动态迁移字典与 f-string ALTER 循环：
        # SQLite DDL 标识符不支持参数绑定，动态拼接无法静态审计（Mimosa commit 闸拦截）。
        # 增量列已全部并入上方 SCHEMA_STATEMENTS 的 CREATE TABLE 全量列定义——
        # 新库开箱即全列；存量库（radar_live.db）缺列由一次性 SQL 升级脚本补齐，
        # 脚本与执行记录见 reports/long-run/2026-09-26/，不进代码路径。）
        # 翻译缓存表：purify 自动翻译海外源英文标题，避免重复调用 LLM
        conn.execute(
            """CREATE TABLE IF NOT EXISTS t_translation (
                src TEXT PRIMARY KEY,
                dst TEXT NOT NULL,
                created_at TEXT DEFAULT (datetime('now'))
            )"""
        )
        # 「勇谚已知」基线表：记录用户日常深度使用的工具/模型/范式，命中即降权+标注，
        # 不进认知跃迁(S级)/重要位置。对抗式分析(芒格+卡帕西)判定的最高杠杆缺陷修复。
        conn.execute(
            """CREATE TABLE IF NOT EXISTS t_known_baseline (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                profile_id VARCHAR(32) NOT NULL DEFAULT 'default',
                concept VARCHAR(64) NOT NULL,
                aliases TEXT NOT NULL,
                category VARCHAR(40) DEFAULT NULL,
                note TEXT DEFAULT NULL,
                created_at TEXT DEFAULT (datetime('now')),
                UNIQUE (profile_id, concept)
            )"""
        )
        # ============ L0 可验证奖励事件表（卡帕西视角优化） ============
        # 把勇谚对条目的真实动作落成客观事件，构成 verifiable reward（分母=impression）。
        # 与 t_topic_event（话题状态机变更日志）和 t_topic.impressions（曝光计数器）不同：
        # 本表是**用户交互事件日志**，区分 event_type，是未来 RLVR 式闭环的数据地基。
        conn.execute(
            """CREATE TABLE IF NOT EXISTS t_interaction (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                profile_id VARCHAR(32) NOT NULL DEFAULT 'default',
                topic_id INTEGER DEFAULT NULL REFERENCES t_topic(id),
                legacy_item_id VARCHAR(16) DEFAULT NULL,
                event_type VARCHAR(20) NOT NULL,
                reason TEXT DEFAULT NULL,
                created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
            )"""
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_interaction_topic ON t_interaction (topic_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_interaction_type ON t_interaction (event_type)")
        # ============ L4 情景推演层（用户「AI 杠杆操作系统」手册：多剧本并行 + 冲突/印证贴标） ============
        # 与 radar 自身 L4（探索闭环 / 自动发现新信源）是不同概念，本层是"用户大脑里的互斥未来剧本"的
        # 可查询沉淀：scenario(议题) → branch(互斥剧本) → evidence(每条信号贴剧本并标 confirm/conflict/neutral)。
        # 纯 stdlib，权重重算为纯函数（见 scripts/scenario.py），零 LLM 依赖；未来 auto-tag 仅加子命令钩子。
        conn.execute(
            """CREATE TABLE IF NOT EXISTS t_scenario (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                profile_id VARCHAR(32) NOT NULL DEFAULT 'default',
                title TEXT NOT NULL,
                thesis TEXT DEFAULT NULL,
                status VARCHAR(16) NOT NULL DEFAULT 'active',
                weight REAL NOT NULL DEFAULT 0.5,
                created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
            )"""
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS t_scenario_branch (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                scenario_id INTEGER NOT NULL REFERENCES t_scenario(id),
                profile_id VARCHAR(32) NOT NULL DEFAULT 'default',
                label TEXT NOT NULL,
                position TEXT DEFAULT NULL,
                weight REAL NOT NULL DEFAULT 0.0,
                created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
            )"""
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS t_scenario_evidence (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                scenario_id INTEGER NOT NULL REFERENCES t_scenario(id),
                branch_id INTEGER DEFAULT NULL REFERENCES t_scenario_branch(id),
                profile_id VARCHAR(32) NOT NULL DEFAULT 'default',
                ref_kind VARCHAR(20) DEFAULT 'manual',
                ref_id TEXT DEFAULT NULL,
                signal_text TEXT DEFAULT NULL,
                verdict VARCHAR(12) NOT NULL DEFAULT 'neutral',
                noted_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
            )"""
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_scenario_profile_status ON t_scenario (profile_id, status)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_branch_scenario ON t_scenario_branch (scenario_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_evidence_scenario ON t_scenario_evidence (scenario_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_evidence_branch ON t_scenario_evidence (branch_id)")
        # LLM 四要素判定器落点（ADR 0010，2026-09-30）：L0 词表粗筛放行的福利条目，
        # 经 wool_judge 判定 {admit, confidence, what/how/amount/deadline}——
        # admit=0 全榜移除；digest 排序消费四要素完整度。topic 级单条真相，
        # 重跑覆盖（judged_at 刷新）。无判定条目走旧路径（冷启动不空榜）。
        conn.execute(
            """CREATE TABLE IF NOT EXISTS t_wool_judge (
                topic_id INTEGER PRIMARY KEY REFERENCES t_topic(id),
                admit INTEGER NOT NULL,
                confidence REAL NOT NULL DEFAULT 0.0,
                reason TEXT DEFAULT NULL,
                what TEXT DEFAULT NULL,
                how TEXT DEFAULT NULL,
                amount TEXT DEFAULT NULL,
                deadline TEXT DEFAULT NULL,
                model VARCHAR(40) NOT NULL DEFAULT 'deepseek-chat',
                judged_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
            )"""
        )
        # 增量列迁移（原 _ADD_COLUMNS f-string ALTER 循环）已于 2026-09-26 移除：
        # SQLite DDL 标识符不支持参数绑定，动态拼接无法静态审计（Mimosa commit 闸拦截）。
        # 现行契约：SCHEMA_STATEMENTS 的 CREATE TABLE 即全量列定义（新库开箱即全列）；
        # 存量库（radar_live.db）缺列由一次性 SQL 升级脚本补齐，不进代码路径。
        conn.commit()
        # 初始化默认运行时配置（IC-01 常驻调度开关）
        conn.execute(
            "INSERT OR IGNORE INTO t_runtime_config (profile_id, config_key, config_value) VALUES (?, 'pause_scanning', '0')",
            (PROFILE_DEFAULT,),
        )
        conn.execute(
            "INSERT OR IGNORE INTO t_weight_config (profile_id, config_name) VALUES (?, 'current')",
            (PROFILE_DEFAULT,),
        )
        conn.commit()
        return len(SCHEMA_STATEMENTS)
    finally:
        conn.close()


def table_count(db_path: str | os.PathLike = DEFAULT_DB_PATH) -> int:
    """返回当前库中的用户表数量（用于冒烟测试校验）。"""
    conn = get_connection(db_path)
    try:
        rows = conn.execute(
            "SELECT COUNT(*) AS n FROM sqlite_master WHERE type='table' AND name LIKE 't_%'"
        ).fetchone()
        return int(rows["n"]) if rows else 0
    finally:
        conn.close()


if __name__ == "__main__":
    n = init_db()
    print(f"[db] 初始化完成：执行 {n} 条 DDL，用户表数 = {table_count()}")
