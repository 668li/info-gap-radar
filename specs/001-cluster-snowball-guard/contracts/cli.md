# Contracts: CLI 与外部改法

本项目对外只有 CLI（`scripts/radar.py` 子命令族）+ 报告文件（Markdown）。本 feature 的契约面：

## C1. ~~`summary-rebuild`~~（**已作废**，T000 证伪：簇建 summary 本就合规、harvest summary 不许动——保留本节仅作决策留痕）

```
python scripts/radar.py summary-rebuild [--apply] [--limit N] [--topic-id N]
```

| 契约 | 约定 |
|---|---|
| 默认 | **dry-run**：只打印将重写/置空的话题数与样例，不写库 |
| `--apply` | 生效；幂等（两次执行第二次报告 0 变更） |
| `--limit N` | 分批（默认 500/轮），配合心跳节奏；超 limit 留待下轮 |
| `--topic-id N` | 单话题试刷（与 `radar.py scan --source-id` 同型的点测姿势） |
| 输出（human） | `summary 回填：话题 475 · 将重写 468 · 将置空 7 · 丢弃成员 23 条 · dry-run` |
| 输出（审计） | `t_audit_log(action='summary_rebuild', detail={...})` |
| 退出码 | 0 成功（含 dry-run）；1 有单话题失败（逐条容错，其余照跑） |
| 约束 | 不动 `t_topic.status/deleted/frozen`；不碰 rel 结构；不回填 `origin_domain` |

同型先例：`radar.py revive --ids`（默认 dry-run + 必须点名）、`entity.py --reopen-unlinked N`——本命令遵循同一纪律。

## C2. `doctor` 告警位（扩展既有输出）

新增一行（在既有 CRIT/WARN 块内）：

```
⚠️ 簇雪球 3 处（近 24h：#2137 占比 0.61 · #2201 占比 0.58 …）→ summary-rebuild --apply
```

- 数据源：`t_audit_log WHERE action='cluster_snowball_warn' AND created_at >= now-24h`
- 契约：主题 id 必现（用户可直连 `radar.py feedback <id>` 或查库）；无数据不打印（不制造噪声）

## C3. 富化 howto 质量闸（行为契约，无新命令）

判定「这段文本配不配进『领取/说明』列」的**形态**清单（constants 进 `guards.py`，禁硬编码）：

| 形态 | 判据 | 处置 |
|---|---|---|
| 新闻导语行 | 首行匹配 `^[^，。]{0,8}\d{1,2}月\d{1,2}日(消息|电|据)|^(据|据悉|报道)` | 判非 howto（不计入可执行） |
| 引流广告 | 含 `中转|低价|稳定不封|开票|站群` 等灰产词 | 剥离后仍不足 2 汉字 → 判非 howto |
| 图片/尺寸残渣 | 已有 `_HOWTO_RESIDUE_RE`（`image\d+×\d+`、`\d+ KB`） | 沿用，**不自宽** |

契约：判非 howto ≠ 删条目（条目仍在榜，领取列回退 `origin_domain` 裸域名并保持 ⏳），符合宪法第三条（可解释、不静默丢信息）。

## C4. FR-006 外部阻塞：fetch_http 改法（**本 feature 不实现，交用户终端**）

> **2026-10-01 复核（T003）**：Mimosa 静态门禁对 `fetcher.py` 网络汇聚区编辑仍为硬拦（commit 前扫描高危），本 feature 维持不实现；本节仅为用户终端放行后的操作留档。

**现状**：`fetcher.py` 的 `fetch_http` 对响应体 `resp.read(2_000_000)` 硬截断；Cloudflare changelog 7.8MB / Vercel News 3.6MB 的 XML 被截成非法片段 → 试抓 0 条（两源已 PAUSED，不占预算）。

**阻塞**：Mimosa 静态门禁判 `fetcher.py` 网络汇聚区编辑为 SSRF 高危（ADR 0012 记录为误报，但宪法第五条：不可绕）。

**改法（用户终端执行，本 feature 只留档）**

1. `fetcher.py`：`2_000_000` → `16_000_000`（16MB 上限，覆盖 7.8MB 最大 feed 2 倍余量）
2. 同处实现条件 GET：请求带 `If-None-Match`/`If-Modified-Since`，读 `t_fetch_watermark` 里存的上次 ETag；命中 304 → 走 unchanged 分支（**注意 ADR 0012 已修 `last_crawl_at` 打戳位置，unchanged 分支现在会正确打戳**）
3. Miniflux 踩过的坑：`Expires: 0` 会让部分源误返 304 漏内容——以 `ETag` 为主、`Last-Modified` 为辅，禁用 `Expires` 判定

**验收命令（用户终端放行后）**

```bash
RADAR_PROXY=http://127.0.0.1:7897 python scripts/radar.py scan --source-id <cloudflare_id> --dry-run   # 期望 ≥1 条
RADAR_PROXY=http://127.0.0.1:7897 python scripts/radar.py scan --source-id <vercel_id> --dry-run      # 期望 ≥1 条
python scripts/radar.py revive --ids <两源> --apply                                                # 复活（默认 dry-run）
```

**禁止**：`--no-verify`、改 Mimosa hook、放宽判定逻辑——三者均为宪法第五条 ERROR。

## C5. 报告文件契约（不变，仅内容语义收敛）

- `reports/羊毛日报_<date>.md`、`reports/羊毛总榜_<date>.md`：Markdown 表结构不变（列：状态/羊毛/类型/价值/截止/领取说明）
- 表头四指标行位置不变（榜头第 5 行插入位）；`cluster_snowball_warn` WARN 以 `⚠️` 前缀追加在既有 WARN 序列
