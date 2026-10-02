# Quickstart: 验证剧本

> 可直接复制执行的验证路径。每步给出命令与**期望结果**；任何一步不符即回滚/不进入下一步。
> 前置：Python ≥3.10；代理 `RADAR_PROXY=http://127.0.0.1:7897`（国际源）；真库 `data/radar_live.db`。

## 0. 收工底线（随时可查）

```bash
python -m unittest discover -s tests          # 期望：OK（基线 643，本 feature 后 645+，skipped=1）
```

## 1. 单元层：summary 语义与身份复核

```bash
python -m unittest tests.test_entity_match tests.test_digest_rules tests.test_guards
```

期望（全绿即过）：

- `TestClusterSnowball` 断言：T000 实录 23 条形态（URL 尾巴/厂商套话）重放挂 rel 数=0；正主金额键 0.95 不受损
- `test_entity_match` 新增：成簇成员过 `title_discipline_ok` —— 正文共享通用词但标题无关的成员**不挂 rel**

## 2. 存量 dry-run（不写库，安全姿势）

```bash
cd scripts && python -c "
import sys; sys.path.insert(0,'.')
import db, entity
conn = db.get_connection()
# 污染面核查（T000 后无需回填；此步核对现状与基线一致）
rows = conn.execute('SELECT id, summary FROM t_topic WHERE deleted=0').fetchall()
n = sum(1 for r in rows if (r['summary'] or '').strip())
print(f'topics with summary: {n}')
conn.close()"
```

期望：与基线一致（475）——确认起点未漂移。

## 3. 端到端：回填 → 重连 → 总榜（前后对照）

```bash
cd scripts && python -c "
import sys; sys.path.insert(0,'.')
import digest
digest.generate_ledger(date_str='2026-09-30')"     # 总榜（覆盖四指标快照）
```

对照基线（2026-10-01 03:00 修正前）：`可领/待确认 40 · 主榜 8 · 附录 32 · 失效 75`，WARN 三条。

**期望**

| 指标 | 前 | 后（期望） |
|---|---|---|
| 可执行率 | 20% | **≥40%**（口径同源；同日小样本实测 38→55%） |
| WARN 条数 | 3 | ≤2（可执行率条消失） |
| 存活条数 | 40 | 40 ±2（口径修复不应改变存活，只改准入） |
| summary p90 长度 | 220 | ≤150 |

回填实跑（**仅在 dry-run 数字与上表一致后**，且避开心跳整点窗口）：

```bash
cd scripts && python -c "
import sys; sys.path.insert(0,'.')
import entity; entity.run_link(conn)"  # 防御性重连验证
```

## 4. 雪球告警可见性

```bash
cd scripts && python -c "
import sys; sys.path.insert(0,'.')
import doctor; doctor.main([])" 2>&1 | grep -A2 "簇雪球"
```

期望：构造污染数据集时出现 `⚠️ 簇雪球 N 处（含 #id 与占比）`；真实存量无污染时**不打印**（无噪声）。

## 5. 回归护栏：反馈通道仍能拉回误断

若步骤 3 出现「真关联被误断」样本（用户或自检发现）：

```bash
cd scripts && python -c "
import sys; sys.path.insert(0,'.')
import radar; radar.main(['feedback', '<topic_id>', '--value', 'useful'])"
```

期望：条目回到榜上且补判定——不推翻 D1 的前提下逐条修。

## 6. 外部阻塞项验收（用户终端放行后，本 feature 不做）

见 [contracts/cli.md](./contracts/cli.md) C4：两条 `scan --dry-run` 各 ≥1 条 → `revive --ids ... --apply`。

## 已知耗时（实测基线）

- 全量测试：~10s；`entity.run_link` 单轮 15-60s；总榜生成（含判定前移）1-3min
- 全程不需要网络（除 C6 试抓）
