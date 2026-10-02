# Data Model: 簇雪球熔断 + 榜面口径同源

**原则**: 零 DDL、零新表。全部落既有列与既有审计通道（宪法：YAGNI 防膨胀）。
**⚠️ T000 修订**：初版「summary 语义变更 + 全量回填」被证伪（`entity.py:480` 簇建 summary 本就是标题串联；harvest/manual 话题的 summary 是正当领取路径文本，回填会误伤）。本文件已按最终形状重写。

## 1. `t_topic.summary` —— 语义不变，仅补成员数上限

| 项 | 现状（T000 核实） | 变更 |
|---|---|---|
| 簇建话题 | `"；".join(others)[:500]`（others=成员标题，**本就不吸正文**） | others 先截前 `SNOWBALL_MEMBER_TITLE_MAX=8` 条（此前无条数上限） |
| harvest/manual 话题 | summary=领取路径文本（羊毛核心信息，判定器输入） | **不动**——这是正当内容不是污染 |
| 全量回填 | — | **取消**（原设计会误伤上者） |

**不变量**
- INV-1: 簇建话题的 summary ⊆ 成员标题集合（前 8 条、≤500 字符），可复算
- INV-2: harvest/manual 话题的 summary 永不被 entity 层改写
- INV-3: 无成员的簇建话题 summary 为 None（既有行为保留）

## 2. 雪球真实进路与堵法（T000 重放 23/23 确证）

| 进路 | 证据 | 堵法 |
|---|---|---|
| URL 尾巴充身份（10/23） | 标题尾巴 `nodeseek.com/post-x` 贡献 `nodeseek`+`post` 身份词，互撞 sc 0.20-0.40 | `tokenize` 剥 `https?://\S+|www\.\S+` |
| 厂商单词+套话凑数（13/23） | `openai/chatgpt/gpt` 归一后一词，配 `anyone/else/got/added/found` 凑 MIN_INTER=2 | strong 计数排除 `WOOL_VENDOR_FAMILY` 键 + `_EN_STOPWORDS` 扩实证套话 |

**不变量**：正主无损——带同金额键的条目走 `offer_key` 0.95 强关联（`_match_score` 优先分支），不依赖 strong 计数。

## 2. `t_topic_source_rel` —— 身份纪律的执行载体（语义收紧，无结构变更）

- 成簇时成员入 rel 前过 `entity.title_discipline_ok`（复用 ADR 0013 既有函数，零新增）
- 拒入者：保持 `processed=0`（下轮重试），`extra.link_attempts` 照 ADR 0012 封顶 3 → 终态 2
- 不变量：单条 rel 的存在必须可由 `title_discipline_ok(raw_title, topic_key)` 复算为真（prune_rels 同尺可复核，构造「当初怎么建、复核就怎么判」的闭环）

## 3. `t_audit_log` —— 复用既有表，新 action 值

| action | 写入时机 | detail JSON |
|---|---|---|
| `cluster_snowball_warn` | 成簇后单成员 token 占比 >`SNOWBALL_TOP_MEMBER_SHARE`(0.60) | `{topic_id, member_n, top_member_share, top_member_id, sample}` |

不变量：`doctor` 读近 24h 的 `cluster_snowball_warn`，WARN 文案含 topic id（可回查）。`summary_rebuild` action 随全量回填取消一并取消。

## 4. 派生量（无存储，运行时计算）

- **单成员 token 占比** = `len(id_toks(top_member_title)) / max(1, len(id_toks(union of member titles)))`，用 `entity._identity_tokens`（身份层，不含机制词）
- **可执行率** = `_admitted / alive`，`_admitted` 改读 `_display_howto`（FR-004）后与榜面「领取/说明」列**同源**
- 两者均为渲染时派生，不写库（宪法：不造冗余状态）

## 5. 实体关系（不变，仅标注受影响边）

```text
t_source ──1:N──> t_raw_item ──N:1──> t_topic ──1:N──> t_topic_source_rel
                        │                    │
                    title+raw_content     summary（簇建=成员标题串联≤8；harvest 不动）
                    （匹配面，URL 剥离）    │
                                            ├──> t_wool_judge（how/deadline 进准入口径，FR-004）
                                            └──> t_audit_log（cluster_snowball_warn）
```

## 6. 迁移与回滚

- 无 DDL、无存量迁移（全量回填已取消——簇建 summary 本就合规，harvest summary 不许动）
- 代码层回滚 = git revert（三个匹配面修正彼此独立，可单独回退）
- rel 层误断回滚靠 `prune_rels` 复算 + 反馈通道（`radar.py feedback`）拉回
