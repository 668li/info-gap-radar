# gate-bench

**给任何二元判定器装上一把可重放的尺子。**

如果你写过任何"用模型/规则判断一条内容该不该进"的逻辑——内容审核、简历筛选、
论文相关性、垃圾信息过滤、优惠信息甄别——你都会遇到同一件事：你**不知道它
准不准**。它跑出了一个漂亮的输出，但没人能说出它的 precision 是 0.4 还是 0.9，
也说不清改动之后是变好还是变坏。

`gate-bench` 解决的就是这件事：给它一批**已标注**的样本和你的判定函数，它给出
precision / recall / 错例清单，并按拒因分组告诉你该改哪条规则。

零依赖，纯 stdlib，Python ≥3.10。整个包 800 行，46 个测试。

---

## 核心前提：能重放的判断才能改进

本包只收**纯函数式判定器**——给定条目字段，无网络、无时钟、无随机数，同一输入
永远同一输出。

```python
def judge(item: dict) -> tuple[bool, list[str]]:
    ...
    return 放行?, ["拒因1", "拒因2"]
```

带 I/O、带时钟、带 LLM 调用的判定器也能接（见下文"接 LLM 判定器"），但那些
数字要理解成"这次跑的快照"，不是"可重放的结论"。区别很重要：可重放意味着你
改完规则能确信数字变化是规则造成的，不是天气造成的。

**拒因列表不要求短路。** 一次跑出全部拒因，而不是遇到第一个就返回——错例的
信息量全在这里。你需要知道的是"它为什么被拒"，不是"它被拒了"。

---

## 60 秒上手

```python
import sys; sys.path.insert(0, ".")          # 或 pip install -e .
from gate_bench import Bench, ReplayJudge, rule_judge

# 你的判定器：标题含 spam 就拒
judge = rule_judge([("spam", lambda i: "spam" in i["title"].lower())])

bench = Bench(
    judge=ReplayJudge(judge),
    gold_path="data/gold.jsonl",              # 你的金标注
    report_dir="reports/",
)

r = bench.evaluate()
m = r["metrics"]
print(f"P={m.precision} R={m.recall}")
print(dict(m.miss_by_reason))                 # 该改哪条规则，一眼看出
print(r["report"])                            # 完整 markdown 报告
```

金标注是 JSONL，每行一条：

```jsonl
{"case_id": "1", "title": "50% off premium plan", "gold": "select", "label_source": "act"}
{"case_id": "2", "title": "cheap spammy deal",  "gold": "reject", "label_source": "manual"}
{"case_id": "3", "title": "hard to say",        "gold": "either", "label_source": "ai"}
```

`gold` 三态：`select` 该进 / `reject` 不该进 / `either` 两可。
**`either` 不计入指标**——把两可硬判成一边会污染 P/R，但丢掉它会让评测集偏离
真实分布，所以留着，只是不算账。

---

## 完整工作流：四步

评测集不该手工攒。真实流程是从行为数据里长出来的。

```
export  ──▶  label  ──▶  import  ──▶  evaluate
  ↑                                        │
  └────────── 改规则，看漏收/误放清单 ────────┘
```

### 1. export —— 从行为数据重算真值 + 抽难例

```python
cfg = LineageConfig(
    positive_feedback={"有用"},
    negative_feedback={"骗人", "无关", "过期"},
    lifecycle_feedback={"过期"},
)

bench.export(
    records=[                      # [(item_id, 字段, 事件流), ...]，事件按时间升序
        ("1", {"title": "great deal"}, [{"kind": "act", "value": "act", "reason": ""}]),
        ("2", {"title": "scam"},     [{"kind": "feedback", "value": "骗人", "reason": ""}]),
    ],
    cfg=cfg,
    pool=[                         # 待挖难例的总体，通常远大于 records
        {"title": "great deal"},
        {"title": "spam deal A"},   # 被闸拒但没有行为数据的条目
        {"title": "spam deal B"},
    ],
)
```

`pool` **强烈建议传**。原因是本包最容易被做错的地方：召回盲区的主体恰恰是那些
**没有行为数据**的条目——它们被闸门拒了，所以没人行动过，所以没有真值可导出。
只在 `records` 里挖难例会得到空集或全是已标的条目。

`pool` 里被闸门拒掉、又没标注的条目，会被写进待标文件（`gold=""`），并附上拒因。

### 2. label —— 补标

人工标，或让模型预标（`label_source: "ai"`）。

### 3. import —— 并入

```python
bench.import_pending()             # 幂等，按标题去重
```

### 4. evaluate —— 出报告

报告包含：总指标、分血统表格、漏收清单（附拒因，**按拒因分组**）、误放清单。

然后改规则，重跑。**看漏收清单里最多的那个拒因类别，那就是下一步该改的地方。**

---

## 四条血统规则（防评估自欺）

大部分人做模型评估时，直接拿模型的自我判断当标签，然后报告一个漂亮数字——
那个数字和真实效果没有关系。以下每条都对应一类具体的自欺，`gate-bench`
把它们做成了代码，不是建议。

### 规则①：真实动作 > 主观反馈

人说"这个有用"和人真的动手用了，不是一回事。
**实现**：`label_from_events` 中 act 事件一票通过，且与事件顺序无关。

### 规则②：生命周期判决 ≠ 质量判决

一条内容过期/下架了，不等于当初不该收。把它标成 reject 等于说"我们的闸门当初
就该拦住它"——那是事后诸葛，会让 recall 虚低。

**实现**：`lifecycle_feedback` 里的取值从纯度负标注中排除。

