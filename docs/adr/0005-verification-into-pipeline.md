# ADR 0005：真值核验进自动化管线（核验闭环 = 语义的最后防线）

- 状态：已接受（2026-09-28，核验进管线工作项）
- 关联：ADR 0003（verification-first：核验走 verify 差分通道）、ADR 0004（est_value 退出排序）；`scripts/welfare_enrich.py`（apply_verification / run_verification）、`scripts/radar.py`（pipeline 6.7/6）、`scripts/digest.py`（_ledger_sort_key / ledger_pool / ledger_alive_top）

## 背景（Context）

apply_verification（spec R10/R11）落地后只挂 `radar.py verify` 手动 CLI，自动化管线不跑：活库 last_verified_at 覆盖 12/1577=0.76%，近 30 天推送 367 条仅 3 条被核验。项目在 final.md 写下「核验闭环才是语义的最后防线」，但防线一直不在自动链路上——富化通道（`_write_status`，ADR 0004 决策⑤）只保证「可领」锚在实抓正文，不产生真值锚；榜单排序（ADR 0004：源层级→截止近→新鲜度）对「是否核验过」零感知。

## 决策（Decision）

1. **pipeline 挂核验步**：6.6/6 截止状态迁移之后、心跳之前插 6.7/6「真值核验」，try/except 失败不阻断（同富化模式）；`RADAR_VERIFY_TOPN`（默认 10）/`RADAR_VERIFY_QUOTA`（默认 12）参数化，TOPN=0 可整步关闭。
2. **选取与渲染同池同序**：核验对象 = `digest.ledger_alive_top`（榜单池构建从 generate_ledger 抽出为 `ledger_pool` 复用）排序后的存活头部；`last_verified_at` 落在核验新鲜窗（7 天）内的跳过，配额让给未核验/超窗条目。
3. **每日配额**：当日（CN 日界）核验动作（t_audit_log 的 verify_diff/verify_unverified 计数，手动 verify CLI 同口径共享预算）达上限即停——心跳 8 轮/天，不设配额会把核验做成对头部条目的高频抓取（宪法 §〇.5 节奏红线）。
4. **回写口径**（复用 apply_verification 差分）：
   - 实抓成功 → last_verified_at=now + status/expiry/howto 差分回写；expiry 只收 ISO（`_expiry_for_write` 归一 + `ensure_iso_expiry` 二次守卫，双保险同富化写入口）。
   - 核验不过（实抓正文无领取路径）→ 状态降级「信息不足」，`feed_flywheel=False`——自动抽取证据弱于人工核验，只降级不触发反馈飞轮的负反馈沉底（飞轮会把负反馈条目置「已失效」沉 💀，那是以人工核验为前提的判决）；「已领完」死证如山，仍走飞轮沉底。
   - 核验失败（probe/jina 全兜底仍失败）→ `{"unverified": True}` 仅留痕，不动任何字段、不碰真值锚（不误杀），下轮心跳可重试。
5. **排序加权**：`_ledger_sort_key` 在源层级之后加核验权重——已核验且新鲜(0) > 已核验但超窗(1) > 未核验(2)，同级内核验越新越前。ADR 0004 的「源层级→截止近→新鲜度」升级为「源层级→核验→截止近→新鲜度」。
6. **新鲜窗常量**：7 天在 digest（`_VERIFY_FRESH_DAYS`）与 welfare_enrich（`VERIFY_FRESH_DAYS`）各留一份（避免模块环），测试锁定相等。

## 拒绝的替代方案（Rejected）

- **核验不过直接走反馈飞轮（无关→沉底）**：自动抽取会把图片帖/换文案帖误杀成 💀——「信息不足」与「已失效」的证据等级不同，前者只配降级；飞轮负反馈杀条目保留给人工核验与用户反馈。
- **用富化时间（welfare_enriched_at）当真值锚**：富化判定与核验差分是两件事，混用会让真值锚永远满覆盖率、核验闭环名存实亡。
- **每轮心跳全量核验**：无配额即对同一批头部条目高频实抓，违宪法 §〇.5。

## 后果（Consequences）

- 正面：核验覆盖随每日配额爬坡（≤12/天）；榜单头部条目优先获得真值锚并在排序中兑现；「核验闭环是最后防线」从口号变成管线步骤，`auto_verify_stats` 审计行让成功/降级/失败率可跨轮对比。
- 代价：每轮 pipeline 多 ≤TopN 次实抓（浏览器通道/jina），心跳耗时上升；TOPN=0 可关闭。
- 中性：手动 `radar.py verify` 行为不变（feed_flywheel 默认 True）；既有差分/枚举/ISO 守卫测试口径全部不变。
