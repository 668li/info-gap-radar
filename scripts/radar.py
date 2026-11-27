"""
info-gap-radar · CLI 入口

串联完整闭环：init（建库）→ migrate（迁移）→ scan（采集）→ entity（实体化关联）
→ score（三维评分）→ digest（每日简报）→ query（检索）。

用法：
  python radar.py init                  # 建 SQLite 库（18 表）
  python radar.py migrate               # 存量迁移（含 IC-02 软处置）
  python radar.py scan [--limit N]      # 真实采集信源
  python radar.py entity [--reset]      # M2：raw_item → topic 证据关联
  python radar.py score [--reset]       # M3：三维加权评分
  python radar.py report [--top N]      # 生成信息差报告（按综合优先级排序，按需手动）
  python radar.py query "Kimi 免费额度" [--gap-fill]   # M4：检索 + 缺口补采
  python radar.py pipeline              # 一键全跑：init→migrate→scan→entity→score→quality

定时调度：ZCode 定时自动化 automation-f02f1eca（每 3 小时，心跳自判模式）
执行 pipeline + doctor + digest --search；契约见 SKILL.md，产品定义见 README.md。
"""

from __future__ import annotations

import argparse
import json
import os

import db
import migrate
import fetcher
import entity
import score
import report
import query
import quality
import channels
import coverage_test
import manual
import persona
import feedback_engine
import diffusion
import rent_policy
import mab
import digest
import audit
import discovery
import source_scout
import explore
import interaction
import scenario
import prospect
import doctor


def datetime_now_utc_iso() -> str:
    """UTC ISO 心跳时间戳（对齐全库 %Y-%m-%dT%H:%M:%S.%fZ 口径）。"""
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _attach_ingest_to_scenario(conn, args, res) -> None:
    """ingest 后把新话题贴到剧本（L4 情景推演）：校验存在性 → tag_evidence → 打印。

    任何失败只提示、不阻断 ingest 结果（贴标是增强，不是主链路）。
    """
    try:
        sid = args.scenario
        row = conn.execute(
            "SELECT id, title FROM t_scenario WHERE id=? AND profile_id=? AND status='active'",
            (sid, db.PROFILE_DEFAULT),
        ).fetchone()
        if not row:
            print(f"[radar] ⚠️ 剧本 #{sid} 不存在或非 active，跳过贴标（ingest 已成功）")
            return
        if args.branch is not None:
            br = conn.execute(
                "SELECT id FROM t_scenario_branch WHERE id=? AND scenario_id=?",
                (args.branch, sid),
            ).fetchone()
            if not br:
                print(f"[radar] ⚠️ 分支 #{args.branch} 不属于剧本 #{sid}，跳过贴标（ingest 已成功）")
                return
        if res.get("topic_id") is None:
            print("[radar] ⚠️ 投喂未产生话题，跳过贴标")
            return
        ev_id = scenario.tag_evidence(
            conn, sid, args.verdict,
            branch_id=args.branch, ref_kind="topic", ref_id=str(res["topic_id"]),
            signal_text=(args.text or "")[:80],
        )
        print(f"[radar] 🎭 已贴剧本 #{sid}「{row['title']}」"
              f"{'分支#' + str(args.branch) + ' ' if args.branch else ''}"
              f"判定={args.verdict}（evidence #{ev_id}，ref=topic:{res['topic_id']}）")
    except Exception as e:  # 贴标失败不拖垮 ingest
        print(f"[radar] ⚠️ 贴标失败（不影响投喂）: {e}")