### 规则③：闸门幸存者不作唯一标注来源

只从"已经被闸门放行的条目"里取真值，会让 precision 天然虚高——被拒的那些根本
没机会产生行为数据。这是幸存者偏差的结构性来源，不是样本量问题。

**实现**：导出时必须显式传 `pool` 覆盖被拒条目；`survivor_free_ids()` 提供检查。

### 规则④：机器自评不是行为真值

自动核验写回的"用户确认"是机器自己给自己打分。页面可达 ≠ 用户认可。

**实现**：`exclude_reason_prefixes`（默认 `verify:` / `auto:` / `machine:`）
把这些事件挡在 gold 之外。

**血统分组**：`act` / `feedback` = 行为真值；`ai` = 模型弱标注；`manual` = 人工。
报告按血统分组呈现，`behavioral_only` 只取行为真值——**弱标注数字不得与行为
真值混读**。

---

## 两个最容易踩的指标坑

### 坑一：全拒闸门的 precision 不是 100%，是 n/a

`precision = TP / (TP + FP)`。一个什么都不放的闸门，分子分母都是 0，结果是
**None（n/a）**，不是满分。

所以**只看 precision 会得出"全部拒掉最准"的荒谬结论**。必须和 recall 同时看，
且 recall 塌了要说出来。报告会在这种情况下显式打印警告。

### 坑二：API 抖动不该拉低 recall

判定器调 LLM 时会有失败。**那是基础设施问题，不是判定器的问题。**

所以分母一律取**实际计分的条目数**（`scored_n` / `select_scored`），不是标注
总数。失败的条目计入 `errors`，不进入 tp/fn/tn/fp。

```python
m.scored_n        # 实际计分数
m.select_scored   # recall 的分母
m.errors          # 调用失败数
```

---

## 接 LLM 判定器

```python
import openai

def llm_judge(item: dict) -> dict:
    r = openai.chat.completions.create(
        model="gpt-4o", temperature=0,
        messages=[{"role": "user", "content": f"标题：{item['title']}"}])
    return {"admit": "<accept>" in r.choices[0].message.content, "reasons": []}

from gate_bench import async_as_replay
judge = async_as_replay(llm_judge, key="admit")
```

`temperature=0` 是评测的前提：不然两次跑的数字差异你无法归因。
单条调用失败抛异常，`bench.evaluate()` 会把它计入 `errors` 而非误放。

---

## 分层判定器

粗筛 + 精判 + 消毒的分层架构，各层可独立校准，合成后当整体校准：

```python
from gate_bench import VersionedJudge

judge = VersionedJudge([
    ("L0词表闸", lambda i: coarse_reject(i)),
    ("L1判定器", lambda i: llm_reject(i)),
    ("L2元组",  lambda i: tuple_reject(i)),
])
```

拒因带层名前缀（`L1判定器:weak_signal`），所以分层归因直接可用——
`miss_by_reason` 会按层分开统计，你能看出是粗筛太狠还是精判太松。

`version()` 会把所有层的源码哈希合成一个，跨层数改了就变。

---

## API 速查

| 类别 | 接口 | 说明 |
|---|---|---|
| 接入 | `rule_judge(rules)` | 若干条独立规则合成判定器，最短路径 |
| 接入 | `ReplayJudge(fn)` | 裸函数包成带版本的对象 |
| 接入 | `VersionedJudge(layers)` | 分层合成，拒因带层名 |
| 接入 | `async_as_replay(fn)` | 返回 dict 的 LLM 判定器 |
| 工作流 | `Bench(judge, gold_path, pending_path, report_dir)` | 评测台 |
| 工作流 | `bench.export(records, cfg, pool)` | 导真值 + 抽难例 |
| 工作流 | `bench.import_pending()` | 并入待标（幂等） |
| 工作流 | `bench.evaluate()` | 出指标 + 报告 |
| 便捷 | `evaluate(judge, gold_path)` | 一行跑完，不落报告 |
| 标注 | `LineageConfig(...)` | 四条血统规则的配置 |
| 标注 | `label_from_events(events, cfg)` | 单条目真值 |
| 标注 | `survivor_free_ids(all, rejected)` | 规则③的检查 |
| 抽样 | `stratify(candidates, cap)` | 按拒因类别分层抽样 |
| 工具 | `source_version(fn)` | 判定逻辑一改，版本自动变 |
| 工具 | `reason_category(reason)` | 拒因归类（分组统计键） |

---

## 为什么版本号这么重要

`gate_version` / `judge_version` 是判定逻辑的哈希。**改了一行规则，数字就不可
比了。** 跨版本直接比较两个 precision 是在自欺——你不知道变化来自规则还是来自
数据分布。

本包所有入口都会返回 `version`，报告头部也会打印它。看到版本不一致的数字对比，
就该停下来。

---

## 它从哪来

从 [info-gap-radar](https://github.com/)（一个 AI 羊毛雷达）的 `gate_eval.py`
抽出。那个项目的判定层焊死在羊毛词表里，但**指标计算、血统规则、分层抽样、
版本哈希、错例分类这 200 行是领域无关的**——它们是天生的仪器，本包就是把这部分
剥出来。

实践基线（词表闸，148 条金标注）：P46.2/R85.7 → 修复轮 R100/P50 → 0930 打脸轮
P51.2/R100。可以看到单一维度优化的代价：把 recall 拉满，precision 掉了一半。
这就是为什么两个数必须一起看。

---

## 跑测试

```bash
cd tools/gate-eval
python -m unittest discover -s tests        # 46 tests
```

## 许可

MIT