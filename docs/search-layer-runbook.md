# 搜索层执行手册（search-layer-runbook）

> 本手册是 2026-09-30 全量实跑验证过的流程固化（当日战果：24 条新羊毛入库、6 条升 ✅、
> 194 条今日话题、doctor 全绿）。任何心跳会话/自动化 agent 按 A→G 顺序执行即可复现，
> 不需要临场发挥。产品判据以 README 为准；frontier 假设派发受 ADR 0006 冻结约束（见 F）。

## A. 全源采集（每轮心跳的地基）

```
RADAR_PROXY=http://127.0.0.1:7897 python scripts/radar.py pipeline
```

- pipeline 内含 limit=0 全量采集 + 自举/前沿播种 + 影子 + 核验 + 判定器 + 富化 + 备份。
- 快速心跳（3h 间隔的中间轮）可换 `scan --respect-interval`，但**每日首轮必须全量 pipeline**。

## B. 体检（CRIT 立即上报；搜索层 WARN 触发本轮 D）

```
python scripts/radar.py doctor
```

「搜索层执行」WARN = 近 24h 零搜索零产出 → 本轮必须完整执行 C–E 再收工。

## C. 搜索层深挖（每日首轮全类目；其余轮按 WARN 触发）

固定词手册在 `references/watchlist.json` 的 search_playbook（8 类目 30 词）。
**双搜索员分工**（并行，互不依赖）：

1. **中文组**：厂商活动 / 学生补贴 / 限免白嫖 / 论坛定向（site: 限定词）
2. **英文组**：英语线报 / GitHub 调研 / 竞赛算力 / 大厂官方学生线

执行要点（两组合同）：
- 每词最多 2 次搜索变体；WebSearch 被 429 限流时换 Exa。
- **羊毛判据**（宁缺毋滥，8-15 条/组为目标）：今天仍可领 + 明确领取路径 + 真金白银。
  硬拒：先花钱/绑卡自动续费、常青免费层、工具/课程/游戏、纯新闻、**已过期（必须核对日期）**、
  旧闻重发（内容农场常把往年活动翻新——查原始出处年份）。
- 产出 findings JSON（`reports/_today_zh.json` / `_today_en.json`），每项：
  `{"title": "一句话（含额度+截止）", "url": "出处或领取页", "summary": "领取路径；价值", "new_source_domain": "聚宝盆型新站才填"}`

## D. 回填与留痕（搜完必做，漏一步=白搜）

```
python scripts/radar.py prospect harvest --file reports/_today_zh.json
python scripts/radar.py prospect harvest --file reports/_today_en.json
python scripts/radar.py prospect record "词1" "词2" ...   # 本轮实际搜过的每个词
```

- harvest 只喂真羊毛；只发现新站没有羊毛 → `candidates add <域名>`（严禁借道 harvest，2026-09-26 事故）。
- frontier 假设如已解冻（ADR 0006）：`frontier plan` → 搜索 → `frontier result --id N --wool K --evidence "URL"`（空手也回填）。

## E. 富化收尾（⏳→✅ 的正路）

```
python scripts/radar.py enrich-welfare --limit 30
```

- 富化队列两队分票：影子校验半队 + 搜索层半队（ai_search 内部按新鲜度优先），
  新 harvest 条目**无需先跑评分**即可进队列（2026-09-30 内化修复）。
- 结果口径：抓到领取路径 → ✅可领；页面实证领完/过期 → 已领完/已失效；抓不到路径 → 信息不足。
  **不硬造 ✅**——搜索员说能领不算数，富化实证才算数（火山方舟 1 亿 token 判死案例，09-30）。

## F. AI 自译（海外条目中文交付的底线机制）

```
python scripts/radar.py self-translate plan --limit 40 > reports/_translate_todo.json
# agent 逐条翻译后写 {原文: 译文} 映射文件，然后：
python scripts/radar.py self-translate apply --file reports/_translate_done.json
```

- 只服务近 2 天窗口（历史存量不在报告里，译了没人看）。
- 深Seek 通道 402 欠费期间，agent 自译是唯一供给；译文进 t_translation 缓存，digest 即吃。

## G. 出报告 + 终验

```
python scripts/radar.py digest            # 羊毛日报（只报当天，按信源分组）
python scripts/radar.py digest --board    # 羊毛总榜（累计全景）
python scripts/radar.py doctor            # 终验：搜索层执行应转 OK 并显示数字
```

- ADR 0013 起 digest 自动对当日新条目跑判定器（判定前移）并做同优惠合并，
  搜索层 harvest 后即使漏跑 E，四要素/截止/合并也由 digest 兜底——但 E 仍是
  ⏳→✅ 的正路，不要省。
- 验收三条（同 README §六.5）：榜上每条都是可薅羊毛；有产出数字；测试全绿
  `python -m unittest discover -s tests`。