def main():
    # 计划任务控制台默认 GBK：CJK/emoji print 直接 UnicodeEncodeError exit=1
    # （2026-09-28 heartbeat_task.log 首跑事故）；统一 UTF-8 见 db.force_utf8_stdio
    db.force_utf8_stdio()
    ap = argparse.ArgumentParser(description="info-gap-radar 本地雷达 CLI")
    sub = ap.add_subparsers(dest="cmd")

    sub.add_parser("init", help="初始化数据库（建 18 张表）")
    sub.add_parser("migrate", help="存量数据迁移（含 IC-02 软处置）")

    p_scan = sub.add_parser("scan", help="真实采集信源")
    p_scan.add_argument("--limit", type=int, default=None)
    p_scan.add_argument("--source-id", type=int, default=None)
    p_scan.add_argument("--respect-interval", action="store_true",
                        help="分层调度：只抓距上次抓取已超过 crawl_interval_minutes 的源"
                             "（供每 3 小时快速扫用；默认全量）")
    p_scan.add_argument("--dry-run", action="store_true",
                        help="试抓（ADR 0008）：指定 --source-id 时真实抓取但回滚不落库；"
                             "否则仅列待抓清单")

    p_watch = sub.add_parser("watch", help="T0 分钟层：策展频道高频增量抓取（ADR 0019）")
    p_watch.add_argument("--ids", type=int, nargs="*", default=None,
                         help="只处理这些源 id（默认全部 T0 源）")
    p_watch.add_argument("--seed", type=int, default=None,
                         help="按真库证据挑 top-N 个 TG 频道标为 T0 并退出")
    p_watch.add_argument("--apply", action="store_true",
                         help="配合 --seed 写库（默认只预览）")
    p_watch.add_argument("--dry-run", action="store_true",
                         help="只列本轮将抓的源，不发起任何网络请求")

    p_search = sub.add_parser(
        "search-layer",
        help="🔍 搜索层：playbook 逐词搜+LLM 判读+资产化入库（ADR 0020；每日一次）")
    p_search.add_argument("--limit", type=int, default=0, help="只跑前 N 个词（排障）")
    p_search.add_argument("--force", action="store_true", help="忽略每日一次守卫")
    p_search.add_argument("--dry-run", action="store_true", help="只列搜索计划，不调 API")

    p_dedup = sub.add_parser("dedup-backfill", help="回填历史条目的 link_key/content_fp 双键（ADR 0019）")
    p_dedup.add_argument("--limit", type=int, default=5000, help="单批行数（默认 5000）")
    p_dedup.add_argument("--all", action="store_true", help="循环回填到无可填行为止")
    p_dedup.add_argument("--dry-run", action="store_true", help="只统计不写库")
    p_dedup.add_argument("--mark-ecom", action="store_true",
                         help="把存量电商价格噪声行置终态（释放 entity 重跑预算）")

    p_pubbf = sub.add_parser(
        "published-backfill",
        help="历史行 published_at 空值回填 fetched_at + published_estimated 标"
             "（2026-10-06 时效诊断；建议空闲窗分批跑）")
    p_pubbf.add_argument("--limit", type=int, default=5000, help="单批行数（默认 5000）")
    p_pubbf.add_argument("--all", action="store_true", help="循环回填到无可填行为止")
    p_pubbf.add_argument("--dry-run", action="store_true", help="只统计不写库")

    p_tier = sub.add_parser("tier", help="分层标记 T0/T1/T2：分钟层/官方公告/兜底层（ADR 0019）")
    p_tier.add_argument("--show", action="store_true", help="列出全部分层现状")
    p_tier.add_argument("--ids", type=int, nargs="*", default=None, help="手工标记这些源")
    p_tier.add_argument("--set", dest="set_tier", default=None, choices=["T0", "T1", "T2", "none"],
                        help="目标分层（none = 撤掉标记）")
    p_tier.add_argument("--seed-t2", action="store_true", help="按信源性质挑 T2 兜底层")
    p_tier.add_argument("--apply", action="store_true", help="写库（默认只预览）")

    p_ent = sub.add_parser("entity", help="M2 实体化：raw_item → topic 证据关联")
    p_ent.add_argument("--reset", action="store_true", help="清空关联并重跑")
    p_ent.add_argument("--threshold", type=float, default=entity.DEFAULT_THRESHOLD)

    p_sco = sub.add_parser("score", help="M3 三维加权评分")
    p_sco.add_argument("--reset", action="store_true")

    p_rep = sub.add_parser("report", help="生成信息差报告")
    p_rep.add_argument("--date", default=None)
    p_rep.add_argument("--top", type=int, default=None)

    p_q = sub.add_parser("query", help="M4 检索话题")
    p_q.add_argument("query", nargs="?", default="")
    p_q.add_argument("--circle", default=None)
    p_q.add_argument("--top", type=int, default=20)
    p_q.add_argument("--gap-fill", action="store_true", help="结果不足时触发缺口补采")

    p_qa = sub.add_parser("quality", help="M5 信源质量量化 + 话题圈层标签")
    p_qa.add_argument("--reset", action="store_true", help="清空 t_source_quality 后重算质量")
    p_qa.add_argument("--circle-only", action="store_true", help="仅重打话题圈层（不动信源质量）")

    sub.add_parser("pipeline", help="一键全跑：init→migrate→scan→entity→score→quality")

    p_sh = sub.add_parser("shadow-run", help="羊毛影子筛选层算分落库（影子模式不投递，spec R07）")
    p_sh.add_argument("--days", type=int, default=3, help="滚动窗口天数（默认 3）")
    p_shr = sub.add_parser("shadow-report", help="影子层 vs 现行闸门对比报告（spec R08）")
    p_shr.add_argument("--date", default=None, help="run_date（YYYY-MM-DD，默认今天）")
    p_ge = sub.add_parser("gate-eval", help="金标注校准台：纯度闸离线重放评测（ADR 0007）")
    p_ge.add_argument("--export", action="store_true",
                      help="导出行为真值到 data/gold.jsonl，并抽被拒难例到 data/gold_pending.jsonl")
    p_ge.add_argument("--import", dest="import_labels", action="store_true",
                      help="把 gold_pending.jsonl 中已标注条目并入 gold.jsonl（按标题去重幂等）")
    p_ge.add_argument("--judge", action="store_true",
                      help="评测 LLM 判定器（ADR 0010）：金标集逐条调 API 出校准报告（与词表闸同卷对比）")
    p_wj = sub.add_parser("wool-judge", help="LLM 四要素判定器（ADR 0010）：是否羊毛+合规判定+四要素抽取，落 t_wool_judge")
    p_wj.add_argument("--limit", type=int, default=200, help="本轮最多判定条数（默认 200）")
    p_wj.add_argument("--redo", action="store_true", help="重判已判定条目（提示词迭代后用）")
    p_wj.add_argument("--dry-run", action="store_true", help="只判不写库")
    p_wj.add_argument("--selfcheck", action="store_true",
                      help="连通性自检：一次最小真实 API 调用（个位数 token，不写库）——"
                           "充值后秒级确认 key 可用；402/超时/无 key 各给一行可行动诊断")
    p_sm = sub.add_parser("source-mode", help="信号源开关（ADR 0008）：signal_only=只作证据折叠附录，不占主榜席")
    p_sm.add_argument("source_ref", help="信源 id 或名称片段")
    p_sm.add_argument("mode", choices=["editorial", "signal_only"])
    p_ti = sub.add_parser("tune-intervals", help="间隔自适应（ADR 0008）：按近 7 天产出调 crawl_interval（每日一次，X/浏览器/盯梢源豁免）")
    p_ti.add_argument("--dry-run", action="store_true", help="只算不写")
    p_shl = sub.add_parser("source-health", help="信源结构性死亡熔断（ADR 0009）：零新增/连续失败/结构突变/关键词脱轨 → 降频或 PAUSE（每日一次，X/浏览器/盯梢源豁免）")
    p_shl.add_argument("--dry-run", action="store_true", help="只算不写")
    p_rv = sub.add_parser("revive", help="复活 PAUSED 源（ADR 0012）：清失败计数 + 间隔回默认，默认只预览")
    p_rv.add_argument("--ids", type=int, nargs="+", required=True, metavar="ID",
                      help="要复活的源 id（必填，无 --all：PAUSE 是不可逆降权，复活须显式点名）")
    p_rv.add_argument("--reason", default="", help="复活理由，写入 t_audit_log 留痕")
    p_rv.add_argument("--apply", action="store_true", help="真写库（缺省只预览）")
    p_srcs = sub.add_parser("sources", help="信源价值榜（ADR 0012）：独占话题率 + 收缩精度 + Wilson 区间（只读）")
    p_srcs.add_argument("--limit", type=int, default=30, help="显示条数（默认 30）")
    p_srcs.add_argument("--window", type=int, default=30, help="独占率统计窗口天数（默认 30）")
    p_srcs.add_argument("--active", action="store_true", help="只看 ACTIVE 源")
    sub.add_parser("backup", help="每日数据资产备份：主库快照+金标注+act收件箱 → 仓库外 info-gap-radar-backups/（每日一次，保留 14 天）")
    p_bk = sub.add_parser("backup-dry", help="备份预览：只算体积不写盘")
    p_ver = sub.add_parser("verify", help="真值核验差分回填（spec R10/R11；核验不了传 --unverified）")
    p_ver.add_argument("--topic-id", type=int, required=True)
    p_ver.add_argument("--status", default=None, choices=["可领", "已领完", "信息不足"],
                       help="核验后的福利状态（枚举，防自由文本破坏过滤口径）")
    p_ver.add_argument("--expiry", default=None,
                       help="核验后的有效期截止（ISO YYYY-MM-DD；散文/批注拒收）")
    p_ver.add_argument("--value-cny", type=float, default=None, help="核验后的 ¥ 估值")
    p_ver.add_argument("--howto", default=None, help="核验后的领取路径")
    p_ver.add_argument("--note", default=None, help="核验证据说明（URL/实测要点）")
    p_ver.add_argument("--unverified", action="store_true",
                       help="核验不了：仅留痕，不写任何字段（不许凭空打标）")

    sub.add_parser("coverage", help="M6 红队覆盖率测试（对抗审查：能不能抓到）")

    p_add = sub.add_parser("add-source", help="安全增量新增单条信源（不重跑 migrate）")
    p_add.add_argument("--name", required=True)
    p_add.add_argument("--url", required=True)
    p_add.add_argument("--channel", required=True, help="channel_type，如 bank_ai_card")
    p_add.add_argument("--category", default=None, help="category_code（默认 uncategorized）")
    p_add.add_argument("--type", default="HTML_LIST", help="source_type: HTML_LIST/RSS/ATOM/...")
    p_add.add_argument("--keywords", default=None)
    p_add.add_argument("--priority", type=int, default=7)
    p_add.add_argument("--frequency", default="daily")
    p_add.add_argument("--extra-json", default=None,
                       help="extra_config JSON，如 BROWSER_X 的搜索词 '{\"search_query\": \"AI 免费 额度\"}'")

    p_pur = sub.add_parser("purify", help="信息提纯聚合：raw→信号分级+主题聚合，输出 Markdown 报告")
    p_pur.add_argument("--days", type=int, default=1, help="统计最近 N 天（默认 1）")
    p_pur.add_argument("--min-score", type=int, default=30, help="保留最低信号分（默认 30）")
    p_pur.add_argument("--top", type=int, default=30, help="每级最多展示条数（0=全量）")

    p_ew = sub.add_parser("enrich-welfare", help="福利正文富化：浏览器抓 linux.do 福利帖正文并结构化『怎么领』")
    p_ew.add_argument("--limit", type=int, default=30, help="本轮最多处理话题数（按综合分降序，默认 30）")
    p_ew.add_argument("--source-id", type=int, default=0, help="福利源 id（默认 0=跨源 R-12 不确定集优先；750=仅 Linux.do 福利板）")
    p_ew.add_argument("--dry-run", action="store_true", help="抓取+抽取+打印，但不写库")

    p_tw = sub.add_parser("tag-welfare", help="补打福利类型：把 linux.do 羊毛板(cat=36)抓回但未识别的话题标上 ai_vendor_welfare_type")
    p_wa = sub.add_parser("wool-audit", help="源羊毛转化率审计：每源话题数/羊毛数/建议（PAUSE/缓刑/保留）")
    p_wa.add_argument("--min-topics", type=int, default=0, help="只看话题数 >= N 的源")
    p_tw.add_argument("--source-id", type=int, default=750, help="福利源 id（默认 750）")

    sub.add_parser("seed-sources", help="把 sources.json 的新类目增量入库（不破坏现有数据）")

    p_ing = sub.add_parser("ingest", help="手动投喂一条信息差（用户报告/直播/AI搜索突破）")

    p_scout = sub.add_parser(
        "scout", help="信源侦察（ADR 0015）：领域名词→引擎自寻源→probe→候选入池（不自动转正）")
    p_scout.add_argument("--topic", required=True, help="领域名词，如：教育信息差")
    p_scout.add_argument("--keywords", default="",
                         help="逗号分隔领域关键词（缺省=topic 本身）")
    p_scout.add_argument("--probe-limit", type=int, default=source_scout.PROBE_CAP,
                         help=f"本轮 probe 上限（默认 {source_scout.PROBE_CAP}）")
    p_scout.add_argument("--no-probe", action="store_true", help="只搜索入池，不探测")
    p_scout.add_argument("--no-write", action="store_true", help="干跑：不落库，报告照出")
    p_scout.add_argument("--json", action="store_true", help="输出 JSON（供 agent 消费）")
    p_ing.add_argument("text", help="提示文本")
    p_ing.add_argument("--url", default=None)
    p_ing.add_argument("--channel", default="user_reported",
                       choices=["user_reported", "live_stream", "ai_search"])
    p_ing.add_argument("--title", default=None)
    p_ing.add_argument("--task-id", type=int, default=None,
                       help="AI 探索编排：回填的探索任务 id（自动 complete_task）")
    p_ing.add_argument("--no-process", action="store_true", help="仅入库不跑 score/report")
    p_ing.add_argument("--scenario", type=int, default=None,
                       help="投喂后把话题贴到剧本（L4 情景推演），如 --scenario 3")
    p_ing.add_argument("--branch", type=int, default=None,
                       help="贴到剧本的互斥分支 id（需配合 --scenario）")
    p_ing.add_argument("--verdict", default="confirm", choices=["confirm", "conflict", "neutral"],
                       help="贴标判定：confirm=印证 / conflict=冲突 / neutral=中性（默认 confirm）")

    p_enr = sub.add_parser("enrich", help="P2-A② 背景补全：AI 回填某话题「对你有何用」")
    p_enr.add_argument("--topic-id", type=int, required=True, help="目标话题 id")
    p_enr.add_argument("--note", required=True, help="「对你有何用」洞察（中文，≤80 字最佳）")
    p_enr.add_argument("--task-id", type=int, default=None,
                       help="关联的 enrich 探索任务 id（自动 complete_task 调方向权重）")
    p_enr.add_argument("--no-process", action="store_true", help="仅落库不跑 score/report")

    p_exp = sub.add_parser("explore", help="开放世界探索：生成/列出/完成探索任务")
    exp_sub = p_exp.add_subparsers(dest="exp_cmd")
    exp_sub.add_parser("run", help="生成全部待办探索任务（term/anomaly/blindspot/open_domain/enrich）")
    p_exp_list = exp_sub.add_parser("list", help="列出探索任务（AI 消费入口）")
    p_exp_list.add_argument("--status", default="pending", choices=["pending", "executing", "done", "cancelled"])
    p_exp_complete = exp_sub.add_parser("complete", help="完成任务（AI 回填后自动调用）")
    p_exp_complete.add_argument("task_id", type=int)
    p_exp_complete.add_argument("--yield", type=float, default=None, dest="yield_score",
                                help="产出评分 1-5（缺省按回填情况自动算）")
    p_exp_complete.add_argument("--ref", default=None, help="回填引用，如 raw_item:12")
    p_exp_far = exp_sub.add_parser("far-neighbor", help="最远邻居探测：找与话题距离最远的方向")
    p_exp_far.add_argument("topic_id", type=int)

    p_cand = sub.add_parser("candidates", help="候选信源池：查看/人工转正/否决")
    cand_sub = p_cand.add_subparsers(dest="cand_cmd")
    p_cand_list = cand_sub.add_parser("list", help="查看候选池")
    p_cand_list.add_argument("--status", default="pending",
                             choices=["pending", "promoted", "rejected", "seen"])
    p_cand_promote = cand_sub.add_parser("promote", help="人工转正候选 → 正式信源")
    p_cand_promote.add_argument("candidate_id", type=int)
    p_cand_reject = cand_sub.add_parser("reject", help="人工否决候选")
    p_cand_reject.add_argument("candidate_id", type=int)
    p_cand_add = cand_sub.add_parser("add", help="只登记新信源域名入候选池（发现新站但没有可领羊毛时用这个，不许走 harvest 造假羊毛）")
    p_cand_add.add_argument("domain", help="新站域名（如 example.com）")
    p_cand_add.add_argument("--name", default=None, help="站点名（可选）")
    p_cand_add.add_argument("--via", default="agent_search", help="来源标注（默认 agent_search）")

    p_ano = sub.add_parser("anomaly", help="反常信号：首次出现的域名/平台")
    ano_sub = p_ano.add_subparsers(dest="ano_cmd")
    p_ano_list = ano_sub.add_parser("list", help="查看反常信号")
    p_ano_list.add_argument("--status", default="new", choices=["new", "evaluated", "promoted", "ignored"])

    p_per = sub.add_parser("persona", help="身份画像向量：show/set/reset/relabel（影响个人化评分）")
    p_per.add_argument("action", choices=["show", "set", "reset", "relabel"])
    p_per.add_argument("pairs", nargs="*", help="set 模式: label=value 列表，如 developer=1.0 ai_user=1.0 student=0.7")
    p_per.add_argument("--limit", type=int, default=0, help="relabel 模式: 最多更新多少条（0=不限）")
    p_per.add_argument("--dry-run", action="store_true", help="relabel 模式: 只预览不改库")

    p_dir = sub.add_parser("direction", help="已冻结（2026-09-25 认知轴删除）：主攻方向向量 legacy 接口，仅兼容保留")
    p_dir.add_argument("action", choices=["show", "set", "reset"])
    p_dir.add_argument("pairs", nargs="*", help="set 模式: 方向=权重，如 认知跃迁=1.0 赚钱=0.8 一人公司=0.9 AI杠杆=0.9")

    p_fb = sub.add_parser("feedback", help="M7-② 反馈牵引：标记话题有用/无效，驱动信源重排与反向挖掘")
    p_fb.add_argument("topic", help="话题 id 或 legacy_id（如 t062）")
    p_fb.add_argument("--value", default="useful", choices=sorted(feedback_engine.POSITIVE | feedback_engine.NEGATIVE))
    p_fb.add_argument("--reason", default=None)

    p_df = sub.add_parser("diffusion", help="M7-③ 信号扩散探测：高价值信号 → 定向挖同类矿点")
    p_df.add_argument("--topic", default=None, help="指定信号话题（id 或 t062）；缺省扫描全部高价值信号")
    p_df.add_argument("--top", type=int, default=5)
    p_df.add_argument("--enqueue", action="store_true", help="把待探测信源入队 t_fetch_task（下一轮 scan 执行）")

    p_mab = sub.add_parser("mab", help="M7-④ 探索调度：查看信源 UCB（多臂老虎机）排名")
    p_mab.add_argument("--top", type=int, default=15)

    p_rent = sub.add_parser("rent", help="源交租金建议（advisory，ADR 0012 起不再 PAUSE）：连续 N 天未产出福利/S/A 的 ACTIVE 信源")
    p_rent.add_argument("--days", type=int, default=14, help="宽限期（天），默认 14")
    p_rent.add_argument("--apply", action="store_true", help="写 advisory 留痕到 t_audit_log（默认仅预览，仍不改任何源状态）")

    p_dig = sub.add_parser("digest", help="🐑 每日羊毛日报（默认，只报今天出现的信息）+ 隐式反馈；--board=累计总榜；--legacy=旧四席精选")
    p_dig.add_argument("--date", default=None, help="YYYY-MM-DD（默认今天）")
    p_dig.add_argument("--rescore", action="store_true", help="生成前先重算评分")
    p_dig.add_argument("--search", action="store_true",
                       help="主动搜索：生成前强制增量采集+实体化+评分，不依赖既有库存")
    p_dig.add_argument("--board", action="store_true",
                       help="改出 🐑 羊毛总榜（多次全流程跑出来的累计全景存货视图；默认=日报，只报当天）")
    p_dig.add_argument("--moat", action="store_true",
                       help="已作废（2026-09-25 羊毛纯度闸接管），参数保留兼容、无效果")
    p_dig.add_argument("--legacy", action="store_true",
                       help="改出旧四席精选简报（默认已换 🐑 羊毛日报，2026-09-30 定稿）")
    g_dig = p_dig.add_mutually_exclusive_group()
    g_dig.add_argument("--ack", nargs="?", const="main", choices=["leap", "main", "stranger", "novel"],
                       help="标记今日 pick 有用（默认 main）")
    g_dig.add_argument("--skip", nargs="?", const="main", choices=["leap", "main", "stranger", "novel"],
                       help="标记今日 pick 无关（默认 main）")
    g_dig.add_argument("--did", type=int, default=None, metavar="N",
                       help="记录真实动手了该席第 N 条（1-based，act 最强正信号，落 t_interaction）")
    p_dig.add_argument("--seat", default="main", choices=["leap", "main", "stranger", "novel"],
                       help="--did 的席位（默认 main）")

    sub.add_parser("doctor", help="一键体检：心跳/扫描缺勤/失败源/代理探活/翻译缺口/DB 完整性/反馈回路")

    p_aud = sub.add_parser("audit", help="周期红队自审：系统是否在窄化视野（覆盖复测/陌生配额/反馈闭环/新奇度）")
    p_aud.add_argument("--date", default=None, help="YYYY-MM-DD（默认今天）")

    p_mark = sub.add_parser("mark", help="L0·记录你对某条目的真实动作（构成可验证奖励信号）")
    p_mark.add_argument("ref", help="话题 id 或 legacy_id（如 t062），或原始条目 id")
    p_mark.add_argument("--event", required=True, choices=interaction.EVENT_TYPES,
                        help="impression/click/open/save/act/dismiss（save/act=正信号，dismiss=负信号）")
    p_mark.add_argument("--reason", default=None)

    p_int = sub.add_parser("interactions", help="L0·查看可验证奖励信号统计（每话题/每源的 save/act/dismiss/impression）")
    p_int.add_argument("--top", type=int, default=15)
    p_int.add_argument("--by", default="topic", choices=["topic", "source"])

    # act 破零（2026-09-29 P0）：did N =「今日端上行第 N 行真实薅到了」——
    # digest --did 曾是死链（不写 history、渲染把 topic id 当序号传），
    # did 独立成命令并固定 main 席位，摩擦降到一条短命令。
    # 2026-09-30 起行序随日报（did N = 日报表第 N 行）。
    p_did = sub.add_parser("did", help="L0·记录真实薅到了日报表第 N 行（act 最强正信号，N=行号）")
    p_did.add_argument("n", type=int, help="日报表行号（1-based，见日报内标注）")
    p_did.add_argument("--date", default=None, help="YYYY-MM-DD（默认今天）")

    p_bd = sub.add_parser("board", help="🐑 羊毛总榜：多次全流程跑出来的累计全景存货（当前仍可薅的全部；日常看 digest 日报）")
    p_bd.add_argument("--date", default=None, help="YYYY-MM-DD（默认今天）")

    sub.add_parser("act-inbox",
                   help="L0·解析动作收件箱（data/inbox/act_*.txt 行首 ✅/❌/💾 幂等落 t_interaction；心跳自动跑）")

    p_scn = sub.add_parser("scenario", help="L4·情景推演层：多剧本并行 + 冲突/印证贴标（用户杠杆手册落地）")
    scn_sub = p_scn.add_subparsers(dest="scn_cmd")
    p_scn_add = scn_sub.add_parser("add", help="建一个议题/未来剧本")
    p_scn_add.add_argument("title", help="议题标题，如「AI 芯片架构路线」")
    p_scn_add.add_argument("--thesis", default=None, help="核心假设：如果 X 趋势延续会怎样")
    p_scn_br = scn_sub.add_parser("branch", help="往剧本挂一个互斥剧本")
    p_scn_br.add_argument("scenario_id", type=int)
    p_scn_br.add_argument("label", help="互斥剧本标签，如 真趋势/资本炒作/被绕开")
    p_scn_br.add_argument("position", nargs="?", default=None, help="该分支的具体主张")
    p_scn_tag = scn_sub.add_parser("tag", help="把一条信号贴到剧本（可指定分支），标 confirm/conflict/neutral")
    p_scn_tag.add_argument("scenario_id", type=int)
    p_scn_tag.add_argument("--branch", type=int, default=None, help="贴到具体互斥分支（缺省=贴整个剧本）")
    p_scn_tag.add_argument("--verdict", required=True, choices=["confirm", "conflict", "neutral"], help="印证/冲突/中性")
    p_scn_tag.add_argument("--ref", default=None, help="引用，如 raw_item:12 / topic:34 / manual")
    p_scn_tag.add_argument("--note", default=None, help="信号摘要/原文")
    p_scn_list = scn_sub.add_parser("list", help="列剧本（附分支数/证据数）")
    p_scn_list.add_argument("--active", action="store_true", help="只看进行中")
    p_scn_w = scn_sub.add_parser("weight", help="按证据重算某剧本各分支权重并打印")
    p_scn_w.add_argument("scenario_id", type=int)
    p_scn_rev = scn_sub.add_parser("review", help="月度复盘视图：各剧本分支权重 + confirm/conflict 计数")

    p_prs = sub.add_parser("prospect", help="杠杆化主动搜索：突破既有源范围，发现沉淀为资产（话题/信源/剧本证据）")
    prs_sub = p_prs.add_subparsers(dest="prs_cmd")
    p_prs_plan = prs_sub.add_parser("plan", help="列出勘探计划（该搜什么：explore 待办任务+剧本派生词+已知基线反向词）")
    p_prs_plan.add_argument("--limit", type=int, default=8, help="explore 待办任务取前 N（默认 8）")
    p_prs_plan.add_argument("--no-known", action="store_true", help="不掺已知基线反向词")
    p_prs_hv = prs_sub.add_parser("harvest", help="把 agent 搜索发现资产化回填（ingest+贴剧本+候选源入池）")
    p_prs_hv.add_argument("--file", required=True, help="findings JSON 文件路径")
    p_prs_sq = prs_sub.add_parser("searched", help="已勘探搜索词（去重基线）")
    p_prs_rec = prs_sub.add_parser("record", help="记录本次实际搜过的词（去重基线，防重复烧钱）")
    p_prs_rec.add_argument("query", nargs="+", help="搜索词（可多个）")
    p_prs_st = prs_sub.add_parser("status", help="勘探健康度：待办任务/已搜词/候选池/剧本数")

    p_fr = sub.add_parser("frontier", help="假设前沿：搜索空间自增殖（生成/计划/回填/播种/状态）")
    fr_sub = p_fr.add_subparsers(dest="fr_cmd")
    fr_sub.add_parser("generate", help="跑全部生成策略（本体叉积/数据外推/死源葬礼/元查询）")
    p_frp = fr_sub.add_parser("plan", help="ε-greedy 选出本轮该搜的假设（探索+利用）")
    p_frp.add_argument("--n", type=int, default=6, help="取前 N 条（默认 6）")
    p_frr = fr_sub.add_parser("result", help="回填真实搜索结果（羊毛产出喂奖励，空手淘汰）")
    p_frr.add_argument("--id", type=int, required=True, help="假设 id（frontier plan 输出）")
    p_frr.add_argument("--wool", type=int, default=0, help="本次搜索命中的可领羊毛条数")
    p_frr.add_argument("--evidence", default="", help="羊毛出处（URL/标题，出处闸留证）")
    fr_sub.add_parser("seed", help="站点假设实证播种（网络探测+L4闸门+转正，pipeline 自动跑）")
    fr_sub.add_parser("status", help="前沿健康度：状态计数/高奖励榜/盯梢建议")

    p_st = sub.add_parser("self-translate", help="AI 自译机制化：plan 取待译外文标题（JSON），apply 回填译文缓存")
    st_sub = p_st.add_subparsers(dest="st_cmd")
    p_stp = st_sub.add_parser("plan", help="取近 N 天未翻译外文标题（打印 JSON 数组，agent 逐条翻译）")
    p_stp.add_argument("--limit", type=int, default=40, help="最多取 N 条（默认 40）")
    p_stp.add_argument("--days", type=int, default=2, help="回看天数（默认 2）")
    p_sta = st_sub.add_parser("apply", help="回填译文：JSON 文件格式 {\"原文\": \"中文译文\"}")
    p_sta.add_argument("--file", required=True, help="译文映射 JSON 文件路径")

    args = ap.parse_args()
    cmd = args.cmd or "pipeline"

    if cmd == "init":
        db.init_db()
        print(f"[radar] 建库完成：{db.table_count()} 张表")
    elif cmd == "migrate":
        migrate.main()
    elif cmd == "scan":
        conn = db.get_connection()
        try:
            stat = fetcher.run_scan(conn, limit=args.limit, source_id=args.source_id,
                                    dry_run=getattr(args, "dry_run", False),
                                    respect_interval=getattr(args, "respect_interval", False))
            if stat.get("dry"):
                print(f"[radar] 试抓完成：源 {stat.get('sources')} · 去重后新条目 {stat.get('new_items')}（未落库）")
            else:
                print(f"[radar] 采集批次 {stat.get('batch_id')}: 成功 {stat.get('success')} / 失败 {stat.get('fail')} / 新条目 {stat.get('new_items')}")
        finally:
            conn.close()
    elif cmd == "search-layer":
        import search_layer
        st = search_layer.run(limit=args.limit, force=args.force, dry_run=args.dry_run)
        if not args.dry_run and not st.get("terms"):
            print("[radar] 搜索层未执行：无 EXA_API_KEY 或 playbook 不可读")
    elif cmd == "watch":
        import tg_watch
        conn = db.get_connection()
        try:
            if args.seed is not None:
                st = tg_watch.seed_t0(conn, limit=args.seed, apply=args.apply)
                verb = "已标记 T0" if args.apply else "预览标记 T0"
                print(f"[radar] {verb}: 扫 {st['scanned']} 个 TG 源 · 入选 {len(st['candidates'])}"
                      f" · 实际改写 {st['changed']}"
                      + ("（未写库，加 --apply 生效）" if st["dry"] else ""))
                for c in st["candidates"]:
                    print(f"    [{c['id']}] {c['name']}: 真羊毛归属 {c['admitted']} · "
                          f"7天产出 {c['yield7']} 条")
            else:
                st = tg_watch.watch_once(conn, source_ids=args.ids, dry_run=args.dry_run)
                print(f"[radar] T0 分钟层: 候选 {st['candidates']} 源 · 本轮到期 {st['due']}"
                      f" · 成功 {st['crawled']} / 失败 {st['fail']} · 新条目 {st['new_items']}"
                      + ("（dry-run 未发起网络请求）" if st["dry"] else ""))
                for w in st["skipped"][:10]:
                    print(f"    [{w['id']}] {w['name']}: {w['reason']}")
                for e in st["errors"][:10]:
                    print(f"    ! {e}")
        finally:
            conn.close()
    elif cmd == "dedup-backfill":
        conn = db.get_connection()
        try:
            if args.mark_ecom:
                st = fetcher.mark_ecom_terminal(conn, limit=args.limit,
                                                dry_run=args.dry_run)
                print(f"[radar] 电商噪声终态: 扫 {st['scanned']} 条待实体化 · "
                      f"标记 {st['marked']} 条 · 待实体化总量 {st['pending_total']}"
                      + ("（dry-run 未写库）" if args.dry_run else ""))
                break_out = True
            else:
                break_out = False
            filled = batches = 0
            remaining = 0
            while True:
                st = fetcher.backfill_identity_keys(conn, limit=args.limit,
                                                    dry_run=args.dry_run)
                filled += st["filled"]
                batches += 1
                remaining = st["remaining"]
                if args.dry_run or remaining == 0 or not args.all or st["scanned"] == 0:
                    break
        finally:
            conn.close()
        if not break_out:
            print(f"[radar] 双键回填: {batches} 批 · 回填 {filled} 行 · 剩余 {remaining}"
                  + ("（dry-run 未写库）" if args.dry_run else ""))
    elif cmd == "published-backfill":
        conn = db.get_connection()
        try:
            filled = batches = skipped = 0
            remaining = 0
            while True:
                st = fetcher.backfill_published_estimates(
                    conn, limit=args.limit, dry_run=args.dry_run)
                filled += st["filled"]
                skipped += st["bad_fetched_skipped"]
                batches += 1
                remaining = st["remaining"]
                # filled==0 也必须退：坏 fetched_at 行永远不回填（scanned>0 但
                # 无进展），没有这道闸 --all 会死循环
                if (args.dry_run or remaining == 0 or not args.all
                        or st["scanned"] == 0 or st["filled"] == 0):
                    break
        finally:
            conn.close()
        print(f"[radar] published 回填: {batches} 批 · 回填 {filled} 行"
              f" · 坏 fetched_at 跳过 {skipped} · 剩余 {remaining}"
              + ("（dry-run 未写库）" if args.dry_run else "")
              + " · 延迟统计请用 json_extract(extra,'$.published_estimated') IS NULL 排除")
    elif cmd == "tier":
        import tg_watch
        conn = db.get_connection()
        try:
            if args.show:
                rows = tg_watch.show_tiers(conn)
                from collections import Counter
                cnt = Counter(r["tier"] for r in rows)
                print(f"[radar] 分层现状: " + " · ".join(
                    f"{k}={v}" for k, v in sorted(cnt.items())))
                for r in rows:
                    if r["tier"] != "-":
                        print(f"    [{r['tier']}] [{r['id']}] {r['name']}: "
                              f"{r['source_type']}/{r['channel_type']} · "
                              f"间隔 {r['crawl_interval_minutes']}min · 连败 {r['consecutive_fail_count']}")
            elif args.seed_t2:
                st = tg_watch.seed_t2(conn, apply=args.apply)
                verb = "已标记 T2" if args.apply else "预览标记 T2"
                print(f"[radar] {verb}: 扫 {st['scanned']} ACTIVE 源 · 入选 {len(st['candidates'])}"
                      f" · 实际改写 {st['changed']}"
                      + ("（未写库，加 --apply 生效）" if st["dry"] else ""))
                for c in st["candidates"][:20]:
                    print(f"    [{c['id']}] {c['name']}: {c['source_type']}/{c['channel_type']}")
            elif args.ids and args.set_tier:
                tier = args.set_tier
                changed = []
                if args.apply:
                    for sid in args.ids:
                        tg_watch.set_tier(conn, sid,
                                          None if tier == "none" else tier)
                        changed.append(sid)
                    conn.commit()
                print(f"[radar] {'已标记' if args.apply else '预览标记'} {len(args.ids)} 源 → {tier}"
                      + ("（未写库，加 --apply 生效）" if not args.apply else ""))
            else:
                print("[radar] tier 需要 --show / --seed-t2 / (--ids N... --set T0|T1|T2|none)")
        finally:
            conn.close()
    elif cmd == "entity":
        conn = db.get_connection()
        try:
            if args.reset:
                entity.reset_entity(conn)
                print("[radar] 已重置实体关联")
            stat = entity.run_link(conn, threshold=args.threshold)
            print(f"[radar] 实体化：处理 {stat['total']} | 关联 {stat['linked']} | 未匹配 {stat['unmatched']}")
        finally:
            conn.close()
    elif cmd == "score":
        conn = db.get_connection()
        try:
            if args.reset:
                score.reset_score(conn)
                print("[radar] 已重置评分")
            stat = score.run_score(conn)
            print(f"[radar] 评分完成：{stat['scored']} 条话题")
        finally:
            conn.close()
    elif cmd == "report":
        path = report.generate(args.date, args.top)
        print(f"[radar] 报告: {path}")
    elif cmd == "query":
        query.cmd_query(args.query, args.circle, args.top, args.gap_fill)
    elif cmd == "quality":
        conn_q = db.get_connection()
        try:
            stat = quality.run_quality_and_circles(conn_q, reset=args.reset, circle_only=args.circle_only)
            if not args.circle_only:
                q = stat["quality"]
                print(f"[radar] 信源质量: {q['sources']} 条 | tier {q['tiers']} | 间隔调整 {q['interval_changes']} 条")
            c = stat["circles"]
            print(f"[radar] 圈层标签: 关联命中 {c['tagged_by_source']} | 启发式兜底 {c['tagged_by_heuristic']} | 合计 {c['total']}")
        finally:
            conn_q.close()
    elif cmd == "coverage":
        coverage_test.main()
    elif cmd == "purify":
        import purify
        purify.run(days=args.days, min_score=args.min_score, top=args.top)
    elif cmd == "enrich-welfare":
        import welfare_enrich
        welfare_enrich.run(args.source_id, args.limit, args.dry_run)
    elif cmd == "wool-audit":
        import wool_audit
        conn = db.get_connection()
        try:
            wool_audit.print_audit(wool_audit.run_audit(conn, min_topics=args.min_topics))
        finally:
            conn.close()
    elif cmd == "tag-welfare":
        import purify
        conn = db.get_connection()
        try:
            n = purify.tag_welfare_topics(conn, args.source_id)
        finally:
            conn.close()
        print(f"[radar] 福利打标完成：{n} 个话题已补打 ai_vendor_welfare_type")
    elif cmd == "shadow-run":
        import wool_shadow
        db.init_db()  # 幂等：裸 CLI 不依赖 pipeline 先跑（新表 t_wool_shadow 在此建）
        conn = db.get_connection()
        try:
            stat = wool_shadow.run_shadow(conn, days=args.days)
        finally:
            conn.close()
        print(f"[radar] 影子层: 重算 {stat['total']} 条 → pass {stat['pass']} / "
              f"uncertain {stat['uncertain']} / discard {stat['discard']}（影子模式不投递）")
    elif cmd == "shadow-report":
        import wool_shadow
        db.init_db()
        conn = db.get_connection()
        try:
            path = wool_shadow.shadow_report(conn, date_str=args.date)
        finally:
            conn.close()
        print(f"[radar] 影子对比报告: {path}")
    elif cmd == "gate-eval":
        import gate_eval
        if args.export:
            db.init_db()  # 幂等：裸 CLI 不依赖 pipeline 先跑
            conn = db.get_connection()
            try:
                st = gate_eval.export(conn)
            finally:
                conn.close()
            print(f"[radar] 金标注导出: gold {st['gold_total']} 条"
                  f"（行为真值 {st['auto']}，保留人工 {st['kept']}）→ {st['gold_path']}")
            print(f"[radar] 待标难例: 候选 {st['candidates']} 抽 {st['pending_new']}"
                  f"（存量已标 {st['pending_total'] - st['pending_new']}）→ {st['pending_path']}")
        elif args.import_labels:
            st = gate_eval.import_pending()
            print(f"[radar] 并入 gold {st['imported']} 条 · 待标剩余 {st['pending_left']}"
                  f" · gold 总量 {st['gold_total']}")
        elif args.judge:
            db.init_db()
            conn = db.get_connection()
            try:
                res = gate_eval.evaluate_judge(conn)
            finally:
                conn.close()
            m = res["metrics"]
            print(f"[radar] judge_version={res['version']} · API失败 {res['api_err']}"
                  f" · 判定 {m['judged']} 条（select {m['select_n']} / reject {m['reject_n']}）")
            print(f"[radar] precision={gate_eval._fmt_ratio(m['precision'])}"
                  f" · recall={gate_eval._fmt_ratio(m['recall'])}"
                  f" · accuracy={gate_eval._fmt_ratio(m['accuracy'])}"
                  f" · 漏收 {m['fn_n']} / 误放 {m['fp_n']}")
            print(f"[radar] 判定器校准报告: {res['report_path']}")
        else:
            db.init_db()
            conn = db.get_connection()
            try:
                res = gate_eval.evaluate(conn)
            finally:
                conn.close()
            m = res["metrics"]
            print(f"[radar] gate_version={res['version']} · 判定 {m['judged']} 条"
                  f"（select {m['select_n']} / reject {m['reject_n']} / either {m['either_n']}）")
            print(f"[radar] precision={gate_eval._fmt_ratio(m['precision'])}"
                  f" · recall={gate_eval._fmt_ratio(m['recall'])}"
                  f" · accuracy={gate_eval._fmt_ratio(m['accuracy'])}"
                  f" · 漏收 {m['fn_n']} / 误放 {m['fp_n']}")
            print(f"[radar] 校准报告: {res['report_path']}")
    elif cmd == "wool-judge":
        import wool_judge
        if args.selfcheck:
            # 纯 API 连通性检查：不 init 库、不碰连接，绝不写库（2026-10-03 验收：
            # 402 停摆后充值要 5 秒内确认 key 可用，不等下轮心跳）
            raise SystemExit(wool_judge.selfcheck())
        db.init_db()  # 幂等：裸 CLI 不依赖 pipeline 先跑（老库补建 t_wool_judge）
        conn = db.get_connection()
        try:
            stats = wool_judge.judge_pool(conn, limit=args.limit,
                                          redo=args.redo, dry_run=args.dry_run)
        finally:
            conn.close()
        print(f"[radar] 判定器: 候选 {stats['candidates']} · 判定 {stats['judged']}"
              f"（收 {stats['admit']} / 拒 {stats['reject']}）· 失败 {stats['failed']}"
              f"{' · dry-run 未写库' if stats['dry_run'] else ''}")
    elif cmd == "source-mode":
        conn = db.get_connection()
        try:
            st = fetcher.set_participation_mode(conn, args.source_ref, args.mode)
        finally:
            conn.close()
        print(f"[radar] [{st['source_id']}] {st['name']}: {st['from']} → {st['to']}"
              + ("（signal_only：独供话题折叠附录，不占主榜席）" if st["to"] == "signal_only" else ""))
    elif cmd == "tune-intervals":
        conn = db.get_connection()
        try:
            st = fetcher.tune_intervals(conn, dry_run=args.dry_run)
        finally:
            conn.close()
        if st.get("skipped"):
            print(f"[radar] 间隔自适应: {st['skipped']}")
        else:
            print(f"[radar] 间隔自适应: 扫 {st['scanned']} 源 · 提频 {st['speedup']} / 降频 {st['slowdown']}"
                  + ("（dry-run 未写库）" if st.get("dry") else ""))
            for c in st["changes"][:15]:
                print(f"    [{c['source_id']}] {c['name']}: 7天{c['yield7']}条 {c['from']}→{c['to']}min")
    elif cmd == "source-health":
        import source_health
        conn = db.get_connection()
        try:
            st = source_health.run(conn, dry_run=args.dry_run)
        finally:
            conn.close()
        if st.get("skipped"):
            print(f"[radar] 死亡熔断: {st['skipped']}")
        else:
            print(f"[radar] 死亡熔断: 扫 {st['scanned']} ACTIVE 源 · "
                  f"观察 {len(st['observe'])} / 降频 {len(st['demoted'])} / PAUSE {len(st['paused'])}"
                  f" / 晋升观察降频 {len(st.get('scout_demoted') or [])}"
                  + ("（dry-run 未写库）" if st.get("dry") else ""))
            for c in (st["paused"] + st["demoted"] + st["observe"])[:20]:
                print(f"    [{c['id']}] {c['name']}: {' / '.join(c['signals'])} → {c['action']}")
    elif cmd == "revive":
        import source_health
        conn = db.get_connection()
        try:
            st = source_health.revive(conn, args.ids, reason=args.reason,
                                      dry_run=not args.apply)
        finally:
            conn.close()
        verb = "预览复活" if st["dry"] else "已复活"
        print(f"[radar] {verb}: {len(st['revived'])} / 跳过 {len(st['skipped'])}"
              + ("（未写库，加 --apply 生效）" if st["dry"] else ""))
        for c in st["revived"]:
            print(f"    [{c['id']}] {c['name']}: PAUSED → ACTIVE"
                  f"（失败计数 {c['from_fail']}→0，间隔 {c['from_interval']}→"
                  f"{source_health.RESET_INTERVAL_MIN}min）")
        for c in st["skipped"]:
            print(f"    [{c['id']}] {c.get('name', '')}: 跳过 — {c['reason']}")
    elif cmd == "sources":
        import source_value
        conn = db.get_connection()
        try:
            rep = source_value.build_report(conn, window_days=args.window)
            print(source_value.render_table(rep, limit=args.limit, only_active=args.active))
            g = rep["gold"]
            if g["unmatched_names"] or g["ambiguous_names"]:
                print("\n金标映射留痕（不静默丢弃）：")
                print("  说明：下列 source_name 未匹配到源名，但其中带 topic_id 的已由"
                      "证据关联路径找回；只有既无源名也无话题关联的才真正丢失。")
                for nm, c in list(g["unmatched_names"].items())[:5]:
                    print(f"  源名未匹配 {nm!r}: {c} 条")
                for nm, c in list(g["ambiguous_names"].items())[:5]:
                    print(f"  源名重名 {nm!r}: 匹配到 {c} 个 source_id，本条不计入")
            print("\n（只读报表，不写库。quality_tier 不在此列：92 个源同为 A 档，无区分度。）")
        finally:
            conn.close()
    elif cmd in ("backup", "backup-dry"):
        import backup
        conn = db.get_connection()
        try:
            st = backup.run_backup(conn, dry_run=(cmd == "backup-dry"))
        finally:
            conn.close()
        if st.get("skipped"):
            print(f"[radar] 备份: {st['skipped']}")
        elif st.get("dry"):
            print(f"[radar] 备份预览 → {st['target']}（未写盘）")
            for name, size in st["files"].items():
                print(f"    - {name}: {size / 1048576:.1f} MB")
            print(f"    合计 {st['total'] / 1048576:.1f} MB")
        else:
            print(f"[radar] 备份完成: {st['target']} · {st['total'] / 1048576:.1f} MB"
                  f" · 清理过期 {len(st['removed'])} 个")
    elif cmd == "verify":
        import welfare_enrich
        if args.unverified:
            observed: dict = {"unverified": True}
        else:
            observed = {}
            if args.status:
                observed["welfare_status"] = args.status
            if args.expiry:
                observed["welfare_expiry"] = args.expiry
            if args.value_cny is not None:
                observed["est_value_cny"] = args.value_cny
            if args.howto:
                observed["welfare_howto"] = args.howto
        db.init_db()
        conn = db.get_connection()
        try:
            res = welfare_enrich.apply_verification(conn, args.topic_id, observed, note=args.note)
        finally:
            conn.close()
        if not res.get("ok"):
            print(f"[radar] verify 失败: {res}")
        else:
            print(f"[radar] verify: topic {args.topic_id} changed={res['changed']} "
                  f"unverified={res['unverified']} feedback={res.get('feedback')}")
    elif cmd == "add-source":
        conn = db.get_connection()
        try:
            url = args.url if args.url.startswith(("http://", "https://")) else "https://" + args.url
            exists = conn.execute(
                "SELECT 1 FROM t_source WHERE profile_id=? AND biz_url=?",
                (db.PROFILE_DEFAULT, url),
            ).fetchone()
            if exists:
                print(f"[radar] 已存在，跳过: {url}")
            else:
                interval = migrate.FREQ_INTERVAL.get(args.frequency, 240)
                cat = args.category or "uncategorized"
                conn.execute(
                    """
                    INSERT INTO t_source
                      (profile_id, name, biz_url, source_type, circle_code, category_code,
                       frequency, crawl_interval_minutes, priority, keyword_filter, channel_type,
                       extra_config)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (db.PROFILE_DEFAULT, args.name, url, args.type, cat, cat,
                     args.frequency, interval, args.priority, args.keywords, args.channel,
                     args.extra_json),
                )
                conn.commit()
                print(f"[radar] 已新增信源: {args.name} ({url}) channel={args.channel}")
        finally:
            conn.close()
    elif cmd == "scout":
        kws = [k for k in (args.keywords or "").split(",") if k.strip()] or [args.topic]
        rep = source_scout.run_scout(
            args.topic, kws, probe_limit=args.probe_limit,
            do_probe=not args.no_probe, write=not args.no_write)
        if args.json:
            print(json.dumps(rep, ensure_ascii=False, indent=1))
        else:
            print(source_scout.render_report(rep))
    elif cmd == "seed-sources":
        conn = db.get_connection()
        try:
            n = migrate.seed_sources_incremental(conn)
            manual.ensure_sentinels(conn)   # 同时建立手动通道哨兵源
            print(f"[radar] 增量入库新信源: {n} 条（现有信源不受影响）；手动通道哨兵源已确保")
        finally:
            conn.close()
    elif cmd == "ingest":
        conn = db.get_connection()
        try:
            res = manual.ingest(
                conn, args.text, url=args.url, channel=args.channel,
                title=args.title, process=not args.no_process, task_id=args.task_id,
            )
            print(f"[radar] 手动投喂完成: 渠道={res['channel']} | raw_item={res['raw_id']} | topic={res['topic_id']} | 新建话题={res['created_topic']}")
            # L4 情景推演：投喂即贴标——把新话题挂到剧本/互斥分支，标 confirm/conflict/neutral
            if args.scenario:
                _attach_ingest_to_scenario(conn, args, res)
            if res.get("task"):
                t = res["task"]
                w = t.get("weight")
                print(f"[radar] 探索任务 #{res['task'].get('task')} 已完成: {t.get('task_type')} yield={t.get('yield')} 权重调整={t.get('action')} → {f'{w:.2f}' if w is not None else 'N/A'}")
            if res.get("task_error"):
                print(f"[radar] 探索任务收尾失败（不影响投喂）: {res['task_error']}")
        finally:
            conn.close()
    elif cmd == "enrich":
        conn = db.get_connection()
        try:
            res = manual.apply_enrich(conn, args.topic_id, args.note, task_id=args.task_id)
            print(f"[radar] 背景补全完成: topic={res['topic_id']} | 已落库 usefulness_note={res['set']}")
            if res.get("task"):
                t = res["task"]
                w = t.get("weight")
                print(f"[radar] 探索任务 #{res['task'].get('task')} 已完成: {t.get('task_type')} "
                      f"yield={t.get('yield')} 权重调整={t.get('action')} → {f'{w:.2f}' if w is not None else 'N/A'}")
            elif res.get("task_error"):
                print(f"[radar] 探索任务收尾失败（不影响补全）: {res['task_error']}")
            if not args.no_process:
                score.run_score(conn)
                print("[radar] 已重算评分")
        finally:
            conn.close()
    elif cmd == "explore":
        conn = db.get_connection()
        try:
            if args.exp_cmd == "run":
                s = explore.generate_all(conn)
                print(f"[radar] 探索任务生成: term={s['term']} anomaly={s['anomaly']} "
                      f"blindspot={s['blindspot']} open_domain={s['open_domain']} enrich={s['enrich']} "
                      f"| 强度={s['intensity']} | 待办 {s['pending']}")
            elif args.exp_cmd == "list":
                tasks = explore.list_pending(conn, status=args.status)
                if not tasks:
                    print(f"[radar] 没有 {args.status} 状态的探索任务（先跑 explore run）")
                for t in tasks:
                    print(f"  #{t['id']} [{t['task_type']}] budget={t['budget']} 过期={t['expires_at'][:16]}")
                    print(f"      {t['query_text']}")
            elif args.exp_cmd == "complete":
                res = explore.complete_task(conn, args.task_id, result_ref=args.ref,
                                            yield_score=args.yield_score, auto_topup=True)
                if res.get("already"):
                    print(f"[radar] 任务 #{args.task_id} 已处于 {res['already']} 状态")
                else:
                    print(f"[radar] 任务 #{args.task_id} ({res['task_type']}) 完成: yield={res['yield']} "
                          f"权重调整={res['action']} → {res['weight']:.2f}")
            elif args.exp_cmd == "far-neighbor":
                tid = explore.pick_far_neighbor(conn, args.topic_id)
                print(f"[radar] 远邻探测任务: {f'已入队 #{tid}' if tid else '未生成（距离不足或队列满）'}")
            else:
                p_exp.print_help()
        finally:
            conn.close()
    elif cmd == "candidates":
        conn = db.get_connection()
        try:
            if args.cand_cmd == "list":
                rows = conn.execute(
                    "SELECT id, domain, name, discover_count, signal_hits, relevance_score, status, last_seen "
                    "FROM t_source_candidate WHERE status=? ORDER BY discover_count DESC, signal_hits DESC LIMIT 30",
                    (args.status,),
                ).fetchall()
                if not rows:
                    print(f"[radar] 候选池没有 {args.status} 状态的候选")
                print(f"  {'ID':>3} {'域名':<32} {'发现':>4} {'信号':>4} {'相关':>5}  {'状态':<9} 名称")
                for r in rows:
                    print(f"  {r['id']:>3} {r['domain']:<32} {r['discover_count']:>4} {r['signal_hits']:>4} {r['relevance_score']:>5.2f}  {r['status']:<9} {(r['name'] or '')[:28]}")
            elif args.cand_cmd == "promote":
                res = discovery.manual_promote(conn, args.candidate_id)
                print(f"[radar] 人工转正: #{res['id']} {res.get('domain')} → {res['status']}")
            elif args.cand_cmd == "reject":
                res = discovery.manual_reject(conn, args.candidate_id)
                print(f"[radar] 人工否决: #{res['id']} → {res['status']}")
            elif args.cand_cmd == "add":
                # 2026-09-26 修复：此处函数内 import 会让 main() 全程把 prospect 当局部变量，
                # 导致 prospect plan/harvest 分支 UnboundLocalError；模块头已 import，删局部版。
                res = prospect.register_domain_only(conn, args.domain, args.name, via=args.via)
                if res.get("registered"):
                    print(f"[radar] 域名已入候选池: #{res['id']} {args.domain}（转正由 discovery 闸门实证决定）")
                else:
                    print(f"[radar] 未登记: {args.domain}（原因: {res.get('reason')}）")
            else:
                p_cand.print_help()
        except ValueError as e:
            print(f"[radar] 参数错误: {e}")
        finally:
            conn.close()
    elif cmd == "anomaly":
        conn = db.get_connection()
        try:
            if args.ano_cmd == "list":
                rows = conn.execute(
                    "SELECT id, signal_type, signal_value, first_seen_in, discover_count, status, created_at "
                    "FROM t_anomaly_signal WHERE status=? ORDER BY id DESC LIMIT 30",
                    (args.status,),
                ).fetchall()
                if not rows:
                    print(f"[radar] 反常信号没有 {args.status} 状态")
                for r in rows:
                    print(f"  #{r['id']} [{r['signal_type']}] {r['signal_value']} ×{r['discover_count']} "
                          f"({r['status']}) 首现: {(r['first_seen_in'] or '')[:40]}")
            else:
                p_ano.print_help()
        finally:
            conn.close()
    elif cmd == "persona":
        conn = db.get_connection()
        try:
            if args.action == "show":
                vec = persona.load_identity_vector(conn)
                print(f"[radar] 当前身份向量 ({persona.CONFIG_KEY}):")
                print(f"  {persona.describe_vector(vec)}")
            elif args.action == "reset":
                conn.execute(
                    "DELETE FROM t_runtime_config WHERE profile_id=? AND config_key=?",
                    (db.PROFILE_DEFAULT, persona.CONFIG_KEY),
                )
                conn.commit()
                vec = persona.load_identity_vector(conn)
                print(f"[radar] 已重置身份向量，回到默认:")
                print(f"  {persona.describe_vector(vec)}")
                stat = score.run_score(conn)
                print(f"[radar] 已重算评分：{stat['scored']} 条话题（主赛道「可多号+可循环」{stat['main_track']} 条）")
            elif args.action == "relabel":
                res = persona.relabel_unlabeled(
                    conn, limit=getattr(args, "limit", 0) or 0,
                    dry_run=getattr(args, "dry_run", False),
                )
                mode = "预览" if getattr(args, "dry_run", False) else "已写入"
                print(f"[radar] 画像补标（{mode}）: 扫描 {res['scanned']} 条 · "
                      f"补标 {res['updated']} 条 · 无关键词跳过 {res['skipped']} 条")
                for s in res["samples"]:
                    print(f"    #{s['id']:>5} {s['title']:<48} → {'+'.join(s['labels'])}")
                if not getattr(args, "dry_run", False) and res["updated"]:
                    stat = score.run_score(conn)
                    print(f"[radar] 已重算评分：{stat['scored']} 条话题（主赛道「可多号+可循环」{stat['main_track']} 条）")
            else:  # set
                pairs = {}
                for p in args.pairs:
                    if "=" not in p:
                        raise ValueError(f"参数必须是 label=value 形式，收到: {p}")
                    k, v = p.split("=", 1)
                    pairs[k.strip()] = v.strip()
                if not pairs:
                    raise ValueError("set 模式需要至少一个 label=value，如 developer=1.0 ai_user=1.0")
                # 部分更新语义：只改传入的标签，其余保留现值（reset 才是整体回默认）
                merged = persona.load_identity_vector(conn)
                merged.update(pairs)
                vec = persona.save_identity_vector(conn, merged)
                print(f"[radar] 身份向量已更新（部分更新，其余标签保留）:")
                print(f"  {persona.describe_vector(vec)}")
                # 更新后立即重算个人化分，让主赛道权重即刻生效
                stat = score.run_score(conn)
                print(f"[radar] 已重算评分：{stat['scored']} 条话题（主赛道「可多号+可循环」{stat['main_track']} 条）")
        except ValueError as e:
            print(f"[radar] 参数错误: {e}")
        finally:
            conn.close()
    elif cmd == "direction":
        conn = db.get_connection()
        try:
            if args.action == "show":
                vec = persona.load_direction_vector(conn)
                print(f"[radar] 当前主攻方向向量 ({persona.DIR_CONFIG_KEY}):")
                print(f"  {persona.describe_direction(vec)}")
            elif args.action == "reset":
                conn.execute(
                    "DELETE FROM t_runtime_config WHERE profile_id=? AND config_key=?",
                    (db.PROFILE_DEFAULT, persona.DIR_CONFIG_KEY),
                )
                conn.commit()
                vec = persona.load_direction_vector(conn)
                print(f"[radar] 已重置主攻方向向量，回到默认:")
                print(f"  {persona.describe_direction(vec)}")
                stat = score.run_score(conn)
                print(f"[radar] 已重算评分：{stat['scored']} 条话题（主攻方向命中 {stat['direction_hit']} 条）")
            else:  # set
                pairs = {}
                for p in args.pairs:
                    if "=" not in p:
                        raise ValueError(f"参数必须是 方向=权重 形式，收到: {p}")
                    k, v = p.split("=", 1)
                    pairs[k.strip()] = v.strip()
                if not pairs:
                    raise ValueError("set 模式需要至少一个 方向=权重，如 认知跃迁=1.0 赚钱=0.8")
                merged = persona.load_direction_vector(conn)
                merged.update(pairs)
                vec = persona.save_direction_vector(conn, merged)
                print(f"[radar] 主攻方向向量已更新（部分更新，其余方向保留）:")
                print(f"  {persona.describe_direction(vec)}")
                stat = score.run_score(conn)
                print(f"[radar] 已重算评分：{stat['scored']} 条话题（主攻方向命中 {stat['direction_hit']} 条）")
        except ValueError as e:
            print(f"[radar] 参数错误: {e}")
        finally:
            conn.close()
    elif cmd == "feedback":
        conn = db.get_connection()
        try:
            res = feedback_engine.apply_feedback(conn, args.topic, args.value, args.reason)
            print(f"[radar] 反馈已生效: {res['topic']} {res['title'][:30]} → {res['action']}")
            print(f"  受影响信源 {len(res['sources_touched'])} 条:")
            for s in res["sources_touched"]:
                print(f"    · {s['name'][:36]:36} priority={s['priority']} 间隔={s['interval']}min")
            if res["keyword_suggestions"]:
                print(f"  反向挖掘候选新信源关键词（可用 add-source 落地）: {', '.join(res['keyword_suggestions'])}")
        except ValueError as e:
            print(f"[radar] 参数错误: {e}")
        finally:
            conn.close()
    elif cmd == "diffusion":
        diffusion.main(ref=args.topic, enqueue=args.enqueue, top=args.top)
    elif cmd == "digest":
        conn = db.get_connection()
        try:
            if args.did is not None:
                try:
                    res = digest.record_did(args.seat, args.did, args.date)
                except ValueError as e:
                    print(f"[radar] digest --did 失败: {e}")
                    return
                print(f"[radar] 行动已记账: {args.seat} 席 第 {res['n']} 条「{(res['title'] or '')[:30]}」"
                      f"→ act（说到做到，这是比 --ack 更硬的真反馈）")
            elif args.ack or args.skip:
                fb = "useful" if args.ack else "noise"
                target = args.ack or args.skip
                try:
                    res = digest.apply_pick_feedback(target, fb, args.date)
                except ValueError as e:
                    print(f"[radar] digest 反馈失败: {e}")
                    return
                n = res.get("applied", 1)
                print(f"[radar] digest 反馈已生效: {target} 席 {n} 条 → {res['action']}"
                      f"（示例: {res['topic']} {res['title'][:30]}）")
                if res["keyword_suggestions"]:
                    print(f"  反向挖掘候选新信源关键词: {', '.join(res['keyword_suggestions'])}")
            else:
                if getattr(args, "legacy", False):
                    path = digest.generate(args.date, rescore=args.rescore, search=args.search,
                                           moat_only=getattr(args, "moat", False))
                elif getattr(args, "board", False):
                    path = digest.generate_ledger(args.date, rescore=args.rescore,
                                                  search=args.search)
                else:
                    if getattr(args, "moat", False):
                        print("[radar] --moat 信源闸已由羊毛纯度闸接管（旧四席用 --legacy）")
                    path = digest.generate_daily(args.date, rescore=args.rescore,
                                                 search=args.search)
                print(f"[radar] digest: {path}")
        finally:
            conn.close()
    elif cmd == "board":
        # 🐑 羊毛总榜（2026-09-30）：多次全流程跑出来的累计全景存货——按需刷新的
        # 纯视图；日常产物是日报（digest 默认），act 记账锚随日报不随总榜。
        path = digest.generate_ledger(args.date)
        print(f"[radar] 羊毛总榜: {path}")
    elif cmd == "audit":
        audit.run_audit(args.date)
    elif cmd == "doctor":
        raise SystemExit(doctor.run())
    elif cmd == "mab":
        conn = db.get_connection()
        try:
            ranked = mab.rank_all(conn, top=args.top)
            print("[radar] 信源 UCB 排名（M7-④ 探索调度，高=该去挖）:")
            print(f"  {'ID':>4} {'信源':<26} {'reward':>6} {'pulls':>5} {'UCB':>6}  质量tier")
            for s in ranked:
                print(f"  {s['id']:>4} {s['name'][:24]:<26} {s['reward']:>6.2f} {s['pulls']:>5} {s['ucb']:>6.2f}  {s['quality_tier'] or '-'}")
        finally:
            conn.close()
    elif cmd == "rent":
        conn = db.get_connection()
        try:
            cands = rent_policy.evaluate(conn, args.days)
            if not cands:
                print(f"[rent] 宽限期 {args.days} 天内，无 ACTIVE 信源需关注（都还在交租，或从未交租被豁免）。")
            else:
                print(f"[rent] 宽限期 {args.days} 天：{len(cands)} 个 ACTIVE 信源建议关注：")
                for c in cands:
                    print(f"  #{c['id']} {c['name'][:34]:34} 上次交租={c['last_rent_paid']} 距今{c['age_days']}天 "
                          f"(ch={c['channel_type']}, prio={c['priority']}) {c.get('reason') or ''}")
                print("[rent] ADR 0012 起本命令**不再 PAUSE 任何源**（--apply 只写 advisory 留痕）。")
                print("[rent] 理由：last_rent_paid 只在手动跑 purify.run() 时刷新，自动心跳不经过它，")
                print("[rent]       所以 age_days 量的是「距上次手动跑 purify」而非「距上次产出」。")
                print("[rent]       不可逆降权改由 `radar.py source-health`（结构信号）决定；")
                print("[rent]       要复活已 PAUSE 的源用 `radar.py revive --ids ... --apply`。")
                n = rent_policy.log_advice(conn, cands, dry_run=not args.apply)
                if args.apply:
                    print(f"[rent] 已写 {n} 条 advisory 留痕（action=rent_advice / actor=advisory），源状态未变。")
                else:
                    print(f"[rent] 以上为预览（dry-run，未写留痕）。加 --apply 写 advisory 留痕。")
        finally:
            conn.close()
    elif cmd == "mark":
        conn = db.get_connection()
        try:
            res = interaction.record_event(conn, args.ref, args.event, args.reason)
            print(f"[radar] 已记录 {args.event} → topic_id={res['topic_id']} legacy={res['legacy_item_id']}")
        except ValueError as e:
            print(f"[radar] 参数错误: {e}")
        finally:
            conn.close()
    elif cmd == "interactions":
        conn = db.get_connection()
        try:
            rows = interaction.aggregate(conn, top_n=args.top, by=args.by)
            if not rows:
                print("[radar] 暂无交互事件（先跑 purify 生成报告以记录 impression，再用 mark 标记 save/act）。")
            else:
                print(f"[radar] 可验证奖励信号（by={args.by}，top {args.top}）：")
                for r in rows:
                    if args.by == "source":
                        print(f"  {r['name'][:34]:34} imp={r['imp']:>3} save/act={r['pos']:>3} dismiss={r['neg']:>3}")
                    else:
                        print(f"  {r['legacy_id']} {str(r['title'])[:26]:26} imp={r['imp']:>3} save/act={r['pos']:>3} dismiss={r['neg']:>3}")
        finally:
            conn.close()
    elif cmd == "did":
        # act 破零（2026-09-29 P0）：短命令记账。N=日报表行号（榜单内已标注）。
        try:
            res = digest.record_did("main", args.n, args.date)
        except ValueError as e:
            print(f"[radar] did 失败: {e}")
            return
        print(f"[radar] 已记录 act：日报第 {res['n']} 行 #{res['topic_id']}「{(res['title'] or '')[:30]}」"
              f"（真实薅到了=唯一硬指标 +1）")
    elif cmd == "act-inbox":
        import act_inbox
        s = act_inbox.parse_inbox()
        print(f"[radar] act 收件箱: 文件 {s['files']} · 标记 {s['marked']} · 新记 {s['recorded']}"
              f" · 重复跳过 {s['dup_skipped']} · 乱行 {s['bad']}")
    elif cmd == "scenario":
        conn = db.get_connection()
        try:
            if args.scn_cmd == "add":
                sid = scenario.add_scenario(conn, args.title, thesis=args.thesis)
                print(f"[radar] 剧本已建 id={sid} | {args.title}")
            elif args.scn_cmd == "branch":
                bid = scenario.add_branch(conn, args.scenario_id, args.label, position=args.position)
                print(f"[radar] 互斥剧本已挂 id={bid} | scenario={args.scenario_id} | {args.label}")
            elif args.scn_cmd == "tag":
                ref_kind, ref_id = "manual", None
                if args.ref:
                    if ":" in args.ref:
                        ref_kind, ref_id = args.ref.split(":", 1)
                    else:
                        ref_kind = args.ref
                eid = scenario.tag_evidence(
                    conn, args.scenario_id, args.verdict, branch_id=args.branch,
                    ref_kind=ref_kind, ref_id=ref_id, signal_text=args.note,
                )
                print(f"[radar] 信号已贴 id={eid} | scenario={args.scenario_id} branch={args.branch} verdict={args.verdict}")
            elif args.scn_cmd == "list":
                rows = scenario.list_scenarios(conn, active_only=args.active)
                for r in rows:
                    print(f"  #{r['id']} {r['title'][:30]:30} w={r['weight']:.2f} 分支={r['branches']} 证据={r['evidence']} {r['status']}")
                print(f"[radar] 共 {len(rows)} 个剧本")
            elif args.scn_cmd == "weight":
                w = scenario.scenario_weights(conn, args.scenario_id)
                for bid, wt in sorted(w.items(), key=lambda kv: -kv[1]):
                    print(f"  branch={bid} weight={wt:.3f}")
            elif args.scn_cmd == "review":
                for item in scenario.review(conn):
                    s = item["scenario"]
                    print(f"# {s['id']} {s['title']}  整体权重={s['weight']:.2f}  证据={s['evidence']}")
                    for b in item["branches"]:
                        print(f"    - [{b['label']}] w={b['weight']:.3f} 印证{b['confirm']}/冲突{b['conflict']}")
        finally:
            conn.close()
    elif cmd == "prospect":
        conn = db.get_connection()
        try:
            if args.prs_cmd == "plan":
                items = prospect.plan(conn, limit_tasks=args.limit, include_known=not args.no_known)
                print(f"[prospect] 勘探计划 {len(items)} 条（{prospect.status(conn)['pending_tasks']} 个待办任务待消费）：")
                for it in items:
                    mark = f"task#{it['task_id']}" if it.get("task_id") else it.get("kind", "")
                    print(f"  • [{mark}] {it['query'][:60]}\n       {it['why']}")
            elif args.prs_cmd == "harvest":
                with open(args.file, encoding="utf-8") as f:
                    findings = json.load(f)
                if not isinstance(findings, list):
                    raise SystemExit("[prospect] --file 须为 findings 数组 JSON")
                stat = prospect.harvest(conn, findings)
                print(f"[prospect] 资产化回填完成: 新话题 {stat['ingested']} · 剧本贴标 {stat['scenario_tagged']} · "
                      f"候选源 {stat['candidates']} · 任务回填 {stat['tasks_done']} · 失败 {stat['errors']}")
            elif args.prs_cmd == "searched":
                sq = prospect.searched_queries(conn)
                print(f"[prospect] 已勘探搜索词 {len(sq)} 条（去重基线，不重复烧钱）：")
                for q in sq:
                    print(f"  • {q[:70]}")
            elif args.prs_cmd == "record":
                n_new = 0
                for q in args.query:
                    if prospect.record_query(conn, q):
                        n_new += 1
                total = len(prospect.searched_queries(conn))
                print(f"[prospect] 已记录 {len(args.query)} 个搜索词（新词 {n_new}，重复跳过 {len(args.query) - n_new}）· 基线共 {total} 条")
            elif args.prs_cmd == "status":
                s = prospect.status(conn)
                print(f"[prospect] 待办任务 {s['pending_tasks']} · 已搜词 {s['searched']} · "
                      f"候选池 {s['candidates_pending']} · 剧本 {s['scenarios_active']}")
        finally:
            conn.close()
    elif cmd == "frontier":
        import frontier
        db.init_db()  # 幂等：裸 CLI 不依赖 pipeline 先跑（pipeline 首步也会建）
        conn = db.get_connection()
        try:
            # ADR 0006（2026-09-29 P2）：act 破零前冻结生成/计划/播种——result
            # 回填（喂奖励）与 status（只读）保留。开关见 db.frozen_no_reward。
            if args.fr_cmd in ("generate", "plan", "seed") and db.frozen_no_reward(conn):
                print(f"[frontier] ADR 0006 冻结中：act 破零前不{['生成', '派假设', '播种'][['generate', 'plan', 'seed'].index(args.fr_cmd)]}"
                      "（解冻：act≥10 条/30 天后由用户批准写 adr0006_freeze_no_reward=off）")
                return
            if args.fr_cmd == "generate":
                g = frontier.generate(conn)
                print(f"[frontier] 生成完成: {g}")
            elif args.fr_cmd == "plan":
                items = frontier.plan(conn, n=args.n)
                print(f"[frontier] 本轮假设 {len(items)} 条（ε-greedy：探索+利用）：")
                for h in items:
                    print(f"  #{h['id']} [{h['kind']}] {h['text'][:60]}\n     {h['why']}")
            elif args.fr_cmd == "result":
                try:
                    r = frontier.record_result(conn, args.id, args.wool, args.evidence)
                except ValueError as e:
                    print(f"[radar] 回填被拒: {e}")
                    raise SystemExit(1)
                print(f"[frontier] 假设 #{r['id']} 已回填: reward={r['reward']} "
                      f"attempts={r['attempts']} status={r['status']}")
            elif args.fr_cmd == "seed":
                s = frontier.seed_candidates(conn)
                print(f"[frontier] 站点播种: 检查 {s['checked']} · 转正 {s['promoted']} · "
                      f"无feed {s['no_feed']} · 闸拦 {s['gated']} · 死亡 {s['dead']}")
            elif args.fr_cmd == "status":
                s = frontier.status(conn)
                print(f"[frontier] 状态 {s['by_status']} | 类型 {s['by_kind']}")
                if s["top_reward"]:
                    print("[frontier] 高奖励假设 TOP5:")
                    for t in s["top_reward"]:
                        print(f"  #{t['id']} r={t['reward']} ×{t['attempts']} {t['text'][:60]}")
                if s["suggest_watch"]:
                    print("[frontier] 盯梢建议（可达无feed，人工判断是否进 watchlist，不自动改）:")
                    for w in s["suggest_watch"]:
                        print(f"  #{w['id']} {w['text']} ({(w['parent'] or '')[:40]})")
            else:
                print("[radar] 用法: radar.py frontier generate|plan|result|seed|status")
        finally:
            conn.close()
    elif cmd == "self-translate":
        import self_translate
        db.init_db()
        conn = db.get_connection()
        try:
            if args.st_cmd == "plan":
                titles = self_translate.plan(conn, limit=args.limit, days=args.days)
                print(json.dumps(titles, ensure_ascii=False, indent=1))
                print(f"[self-translate] 待译 {len(titles)} 条（agent 翻完写 JSON 调 apply）")
            elif args.st_cmd == "apply":
                with open(args.file, encoding="utf-8") as f:
                    pairs = json.load(f)
                if not isinstance(pairs, dict):
                    raise SystemExit("[self-translate] --file 须为 {原文: 译文} 映射 JSON")
                n = self_translate.apply(conn, pairs)
                print(f"[self-translate] 回填 {n} 条译文（重复/空值跳过）")
            else:
                p_st.print_help()
        finally:
            conn.close()
    elif cmd == "pipeline":
        print("[radar] === 1/6 建库 ===")
        db.init_db()
        conn = db.get_connection()
        try:
            # 幂等化（修复：migrate.main() 是破坏性重置，会把 t_feedback/t_topic_score/
            # channel_type 回填全清掉——之前每次 pipeline 都"一键清库"，反馈全丢）
            n_topics = conn.execute(
                "SELECT COUNT(*) n FROM t_topic WHERE profile_id=? AND deleted=0",
                (db.PROFILE_DEFAULT,),
            ).fetchone()["n"]
            if n_topics == 0:
                print("[radar] === 2/6 首次迁移（空库）===")
                migrate.main(force=True)  # 空库无可破坏；人工重置必须 --force（安全闸）
            else:
                print(f"[radar] === 2/6 存量库（{n_topics} 条话题，跳过破坏性迁移）===")
                n_new = migrate.seed_sources_incremental(conn)
                n_cc = migrate.seed_cross_circle_incremental(conn)  # 跨圈层嵌套结构（开放世界）
                manual.ensure_sentinels(conn)
                channels.backfill_channel_types(conn)
                # 截止时间进数据模型（2026-09-28 第八轮）：存量相对词/散文回填 ISO，
                # 幂等可重跑；失败不阻断（下游状态迁移与渲染均按字段优先）。
                try:
                    bres = migrate.backfill_welfare_expiry(conn)
                    if bres["converted"] or bres["nulled"]:
                        print(f"[radar] 存量截止回填: 换算 {len(bres['converted'])}"
                              f" / 置空 {len(bres['nulled'])}")
                except Exception as e:
                    print(f"[radar] ⚠️ 存量截止回填跳过: {type(e).__name__}: {e}")
                print(f"[radar] 信源增量 {n_new} 条；跨圈层信源 {n_cc} 条；哨兵源确保；channel_type 回填")
            print("[radar] === 3/6 采集 ===")
            # limit=0 → 全量采集。此前 limit=132 会把低优先的跨圈层源
            # （cross_circle_*，曾 pri 4-6）永久挤出队列，导致跨圈层从未被抓取。
            stat = fetcher.run_scan(conn, limit=0)
            print(f"[radar] 采集: 成功 {stat.get('success')} / 失败 {stat.get('fail')} / 新条目 {stat.get('new_items')}")
            print("[radar] === 3.5/6 信源自举 + 反常检测（开放世界）===")
            # 3.4 假设前沿：生成（纯本地）+ 站点播种（少量网络探测），挂在 discovery
            # 之前——播种出的转正源直接进入同轮 discovery 评估；失败不阻断主链路。
            try:
                import frontier
                fstat = frontier.run_pipeline_phase(conn)
                g, s = fstat["generate"], fstat["seed"]
                print(f"[radar] frontier: 生成 {g.get('total', 0)}（叉积 {g.get('cross', 0)}"
                      f"/外推 {g.get('cooccur', 0)}/葬礼 {g.get('funeral', 0)}/元 {g.get('meta', 0)}）"
                      f" | 播种: 检查 {s.get('checked', 0)} 转正 {s.get('promoted', 0)}")
            except Exception as e:
                print(f"[radar] ⚠️ frontier 跳过（不影响主链路）: {type(e).__name__}: {e}")
            dstat = discovery.run_discovery(conn)
            print(f"[radar] discovery: 反常 {dstat.get('anomalies')} | 评估 {dstat.get('checked')} | 转正 {dstat.get('promoted')}")
            print("[radar] === 4/6 实体化 ===")
            estat = entity.run_link(conn)
            print(f"[radar] 实体化: 关联 {estat['linked']} / 未匹配 {estat['unmatched']}")
            print("[radar] === 5/6 评分 ===")
            sstat = score.run_score(conn)
            print(f"[radar] 评分: {sstat['scored']} 条")
            print("[radar] === 5.6/6 羊毛影子筛选层（失败不阻断）===")
            try:
                import wool_shadow
                shstat = wool_shadow.run_shadow(conn)
                print(f"[radar] 影子层: 重算 {shstat['total']} 条（pass {shstat['pass']}"
                      f"/uncertain {shstat['uncertain']}/discard {shstat['discard']}）"
                      "——影子模式，不投递")
            except Exception as e:
                print(f"[radar] ⚠️ 影子层跳过（不影响主链路）: {type(e).__name__}: {e}")
            print("[radar] === 5.5/6 术语探索任务 + 背景补全任务（自适应强度）===")
            exp = explore.generate_all(conn)
            print(f"[radar] 探索任务: term={exp['term']} anomaly={exp['anomaly']} "
                  f"blindspot={exp['blindspot']} open_domain={exp['open_domain']} "
                  f"enrich={exp['enrich']} | 强度={exp['intensity']} | 待办 {exp['pending']}")
            print("[radar] === 6/6 信源质量 + 圈层标签 (M5) ===")
            qstat = quality.run_quality_and_circles(conn)
            print(f"[radar] 质量: {qstat['quality']['sources']} 条 tier {qstat['quality']['tiers']} | 圈层: {qstat['circles']['total']} 条")
            # 福利正文富化接主链路：真实领取路径来自 welfare_howto
            # （浏览器通道抓 linux.do 福利帖正文结构化）。不富化 = 领取路径缺失，
            # A 层可信度下降（无出处条目会被榜单出处闸压到 ⏳）。
            # 失败不阻断主链路（浏览器通道是增强，不是地基）；limit 由
            # RADAR_ENRICH_LIMIT 参数化（默认 15，spec Q3 提额待频控实测）。
            print("[radar] === 6.5/6 福利正文富化（浏览器通道，失败不阻断）===")
            try:
                import welfare_enrich
                # source_id=0 跨源模式（2026-09-26）：候选=影子不确定集优先（R12），
                # 抓取链 = 批量预取 → probe 单帖重试 → jina 公开页兜底；
                # 吞吐参数化（审查 P1-2）：RADAR_ENRICH_LIMIT 覆盖，默认 15 不变（spec Q3 待频控实测）
                enrich_limit = int(os.environ.get("RADAR_ENRICH_LIMIT", "15"))
                wres = welfare_enrich.run(0, enrich_limit, False)
                ws = wres.get("stats", {})
                print(f"[radar] 福利富化: 候选 {ws.get('total', 0)} / 成功 {ws.get('ok', 0)} / 失败 {ws.get('fail', 0)}"
                      f" / 批量命中 {ws.get('batch_hit', 0)} / jina兜底 {ws.get('jina_hit', 0)}")
            except Exception as e:
                print(f"[radar] ⚠️ 福利富化跳过（不影响主链路）: {type(e).__name__}: {e}")
            # 截止时间随时间迁移（2026-09-28 第八轮，编号按代码位置对位）：
            # 把「截止已过的可领」迁「已失效」（DB 层幂等）——放在富化之后、
            # 心跳之前，富化本轮新写的短时效羊毛即纳入口径。失败不阻断（同上模式）。
            print("[radar] === 6.6/6 福利截止状态迁移（幂等，失败不阻断）===")
            try:
                import welfare_enrich
                n_expired = welfare_enrich.migrate_expired_status(conn)
                if n_expired:
                    print(f"[radar] 截止已过：{n_expired} 条「可领」迁移「已失效」")
            except Exception as e:
                print(f"[radar] ⚠️ 过期状态迁移跳过（不影响主链路）: {type(e).__name__}: {e}")
            # 真值核验进管线（2026-09-28 第九轮，ADR 0005）：当前榜 TopN 实抓核验，
            # 复用 apply_verification 差分回写——核验闭环（ADR 0003①「核验走 verify
            # 差分通道」）从手动 CLI 接入自动链路，last_verified_at 覆盖率随每日
            # 配额爬坡。配额防高频：当日（CN 日界）已核验达上限即停（心跳 8 轮/天
            # 否则会反复实抓同一批头部条目）。失败不阻断（同富化模式：核验是
            # 增强层，抓取链抖动不挡主链路）；RADAR_VERIFY_TOPN=0 可整步关闭。
            print("[radar] === 6.7/6 真值核验（当前榜 TopN 实抓，失败不阻断）===")
            try:
                import welfare_enrich
                v_topn = int(os.environ.get("RADAR_VERIFY_TOPN",
                                            str(welfare_enrich.VERIFY_TOPN_DEFAULT)))
                v_quota = int(os.environ.get("RADAR_VERIFY_QUOTA",
                                             str(welfare_enrich.VERIFY_QUOTA_DEFAULT)))
                vres = welfare_enrich.run_verification(conn, topn=v_topn, quota=v_quota)
                vs = vres.get("stats", {})
                print(f"[radar] 真值核验: 选取 {vs.get('selected', 0)}"
                      f" / 实证 {vs.get('verified', 0)}（降级 {vs.get('downgraded', 0)}"
                      f" / 已领完 {vs.get('claimed_out', 0)} / 确认 {vs.get('confirmed', 0)}）"
                      f" / 抓取失败 {vs.get('fetch_fail', 0)}"
                      f" / 当日配额 {vs.get('quota_used_after', 0)}/{vs.get('quota', 0)}")
            except Exception as e:
                print(f"[radar] ⚠️ 真值核验跳过（不影响主链路）: {type(e).__name__}: {e}")
            # LLM 四要素判定器（2026-09-30 ADR 0010 换尺）：L0 词表粗筛放行的
            # 福利条目做语义判定（是否羊毛/是否合规 + 四要素抽取），落 t_wool_judge；
            # digest 消费——admit=0 全榜移除，主榜/置顶排序按四要素完整度>截止>
            # 核验>新鲜（✅可达降权）。接在 6.7 核验后：核验差分可能改写
            # howto/expiry，判定要看得见最新值。失败不阻断（无判定条目走旧路径，
            # 下轮心跳补判）；RADAR_JUDGE_LIMIT=0 可整步关闭。
            print("[radar] === 6.75/6 羊毛判定器（LLM 四要素，失败不阻断）===")
            try:
                import wool_judge
                j_limit = int(os.environ.get("RADAR_JUDGE_LIMIT", "200"))
                if j_limit > 0:
                    jstat = wool_judge.judge_pool(conn, limit=j_limit)
                    print(f"[radar] 判定器: 候选 {jstat['candidates']} · 判定 "
                          f"{jstat['judged']}（收 {jstat['admit']} / 拒 {jstat['reject']}）"
                          f" · 失败 {jstat['failed']}")
                else:
                    print("[radar] 判定器: RADAR_JUDGE_LIMIT=0 本轮跳过")
            except Exception as e:
                print(f"[radar] ⚠️ 羊毛判定器跳过（不影响主链路）: {type(e).__name__}: {e}")
            # act 收件箱解析（2026-09-29 P0 act 破零）：用户在 data/inbox/act_*.txt
            # 行首标 ✅/❌/🚫/👀/💾（四态回执，ADR 0009），此处幂等落库 t_interaction
            # （行级查重，同一行只记一次）。失败不阻断（同上模式：act 是记账层，
            # 抖动不挡主链路）。
            print("[radar] === 6.8/6 act 收件箱解析（幂等，失败不阻断）===")
            try:
                import act_inbox
                ist = act_inbox.parse_inbox(conn)
                print(f"[radar] act 收件箱: 文件 {ist.get('files', 0)} · 新记 {ist.get('recorded', 0)}"
                      f"（重复跳过 {ist.get('dup_skipped', 0)} / 乱行 {ist.get('bad', 0)}）")
            except Exception as e:
                print(f"[radar] ⚠️ act 收件箱解析跳过（不影响主链路）: {type(e).__name__}: {e}")
            # 搜索层（2026-10-08 ADR 0020 缺陷一）：playbook 逐词搜 + LLM 判读 +
            # 资产化入库。**此前搜索层只是 agent 手动的文字契约**（SKILL.md 写
            # 「可审计硬闸门」但 Python 跑不出来）——ADR 0013 实测 09-30 日报 18/19 条
            # 来自手动搜索层、信源管道只贡献 1 条且是误报；2026-10-08 复现
            # （825 条入库→端上 1 条，手动搜 30 秒→$7,000 活动话题库 0 命中）。
            # 每日一次（UTC 日界守卫），失败不阻断（增强层，抖动不挡主链路）。
            print("[radar] === 6.85/6 搜索层（playbook 逐词搜 + LLM 判读，每日一次，失败不阻断）===")
            try:
                import search_layer
                sstat = search_layer.run()
                if not sstat.get("terms"):
                    print("[radar] 搜索层: 未执行（无凭证或 playbook 不可读，见 doctor 检查 12）")
            except Exception as e:
                print(f"[radar] ⚠️ 搜索层跳过（不影响主链路）: {type(e).__name__}: {e}")
            # 信源间隔自适应（2026-09-29 ADR 0008 F3）：按近 7 天产出调
            # crawl_interval——高产提频、零产降频；X/浏览器/盯梢源豁免（合规红线
            # 与指纹节奏人工把控），失败源不动。每日一次（CN 日界守卫）。
            # 失败不阻断（同上模式：调参是增强层，抖动不挡主链路）。
            print("[radar] === 6.9/6 信源间隔自适应（每日一次，失败不阻断）===")
            try:
                tstat = fetcher.tune_intervals(conn)
                if tstat.get("skipped"):
                    print(f"[radar] 间隔自适应: {tstat['skipped']}")
                else:
                    print(f"[radar] 间隔自适应: 扫 {tstat['scanned']} 源 · "
                          f"提频 {tstat['speedup']} / 降频 {tstat['slowdown']}")
            except Exception as e:
                print(f"[radar] ⚠️ 间隔自适应跳过（不影响主链路）: {type(e).__name__}: {e}")
            # 信源结构性死亡熔断（2026-09-29 ADR 0009）：零新增/连续失败/结构突变/
            # 关键词脱轨四快信号 → 降频或 PAUSE，先于行为回报止损抓取预算。
            # 每日一次（CN 日界守卫），失败不阻断（熔断是止损层，抖动不挡主链路）。
            print("[radar] === 6.92/6 信源死亡熔断（每日一次，失败不阻断）===")
            try:
                import source_health
                hstat = source_health.run(conn)
                if hstat.get("skipped"):
                    print(f"[radar] 死亡熔断: {hstat['skipped']}")
                else:
                    print(f"[radar] 死亡熔断: 扫 {hstat['scanned']} 源 · 观察 "
                          f"{len(hstat['observe'])} / 降频 {len(hstat['demoted'])} / PAUSE {len(hstat['paused'])}"
                          f" / 晋升观察降频 {len(hstat.get('scout_demoted') or [])}")
            except Exception as e:
                print(f"[radar] ⚠️ 死亡熔断跳过（不影响主链路）: {type(e).__name__}: {e}")
            # 数据资产备份（2026-09-29 用户批准）：主库快照+金标注+act收件箱 →
            # 仓库外 info-gap-radar-backups/，保留 14 天。每日一次（CN 日界守卫），
            # 失败不阻断（同上模式：备份是保险层，抖动不挡主链路）。
            print("[radar] === 6.95/6 数据资产备份（每日一次，失败不阻断）===")
            try:
                import backup
                bstat = backup.run_backup(conn)
                if bstat.get("skipped"):
                    print(f"[radar] 备份: {bstat['skipped']}")
                else:
                    print(f"[radar] 备份完成: {bstat['target']} · "
                          f"{bstat['total'] / 1048576:.1f} MB")
            except Exception as e:
                print(f"[radar] ⚠️ 备份跳过（不影响主链路）: {type(e).__name__}: {e}")
            # 心跳：doctor/缺勤自检依据（2026-09-04/07/08 三天静默缺勤事故后加）
            db.set_config(conn, doctor.HEARTBEAT_KEY,
                          datetime_now_utc_iso())
            print("[radar] 心跳已写入")
        finally:
            conn.close()
        # 2026-09-06 大改：摘除原 step 7（report 全量报告，240-277KB/天无人消费，
        # 需要时手动 `radar.py report`）与 step 8（digest 无搜索重复生成——
        # 每日自动化随后会跑 `digest --search` 带搜索版）。pipeline 止于质量层。


if __name__ == "__main__":
    main()
