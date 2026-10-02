# radar-engine —— 通用信息差引擎（specs/002 · ADR 0016 前身）

**给一个领域 profile（JSON），从觅食到日报跑通全链：换领域 = 换 profile，不改引擎代码。**

羊毛雷达和教育机会雷达是同一个引擎的两个实例。这不是聚合器（TrendRadar 领地），
也不是简报生成器（meridian 领地）——定位词只有三个，每个都是全市场零先例或近零：

| 定位词 | 是什么 | 市场现状 |
|---|---|---|
| **自觅食信源** | 引擎自己搜索→候选域→feed 探测→人工准入，换领域冷启动为零 | news-llama 五级发现是孤例；头部项目（TrendRadar/zenfeed/meridian）源全靠手喂 |
| **可评测闸门** | 金标注 × 确定性重放 → precision/recall，改词表自动出基线 | **全市场零先例**（本仓 tools/gate-eval 已落地） |
| **用掉=投票** | ✅❌🚫👀 行动回执 → 条目沉底 + 信源降权 → 熔断/复活 | **全市场零先例**（newscope 的偏好摘要是黑盒，无信源层记账） |

纪律红线：stdlib-only + SQLite 单机（auto-news 的 K8s 编排重量是死亡陷阱标本）；
信源**只入池不自动转正**（ToS 审慎）；判定器提示词/词表全部进 profile，
引擎代码零领域词。

## 快速上手

```bash
# 教育域日报：从真库读今天的教育源条目 → 闸门 → 蒸馏 → 日报
python -m radar_engine --profile profiles/edu.json --source-ids 1161,1162

# 任意领域：写一个 profile JSON
cp profiles/edu.json profiles/my.json   # 改 mission/词表/四要素语义
python -m radar_engine --profile profiles/my.json --source-ids <你的源id>
```

## Profile 契约（引擎的全部领域知识入口）

见 `profiles/edu.json`（带注释副本说明每个键）。核心五段：

- `mission`：宪法级一句话（只回答什么问题）
- `gate`：强信号词/硬拒词——闸门判据；改词表=版本指纹自动变
- `distill.fields`：四要素（what/how/amount/deadline）的领域语义与单位
- `score`：三轴公理注记 + 便利度查表（语义由 profile 论证，引擎只管形状）
- `digest`：席位文案

## 与主仓的关系

- **主仓羊毛管线零改动**（scripts/ 冻结照跑）；引擎消费同一真库（profile_id 隔离）
- 复用的已验证资产：`fetcher.fetch_http`（SSRF 审计闸）/ `discovery.probe_feed` /
  `source_scout`（觅食）/ `tools/gate-eval`（评测台）/ ADR 0009 回执形状
- 词表外置第一步：`profiles/wool.json` 是 guards.py 词表的诚实子集（v1 用于
  引擎侧等价性验证；主管线切换等 ADR 0016 全量评审）

## 测试

```bash
cd engine && python -m unittest discover -s tests
```
