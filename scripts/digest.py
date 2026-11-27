"""
info-gap-radar · 每日简报（digest.py）

双层产物（2026-09-30 用户定稿「总榜+日报」标准）：
  🐑 羊毛日报（generate_daily，日常默认）——只报「今天这一天」出现的信息：
    今日各论坛/信源新发的羊毛按信源分组全量端出来；今天没有就诚实说没有，
    绝不拿累计存货凑数。act 记账（did N / 动作收件箱）锚定日报行序。
  📜 羊毛总榜（generate_ledger，--board 按需刷新）——多次全流程跑出来的
    累计全景：当前仍可薅的全部存货一张表（2026-09-25 定稿形态：
    🔥Top3 + 📜主榜（真 howto+深链准入 ≤20）+ 📎附录全量保留 + 💀失效沉底），
    羊毛纯度闸内置，宪法反幻觉三闸（出处/估字/产出证据）在此落地。

下方旧四席引擎（leap/main/stranger/novel）是 --legacy 保留形态（冻结，
认知轴置 NULL 后空席合法），产品定义见 README.md，此处注释仅服务 legacy：

隐式反馈（驱动信源重排，见 feedback_engine）：
  python radar.py digest --ack [leap|main|stranger|novel]    # 有用 → 提权提速 + 反向挖掘
  python radar.py digest --skip [leap|main|stranger|novel]   # 无关 → 降权降速

防重复：digest_history 记录近 3 天 main / 近 7 天 stranger、novel 的 topic_id，今日排除（可回退）。

零依赖，纯 stdlib。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import urllib.parse
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from db import (get_connection, PROFILE_DEFAULT, get_config, set_config,
                canonical_domain, registrable_domain)
import feedback_engine
import enrich
import baseline
import value_est
import scenario
import purify
import guards
import discovery  # 域级 kill-list 单一真相：条目第零闸用 in_entry_killed（MIRROR_DOMAINS）

ROOT = Path(__file__).resolve().parent.parent
REPORT_DIR = ROOT / "reports"
CN_TZ = timezone(timedelta(hours=8))

HISTORY_KEY = "digest_history"
REPORTED_KEY = "digest_reported_ids"   # 全历史已报道 topic_id 集合（只增不删，跨天去重基线）
MAIN_RECENT_DAYS = 3      # 该动手：近 3 天推过的不再推
STRANGER_RECENT_DAYS = 7  # 陌生视界：近 7 天推过的不再推
NOVEL_RECENT_DAYS = 7     # 今日新奇：近 7 天推过的不再推
STRANGER_FIT_THRESHOLD = 0.5
NOVEL_THRESHOLD = 0.7     # 与 M7 新奇定义一致：novelty_score≥0.7 才算"高新奇"
SEAT_SIZE = 6             # 每席条数（四席共 24 条；用户 2026-08-09 要求"每天至少 18 个、每类至少 6 个"）
STRANGER_SEAT_SIZE = 9     # 陌生视界席条数（用户 2026-08-12 要求扩至 8-9）

LOW_VALUE_THRESHOLD = 50.0   # P0-2：估算价值 <¥50 视为低价值，该动手席沉底
# 2026-09-30 用户拍板：「500万token 这种弱智的很少的就不要给我」——榜单准入最低价值线。
# 按锚 1亿 token ≈ ¥10 折算，¥2 ≈ 2000万 token 起步；est 没法估（None）不受此线管辖。
MIN_WOOL_VALUE_CNY = 2.0
#: 价值列人话结论分档（2026-10-03 验收 §1.1）：阈值/文案在此一处，
#: 渲染层只查表不自带判断。阈值是审计建议值，用户未拍板（日报验收标准 Q3）。
VERDICT_TIERS = ((1.0, "顺手领，别指望值钱"), (10.0, "小额，值个奶茶"),
                 (100.0, "值一顿饭"), (float("inf"), "这个是真金白银"))
HIGH_SCORE_OVERFLOW = 3.0    # P2-6：综合分 ≥3.0 落归档区时给"高分溢出"提示

# —— 内容质量三闸门（2026-09-09 对抗式审查判决落地：噪声率 73%、行动率 0 的根因是
#   "抓到什么推什么 + 弱信号凑数补位 + 标签造假"）——
# 闸① 风险黑名单（硬拒）：加密出入金等高风险内容，标"高价值"是最恶劣失信。
# 闸② 水帖过滤（软拒）：情绪/闲聊/民生/招聘帖无信息增量——除非带硬信息信号（额度/工具/技术词）。
# 闸③ 未译禁入：英文内容不翻译就不配叫内容交付（四席全拒；铁律见 _td）。
# 席位供给不足时留白明示（宁缺毋滥），不再用弱信号兜底凑数——审查原话：
#   "今天全场只有两条配得上该动手，那就只放两条。"
_RISK_RE = re.compile(r"买[点买\s]*[uU币]|炒币|出入金|USDT|usdt|场外交易|换汇|搬砖套利|"
                      r"代充|代注册|卖号|收号|"
                      # 2026-09-30 用户实测打脸轮：#1926 成品号出售帖入主榜置顶——
                      # 卖号黑产的行话（成品号/质保首登）此前全数漏网；同轮 #1928
                      # 付费代理试用入榜——机场/住宅IP 代理属灰产边缘（宪法风险类），
                      # 与 guards.WELFARE_OFFTOPIC 口径对齐（digest 闸此前不查该表）。
                      r"成品号|质保首登|"
                      r"机场|翻墙|科学上网|住宅\s*[iI][pP]|高匿名|高匿|防关联|"
                      # 2026-10-06 回归补丁：#3019 京东联盟导购帖用变体字「奍」+「搜标题得N」
                      # 规避福利词闸——电商返利导购（直达/加购/搜标题得券）不是 AI 羊毛，
                      # 变体字本身就是绕闸信号。
                      r"搜标题得|第一个加购|u\.jd\.com/|[奍劵]|"
                      r"检测报告|代办证书|代写|包过|代抢")
# 闸②·五 生命周期通知（2026-09-30 Top1 打脸轮：#1807「免费虚拟主机项目停止服务通知」
# 连日置顶——它靠"截止 10-06"赢下「截止近」键，但坏消息的截止日不是羊毛的紧迫性，
# 是负紧迫性：读了也不能薅，只能叹气）。只拦通知/公告形态或标题收尾的停服表述；
# 「停止服务前快来领」这类末班车羊毛不匹配（动词组后紧跟「前/之前」或非收尾位置
# 不构成通知形态）。语义层的漏网由 wool_judge（L1）兜底，词表只拦高置信形态。
_LIFECYCLE_NOTICE_RE = re.compile(
    r"(停止|终止|关停|停运|停服)(服务|运营|营业|维护|更新|支持)?(通知|公告|告示)"
    r"|(停止|终止|关停|停运|停服)(服务|运营|营业|维护|更新|支持)?$"
)
_WATER_RE = re.compile(
    r"感慨|吐槽|心情|难受|迷茫|焦虑|看不懂|什么体验|怎么办|求助|求推荐|聊聊|杂谈|"
    # 2026-10-03 补形态（同族漏网实跑 _gate_reject 返回 None）：
    r"想问|求教|求问|"
    r"内推|招聘|求职|转型|转行|校招|简历|试用期|加班|裁员|排队|租房|公寓|学校|老师|家长|日记|游记|"
    r"职场|前程|"
    r"是不是|会不会|有没有人|好恐怖|好可怕|吗\?*$|吗[?？]|"
    r"婚宴|新郎|打包菜|悟了|外交部|指责|抹黑|抽奖"  # 2026-09-09 真库回归：婚宴新闻/外交部回应/金融AI决赛"我悟了"/抽奖过程空洞帖
)
_INFO_DENSE_RE = re.compile(
    r"免费|送\s*\d+|\d+\s*元|\d+\s*额度|终身|学生认证|学生优惠|白嫖|羊毛|福利|开源|github|"
    r"\.com|\.io|\.ai|v?\d+\.\d+|内测|testflight|邀请|注册|教程|机制|原理|演进|"
    # 2026-10-01 形态补（无错例只提形态）：4 位以上非年份大数=具体量词信息
    # （实证 #2137「补偿的 62500 Credits」曾因密度闸拦进全量流）
    # 2026-10-05 形态收窄：URL 路径段里的数字不是量词信息——那种数字是链接自己，
    # 链接本身没有信息量。错例 r84573/r84576/r84580/r84585/r84587/r84590/r84592/
    # r84593/r86634/r86635/r86658 共 11 条 linux.do 水帖，摘要整条只有一个裸链接
    # https://linux.do/t/topic/<7 位数字>，本分支把 topic ID 当成"具体量词"从而豁免
    # 了水帖闸（例 r84576「点击升级200U套餐，直接弹 未能完成 ，佬们，咋办？」，
    # 摘要 https://linux.do/t/topic/2964473 里的 2964473 就是它活下来的唯一理由）。
    # lookbehind 里带 \d 不是新增语义而是必需的自闭合：缺了它引擎会从数字中段重新
    # 起匹配（2964473 里的 964473），本规则形同虚设——此坑本轮实踩过一次。
    r"(?<![\d/])(?<!19)(?<!20)\d{4,}|"
    r"论文|深度|分析|报告|数据|架构|实现",
    re.I,
)
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
# PR 稿体裁（仅用于认知跃迁席门槛）：厂商发布稿 ≠ 认知跃迁，单弱关键词命中即拒
_PR_RELEASE_RE = re.compile(r"发布|推出|官宣|上新|发布会")
# 新闻体裁闸（仅用于该动手席 2026-09-09 真库回归发现）：股市快讯/政策文没有"动手"可言，
# 却因客观分高挤进该动手席，"怎么做"列套福利模板（"按发放周期续领"）纯误导。
_NEWS_RE = re.compile(
    r"财联社\d+月\d+日电|新华社|路透社|澎湃新闻|"
    r"欧股|美股|港股收|评级|目标价|上调至|下调至|"
    r"加快|聚力|培育|印发|出台|"
    r"快讯|致歉|抢占|站上\d"  # 2026-09-09 真库回归：布伦特原油快讯/紫金矿业致歉/北京政策文曾漏网
)
# 该动手席信号词：只用于"有无福利证据"判定，不再直接构成动手资格（见 _has_action_signal）。
_WELFARE_HINT_RE = re.compile(
    r"免费|限免|限时|限量|(?<![推发配运派])送(?:\s*\d)?|额度|终身|学生认证|学生优惠|教育优惠|白嫖|羊毛|福利|"
    r"(?<!证)券|折扣|立减|返现|补贴|红包|兑换|邀请码|内测|公测|邀测|抢先体验|testflight|试用|薅|抽奖|领取|"
    # 2026-09-30 第二轮全族延伸：资格族 + 发放族 + 紧迫词（紧迫词只进本嗅探层，
    # 不进 guards 打标闸——防 0906 标签膨胀重演）
    r"白名单|体验官|内测员|众测|尝鲜|空投|赠金|抵扣金|体验金|大礼包|礼包|序列号|"
    # 2026-10-01 补偿族（真库实证 #2137：OpenAI Pro 200 补偿 62,500 credits
    # 5 源互证，却因标题无显性福利词被 L0 拦进全量流——本周最大羊毛差点再蒸发）
    r"补偿|\bcompensation\b|"
    r"学生包|白送|白给|免单|0元|开学季|先到先得|名额有限|手慢无|"
    r"\bfree\b|\bgiveaway\b|100%\s*off|\bvoucher\b|\bcoupon\b|\btrial\b|limited\s+time|\bredeem\b|\bclaim\b|"
    r"\bwaitlist\b|\bearly\s+access\b|\bopen\s+beta\b|\bclosed\s+beta\b|\binvite[-\s]only\b|"
    r"\bwhitelist\b|\binsider\b|\bcanary\b|\bpreview\b|\bearly\s+adopter\b|\bsneak\s+peek\b|"
    r"\bfirst\s+look\b|\bairdrop\b|\bfreebie\b|\bgift\s+code\b|\bredemption\s+code\b|"
    r"\breferral\s+code\b|\binvite\s+code\b|\bfree\s+credits?\b|\bstarter\s+(?:pack|kit|credits?)\b|"
    r"\bwelcome\s+credit\b|\bsign-?up\s+bonus\b|\bstudent\s+pack\b|\bfirst\s+come\b|"
    r"\bwhile\s+supplies\s+last\b|\bup\s+for\s+grabs\b|\blimited\s+slots\b|\bon\s+the\s+house\b",
    re.I,
)  # 2026-09-09 二轮审查："送(?:\s*\d)?"合并分支补 lookbehind——"推送 140W"的"送 1"曾绕过
    # "推送"防护让 iPhone 固件新闻进该动手席。本词表现在只判"有无福利证据"（供 _action_steps
    # 决定是否用 farm_tags 模板），动手资格由 _has_action_signal 的路径/估值硬条件决定。
    # 2026-09-25 补英文词：TG 线报英文羊毛此前 0 命中（B 层准入全靠中文词）。
    # 2026-09-30 补内测/公测/beta 族：千问模型内测用户全然不知——申请资格即信息差羊毛。
# 口径剔除闸（用户 2026-08-21 固化口径："游戏/课程一律剔除"）——硬拒，四席全不进。
# 2026-09-09 真库回归：三角洲NPC帖凭"首发"被打"一次性"标签挤进该动手席。
_EXCLUDE_RE = re.compile(
    r"三角洲|佐拉线|抽卡|赛季皮肤|原神|王者荣耀|和平精英|蛋仔|米哈游|崩坏|鸣潮|绝区零|"
    r"塞尔达|宝可梦|黑神话|艾尔登法环|只狼|GTA\s*\d|赛博朋克\s*2077|我的世界|Minecraft|"
    r"喜加一|Steam\s*特惠|游戏内购|"
    r"游戏主机|主机游戏|游戏机|掌机|手柄|"
    r"课程|网课|训练营|公开课|零基础学|"
    r"udemy|coursera|bootcamp|masterclass|\bmooc\b|free\s+course|在线课程|"
    # 2026-09-10 娱乐资源类（真库回归：诛仙剧集/4K 臻彩/上号爽飞 曾挤进今日新奇席）——
    # 盗版影视/游戏代练帖既非认知坐标也非福利路径，与游戏/课程同属"口径外"。
    r"诛仙|剧集|连续剧|影视|臻彩|网盘资源|资源分享|资源帖|"
    r"上号|爽飞|代练|开箱|"
    # 2026-10-03 游戏形态补（实跑 _gate_reject 返回 None 的真漏网）：
    r"网页版.{0,6}(起源|quake|cs)|小游戏|steam|"
    # 2026-10-04 元信源自荐族（误放 t1429-t1437 共 9 条，全 feedback 血统=行为真值，
    # 非 ai 弱标注）：标题形态统一为「<站名+域名>——<该站聚合什么>」——交付物是
    # 「另一个站」而不是一件可领取的东西，对用户零信息增量，与游戏/课程同属口径外。
    # 真库佐证：这 9 条的 t_feedback 全是 noise，理由原文「非羊毛：聚合站导航页，
    # 为登记候选域名误走 ai_search 入库」。两条分支同族（聚合+站 / 榜单类名词+聚合），
    # 不是逐标题打补丁：
    #   聚合站 ← t1429「全国大学生比赛信息聚合站」/ t1430「国际赛事/黑客松聚合站」
    #   热榜聚合 ← t1431「全网热榜聚合」/ t1432「跨平台热榜聚合」
    #   热搜聚合 ← t1433「19 平台热搜聚合」/ t1435「10 平台实时热搜聚合」
    #            / t1436「全网热搜聚合」/ t1437「实时热搜聚合」
    #   热点聚合 ← t1434「24h/3天/7天窗口的热点聚合」
    # 本轮不收裸「聚合」二字：上述 9 条全部带「站/热榜/热搜/热点」这类榜单类名词，
    # 没有一条裸用「聚合」——裸收在本轮没有错例支撑。旁证（不作理由）：t682
    # 「…635 个免费模型端点的聚合 API」含「聚合」，但 gold.jsonl 判 reject
    # （note=feedback:无关），它是自托管聚合工具而非可领取赠送，与本族无关。
    r"聚合站|(?:热榜|热搜|热点)聚合|"
    # 2026-10-05 第二轮（误放 r86668 / r86690 / r86712，出处见归档报告
    # reports/_gate_backup/r003_gate_eval.md:30-32；改前基线 reports/gate_eval_2026-10-04.md:28-40
    # 同族）：「中发帖」= Discourse 跨帖通知的机器形态。这类标题的交付物是「另一个
    # 帖子」，不是一件可领取的东西，与本表已有的资源帖/导航页同属口径外。
    # 成族依据（全 gold 154 行实测）：命中 34 行，其中 gold=select 0 行
    # （33 reject + 1 either）——按族收，不是逐标题打补丁。顺带拦下的同类里
    # 有「GPT代充求推荐」「365家庭版拼车」「今天找代充」「咸鱼代充claude订阅」，
    # 都是灰产伴生，与 ADR 0010 的硬拒口径一致。
    # 收裸「中发帖」而非「在…中发帖」：两者在 gold 上命中集合完全相同（各 34 行），
    # 取更窄的那个，少一处可被标题改写绕过的窗口。
    # 代价（如实记）：r86717「慕慕 在 Command Code 又发邮件来说升级GOAT 5折 中发帖」
    # 是 either，不计指标，但它提到了一个折扣——若将来这类「转发他人折扣」被判
    # select，本条会误伤，届时回来重划边界。
    r"中发帖",
    re.I,  # 2026-09-25 补：英文课程词（Udemy）此前因大小写匹配不上漏过
)

# 工具/软件限免形态（2026-09-25 用户口径：这类只有 AI 相关才收，非 AI 一律硬拒）。
# 形态词不是福利词——"限免/giveaway"描述的是"白送软件"这件事本身。
_GIVEAWAY_SHAPE_RE = re.compile(
    r"限免|限时免|软件限免|白嫖软件|"
    # 2026-09-30 用户实测打脸轮：#1935「平替超级右键专业版…都免费的右键菜单工具」
    # 入主榜置顶——「平替+专业版+免费」是工具 giveaway 的常见变体，此前无形态词命中。
    r"平替|"
    r"free\s+for\s+a\s+limited\s+time|giveawayoftheday|\bgiveaway\b|100%\s*off\s+discount|\b100%\s*off\b",
    re.I,
)


def _has_action_signal(t: dict) -> bool:
    """第三闸（二轮审查严格化）：动手资格 = 领取路径 或 真金白银，二者居其一。

    ① 有领取路径：platform_command / welfare_howto（welfare_enrich 富化产物）；
    ② 有真实估算价值：est_value_cny ≥ LOW_VALUE_THRESHOLD。
    福利词命中不再构成资格——"免费飞机餐是否取消？""把酒店薅急眼了"证明
    标题福利词分不清"福利本体"和"新闻蹭福利词/报道别人薅"（假路径比没路径更毁信任：
    二轮审查判决"从假估值变成假路径"）。真福利没抓到路径时，正路是 welfare_enrich
    富化补路径，而不是靠词面蒙混入席。
    """
    if t.get("platform_command") or t.get("welfare_howto"):
        return True
    ev = t.get("est_value_cny")
    return ev is not None and ev >= LOW_VALUE_THRESHOLD


def _gate_reject(t: dict) -> str | None:
    """内容质量闸门：返回拒绝原因（进不了任何席位）；None=放行。

    疑问句标题（？/? 结尾）默认水帖候选——"早睡早起怎么成了小众爱好？"式
    闲聊引子除非带硬信息信号，否则无信息增量（2026-09-09 真库回归补充）。

    2026-09-10 加第四闸「身份噪声」：生活/情感/消费帖（脱衣舞秀/洗面奶/换手机/
    家长里短）**四席全拒**——用户质问"这内容符合我的身份吗"时，确认这类内容
    只因 novelty 高就把席位占满。它没有可迁移的信息增量，不是认知坐标。
    判定复用 guards.is_life_noise（与 score.py 的价值折价同源，避免两处漂移）。

    2026-10-06 日报质量轮加第零闸「域级 kill-list」：本闸此前只查标题正则、
    从不看 origin_domain/reference_url——返佣镜像/中转站域全靠 L1 判定器兜底
    （判定器停摆期就是裸奔；yxflow 镜像站邀请码帖 t_raw_item 137332、
    laozhang.ai 中转站博客 t_source 1023 是本轮实锤）。只拦席位不删数据，
    白名单可回捞。

    2026-10-06 体验式审查纠偏：初版误用 discovery.in_ad_blacklist（信源准入
    全表，含 qq.com/zhihu.com/github.io 等巨头域），会把腾讯新闻稿/
    serpapi.github.io/知乎专栏上的官方羊毛当返佣镜像误杀（真库 2074/2091/
    1413/1420）。改走 discovery.in_entry_killed（MIRROR_DOMAINS 事实名单）：
    条目闸只认真镜像/中转域，巨头域留给信源准入表。
    """
    for _f in (t.get("origin_domain"), t.get("reference_url")):
        if _f and discovery.in_entry_killed(str(_f)):
            return "域级 kill-list（返佣镜像/中转站域，源头已拉黑）"
    title = str(t.get("title") or "").strip()
    if _EXCLUDE_RE.search(title):
        return "口径剔除（游戏/课程一律不推）"
    # 2026-09-25 用户口径："这些工具和课程，我不满意……一定过滤"——
    # 软件/工具限免（giveaway/限免类形态）只有 AI 相关才收；非 AI 工具白送再多也不推。
    if (_GIVEAWAY_SHAPE_RE.search(title)
            and not guards.is_ai_signal(title + " " + str(t.get("summary") or "")[:200])):
        return "非AI工具限免（2026-09-25 用户口径：只收 AI 羊毛）"
    if guards.is_life_noise(title):
        return "身份噪声（生活/情感/消费帖，无信息增量）"
    if _RISK_RE.search(title):
        return "风险黑名单（加密出入金/灰产边缘）"
    if _LIFECYCLE_NOTICE_RE.search(title):
        return "生命周期通知（停服/关停公告不是羊毛——坏消息的截止日只会白占「截止近」置顶）"
    is_question = title.endswith(("？", "?")) or bool(
        re.search(r"是否|如何看待|怎么看待|会不会|能不能|何时", title))
    if _WATER_RE.search(title) or is_question:
        summary = str(t.get("summary") or "")
        if is_question:
            # 二轮审查：疑问句的豁免词必须在摘要命中——"免费飞机餐是否取消？多家航司回应"
            # 凭标题一个"免费"曾获豁免；摘要缺失（NULL）一律不豁免
            if not _INFO_DENSE_RE.search(summary):
                return "水帖（疑问句且摘要无信息增量）"
        else:
            text = title + " " + summary[:200]
            if not _INFO_DENSE_RE.search(text):
                return "水帖（情绪/闲聊/民生，无信息增量）"
    return None


def _main_news_reject(t: dict) -> str | None:
    """该动手席专属体裁闸：新闻电头/股市快讯/政策文不配"动手"（_gate_reject 之外的二道闸）。

    2026-09-29 ADR 0007 基线错例（t1505 [快讯]美团 LongCat 实名送 500 万 token 被杀）：
    标题自带福利领取证据（_WELFARE_HINT_RE 命中）时体裁闸让位——新闻电头与真羊毛
    可并存；无福利词的快讯/政策文照旧拒。动手资格仍由 _has_action_signal 的
    路径/估值硬条件把守，词面豁免不放行假路径（2026-09-09 事故口径不变）。
    """
    title = str(t.get("title") or "")
    if _NEWS_RE.search(title):
        if _WELFARE_HINT_RE.search(title):
            return None
        return "新闻/政策体裁（无领取路径，不配该动手）"
    return None


def _has_chinese(t: dict) -> bool:
    """未译铁律闸门：标题/摘要/社区信号（含已有译文）全无中文 → 不进四席。

    注意 title_zh（t_translation 缓存里的自译）计入"有中文"：用户的要求是
    "海外内容必须中文呈现"，不是"英文内容一律不给看"——已翻译的就算合格交付。
    """
    return bool(_CJK_RE.search(" ".join(
        str(t.get(k) or "") for k in ("title", "title_zh", "summary", "community_signal")
    )))


#: 认知密度底线（2026-09-10）：跨圈 ≠ 什么都能进——「陌生视界」「今日新奇」这两席是
#: "拓展认知地图"的通道，准入内容必须至少携带一条硬信息（工具/技术/数据/产业/资本动作）。
#: 这挡住的是"低契合 + 高新奇但空无内容"的破圈噪声（此前席位被它占满）。
#: 2026-09-10 补充英文形态：技术深水大量来自 Lobsters/HN 等英文源，只认中文词会把
#: 它们整批漏掉（CUDA Rust / SystemIO / benchmark 等正是最该进席的内容）。
_SUBSTANCE_RE = re.compile(
    r"论文|原理|机制|架构|内核|模型|推理|训练|算力|芯片|半导体|机器人|具身|"
    r"开源|github|算法|性能|协议|编译|源码|数据|报告|研究|白皮书|benchmark|"
    r"策略|回测|估值|产业链|供给|需求|库存|产能|渗透率|"
    r"额度|定价|融资|收购|IPO|财报|营收|毛利|专利|标准|规范|"
    r"kernel|compiler|protocol|benchmark|algorithm|performance|architecture|"
    r"paper|distributed|concurrency|memory|database|CUDA|GPU|LLM|inference|"
    r"training|system\s+design|source\s+code|Rust|Linux|parser|runtime|"
    r"firmware|hardware|driver|embedded|bootloader|RTOS|silicon|microarchitecture|"
    r"unix|posix|syscall|scheduler|latency|throughput|async|await|coroutine|"
    r"design\s+space|millisecond|scalab|correctness|"
    r"固件|驱动|硬件|微架构|指令集|总线|设计空间|延迟|吞吐|毫秒|负载|调度|并发",
    re.I,
)


def _has_substance(t: dict) -> bool:
    """内容是否携带硬信息（用于陌生视界/新奇的准入底线）。"""
    text = " ".join(str(t.get(k) or "") for k in ("title", "title_zh"))
    text += " " + str(t.get("summary") or "")[:300]
    return bool(_SUBSTANCE_RE.search(text))


def _title_tokens(title: str) -> set[str]:
    """标题 token 化：ASCII 词 + 连续 CJK 段的 bigram（单字段补自身）。

    2026-09-09 修复：旧实现对整个 lower 串滑窗，ASCII/CJK 边界产生 '安'、'机机'
    式碎片污染 token 集，把 Meta Muse 对的 Jaccard 压到阈值以下（漏判同事件）。
    """
    low = (title or "").lower()
    toks = set(re.findall(r"[a-z][a-z0-9]{1,}", low))
    for seg in re.findall(r"[\u4e00-\u9fff]+", low):
        if len(seg) >= 2:
            toks |= {seg[i:i + 2] for i in range(len(seg) - 1)}
        else:
            toks.add(seg)
    return toks


def _same_event(a: str, b: str) -> bool:
    """同事件判定：Jaccard≥0.35，或 Jaccard≥0.15 且共享 ASCII 实体词（≥3 字符，如 muse/codex）。

    事故样本：Meta Muse 双源两标题字面不同（"安全虚拟机机制" vs "Muse Secure VM"），
    纯 Jaccard≈0.24 判不出——共享实体词 muse 是更硬的同事件信号（2026-09-09 去重闸）。
    """
    ta, tb = _title_tokens(a), _title_tokens(b)
    if not ta or not tb:
        return False
    jac = len(ta & tb) / len(ta | tb)
    if jac >= 0.35:
        return True
    if jac >= 0.15:
        return any(len(w) >= 3 for w in (ta & tb) if w.isascii())
    return False


def _dedup_picks(picks: list[tuple[dict, str]]) -> tuple[list[tuple[dict, str]], int]:
    """席内同事件合并：保留先入者（已按分排序），返回 (去重后, 合并掉条数)。"""
    kept: list[tuple[dict, str]] = []
    merged = 0
    for t, note in picks:
        if any(_same_event(str(k.get("title") or ""), str(t.get("title") or "")) for k, _ in kept):
            merged += 1
            continue
        kept.append((t, note))
    return kept, merged

# —— 认知跃迁席（2026-08-09 新增）：承载"对你成长最有用"的信号 ——
# 用户主攻方向：① 认知上一个台阶（主要）② 赚钱渠道（次要）。本席单列，与「该动手(可行动福利)」
# 区分：该动手=省钱/福利类可行动；认知跃迁=认知跃迁/赚钱方法/副业/商业模式/一人公司/独立开发/AI编程。
# 选择器 = 纯关键词成长强度（不掺 identity_fit，避免厂商福利高契合污染成长信号）。
LEAP_RECENT_DAYS = 7      # 认知跃迁：近 7 天推过的不再推
LEAP_THRESHOLD = 0.25     # ≥1 个强成长信号词即候选（单命中 base=0.25）
# 2026-09-10：单弱命中不再直接入席。真库回归发现"AI 微小说：认知断层"（命中"认知"）、
# "接线、跑通、部署：用 Gradio 搭 AI 工作流"（命中"工作流"）这类帖子靠**一个泛词**
# 就占了领衔席——词面命中≠内容有价值。现在：≥0.5（两个强信号）直通；
# 单命中须**同时携带硬信息**（_has_substance）才放行，否则只算候选。
LEAP_STRONG_THRESHOLD = 0.5

# —— 认知深水通道（2026-09-10 结构性修复）——
# 事故：用户质问"这内容符合我的身份吗"后查库发现，技术深水内容（CUDA Rust / SystemIO /
# Unix 负载均值 / Async-Await 设计空间 / 斯坦福检索论文）**四席无一处可去**：
#   认知跃迁席只认"成长/赚钱关键词" → 它们不含"认知/赚钱"字面词，落选；
#   陌生视界席只收 identity_fit<0.5 → 它们 fit=1.0 反而被排除；
#   今日新奇席要 novelty≥0.7 → 它们 novelty 中等（0.52~0.62）；
#   该动手席是福利席。
# 于是"最贴他身份的东西"系统性沉底——这正是用户的原话"你的东西反而沉底"。
# 修法：认知跃迁席增设第二条准入路径 = 高身份契合 + 携带硬信息 + 客观分达标。
LEAP_DEEP_FIT = 0.7        # 高身份契合下限（identity_fit）
LEAP_DEEP_MIN_CS = 2.3     # 客观分下限（修复后技术深水约 2.4，生活噪声折价后约 1.9）

# 仅保留"强成长信号"词；剔除易误匹配的赛事/事件/投资词（赛道/创业/融资/IPO/上市/机器人/红利/风口…）
#
# 2026-08-28 补词（主攻方向轴对齐）：原词表用的是"书面语"，漏掉了真人案例的实际表达——
# 例如「一人公司月入200万零员工」曾因只命中"一人公司"拿 0.25 排 17 名进不了席；
# 而「一个人+5个AI代理=年入32万美元」因说"一个人/AI代理/年入"而非书面语，growth=0 直接落选。
# 现补齐三类高精度表达（已验证不会把福利/白嫖话题拉进本席，见 reports/score_direction_axis_2026-08-28.md）：
#   赚钱的口语化金额表达：月入/年入/被动收入/MRR/ARR/营收
#   一人公司的简写与形态：OPC/零员工/个人创业
#   AI 杠杆的中文说法：AI代理
# 注意：刻意不加裸"智能体"/"AI"等泛词——它们充斥通用 AI 产品新闻，会稀释本席精度。
_GROWTH_KEYWORDS = [
    "范式", "跃迁", "认知", "新能力", "新玩法", "新机会", "新方式", "新工作",
    "方法论", "底层逻辑", "第一性原理", "心智", "元认知", "认知框架", "破局", "工作流",
    "提效", "生产力", "从Vibe", "Vibe Coding", "Agentic", "AI代理",
    "赚钱", "变现", "副业", "商业化", "联盟营销", "需求缺口", "蓝海", "商业模式",
    "现金流", "开源变现", "一人公司", "独立开发", "独立开发者", "AI编程", "流量红利", "信息差机会", "套利",
    # 主攻方向·赚钱的口语化金额表达（补词，见上）
    "月入", "年入", "被动收入", "MRR", "ARR", "营收",
    # 主攻方向·一人公司的简写与形态（补词，见上）
    "OPC", "零员工", "个人创业",
]
_GROWTH_RE = re.compile("|".join(re.escape(w) for w in _GROWTH_KEYWORDS))

# 成长维度归类（用于简报表格"维度"列，让用户看见"为什么算成长信号"）
_GROWTH_DIMS = [
    ("认知跃迁", ["范式", "跃迁", "认知", "新能力", "新玩法", "新机会", "新方式", "新工作",
                "方法论", "底层逻辑", "第一性原理", "心智", "元认知", "认知框架", "破局",
                "工作流", "提效", "生产力", "从Vibe", "Vibe Coding", "Agentic",
                "AI代理"]),
    ("赚钱变现", ["赚钱", "变现", "副业", "商业化", "联盟营销", "需求缺口", "蓝海", "商业模式",
                "现金流", "开源变现", "流量红利", "信息差机会", "套利",
                "月入", "年入", "被动收入", "MRR", "ARR", "营收"]),
    ("创业产品", ["一人公司", "独立开发", "独立开发者", "AI编程",
                "OPC", "零员工", "个人创业"]),
]

_VISIBLE_SQL = """
SELECT id, legacy_id, title, status, info_gap_degree, comprehensive_score,
       value_score, urgency_score, accessibility_score, source_count,
       identity_fit, farm_score, farm_tags, personal_score, novelty_score,
       direction_fit, direction_tags,
       applicable_profiles, ai_vendor_welfare_type, platform_command,
       discovery_channel, launch_date, next_verify_due, circle_code,
       reference_url, community_signal, usefulness_note, est_value_cny,
       summary, welfare_howto, welfare_status, welfare_expiry, origin_domain,
       last_verified_at, created_at
FROM t_topic
WHERE profile_id=? AND deleted=0
  AND status NOT IN ('MERGED', 'DISCARDED', 'EXPIRED')
"""


def _local_date() -> str:
    return datetime.now(CN_TZ).strftime("%Y-%m-%d")


def day_window(date_str: str) -> tuple[str, str]:
    """CN 日界 → UTC created_at 半开窗口 [lo, hi)（CN 零点 = UTC 前一日 16:00）。

    「今天出现的信息」统一口径（日报与总榜的今日流共用）：话题 created_at
    （首次入库=雷达发现日）落在当日 CN 窗口内。created_at 是库里唯一可靠的
    时间锚——源帖发布时间缺失/不可信，发现滞后条目按发现日记（诚实口径）。
    """
    d0 = date.fromisoformat(date_str)
    lo = (d0 - timedelta(days=1)).strftime("%Y-%m-%dT16:00")
    hi = d0.strftime("%Y-%m-%dT16:00")
    return lo, hi


#: 无信源关联话题（手动投喂/ingest）在日报分组里的归宿
_CHANNEL_LABEL = {"user_reported": "手动投喂", "live_stream": "直播", "ai_search": "AI 搜索"}


def _load_history(conn) -> dict:
    """读取 digest_history：{日期: {"main": {...}, "stranger": {...}, "real_stranger": bool}}"""
    row = conn.execute(
        "SELECT config_value FROM t_runtime_config WHERE profile_id=? AND config_key=?",
        (PROFILE_DEFAULT, HISTORY_KEY),
    ).fetchone()
    if not row:
        return {}
    try:
        h = json.loads(row[0])
        return h if isinstance(h, dict) else {}
    except (json.JSONDecodeError, TypeError):
        return {}


def _save_history(conn, history: dict) -> None:
    # 只保留最近 14 天，防止无限膨胀
    for d in sorted(history.keys())[:-14]:
        history.pop(d, None)
    conn.execute(
        """
        INSERT INTO t_runtime_config (profile_id, config_key, config_value)
        VALUES (?,?,?)
        ON CONFLICT(profile_id, config_key)
        DO UPDATE SET config_value=excluded.config_value,
                      updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')
        """,
        (PROFILE_DEFAULT, HISTORY_KEY, json.dumps(history, ensure_ascii=False)),
    )
    conn.commit()


def save_ledger_history(conn, date_str: str, main_rows: list[dict]) -> None:
    """act 记账锚：把当日端上行序落 main 席位（`did N` 的 N=第 N 行）。

    2026-09-30 起写入方=羊毛日报（generate_daily，行序=按信源分组后的表序）；
    总榜（generate_ledger）降为纯视图不再写——同日刷新不会覆盖用户正在用的
    回执行。函数名保留（tests/历史数据兼容）。旧缺陷留档（2026-09-29 修复）：
    generate_ledger 从不写 digest_history → record_did 查无席位数据
    必报「席位为空」；置顶区又把 topic id 当 --did 序号渲染——照提示跑必然
    死链。现 main 席位 = 当日榜行序（topic_ids/titles 与旧四席同构），
    `did N` 的 N = 表中第 N 行。
    """
    history = _load_history(conn)
    history[date_str] = {"main": {
        "topic_ids": [t["id"] for t in main_rows],
        "titles": [(t.get("title_zh") or t.get("title") or "") for t in main_rows],
    }}
    _save_history(conn, history)


def _audit_reported_ids(conn) -> set[str]:
    """从 t_audit_log 全量回填历史已报道 topic_id（action='digest' 的 detail 各席 id）。

    只作首次基线：digest_reported_ids 集合一旦建立，以集合为准（追加不删）。
    统一 str 口径（数字 id 与 legacy 字符串 id 都存字符串，避免 int('t013') 炸）。
    """
    out: set[str] = set()
    for row in conn.execute(
        "SELECT detail FROM t_audit_log WHERE profile_id=? AND action='digest' AND detail IS NOT NULL",
        (PROFILE_DEFAULT,),
    ).fetchall():
        try:
            d = json.loads(row[0])
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(d, dict):
            continue
        for slot in ("leap", "main", "stranger", "novel"):
            ids = d.get(slot)
            if isinstance(ids, list):
                out.update(str(x) for x in ids)
    return out


def _load_reported(conn, key: str = REPORTED_KEY) -> set[str]:
    """全历史已报道 topic_id 集合（跨天去重基线，只增不删），str 口径。

    首次为空时用 t_audit_log 全量回填，保证"过往所有已生成日报"即刻生效。
    key 可换用其他集合（如 ledger_reported_ids——全量榜的 🆕 标记基线）。
    """
    row = conn.execute(
        "SELECT config_value FROM t_runtime_config WHERE profile_id=? AND config_key=?",
        (PROFILE_DEFAULT, key),
    ).fetchone()
    if row:
        try:
            v = json.loads(row[0])
            if isinstance(v, list):
                return set(str(x) for x in v)
        except (json.JSONDecodeError, TypeError):
            pass
    if key != REPORTED_KEY:
        return set()
    base = _audit_reported_ids(conn)
    if base:
        _save_reported(conn, base)
    return base


def _save_reported(conn, ids: set, key: str = REPORTED_KEY) -> None:
    conn.execute(
        """
        INSERT INTO t_runtime_config (profile_id, config_key, config_value)
        VALUES (?,?,?)
        ON CONFLICT(profile_id, config_key)
        DO UPDATE SET config_value=excluded.config_value,
                      updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')
        """,
        (PROFILE_DEFAULT, key, json.dumps(sorted(str(x) for x in ids), ensure_ascii=False)),
    )
    conn.commit()


# —— 护城河闸门（2026-09-10 策略重修）——
# 用户质问："ai.hot 搜索不比你差，到底是策略问题？" 查库确认他是对的：
#   全库 869 条话题里，**公共热榜搜不到的只有 95 条（10.9%）**；今日入库 90 条里
#   有获取成本的只有 11 条，去掉噪声后真货 4 条——**其余 88% AI HOT/搜索都能给**。
# 既然 AI 资讯速览是 AI HOT 的活、公共热榜是搜索的活，雷达就不该再拼"信息覆盖面"，
# 只能拼"别人付不到的成本"。故加此闸：只放行有获取成本的条目，公共可搜内容一律不进席。
#   · L2+ 源（过墙浏览器通道 / 论坛 API / 手动勘探）= 别人拿不到 → 放行；
#   · 其余（热榜聚合 / 公开博客 RSS / 论文 / 代码榜）= 任何人可搜 → 不进席（交回 AI HOT/搜索）。
# 代价是简报会变短甚至留白——这正是目的：宁缺毋滥，注意力比条目值钱。
_MOAT_SOURCE_TYPES = ("BROWSER_DISCOURSE", "DISCOURSE_JSON", "MANUAL")


def _moat_topic_ids(conn) -> set[int]:
    """有获取成本（L2+）的话题 id 集合。"""
    rows = conn.execute(
        "SELECT DISTINCT rel.topic_id FROM t_topic_source_rel rel "
        "JOIN t_raw_item ri ON ri.id = rel.raw_item_id "
        "JOIN t_source s ON s.id = ri.source_id "
        "WHERE s.source_type IN (%s)" % ",".join("?" * len(_MOAT_SOURCE_TYPES)),
        _MOAT_SOURCE_TYPES,
    ).fetchall()
    return {r[0] for r in rows}


def _visible_topics(conn) -> list[dict]:
    """可见话题（含**已缓存译文**预挂 title_zh）。

    2026-09-10 修复：原先译文只在渲染阶段（generate_digest 后段）挂上，导致
    `_has_chinese` / `_has_substance` 在**席位判定阶段**看不到译文——
    已翻译的海外技术内容（Lobsters/HN/Import AI）仍被"未译禁入"闸挡在门外，
    于是"最贴身份的技术深水"系统性沉底。现在判定与渲染同源。
    """
    rows = conn.execute(_VISIBLE_SQL, (PROFILE_DEFAULT,)).fetchall()
    topics = [dict(r) for r in rows]
    try:
        cache = dict(conn.execute("SELECT src, dst FROM t_translation"))
    except Exception:
        cache = {}
    if cache:
        for t in topics:
            title = t.get("title")
            if title:
                t["title_zh"] = cache.get(title)
    # 护城河标记：该话题是否有"别人付不到的成本"来源（供 --moat 过滤）
    try:
        mids = _moat_topic_ids(conn)
    except Exception:
        mids = set()
    for t in topics:
        t["_moat"] = t["id"] in mids
    # ADR 0010（2026-09-30）：判定器结论随话题挂载（判定与渲染同源，同 title_zh
    # 挂载思路）。表不存在（老库未跑 init_db）时静默降级为无判定 → 旧路径。
    try:
        jrows = conn.execute(
            "SELECT topic_id, admit, confidence, what, how, amount, deadline "
            "FROM t_wool_judge").fetchall()
        jmap = {r["topic_id"]: dict(r) for r in jrows}
    except Exception:
        jmap = {}
    for t in topics:
        t["_judge"] = jmap.get(t["id"])
    return topics


def _excluded_ids(history: dict, today: str, slot: str, days: int) -> set[int]:
    """近 N 天该槽位推过的 topic_id 集合（用于防重复）。

    兼容两种历史格式：
    - 旧版（单条）：{"topic_id": 123}
    - 新版（批量）：{"topic_ids": [123, 456]}
    """
    out: set[int] = set()
    d = datetime.strptime(today, "%Y-%m-%d")
    for i in range(1, days + 1):
        key = (d - timedelta(days=i)).strftime("%Y-%m-%d")
        entry = history.get(key, {}) or {}
        pick = entry.get(slot) or {}
        if not isinstance(pick, dict):
            continue
        ids = pick.get("topic_ids") or []
        if ids:
            out.update(int(x) for x in ids)
        elif pick.get("topic_id"):
            out.add(int(pick["topic_id"]))
    return out


def _pick_main(topics: list[dict], history: dict, today: str,
               exclude_ids: set[int] | None = None) -> list[tuple[dict, str]]:
    """今日该动手（可行动福利）：信息差最大优先（客观分 comprehensive_score 主导，近 3 天不重复）。

    修正 v0"personal_score 最高"导致的羊毛雷达跑偏：personal_score 里薅型权重
    曾高达 0.34，把"能薅的"顶到第一。现在 main 席回到初心——先看信息差本身
    （客观分 = 价值×0.4 + 紧迫×0.4 + 便利×0.2），个人化分只做同分段 tiebreak。
    2026-08-09 起：认知跃迁类话题（growth_score≥阈值）由「认知跃迁」席承载，本席排除之，
    使 main 真正聚焦"可行动福利"，与用户"该动手（可行动福利）"的重新定义一致。
    """
    ex = exclude_ids or set()
    eligible = [
        t for t in topics
        if t.get("comprehensive_score") is not None
        and "法律红线" not in (t.get("farm_tags") or "")
        and t["id"] not in ex
        and _gate_reject(t) is None          # 2026-09-09 闸门：风险/水帖不进该动手席
        and _main_news_reject(t) is None     # 二道闸：股市快讯/政策文不配"动手"
        and _has_action_signal(t)            # 三道闸：无领取路径/真金白银/福利词 → 不配"动手"
        and _has_chinese(t)                  # 闸门：未译内容不进四席（铁律）
    ]
    if not eligible:
        # 2026-09-09：空席留白而非终止简报——审查原则"宁缺毋滥，席位可留白"。
        # 旧版 raise SystemExit 会让整份简报生成失败（一个席位绑架全部）。
        return [], 0
    excluded = _excluded_ids(history, today, "main", MAIN_RECENT_DAYS)
    pool = [t for t in eligible if t["id"] not in excluded] or eligible
    excl_applied = len(pool) != len(eligible)   # 历史排除是否生效（note 判定用；去重会改 pool 长度，先记）
    # 信息差(客观分)主导排序；P0-2：估算价值 <¥50 的低价值福利（如"百万 tokens≈¥几块"）
    # 沉到池底——高价值福利先填满该动手席，低价值只在池子不够时兜底。
    def _main_key(t):
        ev = t.get("est_value_cny")
        low = ev is not None and ev < LOW_VALUE_THRESHOLD
        # 2026-09-09 真福利前置：审查认定"真金白银+当下能领"是行动率最高品类，
        # 有真实估算价值（≥¥50）的条目压过纯高客观分条目（如"免费AI出图站"）。
        welfare_first = 1 if (ev or 0) >= LOW_VALUE_THRESHOLD else 0
        return (0 if low else 1, welfare_first,
                t.get("comprehensive_score") or 0, t.get("personal_score") or 0)
    pool.sort(key=_main_key, reverse=True)
    pool, merged_n = _dedup_picks([(t, "") for t in pool])
    pool = [t for t, _ in pool]
    picked = pool[:SEAT_SIZE]
    notes: list[tuple[dict, str]] = []
    taken_ids = {t["id"] for t in picked}
    for i, t in enumerate(picked):
        if excl_applied:
            note = "近 3 天推过的不重复，排除后仍在前列"
        elif i == 0:
            note = "客观信息差度最高（价值+紧迫+便利），值得花 5 分钟"
        else:
            note = f"信息差度第 {i + 1} 高，顺手看一眼"
        notes.append((t, note))
    # 2026-09-09 审查判决：跨圈层渗入取消——"破圈浏览"不是动手动作，
    # 该动手席只配可行动福利（真金白银/领取路径/动词指令），破圈内容归陌生视界。
    return notes, merged_n


def _is_stranger(t: dict) -> bool:
    """真·陌生：与用户画像低契合（identity_fit < 0.5）。"""
    fit = t.get("identity_fit")
    if fit is None:
        return False
    return float(fit) < STRANGER_FIT_THRESHOLD


def _pick_stranger(topics: list[dict], history: dict, today: str,
                   exclude_ids: set[int]) -> tuple[list[tuple[dict, str]], int]:
    """
    今日陌生视界：低契合候选中信息差度高者（近 7 天不重复），最多 STRANGER_SEAT_SIZE 条。

    2026-09-09 对抗式审查判决：本席曾退化为"抓取器捞到什么算什么"的泄洪区——
    9 条全标"真·跨圈层高价值"被认定为本轮最严重单点失信（小学老师/杭州公寓/内推全进）。
    现三重改造：
      ① 过闸门（风险黑名单/水帖）+ 未译禁入；
      ② 真·跨圈层不足时**不再用"相对陌生"凑数**——宁可留白，标签只贴在过审条目上；
      ③ real_count 恒等于 picks 数（标签不再说谎）。
    返回 (picks, real_count, merged_n)，merged_n = 席内同事件合并掉的条数。
    """
    excluded = _excluded_ids(history, today, "stranger", STRANGER_RECENT_DAYS)
    # 真·跨圈层池：低契合 + 过闸门 + 有中文 + 未推过 + **携带硬信息**
    # （2026-09-10：最后一条是新增准入底线——"跨圈"必须换回认知，不是收留破圈噪声）
    real_pool = [
        t for t in topics
        if _is_stranger(t) and t["id"] not in exclude_ids and t["id"] not in excluded
        and _gate_reject(t) is None and _has_chinese(t)
        and (_has_substance(t) or (t.get("info_gap_degree") or 0) >= 3.5)
    ]
    real_pool, merged_n = _dedup_picks([(t, "") for t in real_pool])
    real_pool = [t for t, _ in real_pool]
    real_pool.sort(key=lambda t: (t.get("info_gap_degree") or 0, t.get("personal_score") or 0), reverse=True)
    picks: list[tuple[dict, str]] = []
    for t in real_pool[:STRANGER_SEAT_SIZE]:
        fit = t.get("identity_fit")
        note = (f"身份契合仅 {fit:.2f}（<0.5）：与你的画像无关，但信息差度高——这正是信息差的定义"
                if fit is not None else "跨圈层候选：与你的画像无关，但信息差度高")
        picks.append((t, note))
    return picks, len(picks), merged_n


def _pick_novel(topics: list[dict], history: dict, today: str,
                exclude_ids: set[int]) -> tuple[list[tuple[dict, str]], int]:
    """
    今日新奇：novelty_score≥NOVEL_THRESHOLD 中最高者（近 7 天不重复，排除其它席位）。
    认知拓展通道，不追求可行动性——目的是"让你知道有这东西存在"。
    2026-09-09：过审条数不足时留白（次新奇补位已取消，宁缺毋滥）。
    返回 (picks, real_count)，real_count = picks 数。
    """
    excluded = _excluded_ids(history, today, "novel", NOVEL_RECENT_DAYS)
    # P1 社区信号优先：带 HN 社区讨论的话题（cognitive/工程信号密）即使新奇度略低于
    # 0.7 阈值也纳入候选（下限 0.5），且在排序时优先——它们正是"认知拓展 + 社区视角"内容，
    # 也保证 💬 社区怎么看 层能在新奇席稳定浮出。
    # 2026-09-09 闸门：风险/水帖禁入 + 未译禁入；次新奇补位取消（审查判定"韩国出口/光伏破产
    # 式干标题=无解读的新闻简报"，凑数摧毁的是整席信任）。
    real_pool = [
        t for t in topics
        if (
            (t.get("novelty_score") or 0) >= NOVEL_THRESHOLD
            or (t.get("community_signal") and (t.get("novelty_score") or 0) >= 0.5)
        )
        and t["id"] not in exclude_ids
        and _gate_reject(t) is None and _has_chinese(t)
        # 2026-09-10 准入底线：新奇≠随便什么都行——须携带硬信息，或直接命中主攻方向
        # （原先允许 identity_fit≥0.35 兜底，真库回归发现影视资源帖也能拿到 0.5 契合，
        #   口子太松 → 收紧为"硬信息 or 方向命中"，宁缺毋滥）
        and (_has_substance(t) or (t.get("direction_fit") or 0) >= 0.5)
    ]
    real_pool = [t for t in real_pool if t["id"] not in excluded]
    real_pool, merged_n = _dedup_picks([(t, "") for t in real_pool])
    real_pool = [t for t, _ in real_pool]
    real_pool.sort(
        key=lambda t: (
            1 if t.get("community_signal") else 0,
            (t.get("novelty_score") or 0),
            t.get("personal_score") or 0,
        ),
        reverse=True,
    )
    picks: list[tuple[dict, str]] = []
    for t in real_pool[:SEAT_SIZE]:
        note = (f"新奇度 {t.get('novelty_score'):.2f}（≥0.7）：与历史最不像/带新实体/来自新信源——"
                "这条你大概率没见过，值得知道它存在" if t.get("novelty_score") is not None
                else "高新奇候选：这条你大概率没见过，值得知道它存在")
        picks.append((t, note))
    return picks, len(picks), merged_n


def _growth_hits(t: dict) -> set[str]:
    """返回话题命中的强成长信号词集合（基于标题+译文+薅型标签+福利类型+圈层）。"""
    text = " ".join([
        str(t.get("title") or ""),
        str(t.get("title_zh") or ""),   # 2026-09-10：已译海外内容同样参与成长信号判定
        str(t.get("farm_tags") or ""),
        str(t.get("ai_vendor_welfare_type") or ""),
        str(t.get("circle_code") or ""),
    ])
    return set(_GROWTH_RE.findall(text))


def _growth_score(t: dict) -> float:
    """认知跃迁席选择器：纯关键词成长强度（不掺 identity_fit）。

    每个命中词 +0.25，封顶 1.0。无命中 → 0.0（纯福利/无关内容不会进本席）。
    之所以不掺 identity_fit：厂商福利话题常因标签匹配拿到高契合，会把真成长信号压下去；
    本席只认"内容本身是不是认知跃迁/赚钱方法"，与当前画像契合度无关。
    """
    hits = _growth_hits(t)
    if not hits:
        return 0.0
    return round(min(1.0, 0.25 * len(hits)), 3)


def _growth_dimension(t: dict) -> str:
    """归类成长维度，用于简报表格「维度」列。"""
    hits = _growth_hits(t)
    for dim, words in _GROWTH_DIMS:
        if hits & set(words):
            return dim
    # 无成长词命中 = 由"技术深水通道"入席（高契合 + 硬信息 + 客观分达标）
    return "技术深水"


def _pick_leap(topics: list[dict], history: dict, today: str,
              exclude_ids: set[int]) -> tuple[list[tuple[dict, str]], int]:
    """
    今日认知跃迁：成长强度（growth_score≥LEAP_THRESHOLD）最高的信号（近 7 天不重复，排除其它席位）。
    承载"对你成长最有用"的内容——认知跃迁 / 赚钱方法 / 副业 / 商业模式 / 一人公司 / 独立开发 / AI编程。

    2026-09-09 对抗式审查判决落地：
      ① 风险/水帖禁入 + 未译禁入（闸门）；
      ② PR 稿体裁门槛：命中"发布/推出/官宣"且成长信号单弱（<0.5）的厂商稿 ≠ 认知跃迁
        （"蚂蚁百灵发布首个金融增强模型"曾混进领衔席）；
      ③ 强信号不足时留白——弱信号补位取消（"聊聊你独立开发的思维"式论坛水帖曾靠单词命中领衔）。
    2026-09-10 增设**认知深水通道**（第二条准入路径，见 LEAP_DEEP_FIT 注释）：
      成长关键词命中 **或** （高身份契合 + 硬信息 + 客观分达标）均可入席。
      后者承载技术深水/产业判断——对微电子出身的用户，"能长本事的理解"就是认知跃迁。
    返回 (picks, real_count, merged_n)，real_count = picks 数，merged_n = 席内同事件合并掉的条数。
    """
    excluded = _excluded_ids(history, today, "leap", LEAP_RECENT_DAYS)

    def _welfare_like(t: dict) -> bool:
        """福利/一次性资源（学生包、免费授权、额度）——归属「该动手」席。

        2026-09-10 事故：画像补标把「GitHub 学生包」「JetBrains 学生包」的契合度
        从 0.30 提到 0.96 后，它们借技术深水通道（高契合 + 含 GitHub/IDE 等硬词）
        直接挤进认知跃迁席——但学生包是**资源路径**，不是认知坐标。
        判据取福利证据（福利类型/领取动作）或"标题有福利词且有可执行路径"。
        纯技术内容里出现的"免费"（如"免费开源编译器测评"）因无领取路径而不被误伤。
        """
        if str(t.get("ai_vendor_welfare_type") or "").strip():
            return True
        if str(t.get("welfare_howto") or "").strip():
            return True
        title = str(t.get("title") or "")
        return bool(_WELFARE_HINT_RE.search(title)) and _has_action_signal(t)

    def _deep_track(t: dict) -> bool:
        """技术深水通道：高契合 + 携带硬信息 + 客观分达标，且**不是福利资源**。"""
        return (
            (t.get("identity_fit") or 0) >= LEAP_DEEP_FIT
            and (t.get("comprehensive_score") or 0) >= LEAP_DEEP_MIN_CS
            and _has_substance(t)
            and not _welfare_like(t)
        )

    def _growth_gate(t: dict) -> bool:
        """成长关键词通道：强命中（≥0.5）直通；单弱命中须同时携带硬信息。"""
        g = _growth_score(t)
        return g >= LEAP_STRONG_THRESHOLD or (g >= LEAP_THRESHOLD and _has_substance(t))

    def _pr_noise(t: dict) -> bool:
        return (bool(_PR_RELEASE_RE.search(str(t.get("title") or "")))
                and _growth_score(t) < 0.5 and not _deep_track(t))

    real_pool = [
        t for t in topics
        if (_growth_gate(t) or _deep_track(t))
        and t["id"] not in exclude_ids
        and _gate_reject(t) is None and _has_chinese(t)
    ]
    # P0-1：勇谚已知基线——命中"已知产品/概念"且仅为基础信息（发布/上线/是什么）的，
    # 是"把常识当新闻"，从认知跃迁席移除（你天天用的东西不需要系统推）。
    real_pool = [t for t in real_pool if not baseline.is_known_basic(t.get("title", ""))]
    real_pool = [t for t in real_pool if not _pr_noise(t)]
    real_pool = [t for t in real_pool if t["id"] not in excluded]
    real_pool, merged_n = _dedup_picks([(t, "") for t in real_pool])
    real_pool = [t for t, _ in real_pool]
    real_pool.sort(key=lambda t: (
        _growth_score(t),
        t.get("comprehensive_score") or 0,
        t.get("personal_score") or 0,
    ), reverse=True)
    picks: list[tuple[dict, str]] = []
    n_growth = 0
    for t in real_pool[:SEAT_SIZE]:
        if _growth_gate(t):
            n_growth += 1
            dim = _growth_dimension(t)
            note = f"成长维度【{dim}】：内容本身是认知跃迁/赚钱方法信号，对你往上走一步有用"
        else:
            note = (f"技术深水【补认知】：身份契合 {t.get('identity_fit'):.2f} + 客观分 "
                    f"{t.get('comprehensive_score'):.2f}——能长本事的底层理解，"
                    "对你的专业底盘与判断力直接有用")
        picks.append((t, note))
    # real_leap = 真正走"成长关键词通道"入席的条数（技术深水补位的不算）。
    # 原先直接返回 len(picks)，导致简报永远显示"全部强成长信号"——
    # 技术深水入席的条目也被谎报成强信号（2026-09-10 修）。
    return picks, n_growth, merged_n


def _stars(degree: float | None) -> str:
    if degree is None:
        return "☆☆☆☆☆"
    full = max(1, min(5, int(float(degree) + 0.5)))
    return "★" * full + "☆" * (5 - full)


def _action_steps(topic: dict) -> str:
    """生成实操动作：welfare 富化正文 > 获取路径 > 动词开头兜底。

    2026-09-09 审查判决："按获取路径走一遍，确认是否还有效"这种万能模板句
    等于把判断推回给用户——承诺的是动作，交付的是模板。现在：
    ① welfare_howto（welfare_enrich 抓正文抽取的动作句+链接+兑换码）最优先；
    ② platform_command（获取路径）次之；
    ③ 兜底必须是动词开头 + 具体域名 + 诚实标注"未富化"，不再假装有路径。
    """
    howto = str(topic.get("welfare_howto") or "").strip()
    if howto:
        return howto
    pc = str(topic.get("platform_command") or "").strip()
    if pc and "按获取路径" not in pc:
        return pc
    # 二轮审查 P0：farm_tags 模板句只在"确有福利证据"时使用——飞机餐新闻/DeepMind
    # 数据集被上游误打"可循环"，贴"按发放周期续领（日/月）"= 假路径（从假估值变成假路径）。
    text = str(topic.get("title") or "") + " " + str(topic.get("summary") or "")[:120]
    has_welfare_evidence = (topic.get("est_value_cny") is not None
                            or bool(_WELFARE_HINT_RE.search(text)))
    tags = [x.strip() for x in (topic.get("farm_tags") or "").split(",") if x.strip()]
    steps: list[str] = []
    if has_welfare_evidence:
        if "可多号" in tags:
            steps.append("换号/新号注册重复领")
        if "可循环" in tags:
            steps.append("按发放周期续领（日/月）")
        if "一次性" in tags:
            steps.append("仅此一次，先到先得")
    if "多号需节制" in tags:
        steps.append("个人正常领取合规；规模化养号触法，别超规模")
    if not steps:
        url = str(topic.get("reference_url") or "")
        host = urllib.parse.urlparse(url).netloc if url else ""
        if host:
            steps.append(f"打开 {host} → 按页面指引操作（此条未富化，先核实真实性再动手）")
        else:
            steps.append("打开来源链接核实后操作（此条无领取路径，未富化）")
    return " → ".join(steps)


def _esc(text) -> str:
    """表格单元格转义：竖线与换行。"""
    return (str(text or "")).replace("|", "\\|").replace("\n", " ")


def _clip(text, n: int = 36) -> str:
    text = (str(text or "")).strip()
    return text if len(text) <= n else text[: n - 1] + "…"


def _td(t: dict, limit: int = 0, orig_too: bool = False) -> str:
    """标题渲染：外文标题一律显示中文译文（用户硬性要求：展示给我的英文都要过翻译）。

    译文来源：generate_digest 里用 purify.build_translation 统一查 t_translation 缓存
    （缓存没有且 DeepSeek 可用时自动补译并写回缓存），话题 dict 上挂 title_zh。
    降级：缓存/API 都拿不到 → 显示原文并标 🌐未译，绝不中断简报。
    """
    raw = (t.get("title") or "").strip()
    zh = (t.get("title_zh") or "").strip()
    if not zh:
        if purify._needs_translate(raw):
            return _esc(_clip(raw, limit) if limit else raw) + " 🌐未译"
        return _esc(_clip(raw, limit) if limit else raw)
    out = _esc(_clip(zh, limit) if limit else zh)
    if orig_too and zh != raw:
        out += f"<br><sub>{_esc(_clip(raw, 70))}</sub>"
    return out


def _cs_disp(cs: str, cs_cache: dict, cs_untranslated: set) -> str:
    """社区信号（HN 顶层评论）中文渲染：用户硬性要求"国外的我看不懂，你自己翻译后给我"。

    与 purify 同款降级策略：缓存/API 命中 → **中文**＋原文小字；翻译层不可用 → 🌐未译＋原文。
    """
    cs = (cs or "").strip()
    if not cs:
        return cs
    zh = cs_cache.get(cs)
    if zh and zh != cs:
        return f"**{zh}**　_{_clip(cs, 200)}_"
    if cs in cs_untranslated:
        return f"🌐未译：{_clip(cs, 200)}"
    return _clip(cs, 200)


def _type_tag(topic: dict) -> str:
    """表格「类型」列：优先薅型标签，其次从标题特征词推断。"""
    tags = [x.strip() for x in (topic.get("farm_tags") or "").split(",") if x.strip()]
    if "可多号" in tags:
        return "🔁多号"
    if "可循环" in tags:
        return "🔄循环"
    if "一次性" in tags:
        return "⚡一次"
    title = topic.get("title") or ""
    if any(k in title for k in ("叠加", "三重", "双重", "组合")):
        return "🧮叠加"
    if any(k in title for k in ("上线", "发布", "抢注", "内测", "首发")):
        return "⚡新上线"
    return "🧩机会"


def _render(leap_picks: list[tuple[dict, str]], real_leap: int,
            main_picks: list[tuple[dict, str]], str_picks: list[tuple[dict, str]], real_stranger: int,
            novel_picks: list[tuple[dict, str]], real_novel: int,
            archive: list[dict], date_str: str,
            cs_cache: dict | None = None, cs_untranslated: set | None = None,
            merged: dict[str, int] | None = None, moat_only: bool = False) -> list[str]:
    """表格 + 卡片版式：四张表一眼扫完，认知跃迁席领衔，该动手席附详情卡片。

    merged：各席同事件合并掉的条数（2026-09-09 去重闸），用于表头明示。
    留白规则：过审条数不足时席位变短并显示 🈳 行——宁缺毋滥，不用噪声凑数。
    """
    cs_cache = cs_cache or {}
    cs_untranslated = cs_untranslated or set()
    merged = merged or {}
    lines: list[str] = []
    total = len(leap_picks) + len(main_picks) + len(str_picks) + len(novel_picks) + len(archive)

    # —— 头部三句话摘要 ——
    lines.append(f"# 每日信息差简报 · {date_str}")
    lines.append("")
    three: list[str] = []
    if leap_picks:
        l0 = leap_picks[0][0]
        three.append(f"认知跃迁：{_td(l0, 24)}（成长 {_growth_score(l0):.2f}）")
    if main_picks:
        m0 = main_picks[0][0]
        three.append(f"该动手：{_td(m0, 22)}（{m0.get('personal_score', 0):.2f}）")
    if str_picks:
        three.append(f"跨圈层：{real_stranger}/{len(str_picks)} 条真跨圈层")
    if novel_picks:
        n0 = novel_picks[0][0]
        three.append(f"新坐标：{_td(n0, 18)}（新奇 {n0.get('novelty_score', 0):.2f}）")
    lines.append(f"> 🎯 **今日三句话**：{' · '.join(three)}")
    lines.append(f"> 📉 只看下面 4 张表，别刷 {total} 条。看完 `digest --ack` 四连，明天系统更懂你。")
    lines.append("> 📌 **口径**（2026-08-21 固化）：只推全新信息，历史报道过的产品/内容不再出现 · "
                 "游戏/课程一律剔除 · 认知跃迁领衔（你的主攻：①认知上一个台阶 ②赚钱渠道）")
    if moat_only:
        lines.append("> 🛡 **护城河闸门**（2026-09-10 策略重修）：本简报只收**有获取成本**的条目"
                     "（过墙浏览器通道 / 论坛 API / 手动勘探）——公共可搜的资讯（热榜、公开博客、"
                     "论文、代码榜）已整批跳过，那些交给 AI HOT 与搜索。所以这里会短，甚至会空；"
                     "空即是「今天没有值得你花注意力的东西」。")
    lines.append("")
    lines.append("---")
    lines.append("")

    # —— 认知跃迁：表格（领衔，因为你主攻"认知上一个台阶"）——
    _m_leap = f"（同事件已合并 {merged['leap']} 源）" if merged.get("leap") else ""
    lines.append(f"## 🚀 认知跃迁 · {len(leap_picks)} 条（对你成长最有用，优先看）{_m_leap}")
    lines.append("")
    if not leap_picks:
        # 2026-09-09 修复：留白时不再输出空表 + "全部强成长信号"误导横幅
        lines.append("> 🈳 **今日留白**：无过审认知跃迁候选（闸门：非水帖/非PR稿/非风险/已过翻译）"
                     "——宁缺毋滥。补充库存：`prospect plan` 开勘探。")
        lines.append("")
        lines.append("---")
        lines.append("")
    else:
        lines.append("| 成长 | 维度 | 条目 | 🎯对你 | 💬社区 |")
        lines.append("|---|---|---|---|---|")
        for t, _n in leap_picks:
            cs = "💬" if t.get("community_signal") else "—"
            _g = _growth_score(t)
            _gcell = f"{_g:.2f}" if _g else "—"   # 技术深水通道入席者无成长词命中，显示 — 而非 0.00
            lines.append(f"| {_gcell} | {_growth_dimension(t)} | {_td(t, 34)} | {enrich.usefulness_tag(t)} | {cs} |")
        lines.append("")
        # P2-A：认知跃迁是你主攻方向，逐条给"对你有何用"（AI note 优先，否则启发式实时生成）
        for t, _n in leap_picks:
            lines.append(f"> 🎯 **{_td(t, 34)}** 对你有何用：{_esc(enrich.display_usefulness(t))}")
        lines.append("")
        if real_leap < len(leap_picks):
            lines.append(f"> 💡 其中 {real_leap} 条为强成长信号（≥{LEAP_THRESHOLD}）；"
                         f"其余 {len(leap_picks) - real_leap} 条来自**技术深水补认知**"
                         f"（身份契合 ≥{LEAP_DEEP_FIT} + 客观分 ≥{LEAP_DEEP_MIN_CS} 的硬信息）——"
                         "库里强认知/赚钱信号库存不多，建议投喂 L1.5 高信号博客 / L2 半公开源。")
        else:
            lines.append("> 💡 全部强成长信号——认知跃迁 / 赚钱方法 / 副业 / 商业模式 / 一人公司 / 独立开发 / AI编程。"
                         "这是系统替你筛的\"往上走一步\"内容，优先消化。")
        lines.append("")
        lines.append("---")
        lines.append("")

    # —— 该动手：表格 + 详情卡片 ——
    _m_main = f"（同事件已合并 {merged['main']} 源）" if merged.get("main") else ""
    lines.append(f"## 🎯 该动手 · {len(main_picks)} 条（可行动福利，挑 1 条花 5 分钟）{_m_main}")
    lines.append("")
    if not main_picks:
        lines.append("> 🈳 **今日留白**：无过审可行动福利（闸门：非新闻/非水帖/非风险/已过翻译/有领取路径）"
                     "——宁缺毋滥。补充福利库存：`enrich-welfare` 富化 + `prospect plan` 开勘探。")
        lines.append("")
        lines.append("---")
        lines.append("")
    else:
        lines.append("| 分 | 条目 | 类型 | 一句话 | 💰价值 | 🎯对你 |")
        lines.append("|---|---|---|---|---|---|")
        for t, note in main_picks:
            typ = _type_tag(t)
            oneliner = _esc(_clip(_action_steps(t), 20))
            usefulness = enrich.usefulness_tag(t)
            ev = t.get("est_value_cny")
            val_cell = "—" if ev is None else f"≈{value_est.fmt_cny(ev)}"
            lines.append(f"| {t.get('personal_score', 0):.2f} | {_td(t, 26)} | "
                         f"{typ} | {oneliner} | {val_cell} | {usefulness} |")
        lines.append("")
        for i, (t, note) in enumerate(main_picks, 1):
            lines.append(f"### {i} · {_td(t, 0, orig_too=True)}（{t.get('personal_score', 0):.2f}）"
                         f"{_type_tag(t)}")
            lines.append("")
            if note:
                lines.append(f"> **为什么**：{note}")
            kn = baseline.known_label(t.get("title", ""))
            if kn:
                lines.append(f"> **⚠ {kn}**：这条命中你的已知基线（你常用/研究的），自己判断是不是真有新信息，别被当新闻。")
            pc = t.get("platform_command")
            lines.append(f"> **怎么做**：{_esc(pc if pc else _action_steps(t))}")
            notes: list[str] = []
            ftags = (t.get("farm_tags") or "").strip()
            if ftags:
                notes.append(ftags.replace(",", " · "))
            ev = t.get("est_value_cny")
            if ev is not None:
                notes.append(f"💰估算价值≈{value_est.fmt_cny(ev)}" + ("（低价值，沉底）" if ev < LOW_VALUE_THRESHOLD else ""))
            due = t.get("next_verify_due")
            if due:
                notes.append(f"⏰ {str(due)[:16].replace('T', ' ')} 复核")
            if t.get("source_count"):
                notes.append(f"{t['source_count']} 个独立来源")
            ref = t.get("reference_url")
            if ref:
                notes.append(f"[直达]({ref})")
            if notes:
                lines.append(f"> **注意**：{' · '.join(notes)}")
            cs = t.get("community_signal")
            if cs:
                lines.append(f"> **💬 社区怎么看**：{_esc(_cs_disp(cs, cs_cache, cs_untranslated))}")
            lines.append(f"> **🎯 对你有何用**：{_esc(enrich.display_usefulness(t))}")
            # P2-7 条目级反馈入口（审查：--did 上线但 7 天 0 次——反馈入口要嵌进条目）
            lines.append(f"> 🔧 这条反馈：✅ `--fb {t['id']} useful` · ❌ `--fb {t['id']} noise`"
                         f" · 路径失效 `--fb {t['id']} dead`")
            lines.append("")
        lines.append("---")
        lines.append("")

    # —— 陌生视界：表格 ——
    _m_str = f"（同事件已合并 {merged['stranger']} 源）" if merged.get("stranger") else ""
    lines.append(f"## 👽 陌生视界 · {len(str_picks)} 条（强制看 60 秒）{_m_str}")
    lines.append("")
    if not str_picks:
        lines.append("> 🈳 **今日留白**：无过审真·跨圈层候选（闸门：非水帖/非风险/已过翻译，契合<0.5）"
                     "——宁缺毋滥，不用弱信号凑数。补充跨圈层库存：投喂 L2 半公开源（TG 频道等）。")
        lines.append("")
        lines.append("---")
        lines.append("")
    else:
        lines.append("| 契合 | 类型 | 条目 | 🎯对你 | 💬社区 |")
        lines.append("|---|---|---|---|---|")
        for t, _n in str_picks:
            fit = t.get("identity_fit")
            real = fit is not None and float(fit) < STRANGER_FIT_THRESHOLD
            tag = "👽真·跨圈层" if real else "⚠️兜底"
            cs = "💬" if t.get("community_signal") else "—"
            lines.append(f"| {float(fit):.2f} | {tag} | {_td(t, 34)} | {enrich.usefulness_tag(t)} | {cs} |")
        lines.append("")
        if real_stranger < len(str_picks):
            lines.append(f"> 💡 其中 {real_stranger} 条真·跨圈层（契合<0.5）：与你的画像无关但信息差高——"
                         "60 秒判断\"**与我无关**还是**其实有用**\"；其余为兜底，系统在坦白："
                         "**跨圈层库存不足**，建议投喂 L2 半公开源（TG 频道等）。")
        else:
            lines.append("> 💡 全部真·跨圈层——强制看 60 秒：\"**这与你无关**，还是**其实有用**\"？")
        lines.append("")
        lines.append("---")
        lines.append("")

    # —— 新奇：表格 ——
    _m_nov = f"（同事件已合并 {merged['novel']} 源）" if merged.get("novel") else ""
    lines.append(f"## 🧭 今日新奇 · {len(novel_picks)} 条（认知拓展，不追可行动性）{_m_nov}")
    lines.append("")
    if not novel_picks:
        lines.append("> 🈳 今日无过审新奇内容——探索层需要新信源输入，先跑 pipeline 或加跨圈层信源。")
        lines.append("")
        lines.append("---")
        lines.append("")
    else:
        lines.append("| 新奇 | 条目 | 🎯对你 | 💬社区 |")
        lines.append("|---|---|---|---|")
        for t, _n in novel_picks:
            cs = "💬" if t.get("community_signal") else "—"
            lines.append(f"| {t.get('novelty_score', 0):.2f} | {_td(t, 40)} | {enrich.usefulness_tag(t)} | {cs} |")
        lines.append("")
        # P1：HN 社区信号常随新奇席浮出（新实体多来自 HN），补"社区怎么看"层（中文，用户硬性要求）
        _novel_cs = [(t, _n) for t, _n in novel_picks if t.get("community_signal")]
        if _novel_cs:
            lines.append("> 💬 **社区怎么看**（HN 顶层评论，补\"为什么值得关注\"）：")
            for t, _n in _novel_cs:
                lines.append(f"> · {_td(t, 38)}：{_esc(_cs_disp(t['community_signal'], cs_cache, cs_untranslated))}")
            lines.append("")
        else:
            lines.append("> 🧭 不追求可行动性——这些是你认知地图里没有的坐标，值得知道它们存在。")
        lines.append("")
        lines.append("---")
        lines.append("")

    # —— 归档区 ——
    lines.append("## 📦 归档区（其余 Top5，扫一眼）")
    lines.append("")
    lines.append("| 分 | 条目 |")
    lines.append("|---|---|")
    if archive:
        for t in archive:
            lines.append(f"| {t.get('personal_score', 0):.2f} | {_td(t, 60)} |")
        # P1-5 翻译降级补链：未译条目保留"标题+原文链接"（审查：高价值英文内容不该整体沉没）
        _untrans = [t for t in archive
                    if not (t.get("title_zh") or "").strip() and purify._needs_translate(t.get("title") or "")]
        if _untrans:
            _links = " · ".join(f"[{_clip(t['title'], 24)}]({t['reference_url']})"
                                for t in _untrans if t.get("reference_url"))
            if _links:
                lines.append("")
                lines.append(f"> 🌐 **未译补链**（译文 API 恢复后下轮自动补译，先看原文）：{_links}")
        # P2-6 高分溢出提示：综合分很高的条目被四席闸门挡下只落归档（审查：GPT Images 3.20 被挤出视野）
        _hot = [t for t in archive if (t.get("comprehensive_score") or 0) >= HIGH_SCORE_OVERFLOW]
        if _hot:
            _top = max(_hot, key=lambda t: t["comprehensive_score"])
            lines.append("")
            lines.append(f"> 🔥 **高分溢出**：{len(_hot)} 条综合分 ≥{HIGH_SCORE_OVERFLOW:.1f} 挤不进四席落在归档区"
                         f"（最高「{_clip(_top['title'], 24)}」{_top['comprehensive_score']:.2f}）"
                         "——席位闸门没放行，但分数很高，值得扫一眼")
    else:
        lines.append("| - | （无） |")
    lines.append("")
    lines.append("---")
    lines.append("")

    # —— 反馈（压缩成引用块） ——
    lines.append("> 🕹 **反馈**（成本≈0，驱动信源重排）：")
    lines.append("> `digest --ack leap`（认知跃迁有用）· `digest --ack`（该动手有用）· "
                 "`digest --ack stranger`（跨圈层命中）· `digest --ack novel`（视野拓宽）")
    lines.append("> `digest --skip [leap|main|stranger|novel]`（无关/没意思）→ 正反馈提权提速，负反馈降权降速。")
    lines.append("> 条目级：`digest --fb <话题id> [useful|noise|dead]`（有用/无关/路径失效）"
                 "→ 同一信源连续 3 次负反馈自动冷却（一天一爬）。")
    lines.append("> ⚡ **真动手了**：`digest --did 1`（该动手席第 1 条，配 `--seat [席]` 选席）"
                 "→ 记 act 最强正信号，比 --ack 更值钱。")
    lines.append("")
    return lines


def _explore_state(conn) -> dict:
    """开放世界探索状态（透明度）：待办任务 / 候选池 / 本周转正 / 反常信号。"""
    pending = conn.execute(
        "SELECT COUNT(*) n FROM t_explore_task WHERE profile_id=? AND status IN ('pending','executing')",
        (PROFILE_DEFAULT,),
    ).fetchone()["n"]
    candidates = conn.execute(
        "SELECT COUNT(*) n FROM t_source_candidate WHERE profile_id=? AND status='pending'",
        (PROFILE_DEFAULT,),
    ).fetchone()["n"]
    since = (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    promoted = conn.execute(
        """
        SELECT COUNT(*) n FROM t_audit_log
        WHERE profile_id=? AND action='candidate_promote' AND created_at > ?
        """,
        (PROFILE_DEFAULT, since),
    ).fetchone()["n"]
    anomalies = conn.execute(
        "SELECT COUNT(*) n FROM t_anomaly_signal WHERE profile_id=? AND status='new'",
        (PROFILE_DEFAULT,),
    ).fetchone()["n"]
    # P2-B 自适应探索强度（Search Intensity Scaling）：读取 explore 持久化的状态
    intensity = {"level": "hold", "mult": 1.0, "avg_yield": 0.0, "done_7d": 0, "reason": ""}
    irow = conn.execute(
        "SELECT config_value FROM t_runtime_config WHERE profile_id=? AND config_key='explore_intensity'",
        (PROFILE_DEFAULT,),
    ).fetchone()
    if irow:
        try:
            intensity = json.loads(irow[0])
        except (json.JSONDecodeError, TypeError):
            pass
    return {"pending": pending, "candidates": candidates,
            "promoted_7d": promoted, "anomalies": anomalies, "intensity": intensity}


def _active_search(conn) -> dict:
    """规则2「主动搜索」：生成前强制增量采集 + 实体化 + 评分，把最新信号带进日报。

    不依赖既有库存——limit=0 全量采集（对齐 pipeline），尊重各源间隔由调用方决定
    （本函数不传 respect_interval → 沿用 fetcher 默认）。
    返回 {new_raw, linked, created, scored}，供简报自检行展示。
    """
    import score
    from fetcher import run_scan
    from entity import run_link
    stat = run_scan(conn, limit=0)
    ent = run_link(conn)
    sc = score.run_score(conn)
    return {
        "new_raw": int(stat.get("new_items", 0)),
        "linked": int(ent.get("linked", 0)),
        "created": int(ent.get("created_topics", 0)),
        "scored": int(sc.get("scored", 0)),
    }


def _freshness_stats(topics: list[dict]) -> dict:
    """候选池新鲜度：近 7 天新入库（created_at）话题数，用于自检"是否在啃老库存"。"""
    since = (datetime.now(CN_TZ) - timedelta(days=7)).strftime("%Y-%m-%d")
    fresh = sum(1 for t in topics
                if (t.get("created_at") or "")[:10] >= since)
    return {"fresh_7d": fresh, "total": len(topics)}


def _self_check(ids_picked: set, reported_before: set[str]) -> tuple[bool, int]:
    """规则4「自检」：今日报道 ids（str 化）与历史已报道集合是否有交集。

    返回 (是否零重复, 重复条数)。legacy_id 与 topic_id 映射不一致可能少量漏网，
    交集>0 时仅告警、不阻断（宁可少报也不截断报告）。
    """
    dup = {str(i) for i in ids_picked} & reported_before
    return (len(dup) == 0, len(dup))


def _render_scenario(conn) -> list[str]:
    """情景推演段（手册 L4 落地）：把并行养的互斥剧本 + 印证/冲突计数直接呈现。域无关、零回归。"""
    lines: list[str] = []
    rows = scenario.review(conn)
    lines.append("## 🎭 情景推演 · 多剧本并行（你在养的\"未来判断\"）")
    lines.append("")
    if not rows:
        lines.append("> 还没有在养的剧本。`radar.py scenario add \"标题\" --thesis \"一句话\"` 开一个，"
                     "`scenario branch <id> \"剧本A\" \"剧本B\"` 把互斥可能摆一起，"
                     "`scenario tag <id> confirm --branch <bid>` 贴一条信号就重算权重。")
        lines.append("")
        return lines
    lines.append("> 📌 每条都是你押注的一个未来；互相矛盾的剧本摆一起，贴一条信号就重算权重——"
                 "**现实替你打分，不是你嘴硬**。")
    lines.append("")
    lines.append("| 剧本 | 整体确定性 | 互斥剧本 | 证据 |")
    lines.append("|---|---|---|---|")
    for r in rows:
        s = r["scenario"]
        w = float(s.get("weight", 0.5))
        lines.append(f"| {_esc(_clip(s['title'], 30))} | {w*100:.0f}% | "
                     f"{len(r['branches'])} | {s.get('evidence', 0)} |")
    lines.append("")
    for r in rows:
        s = r["scenario"]
        w = float(s.get("weight", 0.5))
        lines.append(f"### {_esc(_clip(s['title'], 40))}（整体确定性 {w*100:.0f}%）")
        lines.append("")
        if s.get("thesis"):
            lines.append(f"> 🧠 你的判断：{_esc(_clip(s['thesis'], 80))}")
            lines.append("")
        if not r["branches"]:
            lines.append("> （还没挂互斥剧本——`scenario branch <id> \"剧本A\" \"剧本B\"` 把矛盾可能摆一起）")
            lines.append("")
            continue
        for b in r["branches"]:
            bw = float(b["weight"])
            c, cf = int(b["confirm"]), int(b["conflict"])
            mark = "🟢" if c > cf else ("🔴" if cf > c else "⚪")
            lines.append(f"- {mark} {_esc(_clip(b['label'], 40))}（权重 {bw*100:.0f}%，印证 {c} / 冲突 {cf}）")
        lines.append("")
        if any(int(b["conflict"]) > 0 for b in r["branches"]):
            lines.append("> ⚠️ 有剧本被现实打脸（冲突 > 印证）——别只盯着你想要的那个，矛盾信号在说话。")
            lines.append("")
    return lines


# ======================================================================
# 🐑 羊毛总榜（2026-09-25 用户定稿形态；2026-09-30 起为累计视图，日报 → generate_daily）
# 用户原话："把全部的信息差给我列举出来，然后在最上面和我说最值得的，这就完了。
#            我不要你给我那种每天就给我几条，还是无意义的信息。"
# 2026-09-30 用户标准升级：总榜退居「多次全流程跑出来的累计资产」（--board 按需
# 刷新，纯视图不写 act 记账锚）；日常默认产物换成日报——「集中在这一天所发生的
# 事情，找到这一天出现的信息；没有就诚实报告」。四条设计约束不变：
#   ① 全景窗口：活动只要还能领就一直上榜——"只推新"口径作废（周末 token 分发这类
#     持续 2-3 天的活动不再只出现一次）；今天新上榜的标 🆕。
#   ② 全量列举：过羊毛纯度闸的全部进榜，不搞精选席位；没有上限也不凑数。
#     2026-09-28 准入倒置收紧：主榜（≤20）只收「真 howto+深链」条目，其余
#     合规条目折叠附录区——全量可见不变，头部质量升级（判决①②）。
#   ③ 三态标注：✅可领（富化确认）/ ⏳待确认（关键词候选）/ 💀已失效；
#     风险类（代充/卖号/出入金）、游戏/课程口径外、生活噪声硬拒不进（复用 _gate_reject）。
#   ④ 价值排序（2026-09-28 ADR 0004 重修）：源层级 > 截止近 > 新鲜度；
#     est_value 退出排序、只作展示（「估」字标注照旧）；最值得 Top3 置顶。
#     同日判决③④：榜头发布四指标（可执行/核验/重复/错站），越阈即 WARN。
# ======================================================================

LEDGER_REPORTED_KEY = "ledger_reported_ids"   # 🆕 标记基线（首次上榜检测），不做排除
LEDGER_MAIN_CAP = 20                          # 主榜席位上限（2026-09-28 判决②：主榜 ≤20，
                                              # 其余合规条目折叠附录区；原 B 层 40 条展示帽由准入分流取代）
# 快过期固定位窗口（2026-10-06 修复 B）：72h 内截止。welfare_expiry 是日期粒度
# （无时刻），2 天=截止日距今 0/1/2 天——第 3 天的截止最少还有 72h+，不进位。
EXPIRY_SOON_WINDOW_DAYS = 2
_WELFARE_DEAD_RE = re.compile(r"已领完|已过期|已失效|已结束|名额已满|结束")
# 标题专用窄词表（2026-09-26 调研员事故：#672 标题自带【已结束】却标 ✅——
# 死词此前只查 welfare_status 字段不看标题）。去掉裸"结束"防"周末结束前领"误伤。
_WELFARE_DEAD_TITLE_RE = re.compile(r"已领完|已过期|已失效|已结束|名额已满")
_CLAIM_RE = re.compile(
    r"注册|领取|申领|申请|白嫖|薅|羊毛|限免|限时|先到先得|每日|签到|兑换码|邀请码|"
    r"学生|教育优惠|学生优惠|内测|公测|试用|体验|报名|发放|赠送|送\s*\d|开放|免费|"
    # 2026-10-01 补偿族领取面（实证 #2137：到账=补偿类羊毛的领取动作）
    r"到账|补偿|"
    r"\bfree\b|\bgiveaway\b|100%\s*off|limited\s+time|\bclaim\b|\bredeem\b|sign\s*up|\bregister\b")

# 闸⑤ 大额消费前置硬拒（2026-09-25 用户反馈："一般来说需要我花钱的就不要给我说了"）：
#   先掏几千上万的"羊毛"（返校季购机送耳机/以旧换新类）不是羊毛，是消费引导。
# 2026-10-06 回归补丁：#3016「魔兽世界买 388 元礼包抢先体验」——把"要花的钱"当羊毛价值
#   估了 ¥388 入高价值名单；「礼包/内购/购买 N 元」付费前置形态入闸。
_BIG_SPEND_RE = re.compile(
    r"返校季|以旧换新|购机|分期|预存|MacBook|iPhone\s|iPad|AirPods|教育优惠购|"
    r"礼包|内购|购买\s*\d+\s*元|[填写领取]\s*\d{2,}\s*元礼包")
# 闸⑥ 常青福利移出主榜（2026-09-25 用户反馈："时间已经很长，基本上没用的就不要给我发"）：
#   一直都在的新用户/永久/每日刷新额度没有信息差；但有截止/限时信号的除外。
_EVERGREEN_RE = re.compile(
    r"新用户|注册即送|注册送|首次注册|开通即送|永久免费|长期有效|长期可|"
    r"每天免费|每天\s*\d+\s*万?|每日\s*\d+\s*万?|认证送|认证\s*\d+")
_TIMELIMIT_RE = re.compile(
    r"限时|限免|限量|先到先得|截止|过期|倒计时|仅剩|最后\s*\d+\s*天|24h|\d+\s*天内|今日|本周|周末|国庆|公测|邀测|内测")
# 闸⑦ 非AI消费羊毛整体出榜（2026-09-30 用户拍板，ADR 0010）：视频/音乐会员、
# 外卖/出行/电商券、线下生活羊毛与 AI 羊毛使命无关。刻意**窄品牌词**匹配——
# 「美团 LongCat」「B站灵感」这类 AI 厂商条目含同品牌词但语义是 AI 福利，
# 不得被误拦；语义层的漏网由 wool_judge 判定器兜底（L1），词表只拦高置信形态。
_NON_AI_WOOL_RE = re.compile(
    r"网易云音乐|QQ音乐|酷狗音乐|酷我音乐|爱奇艺|腾讯视频会员|优酷会员|芒果TV"
    r"|哔哩哔哩大会员|B站大会员|外卖红包|饿了么|美团外卖|滴滴|打车券|机票券|酒店券"
    r"|奶茶|星巴克|瑞幸|肯德基|麦当劳|话费充值|视频VIP|音乐VIP")


def _topic_urls(conn) -> dict[int, str]:
    """topic_id → 展示链接（reference_url 优先，缺则取任一来源 raw_item.url）。"""
    urls: dict[int, str] = {}
    for r in conn.execute(
        "SELECT rel.topic_id, ri.url FROM t_topic_source_rel rel "
        "JOIN t_raw_item ri ON ri.id = rel.raw_item_id WHERE ri.url IS NOT NULL"
    ):
        urls.setdefault(int(r[0]), r[1])
    return urls


def _topic_source_names(conn) -> dict[int, list[str]]:
    """topic_id → 供证信源名列表（raw_item.id 升序=先抓到的先列，去重保序）。

    日报按信源分组的依据（2026-09-30 用户标准：「很多论坛今天发了什么，
    就按论坛拿出来」）。无 rel 的话题（手动投喂/ingest）由调用方回退
    discovery_channel 标注。"""
    out: dict[int, list[str]] = {}
    try:
        rows = conn.execute(
            "SELECT rel.topic_id, s.name FROM t_topic_source_rel rel "
            "JOIN t_raw_item ri ON ri.id = rel.raw_item_id "
            "JOIN t_source s ON s.id = ri.source_id "
            "ORDER BY rel.raw_item_id"
        ).fetchall()
    except Exception:
        rows = []
    for r in rows:
        names = out.setdefault(int(r["topic_id"]), [])
        if r["name"] and r["name"] not in names:
            names.append(r["name"])
    return out


def _last_scan_stat(conn) -> dict:
    row = conn.execute(
        "SELECT status, total_sources, success_count, fail_count, new_topics_count, "
        "started_at FROM t_scan_log ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return dict(row) if row else {}


def _parse_iso_expiry(exp) -> "date | None":
    """福利截止字段 → date。字段优先口径（2026-09-28 第八轮）：只认 ISO YYYY-MM-DD。

    写入侧已收口：富化写入口过 welfare_enrich.ensure_iso_expiry 守卫（相对词
    「N天」换算富化日+N 的绝对日期、散文置 NULL），存量由 migrate.backfill_welfare_expiry
    回填——本字段非空即 ISO。渲染期不再对散文做正则猜测：#1285 事故即核验批注
    「领取后1年有效（无全局截止，2026-09-27 官方页核验）」被正则抠出日期，
    全库唯一可兑现条目被误杀进💀区。非 ISO 一律 None（不猜、不误杀）。"""
    if not exp:
        return None
    try:
        return date.fromisoformat(str(exp).strip()[:10])
    except ValueError:
        return None


#: 搜索引擎/导航泛首页主机——只配「去这里搜」，不配当出处（深链不受影响）
_GENERIC_HOME_HOSTS = {
    "google.com", "baidu.com", "bing.com", "duckduckgo.com",
    "sogou.com", "so.com", "yahoo.com",
}


def _is_usable_provenance_url(purl) -> bool:
    """出处 URL 可用性（宪法 §〇.3 出处闸的谓词，2026-09-27 第五轮 TDD）。

    http(s) + 有主机才算 URL；泛首页主机且无有效路径 = 断链出处拒绝；
    同主机深链（x.com/user/status/…、v2ex.com/t/…）与官方产品页照常通过。"""
    u = str(purl or "")
    if not u.startswith(("http://", "https://")):
        return False
    parsed = urllib.parse.urlparse(u)
    host = (parsed.hostname or "").lower().removeprefix("www.")
    if not host:
        return False
    if host in _GENERIC_HOME_HOSTS and (parsed.path or "/") in ("", "/"):
        return False
    return True


# ======================================================================
# 主榜准入倒置（2026-09-28 判决：核验+可执行路径从加分项变成上榜准入）
# 背景：今日榜 180 行中 130 行领取列是裸域名/「ai_search」（72%）、README
# 承诺「每条回答怎么领」却没有一条能直接照做。主榜准入 = 真 howto + 深链；
# 不满足 → 折叠附录区（保留可见但降级）。B 层同闸（见 ledger_pool）。
# ======================================================================

#: 论坛模板句（linux.do 公益推广声明块——纯样板，不含任何领取指令）
_HOWTO_TEMPLATE_RE = re.compile(
    r"^\s*本帖使用社区公益推广|^\s*我申明并遵循社区要求")
#: 图片残渣 token（抓取正文残留）：尺寸 WxH / 体积 KB / UUID 与长 hex 文件名
_HOWTO_RESIDUE_RE = re.compile(
    r"\S*\d+[×xX✕]\d+\S*"                 # Snipaste_..._1920×1026 / image1080×2302
    r"|\b\d+(?:\.\d+)?\s*[KkMm][Bb]\b"    # 173 KB / 6.32 KB
    r"|\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b"   # UUID 文件名
    r"|\b[0-9a-f]{16,}\b",                # 长 hex 哈希文件名
    re.I)
#: howto 行首「领取链接/领取地址/链接/地址」类标签前缀——无指令信息，判定前
#: 先剥掉（标签自带 4 个汉字，不剥就会喂饱 ≥2 汉字兜底、掩护无指令行）
_HOWTO_LABEL_RE = re.compile(
    r"^(?:领取链接|领取地址|领取|链接|地址|报名|入口|直达)\s*[:：]?\s*", re.I)
#: 整行（剥标签后）只是「一枚/一串链接或裸域名」——没有指令文本，用户看到的
#: 领取列＝又一枚 URL，与出处链接重复，不回答「怎么领」。多枚 URL 以空白分隔
#: 同样算：#1224 旁路——多链接行含空格漏过原单 URL 全行匹配，标签汉字又喂饱
#: 兜底，首日出榜即击穿主榜 20 席中 4 席
_HOWTO_URL_ONLY_RE = re.compile(
    r"(?:(?:https?://)?[\w.-]+\.[a-z]{2,}(?::\d+)?(?:/\S*)?/?\s*)+$", re.I)
#: howto 文本中的域名提取（错站率用；末段须为字母 TLD，滤掉 1.2.3 之类版本号）
_HOWTO_DOMAIN_RE = re.compile(r"(?:https?://)?([a-z0-9-]+(?:\.[a-z0-9-]+)+)", re.I)


def _howto_is_real(t: dict) -> bool:
    """主榜准入条件①「真 howto」：领取列必须回答「怎么领」——非裸域名/纯
    链接行、非「ai_search」字样、非图片残渣、非论坛模板句；无 howto 直接
    不合格（领取列只会落到 origin_domain 裸域名兜底，即今日榜 72% 的病灶）。

    ADR 0014 FR-004 口径同源：取值改走 `_display_howto`（judge.how 优先，
    与榜面「领取/说明」列同一字符串）。事故史：本函数曾只读
    welfare_howto，而渲染已吃 judge.how——「量的不是显示的」，实测同库
    可执行率 38%→55% 的系统性低估（research.md R3）。残渣/模板/汉字≥2
    判据逐条保留：换源不放水。"""
    raw = _display_howto(t).strip()
    if not raw:
        return False
    if "ai_search" in raw.lower():
        return False
    line = _HOWTO_RESIDUE_RE.sub(" ", raw.splitlines()[0]).strip()
    if not line:
        return False
    # ADR 0014 FR-005：新闻导语/引流广告形态（与 welfare_enrich.build_howto
    # 同源常量）——错站样本 #232（PANews 导语当 howto）、#664（引流广告）
    import guards
    if guards.HOWTO_NEWS_LEAD_RE.search(line) or guards.HOWTO_AD_RE.search(line):
        return False
    if _HOWTO_TEMPLATE_RE.match(line):   # 首行以模板句开头＝用户看到的只有样板
        return False
    # 剥「领取链接:」类标签前缀再判：剥后整行是纯 URL 集合（一枚或空白分隔
    # 多枚）即拒——多链接行曾靠空格漏过单 URL 全行匹配（#1224 旁路）
    if _HOWTO_URL_ONLY_RE.fullmatch(_HOWTO_LABEL_RE.sub("", line)):
        return False
    # 实质指令兜底：剥残渣后至少 2 个汉字（实测全榜真 howto 均满足；
    # 尺寸/哈希/纯标点残渣行过不了这关）。计数同剥标签——标签自带汉字，
    # 不剔除就会喂饱兜底（#1224 旁路的另一半）
    return len(re.findall(r"[\u4e00-\u9fff]", _HOWTO_LABEL_RE.sub("", line))) >= 2


def _is_deep_link(purl) -> bool:
    """主榜准入条件②「深链」：URL 含路径、非站点根（cloud.siliconflow.cn 这类
    裸首页不算——点进去还得自己找活动页，不算可执行路径）。http(s) 之外一律否。"""
    u = str(purl or "")
    if not u.startswith(("http://", "https://")):
        return False
    return bool(urllib.parse.urlparse(u).path.strip("/"))


def _ledger_admission(t: dict, purl: str) -> bool:
    """主榜准入＝真 howto + 深链（2026-09-28 判决①）。purl 与渲染同源
    （reference_url 优先、缺则源关联 raw_item.url），口径在 ledger_pool 统一算。"""
    return _howto_is_real(t) and _is_deep_link(purl)


def _welfare_mark(t: dict, today: str) -> str:
    """三态标注：💀 已失效 / ✅ 可领（富化确认）/ ⏳ 待确认。"""
    st = str(t.get("welfare_status") or "")
    if st and _WELFARE_DEAD_RE.search(st):
        return "💀"
    # 标题自带死词（【已结束】/已领完…）= 源头宣判，直接沉底（2026-09-26 修复）
    title = f"{t.get('title_zh') or ''} {t.get('title') or ''}"
    if title.strip() and _WELFARE_DEAD_TITLE_RE.search(title):
        return "💀"
    exp_date = _parse_iso_expiry(t.get("welfare_expiry"))
    if exp_date is not None:
        try:
            if exp_date < datetime.strptime(today, "%Y-%m-%d").date():
                return "💀"
        except ValueError:
            pass
    if st == "可领":
        return "✅"
    return "⏳"


def _is_claimable(t: dict) -> bool:
    """正文准入（2026-10-03 用户拍板：正文只收可领取羊毛；验收 §2.1）。

    ✅ 实抓确认领取路径（welfare_status='可领'）——唯一硬指标；
    或 判定器 admit=1 **且** 主榜准入（真 howto + 深链）——未实抓但判定器已
    语义确认「有领取动作」且领取路径可照做，容其进正文但必须标 ⏳。
    无判定条目一律不可领取：L1 失效期宁可空正文，也不端噪声上桌。
    与 _admitted 正交：_admitted 管「够不够格进主榜席」，_claimable 管
    「该不该出现在正文」（附录保留可见 = 信息不失踪）。
    """
    if t.get("_mark") == "💀":
        return False
    if t.get("_mark") == "✅":
        return True
    j = t.get("_judge") or {}
    return bool(j.get("admit")) and bool(t.get("_admitted"))


def _enforce_l1_down(alive: list[dict], appendix: list[dict],
                     ) -> tuple[list[dict], list[dict], int]:
    """L1 判定器全挂日的正文强制收紧（2026-10-06 P1-2，CRIT 分支的执行点）。

    「未实抓确认的条目一律进附录」的承诺此前只靠 _is_claimable 单点兑现；
    本函数是独立第二道执行点：正文只留 ✅ 实抓确认（welfare_status='可领'，
    _mark='✅'），其余全部移入折叠附录。判定停摆日本就该空正文——10-03
    #2557 付费优惠码/#2619 疑问水帖正是「判定缺位 + 无正文分流闸」的错例。
    返回 (正文, 附录, 移入附录条数)。
    """
    body = [t for t in alive if t.get("_mark") == "✅"]
    demoted = [t for t in alive if t.get("_mark") != "✅"]
    return body, demoted + appendix, len(demoted)


def _freshness_ts(t: dict) -> float:
    """created_at → epoch 秒（缺失/解析失败=0.0 最旧）；ISO-Z 串统一时区后可比。"""
    try:
        return datetime.fromisoformat(
            str(t.get("created_at") or "").replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


#: 核验新鲜窗（天，2026-09-28 核验进管线，ADR 0005）：last_verified_at 落在窗内
#: =「已核验且新鲜」。与 welfare_enrich.VERIFY_FRESH_DAYS 同一口径（两处常量
#: 各留一份避免模块环，测试锁定相等，改动须同步）。
_VERIFY_FRESH_DAYS = 7


def _verified_ts(t: dict) -> float:
    """last_verified_at → epoch 秒（缺失/解析失败=0.0，同 _freshness_ts 口径）。"""
    try:
        return datetime.fromisoformat(
            str(t.get("last_verified_at") or "").replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


#: 厂商官方注册域 → 厂商族（2026-10-06 P2 排序直证键；词表底座=entity.WOOL_VENDOR_FAMILY
#: 的族名，domain 维度另立一张表——词头族表管「标题说的是谁」，本表管「出处链接落
#: 在谁的官方域」）。只收「注册域整体=官方产品/活动域」的条目：qq.com/baidu.com/
#: github.com 这类巨头门户域整域映射会把普通新闻/任意仓库链接误当厂商直证
#: （2074 腾讯活动挂在 news.qq.com、任意 GitHub 仓库都不是官方活动页），宁缺勿滥
#: ——漏映射只是没有加分，误映射会抬升论坛噪声。
_VENDOR_DOMAIN_FAMILY = {
    "openai.com": "openai", "chatgpt.com": "openai",
    "anthropic.com": "anthropic", "claude.ai": "anthropic",
    "gemini.google": "google", "deepmind.google": "google", "lab.google": "google",
    "bigmodel.cn": "zhipu", "zhipuai.cn": "zhipu", "chatglm.cn": "zhipu",
    "zhipu.ai": "zhipu",
    "deepseek.com": "deepseek",
    "moonshot.cn": "moonshot", "moonshot.ai": "moonshot", "kimi.com": "moonshot",
    "qwen.ai": "qwen", "aliyun.com": "alibaba", "alibabacloud.com": "alibaba",
    "doubao.com": "doubao", "volcengine.com": "volcengine",
    "x.ai": "xai", "meta.com": "meta", "llama.com": "meta",
    "mistral.ai": "mistral", "cursor.com": "cursor",
    "windsurf.com": "windsurf", "codeium.com": "windsurf",
    "modelscope.cn": "modelscope", "siliconflow.cn": "siliconflow",
    "minimaxi.com": "minimax", "perplexity.ai": "perplexity",
    "openrouter.ai": "openrouter", "groq.com": "groq", "cerebras.ai": "cerebras",
    "nvidia.com": "nvidia", "microsoft.com": "microsoft", "tencent.com": "tencent",
    "cloudflare.com": "cloudflare", "vercel.com": "vercel",
    "huggingface.co": "huggingface", "replicate.com": "replicate",
    "together.ai": "together",
}


def _mapped_vendor_family(v) -> "str | None":
    """URL/域字符串 → 官方域族名；未命中官方域表返回 None。"""
    d = canonical_domain(str(v or ""))
    if not d:
        return None
    return _VENDOR_DOMAIN_FAMILY.get(registrable_domain(d))


def _vendor_direct_evidence(t: dict) -> int:
    """厂商官方域直证（2026-10-06 P2-4）：1=直证，0=无。

    规则（双域同族校验，防搬运站伪造官方出处）：
      - 领取链接 reference_url 命中官方域 = 最强直证（用户实际要去的地方在
        官方域）；origin_domain 也命中时必须**同族**（origin=openai.com +
        reference=anthropic.com 的矛盾组合判 0）。
      - reference_url 未命中官方域一律 0——「origin 填官方域、链接指 v2ex」
        的搬运形态（本轮诊断验收用例 ③）不得凭 origin 抬位。
      - reference_url 缺失/不可解析时 origin 独证可计（出处闸本就要求
        reference，此形态罕见）。
    """
    fo = _mapped_vendor_family(t.get("origin_domain"))
    fr = _mapped_vendor_family(t.get("reference_url"))
    if fr:
        return 1 if (fo is None or fo == fr) else 0
    has_ref = canonical_domain(str(t.get("reference_url") or "")) is not None
    if fo and not has_ref:
        return 1
    return 0


# ======================================================================
# 错站规则（2026-10-06 日报价值轮修复 A）：条目标题/判定/领取说明提到官方域
# （厂商族），而领取链接落在第三方站（线报站/聚合站/个人博客）＝错站——
# 该条退出置顶/动手席，强制 ⏳ + 「入口待补链」；不杀条目不删数据（附录保留
# 可见，补到官方链路后自动回正榜）。真库错例：2081（智谱 3 亿 token，
# reference=3520.net 线报站）、2073（xmsumi.com 聚合站）、2072（qingyuntop.ai
# 个人博客）；官方域直证对照 2084/2087/2335/2085/1420/1428（reference 均在
# 官方域，不受影响）。
# ======================================================================

#: 已知搬运/聚合载体域（真库三错例的注册域；新载体凭真库错例扩充，不预判）。
#: 与 discovery.MIRROR_DOMAINS（返佣镜像/中转，条目第零闸杀）分工：这里只
#: 降权标注不杀条目——载体上的羊毛本身常是真的（test_domain_killlist 锁定该分工）。
_WRONG_SITE_CARRIER_DOMAINS = {"3520.net", "xmsumi.com", "qingyuntop.ai"}


def _mentioned_official_domain_fams(t: dict) -> set[str]:
    """条目文本里**官方域字面量**命中的厂商族（如 bigmodel.cn/claude.ai 写在
    标题/摘要/领取说明/判定四要素里）。

    只认域字面量、不认产品词（智谱/DeepSeek 作模型名不算）——产品词族会把
    「他厂商模型挂在官方合作页」的条目误判错站（真库 #228 scnet.cn 超算官方页、
    #179 zed.dev 官方实测误伤，收窄时剔除）。域扫描复用 _HOWTO_DOMAIN_RE，
    族映射复用 _mapped_vendor_family（与 _vendor_direct_evidence 同一张表）。"""
    j = t.get("_judge") or {}
    text = " ".join(str(t.get(k) or "") for k in (
        "title", "title_zh", "summary", "welfare_howto", "platform_command",
        j.get("what"), j.get("how"), j.get("reason")))
    out: set[str] = set()
    for m in _HOWTO_DOMAIN_RE.findall(text):
        fam = _mapped_vendor_family(m)
        if fam:
            out.add(fam)
    return out


def _wrong_site(t: dict, urls: dict[int, str] | None = None) -> str | None:
    """错站判定：返回标注用的厂商族说明，None=正常。

    两路触发（均有真库错例背书，证据见类注释）：
      ① 文本提到官方域字面量（族 F）而有效链接（reference_url 优先、缺则
        源关联 raw_item.url，与渲染/出处闸同源）不落在任何官方域——2081 型
        （标题/howto 写着 bigmodel.cn，链接却指 3520.net）；
      ② 有效链接注册域落在已知载体域——2073/2072 型。
    reference 缺失/非 http 不判（出处闸另有强制 ⏳ 处置）；链接本身在官方域
    （哪怕交叉族）不判——出处是官方页就不叫错站。"""
    purl = str(t.get("reference_url") or (urls or {}).get(t["id"]) or "")
    if not purl.startswith(("http://", "https://")):
        return None
    fams = _mentioned_official_domain_fams(t)
    reg = registrable_domain(canonical_domain(purl) or "")
    if reg in _WRONG_SITE_CARRIER_DOMAINS:
        return "、".join(sorted(fams)) if fams else "厂商未明"
    if fams and _mapped_vendor_family(purl) is None:
        return "、".join(sorted(fams))
    return None


def _seat_worthy(t: dict) -> bool:
    """置顶/动手席准入（2026-10-06 修复 A 加错站闸）：可领取 + 主榜准入 +
    非错站。错站条目退附录保留可见（信息不失踪），补到官方链路（enrich-welfare
    /核验回填 reference_url）后下次渲染自动回席。"""
    return bool(t.get("_claimable") and t.get("_admitted")
                and not t.get("_wrong_site"))


# —— 门槛尾注（2026-10-06 修复 E，最小实现=正则族+条目尾注）——
# 受众门槛三字段：限美加 / 需付费前提 / 需公司实体或参赛。防膨胀纪律：
# 词族收窄见各注释；真库全量条目命中清单已附证据（38/2796≈1.36%，
# 族分布：参赛 34/限美加 3/付费 1——复核员全库复算口径，验收 E）。
_ELIGIBILITY_TAGS: tuple[tuple[str, "re.Pattern[str]"], ...] = (
    # 限美加：只收「美加/美国/加拿大+学生·用户」与「限/仅限」限定形态——
    # 裸「美国」不收（新闻「美国政府」会误标）。真库锚：2085「美加大学生」、
    # 2086「限美国大学生」。
    ("限美加", re.compile(
        r"美加|美国(?:大学生|学生|用户)|加拿大学生|加拿大大学生"
        r"|仅限(?:美国|加拿大|北美)|限美国|北美大学生", re.I)),
    # 需付费前提：只认「需/已有 + 付费·订阅·Pro/Max/Plus」与「Pro/Max 领/用户可领」
    # 方向；裸「付费用户」不收（#2072「已付费用户权益自动顺延」、#231「付费用户
    # 也可领」实测误伤）；「无需付费」以 (?<![无不免]) 排除（#1418 实测误伤）；
    # 厂商标记前加 lookbehind 防「Qwen3.8-Max」类模型名命中（#231 实测）。
    ("需付费前提", re.compile(
        r"(?<![无不免])需[^，。；、\n]{0,8}(?:Pro|Max|Plus|付费|订阅)"
        r"|已有\s*(?:Pro|Max|Plus|付费|订阅)"
        r"|(?<![A-Za-z0-9.-])(?:Pro|Max|Plus)\s*/\s*(?:Pro|Max|Plus)"
        r"\s*(?:用户|会员)?\s*(?:可领|专属|限定|专享|领)"
        r"|(?<![A-Za-z0-9.-])(?:Pro|Max|Plus)\s*(?:用户|会员|订阅|计划)"
        r"\s*(?:可领|领取|专属|限定|专享)"
        r"|(?<![A-Za-z0-9.-])(?:Pro|Max|Plus)(?:用户|计划|订阅)?领", re.I)),
    # 需公司实体或参赛：赛事族 + 公司实体族。「企业认证」不收——#156/#176 实测
    # 「个人认证 20 万/企业认证 100 万」双轨并存，标实体门槛误导；startups 只认
    # 复数（#1420「for Startups」锚；单数 startup 是新闻/仓库名噪声）。
    ("需公司实体或参赛", re.compile(
        r"参赛|挑战杯|黑客松|[Hh]ackathon|大赛|公司实体"
        r"|企业(?:用户|账号|邮箱)|初创(?:公司|团队)|[Ss]tartups\b")),
)


def _eligibility_tags(t: dict) -> list[str]:
    """门槛尾注（修复 E）：标题+摘要前 150 字命中正则族即标注（spec 口径：
    渲染层从标题/摘要推导）。返回形如 ['限美加', '需付费前提']。"""
    text = " ".join(str(t.get(k) or "") for k in ("title", "title_zh"))
    text += " " + str(t.get("summary") or "")[:150]
    return [name for name, rx in _ELIGIBILITY_TAGS if rx.search(text)]


def _entry_footnotes(t: dict) -> str:
    """条目尾注统一拼装（修复 A「入口待补链」+ 修复 E 门槛族），供榜行/置顶位
    附加。无尾注返回空串。"""
    bits: list[str] = []
    if t.get("_wrong_site"):
        bits.append("入口待补链")
    bits.extend(_eligibility_tags(t))
    return "〔" + "·".join(bits) + "〕" if bits else ""


def _ledger_sort_key(t: dict, now: "datetime | None" = None):
    # ADR 0004（2026-09-28 判决）：est_value 退出排序——标题正则估值是标题 max 数
    # 的投影、无真值校准，奖池/返利帖天然占优（「标题数字越大排名越高」事故）。
    # ¥ 只作展示字段（渲染保留「估」标注）。明示面值键因库中暂无该字段而跳过
    # （见 ADR 0004 决策①）。
    # ADR 0005（2026-09-28 核验进管线）：源层级之后加核验权重——真值核验是语义
    # 最后防线（ADR 0003①）：已核验且新鲜(0) > 已核验但超窗(1) > 未核验(2)，
    # 同级内核验越新越前；超窗核验仍先于未核验（查证过一次的条目保留历史可信度）。
    # ADR 0010（2026-09-30 换尺）：核验 vkey 语义=页面可达已被当日榜证伪
    # （置顶 3 全是「可达噪声」），降级到截止之后；四要素完整度（判定器产物
    # {what/how/amount/deadline}）升为第一内容键——「值得动手」由四要素说话。
    # 无判定条目 completeness=0 排判定齐全条目之后（判定随逐轮覆盖爬坡）。
    tier_rank = 0 if t.get("_tier") == "A" else 1
    # 2026-10-06 P2-4 厂商官方域直证：前移一档（A 档内置顶段、B 升入 A 段）——
    # 判定恢复后官方活动条目仍可能与论坛转述同权，出处落在官方域的条目证据
    # 更硬。只动排序不动准入；09-30 批（2084 claude.ai / 2085
    # developers.openai.com / 2086 chatgpt.com / 2087 gemini.google / 2335
    # anthropic.com / 2336 developers.openai.com）为回归集。
    if _vendor_direct_evidence(t):
        tier_rank -= 1
    vts = _verified_ts(t)
    now_ts = (now or datetime.now(timezone.utc)).timestamp()
    if vts <= 0:
        vkey = (2, 0)                         # 未核验
    elif now_ts - vts <= _VERIFY_FRESH_DAYS * 86400:
        vkey = (0, -vts)                      # 已核验且新鲜：核验越新越前
    else:
        vkey = (1, -vts)                      # 已核验但超窗
    exp_date = _parse_iso_expiry(t.get("welfare_expiry"))
    if exp_date is not None:
        exp_key = (0, exp_date.toordinal())   # 有明确截止：日期越近越前
    else:
        exp_key = (1, 0)                      # 无截止/非 ISO（不猜，存量已回填）排其后
    import wool_judge
    n_elements = wool_judge.completeness(t.get("_judge"))
    return (tier_rank, -n_elements, exp_key, vkey, -_freshness_ts(t))


# —— 榜头四指标（2026-09-28 判决③④：每次生成计算+渲染，低劣即 WARN）——

#: 阈值依据（2026-09-28 活库 204 条存活实测：可执行 23%、核验 3.9%、重复 2.0%、
#: 错站 66.7%——WARN 今天就应当响，响即是本判决要的诚实）：
#: - 可执行率 <0.30 告警：README 承诺「每条回答怎么领」；主榜准入后主榜全量
#:   可执行，全榜存量 30% 是富化补链近期可达的最低兑现线，再低=入库速度跑赢补链。
#: - 核验率 <0.10 告警：核验配额 12 条/日（ADR 0005），两百条量级的榜 1-2 周
#:   稳态应过 10%；再低说明核验步停摆或配额名存实亡。
#: - 重复率 >0.05 告警（反向指标，超阈即告警）：归一化标题重复超 5%＝去重/归并
#:   失效；今日 2.0% 为正常水位。
#: - 错站率 >0.30 告警（反向指标）：howto 指向域名与出处域名不一致超三成＝
#:   领取路径与出处大面积脱节（跨站转载/漏填链接）。
_METRIC_WARN = {"executable_min": 0.30, "verified_min": 0.10,
                "duplicate_max": 0.05, "wrong_site_max": 0.30}


def _dup_title_key(t: dict) -> str:
    r"""归一化标题（小写、去符号/空白；\w 含 CJK，只剥标点）——重复率用。"""
    return re.sub(r"[\W_]+", "", str(t.get("title_zh") or t.get("title") or "")).lower()


def _display_howto(t: dict) -> str:
    """榜面「领取/说明」统一展示源（ADR 0010 四要素反哺，2026-09-30 落地）：
    判定器抽取的干净路径（how，≤40 字、语义判定时所见即所得）优先于富化正文
    碎片——脏 howto（无关图链/平台介绍/广告残留）是错站率 WARN 的主根因；
    渲染与错站率指标共用本函数，保证「量的就是展示的」。无判定回退旧链路。"""
    j = t.get("_judge") or {}
    return (str(j.get("how") or "").strip()
            or str(t.get("welfare_howto") or t.get("platform_command") or ""))


def ledger_metrics(alive: list[dict], urls: dict[int, str]) -> dict:
    """榜头四指标（分母=全量存活条目，💀 不计）：
    可执行率（真 howto+深链占比）/ 核验率（last_verified_at 非空占比）/
    重复率（归一化标题出现 >1 次的条目占比）/ 错站率（howto 提得出域名且出处
    有主机的可比条目中，二者不同源占比——无可比对项的条目不误导，不入分母）。
    仅统计已过 ledger_pool 的条目（_admitted 须已算好）。"""
    total = len(alive)

    def _rate(n: int, d: int) -> float:
        return (n / d) if d else 0.0

    exec_n = sum(1 for t in alive if t.get("_admitted"))
    ver_n = sum(1 for t in alive if str(t.get("last_verified_at") or "").strip())
    cnt: dict[str, int] = {}
    for t in alive:
        k = _dup_title_key(t)
        if k:
            cnt[k] = cnt.get(k, 0) + 1
    dup_n = sum(c for c in cnt.values() if c > 1)
    cmp_n = wrong_n = 0
    for t in alive:
        howto = _display_howto(t)
        doms = {m.lower().removeprefix("www.") for m in _HOWTO_DOMAIN_RE.findall(howto)
                if m.rstrip(".").split(".")[-1].isalpha()}
        u = str(t.get("reference_url") or urls.get(t["id"]) or "")
        host = (urllib.parse.urlparse(u).hostname or "").lower().removeprefix("www.")
        if not doms or not host:
            continue
        cmp_n += 1
        if host not in doms:
            wrong_n += 1
    return {"total": total,
            "executable_n": exec_n, "executable_rate": _rate(exec_n, total),
            "verified_n": ver_n, "verified_rate": _rate(ver_n, total),
            "duplicate_n": dup_n, "duplicate_rate": _rate(dup_n, total),
            "wrong_site_n": wrong_n, "wrong_site_cmp": cmp_n,
            "wrong_site_rate": _rate(wrong_n, cmp_n)}


def metric_warns(m: dict) -> list[str]:
    """四指标阈值告警：可执行率/核验率低于阈值、重复率/错站率高于阈值即 WARN
    （后两者「高」才坏，「低于合理阈值」对它们取反方向）。空榜不告警
    （留白另有 doctor「24h 无榜」CRIT 兜底）。"""
    if not m.get("total"):
        return []
    out = []
    if m["executable_rate"] < _METRIC_WARN["executable_min"]:
        out.append(f"可执行率 {m['executable_rate']:.0%}＜阈值 {_METRIC_WARN['executable_min']:.0%}")
    if m["verified_rate"] < _METRIC_WARN["verified_min"]:
        out.append(f"核验率 {m['verified_rate']:.0%}＜阈值 {_METRIC_WARN['verified_min']:.0%}")
    if m["duplicate_rate"] > _METRIC_WARN["duplicate_max"]:
        out.append(f"重复率 {m['duplicate_rate']:.0%}＞阈值 {_METRIC_WARN['duplicate_max']:.0%}")
    if m["wrong_site_rate"] > _METRIC_WARN["wrong_site_max"]:
        out.append(f"错站率 {m['wrong_site_rate']:.0%}＞阈值 {_METRIC_WARN['wrong_site_max']:.0%}")
    return out


def _metrics_line(m: dict) -> str:
    """榜头四指标渲染行（判定③：每次生成计算+渲染；ⓘ 错站率分母=可比条目）。"""
    warns = metric_warns(m)
    rates = (f"可执行率 {m['executable_rate']:.0%}（{m['executable_n']}/{m['total']}）"
             f" · 核验率 {m['verified_rate']:.0%}（{m['verified_n']}/{m['total']}）"
             f" · 重复率 {m['duplicate_rate']:.0%}（{m['duplicate_n']}/{m['total']}）"
             f" · 错站率 {m['wrong_site_rate']:.0%}（{m['wrong_site_n']}/{m['wrong_site_cmp']}）")
    tail = "⚠️ WARN：" + "、".join(warns) if warns else "✅ 四指标达标"
    return f"> 🧾 榜单质量：{rates} —— {tail}"


def _cell(text, n: int = 52) -> str:
    out = str(text or "").replace("|", "／").replace("\n", " ").strip()
    return out[:n] + "…" if len(out) > n else out


def _fmt_est(ev) -> str:
    """¥ 估值渲染：小值不被 :.0f 抹成「估¥0」（2026-09-30 真集成修复）。

    锚口径 ¥0.1/1M token 是合法估值，显示必须保留有效数字：
    ≥100 取整；≥10 一位小数；<10 两位小数（后两档剥尾零）。
    """
    try:
        v = float(ev)
    except (TypeError, ValueError):
        return "—"
    if v >= 100:
        return f"估¥{v:.0f}"
    s = f"{v:.1f}" if v >= 10 else f"{v:.2f}"
    return "估¥" + s.rstrip("0").rstrip(".")


#: 无锚可算的显示文案（验收 §1.4）：est 与判定器 amount 同时为空时用它，
#: 不再输出裸「—」——裸横杠分不清「没估」和「估不出来」。
_NO_ANCHOR_CELL = "—（无锚可算）"


def _verdict_for(ev: float) -> str:
    """人话结论：查 VERDICT_TIERS 取第一个 ev < 阈值档。"""
    for thr, label in VERDICT_TIERS:
        if ev < thr:
            return label
    return VERDICT_TIERS[-1][1]


def _fmt_est_cell(t: dict) -> str:
    """价值列的**唯一**渲染入口（2026-10-03 验收 §1.1/§1.4）。

    四条路径，读者不用追问就能回答「这个数怎么算的、所以值不值」：
      一 token 折算有算式：估¥0.5（500万 token × ¥0.1/百万）· 顺手领，别指望值钱
      二 纯现金面值：      估¥300（面值，非 token 折算）· 值一顿饭
      三 判定器 amount 兜底：6000万Tokens（原文量化权益，非 ¥ 折算）
      四 两处皆空：        —（无锚可算）
    数量与锚价都来自 value_est（唯一真相），本函数不硬编码任何 ¥ 数值。
    """
    j = t.get("_judge") or {}
    ev = None
    if t.get("est_value_cny") is not None:
        try:
            ev = float(t["est_value_cny"])
        except (TypeError, ValueError):
            ev = None
    if ev is not None:
        text = " ".join(str(x) for x in (
            t.get("title_zh"), t.get("title"), t.get("farm_tags"),
            t.get("ai_vendor_welfare_type")) if x)
        bd = value_est.token_breakdown(text)
        if bd:
            _val, qty = bd
            price = value_est.anchor_info()[0]
            return f"{_fmt_est(ev)}（{qty} × ¥{price:g}/百万）· {_verdict_for(ev)}"
        return f"{_fmt_est(ev)}（面值，非 token 折算）· {_verdict_for(ev)}"
    amt = _cell(j.get("amount") or "", 18)
    if amt:
        return f"{amt}（原文量化权益，非 ¥ 折算）"
    return _NO_ANCHOR_CELL


def _render_ledger(date_str: str, top: list[dict], main: list[dict], dead: list[dict],
                   hidden_alive: int, n_reject: int, urls: dict[int, str],
                   scan_stat: dict, n_bigspend: int = 0, n_evergreen: int = 0,
                   n_unsourced: int = 0, appendix: list[dict] | None = None,
                   metrics: dict | None = None, n_lowvalue: int = 0,
                   n_nonai: int = 0, n_judge_out: int = 0,
                   stream: list[dict] | None = None,
                   merged_dups: list[dict] | None = None) -> list[str]:
    try:
        import value_est
        price, as_of = value_est.anchor_info()
        if price is None:
            anchor_note = ("💰 ⚠️ 估值锚缺失/损坏（references/value_anchor.json）——"
                           "本榜金额一律「无锚可算」，请先修复锚文件再信任何 ¥。")
        else:
            anchor_note = f"💰 估值锚：¥{price:g}/1M tokens（{as_of} 校准，唯一落点 references/value_anchor.json）；所有 ¥ 均为估算，不是报价。"
    except Exception:
        anchor_note = "💰 所有 ¥ 均为粗略估算，不是报价。"
    try:
        import act_inbox
        receipt_line = act_inbox.RECEIPT_LINE
    except Exception:
        receipt_line = ("> ✍️ 回执四态：✅成功 · ❌失败 · 🚫不适用 · 👀仅触达 —— "
                        "data/inbox/act_<日期>.txt 行首加一个符号即记账。")
    lines = [
        f"# 🐑 AI 羊毛总榜（累计全景）· {date_str}",
        "",
        "> 🎯 **最值得的已置顶；下面全量列举当前仍可薅的所有羊毛，四要素齐 > 截止近 > 已核验（排序口径见 ADR 0010/0004，¥ 估值仅展示不排序）。**",
        "> 📌 口径（2026-09-25 定稿）：**当前仍可薅的全景**——活动没过期就一直上榜，🆕=今天新上榜。"
        "每条标注 ✅可领（富化确认）/ ⏳待确认（关键词候选，富化前别全信）/ 💀已失效。",
        f"> {anchor_note}",
        f"> {value_est.anchor_correction_note()}",
        "> 🚫 两不收（2026-09-25 你定的）：要先花钱的（返校季购机类）不收；一直都在的常青福利"
        "（新用户/永久/每日额度）不收——白给的、新出的、快过期的才叫羊毛。",
        "> 🛡 风险类（代充/卖号/出入金/灰产）与游戏/课程蹭词硬拒不进榜。看完榜请用文末模板反馈（同源连续 3 次负反馈自动冷却）。",
        receipt_line,
        "",
    ]
    if metrics is not None:
        lines.insert(4, _metrics_line(metrics))   # 榜头四指标紧跟口径声明（判决③）
    if merged_dups:
        merge_lines = [f"> 🔁 同优惠合并 {len(merged_dups)} 处"
                       f"（同一羊毛的多源复读只占一坑，信息不失踪）："]
        for d in merged_dups[:8]:
            merge_lines.append(f"- #{d['id']} {_cell(d.get('title_zh') or d.get('title') or '', 40)}"
                               f" → 并入 #{d.get('_merged_into')}"
                               f"（{_cell(d.get('_merged_into_title') or '', 30)}）")
        if len(merged_dups) > 8:
            merge_lines.append(f"- …等 {len(merged_dups)} 处")
        lines.insert(5, "")
        for _i, _l in enumerate(merge_lines):
            lines.insert(6 + _i, _l)
    appendix = appendix if appendix is not None else []

    def _row(t: dict) -> str:
        url = t.get("reference_url") or urls.get(t["id"]) or ""
        if not str(url).startswith("http"):
            url = ""
        name = t.get("title_zh") or t.get("title") or ""
        mark = t["_mark"] + ("🆕" if t["_is_new"] else "")
        title_cell = f"[{_cell(name, 56)}]({url})" if url else _cell(name, 56)
        wt = t.get("ai_vendor_welfare_type") or ("候选" if t.get("_tier") == "B" else "—")
        j = t.get("_judge") or {}
        # 价值/截止列四要素反哺：est 缺失时展示判定器抽取的量化权益（如「6000万Tokens」）；
        # welfare_expiry 缺失时用判定 deadline（仅原文明确给出的，禁止猜测口径）
        # 价值单元格统一走 _fmt_est_cell（算式 + 人话结论，验收 §1.1）。
        ev = _fmt_est_cell(t)
        exp = (str(t.get("welfare_expiry") or "").strip()[:10]
               or str(j.get("deadline") or "").strip()[:10] or "—")
        howto = _display_howto(t)
        howto_cell = _cell(howto.splitlines()[0], 44) if howto else _cell(t.get("origin_domain") or "", 20)
        # 条目尾注（2026-10-06 修复 A/E）：错站「入口待补链」+ 门槛族，附在说明列尾
        note = _entry_footnotes(t)
        if note:
            howto_cell = _cell(howto_cell + note, 44 + len(note))
        return f"| {mark} | #{t['id']} {title_cell} | {wt} | {ev} | {exp} | {howto_cell} |"

    # 标题诚实（2026-10-06 修复 C）：「先领这 N 个」按实际条数渲染——
    # 写 3 实际 1 的错例（2026-10-06 日报）不得再发生；0 条走留白诚实口径。
    lines.append(f"## 🔥 今天先领这 {len(top)} 个")
    lines.append("")
    if not top:
        lines.append("> 🈳 **今日留白**：当前没有任何过闸羊毛——不是没列，是全网勘探就这么多。看底部勘探量。")
    else:
        for i, t in enumerate(top, 1):
            url = t.get("reference_url") or urls.get(t["id"]) or ""
            if not str(url).startswith("http"):
                url = ""
            name = t.get("title_zh") or t.get("title") or ""
            bits = []
            # 价值位统一走 _fmt_est_cell（算式 + 人话结论）。无锚可算的占位不进摘要
            # 行——摘要行没有「价值」列可填，挂了只会变成「 — —（无锚可算）」的噪声。
            _cell_ev = _fmt_est_cell(t)
            if _cell_ev != _NO_ANCHOR_CELL:
                bits.append(_cell_ev)
            exp = (str(t.get("welfare_expiry") or "").strip()[:10]
                   or str((t.get("_judge") or {}).get("deadline") or "").strip()[:10])
            if exp and exp != "9999":
                bits.append(f"截止 {exp}")
            note = _entry_footnotes(t)   # 置顶位同样带 A/E 尾注（错站/门槛）
            if note:
                bits.append(note.strip("〔〕"))
            head = _display_howto(t).splitlines()
            line = f"{i}. **#{t['id']} {_cell(name, 60)}**"
            if url:
                line = f"{i}. **#{t['id']}** [{_cell(name, 58)}]({url})"
            if bits:
                line += " — " + " · ".join(bits)
            lines.append(line)
            if head:
                lines.append(f"   领取：{_cell(head[0], 90)}")
            # act 破零（2026-09-29 P0 断链②）：旧提示把 topic id 当 --did 的序号传，
            # 照跑必报「序号超界」。did N 的 N=主榜行号；置顶 i 即主榜第 i 行。
            lines.append(f"   薅到了？`python scripts/radar.py did {i}`（主榜第 {i} 行，act=唯一硬指标）")
    lines.append("")

    # 主榜=真 howto+深链准入（判决①），≤LEDGER_MAIN_CAP 条；其余折叠附录（判决②）
    lines.append(f"## 📜 主榜（{len(main)} 条，真 howto+深链准入 ≤{LEDGER_MAIN_CAP}；四要素齐 > 截止近 > 已核验，ADR 0010）")
    lines.append("")
    if main:
        lines.append("| 状态 | 羊毛 | 类型 | 价值 | 截止 | 领取/说明 |")
        lines.append("|---|---|---|---|---|---|")
        for t in main:
            lines.append(_row(t))
    else:
        lines.append("（今日无条目达到主榜准入——全在附录，别慌，都在下面）")
    if n_unsourced:
        lines.append(f"")
        lines.append(f"（⚠️ 全榜 {n_unsourced} 条 A 层无出处（无链接且无来源关联）：已强制 ⏳ 待确认——"
                     "补出处靠 enrich-welfare 富化或确认源关联）")
    if hidden_alive:
        lines.append(f"")
        lines.append(f"（另有 {hidden_alive} 条未富化候选被截断——跑 `enrich-welfare` 富化后进正榜）")
    lines.append("")

    if appendix:
        lines.append(f"## 📎 附录（{len(appendix)} 条，未达准入/超席/未实抓确认——默认折叠）")
        lines.append("")
        lines.append("<details>")
        lines.append(f"<summary>▶ 展开查看 {len(appendix)} 条（⏳ 待确认 / 闲聊 / 资讯 / 未实抓）</summary>")
        lines.append("")
        lines.append("| 状态 | 羊毛 | 类型 | 价值 | 截止 | 领取/说明 |")
        lines.append("|---|---|---|---|---|---|")
        for t in appendix:
            lines.append(_row(t))
        lines.append("")
        lines.append("</details>")
        lines.append("")

    lines.append(f"## 💀 已失效/已领完（{len(dead)} 条）")
    lines.append("")
    if dead:
        for t in dead[:15]:
            name = t.get("title_zh") or t.get("title") or ""
            lines.append(f"- #{t['id']} {_cell(name, 56)}（{t.get('welfare_status') or '已过期'}）")
        if len(dead) > 15:
            lines.append(f"- …等 {len(dead)} 条")
    else:
        lines.append("（无）")
    lines.append("")

    ok = scan_stat.get("success_count")
    tot = scan_stat.get("total_sources")
    started = str(scan_stat.get("started_at") or "")[:16]
    n_alive = len(main) + len(appendix)
    n_new = sum(1 for t in main + appendix if t["_is_new"])
    stream = stream or []
    if stream:
        lines.append(f"## 🌊 今日新出现（{len(stream)} 条未入选——抓到了但没推给你）")
        lines.append("")
        lines.append("> 推荐位宁缺毋滥；但信息不失踪——下面是今天出现过、被闸门/判定器按「常见、时效差或非羊毛」拦下的全量流，"
                     "扫一眼有没有你想要的。想要哪条：`radar.py feedback <#id> --value useful` 反馈拉回 + 补判定。")
        lines.append("")
        lines.append("<details>")
        lines.append(f"<summary>▶ 今日全量流（{len(stream)} 条被拦——信息不失踪，展开查看）</summary>")
        lines.append("")
        for s in stream[:80]:
            lines.append(f"- #{s['id']} {_cell(s.get('title') or '', 52)} — {s['label']}")
        if len(stream) > 80:
            lines.append(f"- …等 {len(stream)} 条")
        lines.append("")
        lines.append("</details>")
        lines.append("")
    lines.append("---")
    lines.append("")
    # 自主发现（真集成 2026-09-30）：榜上来自搜索层（frontier/ai_search）的存活
    # 条数——勘探量语义的组成部分，让"雷达自己找食"的产出可见可查。
    n_auto = sum(1 for t in (top + main + appendix)
                 if t.get("discovery_channel") == "ai_search")
    lines.append(
        f"> 📊 **勘探量**：最近扫描 {started}Z · 成功 {ok}/{tot} 源 · 新入库 "
        f"{scan_stat.get('new_topics_count', 0)} 条 · 榜单：可领/待确认 {n_alive}"
        f"（主榜 {len(main)} · 附录 {len(appendix)} · 🆕 {n_new}）· 失效 {len(dead)} · 闸门挡掉 {n_reject} 条噪声/风险"
        f" · 已隐：常青 {n_evergreen} · 需先消费 {n_bigspend}（白给的才上榜）· 低价值 {n_lowvalue}"
        f" · 判定器拒 {n_judge_out}（ADR 0010）· 非AI {n_nonai}"
        f" · **自主发现 {n_auto}**（搜索层战果，doctor 搜索层审计同步核数）")
    lines.append("")
    lines.append("> 📮 **反馈模板**（看完榜顺手记一笔，产品只靠这个变准；act=真实薅到，是唯一硬指标）：")
    lines.append("> ```")
    for i, t in enumerate(top, 1):
        name = t.get("title_zh") or t.get("title") or ""
        lines.append(f"> python scripts/radar.py did {i}   # 置顶{i} #{t['id']} {_cell(name, 22)} 真实薅到了")
    lines.append("> python scripts/radar.py feedback <#id> --value useful   # 有用")
    lines.append("> python scripts/radar.py feedback <#id> --value noise    # 不是羊毛")
    lines.append("> python scripts/radar.py feedback <#id> --value 已失效  # 路径失效")
    lines.append("> python scripts/feedback_chat.py \"#3 赞 #7 拒\"   # 聊天式一把喂（推荐）")
    lines.append("> python scripts/radar.py act-inbox   # 或直接编辑 data/inbox/act_今日.txt：行首标 ✅成功 / ❌失败 / 🚫不适用 / 👀仅触达 / 💾收藏")
    lines.append("> ```")
    lines.append("> （`did N` 的 N=主榜自上而下第 N 行；动作收件箱 `data/inbox/act_今日.txt` "
                 "装的是**当日 act 行序**——日报有货时即日报表行序，日报空日则自动回落到本主榜）")
    lines.append("> ⚠️ 注意 `#N` 是 topic_id、`did N` 是行号，两套编号不可混用："
                 "上面的 `feedback_chat.py \"#3 赞\"` 里的 3 是 topic_id，"
                 "不是置顶第 3 条。照抄前请确认该 topic_id 真实存在。）")
    return lines


def ledger_pool(topics: list[dict], urls: dict[int, str], date_str: str,
                ledger_seen: set[str] | None = None) -> tuple[list[dict], dict]:
    """榜单池构建（2026-09-28 核验进管线时从 generate_ledger 抽出：核验步取
    同池同闸同序的存活头部，保证「核验的就是榜上看到的」）。

    纯度闸（口径剔除/非AI工具限免/身份噪声/风险/水帖）→ A/B 分层 → 三态标注
    （💀/✅/⏳）→ 主榜准入（真 howto+深链，A/B 同闸，2026-09-28 判决①）→
    A 层出处闸（无出处强制 ⏳）。返回 (pool, stats)；stats 含
    reject/bigspend/evergreen/unsourced 计数（generate_ledger 渲染脚注用），
    条目挂 _mark/_is_new/_admitted（主榜/附录分流用）。
    ledger_seen 仅 🆕 标记用，核验步等旁路调用传 None 即不标 🆕。"""
    pool: list[dict] = []      # 过羊毛纯度闸的全量羊毛
    stream: list[dict] = []    # 2026-09-30 用户拍板：未入选条目不失踪——今日全量流
    n_reject = 0
    n_bigspend = 0
    n_evergreen = 0
    n_lowvalue = 0
    n_nonai = 0
    n_judge_out = 0
    for t in topics:
        title = str(t.get("title") or "")
        rs = _gate_reject(t) or _main_news_reject(t)
        if rs:
            n_reject += 1
            stream.append({"id": t["id"], "title": title, "created_at": t.get("created_at"),
                           "label": f"闸门拒：{str(rs)[:30]}"})
            continue
        if not _has_chinese(t):
            stream.append({"id": t["id"], "title": title, "created_at": t.get("created_at"),
                           "label": "未译（海外内容中文交付铁律）"})
            continue
        # ADR 0010 L1（2026-09-30）：判定器拒 = 非羊毛/不合规——主榜/附录移除；
        # 2026-09-30 用户追加判决：信息不失踪，进「今日新出现」流（推荐位宁缺毋滥，
        # 但用户要能扫到今天出现过什么）。
        # 2026-10-06 修复 D：无理由拒绝禁止再渲染成「未给出理由」——历史落库的
        # NULL reason 行与新判定（wool_judge.NO_REASON_FALLBACK 落库默认理由）
        # 统一回落同一句规则级默认理由，诚实说明是 LLM 侧缺位而非真有拒因。
        import wool_judge
        jv = t.get("_judge")
        if jv is not None and not jv.get("admit"):
            n_judge_out += 1
            stream.append({"id": t["id"], "title": title, "created_at": t.get("created_at"),
                           "label": f"判定器拒：{(jv.get('reason') or wool_judge.NO_REASON_FALLBACK)[:30]}"})
            continue
        # ADR 0010 闸⑦：非AI消费羊毛整体出榜（窄品牌词，语义漏网归判定器）
        if _NON_AI_WOOL_RE.search(title):
            n_nonai += 1
            stream.append({"id": t["id"], "title": title, "created_at": t.get("created_at"),
                           "label": "非 AI 消费羊毛（2026-09-30 整体出榜）"})
            continue
        if _BIG_SPEND_RE.search(title):
            n_bigspend += 1
            stream.append({"id": t["id"], "title": title, "created_at": t.get("created_at"),
                           "label": "需先消费（大额补贴/购机类）"})
            continue
        if (_EVERGREEN_RE.search(title)
                and not _TIMELIMIT_RE.search(title)
                and not t.get("welfare_expiry")):
            n_evergreen += 1
            stream.append({"id": t["id"], "title": title, "created_at": t.get("created_at"),
                           "label": "常青（永久/每日额度，无信息差）"})
            continue
        # 2026-09-30 用户拍板（MIN_WOOL_VALUE_CNY）：估出来不值最低线（500万token
        # ≈¥0.5 一类）不入池；est 缺失（None）= 没法估，不受此线管辖。
        ev = t.get("est_value_cny")
        if ev is not None and ev < MIN_WOOL_VALUE_CNY:
            n_lowvalue += 1
            stream.append({"id": t["id"], "title": title, "created_at": t.get("created_at"),
                           "label": f"低价值（估¥{ev:g} < ¥{MIN_WOOL_VALUE_CNY:g}）"})
            continue
        has_fields = any(t.get(k) for k in (
            "ai_vendor_welfare_type", "welfare_howto", "est_value_cny",
            "welfare_status", "welfare_expiry"))
        dense_text = title + " " + str(t.get("summary") or "")[:200]
        if has_fields:
            t["_tier"] = "A"
            pool.append(t)
        elif (_WELFARE_HINT_RE.search(title) and _CLAIM_RE.search(title)
              and _INFO_DENSE_RE.search(dense_text)):
            t["_tier"] = "B"
            pool.append(t)
        else:
            stream.append({"id": t["id"], "title": title, "created_at": t.get("created_at"),
                           "label": "弱信号（无福利字段/候选词不足，待判定器补判）"})
    n_unsourced = 0
    # ADR 0013：判定器 deadline 合成展示期。富化未跑/未命中的条目（搜索层
    # 新条目几乎全部如此），判定器从原文抽的截止是唯一截止来源——不合成，
    # 「Claude 10-7 截止」这类条目会以 ⏳ 无限期活在榜上（#679 9-09 截止
    # 至 9-30 仍 ⏳ 的实锤）。只改运行时 dict，不写库；正则严校防 LLM 幻觉日。
    # 年份幻觉纠偏（2026-09-30 实证）：判定器把「10月7日」抽成 2025-10-07，
    # 直接合成会把真羊毛（Claude $100/$250、Google AI Pro 学生）误杀成 💀。
    # 去年同月日 → +1 年；近过去（≤45 天）= 真过期照用；更远的过去 = 幻觉
    # 日期，宁可不合成（⏳）也不误杀。
    for t in pool:
        if not str(t.get("welfare_expiry") or "").strip():
            jd = str((t.get("_judge") or {}).get("deadline") or "").strip()
            if not _JUDGE_DEADLINE_RE.match(jd):
                continue
            try:
                dy = date.fromisoformat(jd)
                today_d = date.fromisoformat(date_str)
                if dy < today_d and dy.year == today_d.year - 1:
                    dy = dy.replace(year=today_d.year)
                if dy >= today_d:
                    t["welfare_expiry"] = dy.isoformat()
                elif (today_d - dy).days <= 45:
                    t["welfare_expiry"] = jd
            except (ValueError, OverflowError):
                continue
    seen = ledger_seen if ledger_seen is not None else set()
    for t in pool:
        t["_mark"] = _welfare_mark(t, date_str)
        t["_is_new"] = (str(t["id"]) not in seen
                        and str(t.get("legacy_id") or t["id"]) not in seen)
        purl = str(t.get("reference_url") or urls.get(t["id"]) or "")
        # 主榜准入（2026-09-28 判决①②）：真 howto+深链，A/B 层同闸——
        # 不满足的条目照常过纯度闸进池，渲染期折叠附录区（保留可见但降级）
        # ADR 0008：signal_only 源独供的话题不占主榜席（附录折叠保留可见）
        t["_admitted"] = _ledger_admission(t, purl) and not t.get("_signal_only")
        if t.get("_tier") == "A":
            # 宪法 §〇.3 出处闸：reference_url 与源关联（raw_item.url）皆无 = 无出处；
            # 2026-09-27 加固：搜索引擎泛首页（无路径的 google.com 等）不算出处
            # （#1342 事故：点击「领取」即落到搜索首页）——同主机深链不受影响
            t["_has_provenance"] = _is_usable_provenance_url(purl)
            if not t["_has_provenance"]:
                if t["_mark"] != "💀":
                    t["_mark"] = "⏳"  # 无出处强制待确认，富化/补链后才可升 ✅
                    n_unsourced += 1
        # 错站规则（2026-10-06 修复 A）：判定/领取说明提到官方域而链接落第三方站
        # ＝错站——强制 ⏳（✅ 不得再标可领），渲染层退出置顶/动手席（_seat_worthy）。
        # 不杀条目：附录保留可见，补到官方链路后自动回正。💀 已失效条目不再改标。
        ws = _wrong_site(t, urls)
        if ws and t["_mark"] != "💀":
            t["_wrong_site"] = True
            t["_wrong_site_fam"] = ws
            if t["_mark"] == "✅":
                t["_mark"] = "⏳"
        # 正文准入（2026-10-03）：必须在 A 层出处闸改写 _mark 之后算——
        # ✅ 被降成 ⏳ 的条目不该再算「可领取」。
        t["_claimable"] = _is_claimable(t)
    return pool, {"reject": n_reject, "bigspend": n_bigspend,
                  "evergreen": n_evergreen, "unsourced": n_unsourced,
                  "lowvalue": n_lowvalue, "nonai": n_nonai,
                  "judge_out": n_judge_out, "stream": stream}


#: 判定器 deadline 严校（合成 welfare_expiry 只认这个形制，防 LLM 幻觉日把
#: 全榜误杀成 💀）
_JUDGE_DEADLINE_RE = re.compile(r"^20[0-3]\d-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])$")


def _judge_newcomers(conn, pool: list[dict], limit: int = 200) -> dict:
    """ADR 0013 判定前移：出榜前先让 L1 判定器看过这批条目。

    病灶（2026-09-30 量化）：pipeline 6.75 判定步先于搜索层 harvest 执行，
    digest 又不再判定——搜索层条目从产生到被端上桌，判定器从没碰过
    （t_wool_judge 里 manual_ai_search 圈层 0 行，四要素全空列）。
    在 digest 内补一次判定；无 key / 调用失败降级不阻断（与 pipeline 同纪律）。

    2026-10-06 P1-3：默认 limit 40→200（与 pipeline RADAR_JUDGE_LIMIT 默认同档）
    ——当日入库实测 80 条而旧 limit=40 只覆盖一半，判定覆盖率 10% 的漏斗塌方
    里有调度份；候选顺序经 wool_judge._prioritize 让厂商∩福利词头先花配额。
    """
    import llm_providers
    if not llm_providers.configured():
        return {"skipped": "no_key"}
    import wool_judge
    unjudged = wool_judge._prioritize(
        [t for t in pool if t.get("_judge") is None], limit)
    if not unjudged:
        return {"candidates": 0}
    stats = wool_judge.judge_pool(conn, limit=limit, candidates=unjudged)
    ids = [t["id"] for t in unjudged]
    qmarks = ",".join("?" * len(ids))
    jrows = {r["topic_id"]: dict(r) for r in conn.execute(
        f"SELECT topic_id, admit, confidence, reason, what, how, amount, deadline "
        f"FROM t_wool_judge WHERE topic_id IN ({qmarks})", ids)}
    for t in pool:
        if t["id"] in jrows:
            t["_judge"] = jrows[t["id"]]
    return stats


def merge_offer_dups(items: list[dict]) -> tuple[list[dict], list[dict]]:
    """ADR 0013 同优惠合并：offer_key 金额交集非空且厂商族一致 = 同一羊毛的
    多源复读。保留排序最优一条（items 须已按 _ledger_sort_key 排好），其余从
    榜面移除并打 _merged_into 供脚注交代——信息不失踪，但不再让同一赠金占
    三个坑。金额键或厂商族缺失的条目不参与（仅金额同而主体不明是不同优惠）。"""
    import entity  # 身份键在 entity（惰性导入同 welfare_enrich 惯例）
    n = len(items)
    parent = list(range(n))

    def _find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    keys = [entity.offer_key(t.get("title")) for t in items]
    for i in range(n):
        if not keys[i]:
            continue
        for j in range(i + 1, n):
            if not keys[j]:
                continue
            amt_i = keys[i][1] & keys[j][1]
            # 合并必须厂商族一致：仅金额相同而主体不明（「云平台A/B 各送
            # 3000万Token」）是不同优惠——集成回归 test_main_cap_20 锁此口径
            if amt_i and (keys[i][0] & keys[j][0]):
                pi, pj = _find(i), _find(j)
                if pi != pj:
                    parent[max(pi, pj)] = min(pi, pj)
    groups: dict[int, list[int]] = {}
    for i in range(n):
        groups.setdefault(_find(i), []).append(i)
    kept: list[dict] = []
    removed: list[dict] = []
    for idxs in groups.values():
        if len(idxs) == 1:
            kept.append(items[idxs[0]])
            continue
        head = items[idxs[0]]
        head["_merged_n"] = len(idxs)
        for k in idxs[1:]:
            items[k]["_merged_into"] = head["id"]
            items[k]["_merged_into_title"] = str(head.get("title_zh")
                                                 or head.get("title") or "")
            removed.append(items[k])
        kept.append(head)
    return kept, removed


def signal_only_topic_ids(conn) -> set[int]:
    """信号源独供的话题 id 集合（ADR 0008 F2）。

    signal_only 源（participation_mode='signal_only'）条目照常采集评分富化，
    但一个话题若其**全部**证据都来自 signal_only 源（无任何 editorial 源佐证），
    则不占主榜席——ledger_pool 里 `_admitted` 判负折叠附录。无 rel 记录的话题
    不受影响（默认 editorial 语义）。"""
    rows = conn.execute(
        """
        SELECT DISTINCT rel.topic_id
        FROM t_topic_source_rel rel
        JOIN t_source s ON s.id = rel.source_id
        WHERE s.deleted = 0 AND s.participation_mode = 'signal_only'
          AND rel.topic_id NOT IN (
              SELECT rel2.topic_id
              FROM t_topic_source_rel rel2
              JOIN t_source s2 ON s2.id = rel2.source_id
              WHERE s2.deleted = 0 AND s2.participation_mode <> 'signal_only')
        """
    ).fetchall()
    return {r["topic_id"] for r in rows}


def _stamp_signal_only(conn, topics: list[dict]) -> None:
    """把 signal_only 独供标记挂到 topics 字典上（generate_ledger / ledger_alive_top 共用）。"""
    sig_ids = signal_only_topic_ids(conn)
    if sig_ids:
        for t in topics:
            if t.get("id") in sig_ids:
                t["_signal_only"] = True


def ledger_alive_top(conn, n: int | None = None) -> list[dict]:
    """当前榜存活条目（非💀）按 _ledger_sort_key 排序取前 n（None=全量）。

    2026-09-28 核验步（welfare_enrich.run_verification）入口：核验对象=当前
    榜头部的可见条目——与渲染同池（ledger_pool 纯度闸）、同序（ADR 0004/0005
    排序）。⚠️ 截止已过「可领」的 DB 层迁移（migrate_expired_status）不在此
    做——pipeline 6.6/6 先行，独立调用方需自行保证或容忍陈旧状态。"""
    topics = _visible_topics(conn)
    _stamp_signal_only(conn, topics)
    urls = _topic_urls(conn)
    pool, _ = ledger_pool(topics, urls, _local_date())
    alive = sorted((t for t in pool if t["_mark"] != "💀"), key=_ledger_sort_key)
    return alive if n is None else alive[:n]


def generate_ledger(date_str: str | None = None, search: bool = False,
                    rescore: bool = False) -> str:
    """生成全量羊毛榜（形态约束见上方「全量羊毛榜」注释块）。"""
    if search:
        conn0 = get_connection()
        try:
            _active_search(conn0)
        finally:
            conn0.close()
    if rescore:
        import score
        conn0 = get_connection()
        try:
            score.run_score(conn0)
        finally:
            conn0.close()
    date_str = date_str or _local_date()
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    conn = get_connection()
    try:
        # 截止时间进数据模型（2026-09-28 第八轮）：渲染前先把「截止已过的可领」
        # 迁「已失效」（DB 层幂等），三态标注读 DB 真值；失败不阻断渲染。
        try:
            import welfare_enrich
            n_expired = welfare_enrich.migrate_expired_status(conn, today=date_str)
            if n_expired:
                print(f"[digest] 截止已过：{n_expired} 条「可领」迁移「已失效」")
        except Exception as e:
            print(f"[digest] ⚠️ 过期状态迁移跳过: {type(e).__name__}: {e}")
        topics = _visible_topics(conn)
        if any(t.get("personal_score") is None for t in topics):
            import score
            score.run_score(conn)
            topics = _visible_topics(conn)
        _stamp_signal_only(conn, topics)
        ledger_seen = _load_reported(conn, LEDGER_REPORTED_KEY)
        urls = _topic_urls(conn)
        pool, pstats = ledger_pool(topics, urls, date_str, ledger_seen)
        # ADR 0013 判定前移（总榜同日报）：判定生效后重算池
        _jst = _judge_newcomers(conn, pool)
        if _jst.get("judged"):
            print(f"[digest] 总榜判定前移：判定 {_jst['judged']}"
                  f"（收 {_jst.get('admit', 0)} / 拒 {_jst.get('reject', 0)}）")
            pool, pstats = ledger_pool(topics, urls, date_str, ledger_seen)
        n_reject = pstats["reject"]
        n_bigspend = pstats["bigspend"]
        n_evergreen = pstats["evergreen"]
        n_unsourced = pstats["unsourced"]
        n_lowvalue = pstats["lowvalue"]
        # 今日全量信息流（2026-09-30 用户拍板）：未入选条目按 CN 日界过滤——
        # 只展示今天出现过的，历史存量不进流（避免几千行噪音）。
        _lo, _hi = day_window(date_str)
        stream = [s for s in (pstats.get("stream") or [])
                  if _lo <= str(s.get("created_at") or "")[:16] < _hi]
        n_nonai = pstats["nonai"]
        n_judge_out = pstats["judge_out"]

        dead = sorted((t for t in pool if t["_mark"] == "💀"), key=_ledger_sort_key)
        alive = sorted((t for t in pool if t["_mark"] != "💀"), key=_ledger_sort_key)
        # ADR 0013 同优惠合并（总榜）：同羊毛多源复读只占一坑，互证数进附录行
        alive, merged_dups = merge_offer_dups(alive)
        n_cand = sum(1 for t in alive if t.get("_tier") == "B")
        # 主榜准入倒置（2026-09-28 判决①②）：真 howto+深链才进主榜（≤20 席，
        # 排序口径不变），未达准入/超席的合规条目（含 B 层）折叠附录区——
        # 保留可见但降级；附录不设上限（全量列举口径不变）。
        main: list[dict] = []
        appendix: list[dict] = []
        for t in alive:
            # 正文收紧（2026-10-03 F3）：_admitted（够不够格进主榜席）
            # 与 _claimable（该不该进正文）两道闸——未实抓确认/未达准入的条目
            # 留附录但默认折叠，不与可领取羊毛抢正文视线。
            # 2026-10-06 修复 A：错站条目（判定/领取说明提到官方域而链接落第三方
            # 站）退出主榜/置顶，退附录带「入口待补链」（_seat_worthy 统一口径）。
            if _seat_worthy(t) and len(main) < LEDGER_MAIN_CAP:
                main.append(t)
            else:
                appendix.append(t)
        hidden_alive = 0
        top = main[:3]
        # 榜头四指标（判决③④）：对全量存活条目计算，低于阈值即 WARN 打印+渲染
        metrics = ledger_metrics(alive, urls)
        for w in metric_warns(metrics):
            print(f"[digest] ⚠️ WARN {w}")

        # 标题翻译（海外内容必须中文交付；DeepSeek 402 时只吃缓存，缺口由每日自动化 AI 自译补）
        shown_all = top + main + appendix + dead[:15]
        try:
            tmap, _ = purify.build_translation(conn, [t["title"] for t in shown_all])
        except Exception as e:
            print(f"[digest] 翻译层异常，降级为原文：{type(e).__name__}: {e}")
            tmap = {}
        for t in shown_all:
            if tmap.get(t["title"]):
                t["title_zh"] = tmap[t["title"]]

        scan_stat = _last_scan_stat(conn)
        lines = _render_ledger(date_str, top, main, dead, hidden_alive,
                               n_reject, urls, scan_stat, n_bigspend, n_evergreen,
                               n_unsourced, appendix=appendix, metrics=metrics,
                               n_lowvalue=n_lowvalue, n_nonai=n_nonai,
                               n_judge_out=n_judge_out, stream=stream,
                               merged_dups=merged_dups)

        out_path = REPORT_DIR / f"羊毛总榜_{date_str}.md"
        out_path.write_text("\n".join(lines), encoding="utf-8")

        ledger_seen |= {str(t["id"]) for t in pool}
        _save_reported(conn, ledger_seen, LEDGER_REPORTED_KEY)
        conn.execute(
            "INSERT INTO t_audit_log (profile_id, actor, action, target_type, target_id, detail)"
            " VALUES (?, 'system', 'digest_ledger', 'report', ?, ?)",
            (PROFILE_DEFAULT, date_str,
             json.dumps({"alive": len(alive), "cand": n_cand, "dead": len(dead),
                         "shown": len(main) + len(appendix), "hidden": hidden_alive,
                         "main": len(main), "appendix": len(appendix),
                         "metrics": {k: v for k, v in metrics.items()
                                     if k.endswith("_rate")},
                         "reject": n_reject, "unsourced_a": n_unsourced,
                         "top": [t["id"] for t in top]},
                        ensure_ascii=False)),
        )
        # 2026-09-30 总榜降级为纯视图：不再写 digest_history / 动作收件箱——
        # act 记账锚（did N 行号 + 当日收件箱）随日报走（generate_daily），
        # 总榜同日刷新不会覆盖用户正在用的回执行。
        conn.commit()
        set_config(conn, "radar_heartbeat",
                   datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"))
        print(f"[digest] 羊毛总榜已生成: {out_path}")
        print(f"  可领/待确认 {len(alive)} 条（候选 {n_cand}）· 主榜 {len(main)} · "
              f"附录 {len(appendix)} · 失效 {len(dead)} · 置顶 {len(top)} · 闸门挡掉 {n_reject}")
        return str(out_path)
    finally:
        conn.close()


# ======================================================================
# 🐑 羊毛日报（2026-09-30 用户定稿：日常默认产物）
# 用户标准原话：总榜是"经过多次跑全流程得出来的"；"每天你就集中在这一天所
#   发生的事情，找到这一天出现的信息——很多论坛今天发了什么羊毛就拿出来；
#   没有的话，就直接诚实给我报告"。
# 结构：🔥今天先看这3个（总榜同款排序取今日头3）+ 📜今天新羊毛（按信源分组，
# 全量列举不凑数）+ 🌊今日全量流（出现但被拦，信息不失踪）+ 📊今日勘探量。
# 空日形态 = 诚实一行「今天没有新羊毛」+ 今日全量流——不拿存货凑数。
# act 记账锚（save_ledger_history + 动作收件箱）随日报写，did N = 日报表第 N 行。
# ======================================================================

def _daily_row(t: dict, urls: dict[int, str]) -> str:
    """日报表行（列口径与总榜 _row 同源：四要素反哺 est/expiry/howto）。"""
    url = t.get("reference_url") or urls.get(t["id"]) or ""
    if not str(url).startswith("http"):
        url = ""
    name = t.get("title_zh") or t.get("title") or ""
    title_cell = f"[{_cell(name, 56)}]({url})" if url else _cell(name, 56)
    j = t.get("_judge") or {}
    ev = _fmt_est_cell(t)
    exp = (str(t.get("welfare_expiry") or "").strip()[:10]
           or str(j.get("deadline") or "").strip()[:10] or "—")
    howto = _display_howto(t)
    # ADR 0013：同优惠多源复读合并后，保留行标注互证源数（信息量反升）
    mtag = (f"互证{t['_merged_n']}源 · " if t.get("_merged_n", 0) > 1 else "")
    howto_cell = ((mtag + _cell(howto.splitlines()[0], 44)) if howto
                  else (mtag + _cell(t.get("origin_domain") or "", 20)) or "—")
    # 条目尾注（2026-10-06 修复 A/E）：错站「入口待补链」+ 门槛族
    note = _entry_footnotes(t)
    if note:
        howto_cell = (howto_cell + note) if howto_cell else note
    wt = t.get("ai_vendor_welfare_type") or ("候选" if t.get("_tier") == "B" else "—")
    return f"| {t['_mark']} | #{t['id']} {title_cell} | {wt} | {ev} | {exp} | {howto_cell} |"


def _render_daily(date_str: str, alive: list[dict], dead: list[dict],
                  groups: list[tuple[str, list[dict]]], ordered: list[dict],
                  stream: list[dict], urls: dict[int, str], scan_stat: dict,
                  n_today_topics: int, n_auto_today: int = 0,
                  merged_dups: list[dict] | None = None,
                  appendix: list[dict] | None = None,
                  expiring: list[dict] | None = None,
                  exp_coverage: tuple[int, int] | None = None) -> list[str]:
    """日报版式：有货按信源端出来，没货诚实说没有（2026-09-30 用户标准）。

    groups/ordered 同源（ordered=分组展平序）：did N 的 N 与「今天先看这 N 个」
    里标注的行号都指向日报表第 N 行，与 save_ledger_history/收件箱行序一致。
    appendix=不可领取的存活条目（2026-10-03 正文收紧）：折叠区渲染，不进 ordered，
    故不进 act 回执行——回执行只对正文负责。
    expiring=快过期固定位（2026-10-06 修复 B）：72h 内截止且仍存活的条目，
    不受「只报当天」口径限制；exp_coverage=(存活总数, 有明确截止数据数) 供
    空位诚实说明（deadline 数据完整率低，缺数据不造假）。
    """
    try:
        import value_est
        price, as_of = value_est.anchor_info()
        if price is None:
            anchor_note = ("💰 ⚠️ 估值锚缺失/损坏（references/value_anchor.json）——"
                           "本日报金额一律「无锚可算」，请先修复锚文件再信任何 ¥。")
        else:
            anchor_note = f"💰 估值锚：¥{price:g}/1M tokens（{as_of} 校准）；所有 ¥ 均为估算，不是报价。"
    except Exception:
        anchor_note = "💰 所有 ¥ 均为粗略估算，不是报价。"
    lines = [
        f"# 🐑 AI 羊毛日报 · {date_str}",
        "",
        "> 📌 口径（2026-09-30 定稿）：**日报只报今天出现的信息**——今天各源发了什么羊毛"
        "就端什么，没发就明说没有，不拿存货凑数。累计全景看总榜：`python scripts/radar.py board`。",
        f"> {anchor_note}",
        f"> {value_est.anchor_correction_note()}",
        "",
    ]
    rowno = {t["id"]: i + 1 for i, t in enumerate(ordered)}
    if not alive:
        if n_today_topics:
            lines.append(f"> 🈳 **今天没有新羊毛。** 不是漏报：今天各源新入库 {n_today_topics} 条，"
                         "过纯度闸/判定器后没有值得端上来的——下面「今日全量流」是它们去了哪。")
        else:
            lines.append("> 🈳 **今天没有新羊毛。** 今天各源 0 新条目（扫描量见底部）——"
                         "没有新信息，不是漏报。累计存货看总榜。")
        lines.append("")
        if dead:
            names = " · ".join(
                f"#{t['id']} {_clip(t.get('title_zh') or t.get('title') or '', 36)}"
                for t in dead[:8])
            lines.append(f"> 💀 今日入库即失效 {len(dead)} 条：{names}")
            lines.append("")
    else:
        # 标题诚实（2026-10-06 修复 C）：「先看这 N 个」按实际条数渲染，
        # 1 条写 1 条；0 条不进本分支（空日诚实口径在上面）。
        lines.append(f"## 🔥 今天先看这 {min(3, len(alive))} 个")
        lines.append("")
        for i, t in enumerate(alive[:3], 1):
            url = t.get("reference_url") or urls.get(t["id"]) or ""
            if not str(url).startswith("http"):
                url = ""
            name = t.get("title_zh") or t.get("title") or ""
            j = t.get("_judge") or {}
            bits = []
            _cell_ev = _fmt_est_cell(t)
            if _cell_ev != _NO_ANCHOR_CELL:
                bits.append(_cell_ev)
            exp = (str(t.get("welfare_expiry") or "").strip()[:10]
                   or str(j.get("deadline") or "").strip()[:10])
            if exp:
                bits.append(f"截止 {exp}")
            note = _entry_footnotes(t)   # 置顶位同样带 A/E 尾注（错站/门槛）
            if note:
                bits.append(note.strip("〔〕"))
            row = rowno[t["id"]]
            line = (f"{i}. **#{t['id']} {_cell(name, 60)}**"
                    f"（{t.get('_src') or '手动投喂'} · 日报第 {row} 行）")
            if url:
                line = (f"{i}. **#{t['id']}** [{_cell(name, 58)}]({url})"
                        f"（{t.get('_src') or '手动投喂'} · 日报第 {row} 行）")
            if bits:
                line += " — " + " · ".join(bits)
            lines.append(line)
            head = _display_howto(t).splitlines()
            if head:
                lines.append(f"   领取：{_cell(head[0], 90)}")
            lines.append(f"   薅到了？`python scripts/radar.py did {row}`（act=唯一硬指标）")
        lines.append("")
        lines.append(f"## 📜 今天新羊毛 · {len(alive)} 条（按信源分组，全量列举）")
        lines.append("")
        for sname, rows in groups:
            lines.append(f"### {sname}（{len(rows)} 条）")
            lines.append("")
            lines.append("| 状态 | 羊毛 | 类型 | 价值 | 截止 | 领取/说明 |")
            lines.append("|---|---|---|---|---|---|")
            for t in rows:
                lines.append(_daily_row(t, urls))
            lines.append("")
        if dead:
            names = " · ".join(
                f"#{t['id']} {_clip(t.get('title_zh') or t.get('title') or '', 36)}"
                for t in dead[:8])
            more = f"（等 {len(dead)} 条）" if len(dead) > 8 else ""
            lines.append(f"> 💀 今日入库即失效 {len(dead)} 条：{names}{more}")
            lines.append("")
    # 快过期固定位（2026-10-06 修复 B）：72h 内截止且仍存活的条目无条件展示，
    # 不受「只报当天」口径限制——截止近的存货必须今天看见。固定位=空位也要
    # 诚实说明（deadline 数据完整率低，缺数据的条目不进位、不猜不造假）。
    expiring = expiring or []
    n_alive_pool, n_with_exp = exp_coverage or (0, 0)
    lines.append(f"## ⏰ 快过期（72h 内截止 · {len(expiring)} 条）")
    lines.append("")
    if expiring:
        lines.append("> 有明确截止数据且仍存活的条目，按截止日升序——错站条目照常展示"
                     "（标⏳入口待补链，链接不可照做先别跑）。")
        lines.append("")
        lines.append("| 状态 | 羊毛 | 截止 | 领取/说明 |")
        lines.append("|---|---|---|---|")
        for t in expiring:
            url = t.get("reference_url") or urls.get(t["id"]) or ""
            if not str(url).startswith("http"):
                url = ""
            name = t.get("title_zh") or t.get("title") or ""
            title_cell = f"[{_cell(name, 44)}]({url})" if url else _cell(name, 44)
            howto = _display_howto(t)
            howto_cell = _cell(howto.splitlines()[0], 40) if howto else "—"
            note = _entry_footnotes(t)
            if note:
                howto_cell = _cell(howto_cell + note, 40 + len(note))
            lines.append(f"| {t['_mark']} | #{t['id']} {title_cell} "
                         f"| {str(t.get('welfare_expiry') or '')[:10]} | {howto_cell} |")
        lines.append("")
    else:
        rate = f"{n_with_exp / n_alive_pool:.0%}" if n_alive_pool else "—"
        lines.append(f"> （今日无 72h 内截止且仍存活的条目——当前存活 {n_alive_pool} 条中"
                     f"有明确截止数据的 {n_with_exp} 条（{rate}）；缺失截止数据的条目"
                     "不进本位，不猜不造假。）")
        lines.append("")
    appendix = appendix if appendix is not None else []
    if appendix:
        lines.append(f"## 📎 附录（{len(appendix)} 条，未实抓确认/未达准入——默认折叠）")
        lines.append("")
        lines.append("<details>")
        lines.append(f"<summary>▶ 展开查看 {len(appendix)} 条（⏳ 待确认 / 闲聊 / 资讯 / 非 AI）</summary>")
        lines.append("")
        lines.append("| 状态 | 羊毛 | 类型 | 价值 | 截止 | 领取/说明 |")
        lines.append("|---|---|---|---|---|---|")
        for t in appendix:
            lines.append(_daily_row(t, urls))
        lines.append("")
        lines.append("</details>")
        lines.append("")
    if stream:
        lines.append(f"## 🌊 今日全量流（{len(stream)} 条出现但没进榜——信息不失踪）")
        lines.append("")
        lines.append("> 今天出现过、被闸门/判定器按「非羊毛/风险/常青/低价值/体裁」拦下的条目。"
                     "想要哪条：`radar.py feedback <#id> --value useful` 反馈拉回 + 补判定。")
        lines.append("")
        lines.append("<details>")
        lines.append(f"<summary>▶ 今日全量流（{len(stream)} 条被拦——信息不失踪，展开查看）</summary>")
        lines.append("")
        for s in stream[:80]:
            lines.append(f"- #{s['id']} {_cell(s.get('title') or '', 52)} — {s['label']}")
        if len(stream) > 80:
            lines.append(f"- …等 {len(stream)} 条")
        lines.append("")
        lines.append("</details>")
        lines.append("")
    if merged_dups:
        lines.append(f"> 🔁 同优惠合并 {len(merged_dups)} 处"
                     f"（同一羊毛的多源复读只占一坑，去向如下——信息不失踪）：")
        for d in merged_dups[:8]:
            lines.append(f"- #{d['id']} {_cell(d.get('title_zh') or d.get('title') or '', 40)}"
                         f" → 并入 #{d.get('_merged_into')}（{_cell(d.get('_merged_into_title') or '', 30)}）")
        if len(merged_dups) > 8:
            lines.append(f"- …等 {len(merged_dups)} 处")
        lines.append("")
    lines.append("---")
    lines.append("")
    ok = scan_stat.get("success_count")
    tot = scan_stat.get("total_sources")
    started = str(scan_stat.get("started_at") or "")[:16]
    lines.append(
        f"> 📊 **今日勘探量**：最近扫描 {started}Z · 成功 {ok}/{tot} 源 · 今日新入库 "
        f"{n_today_topics} 条 · 端上 {len(alive)} 条 · 入库即失效 {len(dead)} 条 · 拦下 {len(stream)} 条"
        f" · **自主发现 {n_auto_today}**（搜索层今日战果）")
    lines.append("")
    lines.append("> ✍️ 回执记账：打开 data/inbox/act_" + date_str + ".txt 在行首标 "
                 "✅成功 / ❌失败 / 🚫不适用 / 👀仅触达 / 💾收藏（心跳自动落账）；"
                 "或 `python scripts/radar.py did N`（N=日报表第 N 行）。")
    return lines


def generate_daily(date_str: str | None = None, search: bool = False,
                   rescore: bool = False) -> str:
    """生成羊毛日报（2026-09-30 用户定稿：日报=当天出现的信息，空日诚实留白）。

    与总榜（generate_ledger）分工：
      日报 = 当日 CN 窗口（day_window）新入库话题过同一套纯度闸+判定器
             （ledger_pool），按信源分组全量端出；save_ledger_history +
             act_inbox 随日报写（did N = 日报表第 N 行）。
      总榜 = 累计全景（多次全流程跑出来的存货），--board 按需刷新的纯视图，
             不写记账锚（避免覆盖当日回执行）。
    """
    if search:
        conn0 = get_connection()
        try:
            _active_search(conn0)
        finally:
            conn0.close()
    if rescore:
        import score
        conn0 = get_connection()
        try:
            score.run_score(conn0)
        finally:
            conn0.close()
    date_str = date_str or _local_date()
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    conn = get_connection()
    try:
        try:
            import welfare_enrich
            n_expired = welfare_enrich.migrate_expired_status(conn, today=date_str)
            if n_expired:
                print(f"[digest] 截止已过：{n_expired} 条「可领」迁移「已失效」")
        except Exception as e:
            print(f"[digest] ⚠️ 过期状态迁移跳过: {type(e).__name__}: {e}")
        topics = _visible_topics(conn)
        if any(t.get("personal_score") is None for t in topics):
            import score
            score.run_score(conn)
            topics = _visible_topics(conn)
        _stamp_signal_only(conn, topics)
        urls = _topic_urls(conn)
        src_names = _topic_source_names(conn)
        lo, hi = day_window(date_str)
        today = [t for t in topics if lo <= str(t.get("created_at") or "")[:16] < hi]
        pool, pstats = ledger_pool(today, urls, date_str)
        # ADR 0013 判定前移：今日新条目出榜前先过 L1 判定器（搜索层条目此前
        # 永远轮不到判定），判定生效后重算池（admit=0 出榜、deadline 合成、
        # 四要素参与排序）。失败降级不阻断。
        _jst = _judge_newcomers(conn, pool)
        if _jst.get("judged"):
            print(f"[digest] 判定前移：判定 {_jst['judged']}"
                  f"（收 {_jst.get('admit', 0)} / 拒 {_jst.get('reject', 0)}）"
                  f" · 失败 {_jst.get('failed', 0)}")
            pool, pstats = ledger_pool(today, urls, date_str)
        # 验收 §2.3：判定器失效不得静默。wool_judge._work 把异常整条吞掉
        # （scripts/wool_judge.py:188-191），judge_pool 照常返回 stats，
        # 调用方不看 failed 就当判定跑过了——L1 一挂，所有准入自动退化成
        # 「没判定」，正文会空。显式喊出来，别只 print 一行就继续。
        l1_down = bool(_jst.get("failed")) and not _jst.get("judged")
        if l1_down:
            print("[digest] ❌ CRIT L1 判定器失效：调用全失败、判定 0 条"
                  f"（{_jst.get('error') or '详见 radar.py wool-judge 输出'}）。"
                  "本份日报的正文准入缺语义闸——未实抓确认的条目一律进附录，"
                  "跑 `python scripts/radar.py doctor` 看判定器体检。")
        alive_all = sorted((t for t in pool if t["_mark"] != "💀"), key=_ledger_sort_key)
        dead = [t for t in pool if t["_mark"] == "💀"]
        # 正文分流（2026-10-03 F2，验收 §2.1/§2.2）：日报此前把全部存活条目
        # 平铺进「📜 今天新羊毛」，闲聊帖与非 AI 优惠码与真羊毛同权上桌。
        # 现在可领取的进正文，其余进折叠附录——对齐总榜 ADR 0011 双层口径。
        # 2026-10-06 修复 A：错站条目退出正文/置顶（_seat_worthy 统一口径），
        # 退附录带「入口待补链」——与总榜主榜同闸，两榜口径不再漂移。
        alive = [t for t in alive_all if _seat_worthy(t)][:LEDGER_MAIN_CAP]
        appendix = [t for t in alive_all if not _seat_worthy(t)]
        if l1_down:
            # 2026-10-06 P1-2：CRIT 承诺从此有第二道执行点——此前「未实抓确认
            # 的条目一律进附录」只靠 _is_claimable 单点兑现（10-03 垃圾上桌后
            # 补的新闸，未提交防回退期），判定停摆日（10-04/10-05 alive=0）
            # 实跑虽生效，但闸一旦被回退 CRIT 就会重新变回假承诺。这里独立
            # 再收紧一次：正文只留 ✅ 实抓确认，其余移附录（宁缺毋滥口径）。
            alive, appendix, n_demoted = _enforce_l1_down(alive, appendix)
            if n_demoted:
                print(f"[digest] L1 停摆收紧：{n_demoted} 条未实抓确认条目移入附录")
        # ADR 0013 同优惠合并：同一羊毛多源复读只占一坑（Claude $100/$250
        # 曾以两条面目同列日报前排）
        alive, merged_dups = merge_offer_dups(alive)
        # 按信源分组（组间条数降序）：表格顺序 = ordered = did N / 收件箱行序。
        # 多源话题归入先供证的信源组（组名只做归属，证据链在总榜全量可见）。
        by_src: dict[str, list[dict]] = {}
        for t in alive:
            names = src_names.get(t["id"]) or []
            gname = names[0] if names else _CHANNEL_LABEL.get(
                str(t.get("discovery_channel") or ""), "手动投喂")
            t["_src"] = gname
            by_src.setdefault(gname, []).append(t)
        groups = sorted(by_src.items(), key=lambda kv: (-len(kv[1]), kv[0]))
        ordered = [t for _, rows in groups for t in rows]
        # 快过期固定位（2026-10-06 修复 B）：对全量可见条目再过一遍同一套池闸
        # （判定器拒/闸门拒不进=「仍存活」语义与总榜一致；今日判定前移的结果
        # 经共享 dict 已在位），取 72h 内截止的存活条目。72h 边界按日期粒度
        # 收口：截止日与今天差 0/1/2 天（2 天=今夜起最迟 72h 后零点前）。
        # deadline 数据完整率仅 ~4%：缺数据不进位，空位诚实标注覆盖率。
        full_pool, _full_stats = ledger_pool(topics, urls, date_str)
        _today_d = date.fromisoformat(date_str)
        expiring = []
        for t in full_pool:
            if t.get("_mark") == "💀":
                continue
            d = _parse_iso_expiry(t.get("welfare_expiry"))
            if d is None:
                continue
            if 0 <= (d - _today_d).days <= EXPIRY_SOON_WINDOW_DAYS:
                expiring.append(t)
        expiring.sort(key=lambda t: (_parse_iso_expiry(t.get("welfare_expiry")),
                                     _ledger_sort_key(t)))
        n_alive_pool = sum(1 for t in full_pool if t.get("_mark") != "💀")
        n_with_exp = sum(1 for t in full_pool
                         if t.get("_mark") != "💀"
                         and _parse_iso_expiry(t.get("welfare_expiry")) is not None)
        shown = alive + appendix + dead + expiring
        try:
            tmap, _ = purify.build_translation(conn, [t["title"] for t in shown])
        except Exception as e:
            print(f"[digest] 翻译层异常，降级为原文：{type(e).__name__}: {e}")
            tmap = {}
        for t in shown:
            if tmap.get(t["title"]):
                t["title_zh"] = tmap[t["title"]]
        scan_stat = _last_scan_stat(conn)
        stream = pstats.get("stream") or []
        # 自主发现（真集成 2026-09-30）：今日窗口内搜索层（ai_search）新发现条数
        n_auto_today = sum(1 for t in today if t.get("discovery_channel") == "ai_search")
        lines = _render_daily(date_str, alive, dead, groups, ordered, stream,
                              urls, scan_stat, len(today), n_auto_today=n_auto_today,
                              merged_dups=merged_dups, appendix=appendix,
                              expiring=expiring,
                              exp_coverage=(n_alive_pool, n_with_exp))
        # act 记账锚随日报：did N = 日报表第 N 行；收件箱当日覆盖（ADR 0009）
        #
        # 空日回落（2026-10-06）：日报端不上新货时 ordered=[] → 锚点与收件箱双双为空，
        # 于是总榜页脚让人敲的 `did 1/2/3` 必然报「席位为空」，「行首标 ✅」的文件也
        # 没有任何行可标——**唯一成功指标的两个入口同时断链**，而这正是 act 30 天
        # 只有 1 条的机械原因（实测 10-01~10-05 五个收件箱全部 0 条目）。
        # 空日不等于无动作可做：总榜仍端着「🔥 今天先领这 3 个」。故 act 行序回落到
        # 总榜主榜（同一排序口径），并**在日报正文里写明 N 的含义变了**，不静默换语义。
        act_rows = ordered
        act_from = "daily"
        if not act_rows:
            act_rows = ledger_alive_top(conn)
            if act_rows:
                act_from = "ledger"
                lines += ["",
                          "> 📌 **今天日报无新增，act 记账改用总榜主榜行序**："
                          f"`did N` 的 N = 总榜主榜第 N 行（共 {len(act_rows)} 条），"
                          "标记方式不变——在 `data/inbox/act_" + date_str + ".txt` "
                          "对应行行首加 ✅ 即记账。"]
        out_path = REPORT_DIR / f"羊毛日报_{date_str}.md"
        out_path.write_text("\n".join(lines), encoding="utf-8")
        save_ledger_history(conn, date_str, act_rows)
        try:
            import act_inbox
            n_in = act_inbox.write_inbox(date_str, act_rows)
            print(f"[digest] 动作收件箱已更新: {n_in} 条 → data/inbox/act_{date_str}.txt"
                  f"（行首标 ✅/❌/🚫/👀/💾 即记账）"
                  + ("｜空日回落：行序取自总榜主榜" if act_from == "ledger" else ""))
        except Exception as e:
            print(f"[digest] ⚠️ 动作收件箱生成跳过: {type(e).__name__}: {e}")
        conn.execute(
            "INSERT INTO t_audit_log (profile_id, actor, action, target_type, target_id, detail)"
            " VALUES (?, 'system', 'digest_daily', 'report', ?, ?)",
            (PROFILE_DEFAULT, date_str,
             json.dumps({"alive": len(alive), "dead": len(dead), "shown": len(ordered),
                         "today_topics": len(today), "stream": len(stream),
                         "reject": pstats["reject"], "judge_out": pstats["judge_out"],
                         "sources": len(groups), "top": [t["id"] for t in alive[:3]]},
                        ensure_ascii=False)),
        )
        conn.commit()
        set_config(conn, "radar_heartbeat",
                   datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"))
        print(f"[digest] 羊毛日报已生成: {out_path}")
        print(f"  今日新入库 {len(today)} 条 · 端上 {len(alive)} 条（{len(groups)} 个信源有货）"
              f" · 入库即失效 {len(dead)} · 拦下 {len(stream)}")
        return str(out_path)
    finally:
        conn.close()


def generate(date_str: str | None = None, rescore: bool = False, search: bool = False,
             moat_only: bool = False) -> str:
    """生成今日简报（三席各 SEAT_SIZE 条 + 归档 Top5），记录 picks 供 --ack/--skip 定位。

    用户 2026-08-21 固化的四条规则：
      ① 全历史去重：exclude_ids 初始为 digest_reported_ids（只增不删），四席+归档
         全部排除历史已报道 → 每日只产信息增量。
      ② 主动搜索：search=True 时生成前强制增量采集+实体化+评分（不依赖既有库存）。
      ③ 口径一致：简报头部声明主攻口径（认知跃迁领衔 / 游戏课程剔除 / 只推新）。
      ④ 输出前自检：统计今日报道与历史交集，简报尾部声明"重复 0 / 新增 N"。

    moat_only=True（2026-09-10 策略重修）：只放行"有获取成本"的条目（见 _MOAT_SOURCE_TYPES），
      公共可搜内容（热榜/公开博客/论文/代码榜）不进简报——那些交回 AI HOT 与搜索。
      输出会显著变短甚至留白，这是设计目标：雷达只拼别人付不到的成本。
    """
    if search:
        conn0 = get_connection()
        try:
            _active_search(conn0)
        finally:
            conn0.close()
    if rescore:
        import score
        conn0 = get_connection()
        try:
            score.run_score(conn0)
        finally:
            conn0.close()
    date_str = date_str or _local_date()
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    conn = get_connection()
    try:
        topics = _visible_topics(conn)
        moat_skipped = 0
        if moat_only:
            _before = len(topics)
            topics = [t for t in topics if t.get("_moat")]
            moat_skipped = _before - len(topics)
            print(f"[digest] 护城河闸门：公共可搜 {moat_skipped} 条已跳过（AI HOT/搜索可给），"
                  f"仅保留有获取成本 {len(topics)} 条")
        if not topics:
            raise SystemExit("[digest] 没有可见话题，先跑 pipeline / ingest 再试")
        # 有未评分话题时自动补评分：保证该动手/陌生视界基于最新个人化分
        # （手动 ingest 的话题不会自动进评分，digest 必须兜底这一环）
        if any(t.get("personal_score") is None for t in topics):
            import score
            score.run_score(conn)
            topics = _visible_topics(conn)
            if moat_only:
                topics = [t for t in topics if t.get("_moat")]
        history = _load_history(conn)
        # 规则① 全历史去重：已报道集合（str 口径）作为初始排除集，id 或 legacy_id 命中即排除
        reported = _load_reported(conn)
        reported_excl = {t["id"] for t in topics
                         if str(t["id"]) in reported or str(t.get("legacy_id") or t["id"]) in reported}
        # 认知跃迁席先选（成长信号优先承载），其后各席排除已入选话题，避免重复。
        def _do_picks(tp, excl):
            lp, rl, ml = _pick_leap(tp, history, date_str, exclude_ids=excl)
            lp_ids = {t["id"] for t, _ in lp}
            mp, mm = _pick_main(tp, history, date_str, exclude_ids=excl | lp_ids)
            mp_ids = {t["id"] for t, _ in mp}
            sp, rs, ms = _pick_stranger(tp, history, date_str, exclude_ids=excl | mp_ids | lp_ids)
            sp_ids = {t["id"] for t, _ in sp}
            np_, rn, mn = _pick_novel(
                tp, history, date_str, exclude_ids=excl | mp_ids | lp_ids | sp_ids,
            )
            return lp, rl, ml, mp, mm, sp, rs, ms, np_, rn, mn

        leap_picks, real_leap, merged_leap, main_picks, merged_main, \
            str_picks, real_stranger, merged_str, novel_picks, real_novel, merged_nov = \
            _do_picks(topics, reported_excl)

        # 二轮审查 P1 落地：供给不足自动触发主动搜索——"不是精选后留白，是懒得找所以空着"。
        # 该动手+认知跃迁双空且本次未搜索时，自动补一轮增量采集+评分并重选；
        # 搜索后仍空才允许留白，自检行注明"已自动触发"。
        search_auto = False
        search_stats: dict = {}
        if not search and not main_picks and not leap_picks:
            print("[digest] 供给不足（该动手/认知跃迁双空）→ 自动触发主动搜索补库存")
            search_stats = _active_search(conn)
            search = True
            search_auto = True
            topics = _visible_topics(conn)
            if any(t.get("personal_score") is None for t in topics):
                import score
                score.run_score(conn)
                topics = _visible_topics(conn)
            if moat_only:
                topics = [t for t in topics if t.get("_moat")]
            reported_excl = {t["id"] for t in topics
                             if str(t["id"]) in reported or str(t.get("legacy_id") or t["id"]) in reported}
            (leap_picks, real_leap, merged_leap, main_picks, merged_main,
             str_picks, real_stranger, merged_str, novel_picks, real_novel, merged_nov) = \
                _do_picks(topics, reported_excl)
        leap_ids = {t["id"] for t, _ in leap_picks}
        main_ids = {t["id"] for t, _ in main_picks}
        str_ids = {t["id"] for t, _ in str_picks}
        merged = {"leap": merged_leap, "main": merged_main, "stranger": merged_str, "novel": merged_nov}

        # 归档区：排除四席后按信息差(客观分)优先取 Top5（同样排除历史已报道）
        # 2026-09-10：归档区同样过闸门——此前它不过闸，导致"吃鸡缩毒圈"等生活噪声
        # 从"后门"出现在简报里（用户看到的简报整体仍然不对路）。
        chosen = main_ids | leap_ids | str_ids | {t["id"] for t, _ in novel_picks}
        archive = sorted(
            (t for t in topics if t["id"] not in chosen | reported_excl
             and t.get("comprehensive_score") is not None
             and _gate_reject(t) is None
             and (_has_chinese(t) or _has_substance(t))),
            key=lambda t: (t["comprehensive_score"], t.get("personal_score") or 0), reverse=True,
        )[:5]

        # 社区信号（HN 顶层评论）统一翻译成中文（用户硬性要求"国外的我看不懂，你自己翻译后给我"）
        # 复用 purify.build_translation：查 t_translation 缓存 → DeepSeek 翻译 → 写缓存 → 失败降级标🌐未译
        _cs_list = [t["community_signal"] for t, _ in
                    (leap_picks + main_picks + str_picks + novel_picks)
                    if t.get("community_signal")]
        cs_cache, cs_untranslated = purify.build_translation(conn, _cs_list)

        # 标题翻译（用户硬性要求：展示给我的英文一律中文）：四席+归档统一查缓存/补译，
        # 命中则 _td() 渲染中文（详情卡附原文小字），未命中则标 🌐未译，不中断简报。
        _shown_topics = [t for t, _ in (leap_picks + main_picks + str_picks + novel_picks)] + list(archive)
        try:
            _tmap, _ = purify.build_translation(conn, [t["title"] for t in _shown_topics])
        except Exception as e:
            print(f"[digest] 标题翻译层异常，降级为原文：{type(e).__name__}: {e}")
            _tmap = {}
        for t in _shown_topics:
            t["title_zh"] = _tmap.get(t["title"])

        lines = _render(leap_picks, real_leap, main_picks, str_picks, real_stranger,
                        novel_picks, real_novel, archive, date_str,
                        cs_cache=cs_cache, cs_untranslated=cs_untranslated, merged=merged,
                        moat_only=moat_only)
        # 缺勤警示（2026-09-04/07/08 三天静默缺勤事故后加）：心跳 >36h 时在简报头部插入横幅，
        # 让下一次任何形式的运行（自动化/手动）都能立刻暴露缺勤，而不是静默续跑。
        _hb = get_config(conn, "radar_heartbeat")
        if _hb:
            try:
                _hb_dt = datetime.fromisoformat(str(_hb).replace("Z", "+00:00"))
                _hb_h = (datetime.now(timezone.utc) - _hb_dt).total_seconds() / 3600.0
            except ValueError:
                _hb_dt, _hb_h = None, None
            if _hb_h is not None and _hb_h > 36.0:
                lines.insert(2, f"> 🚨 **缺勤警示**：上次雷达运行是 {_hb[:16]}（距今 {_hb_h:.0f} 小时）——"
                                "每日自动化疑似连续缺勤，跑 `radar.py doctor` 看哪条腿瘸了。")
                lines.insert(3, "")
        # 情景推演段（手册 L4 落地，域无关）：并行养的互斥剧本 + 印证/冲突计数
        lines.extend(_render_scenario(conn))
        # 开放世界探索状态（透明节，单行）

        es = _explore_state(conn)
        it = es.get("intensity", {})
        it_level = it.get("level", "hold")
        it_mult = it.get("mult", 1.0)
        it_reason = it.get("reason", "")
        it_pos = it.get("positive_7d", 0)   # L0 真实正交互（save/act），驱动探索强度
        lines.append(f"> 🛰 **探索**：{es['pending']} 任务待办 · {es['candidates']} 候选池 · "
                     f"近 7 天转正 {es['promoted_7d']} · 反常 {es['anomalies']} · "
                     f"你真实收藏/行动 {it_pos} 次 · "
                     f"自适应强度 **{it_level}**（×{it_mult}）"
                     "（`explore list` / `candidates list` / `anomaly list` 可查）")
        if it_reason:
            lines.append(f"> 🛰 强度依据：{it_reason}")
        # 反馈回路可见化（2026-09-09 迭代）：让"ack→信源重排"的闭环在简报里现形
        try:
            _fb = conn.execute(
                "SELECT COUNT(*) n, "
                "SUM(CASE WHEN feedback IN ('useful','有用','薅到了','已领取') THEN 1 ELSE 0 END) pos, "
                "SUM(CASE WHEN feedback IN ('noise','无关','过期','已失效','骗局') THEN 1 ELSE 0 END) neg "
                "FROM t_feedback WHERE recorded_at >= ?",
                ((datetime.now(CN_TZ) - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ"),),
            ).fetchone()
            _fbn = _fb["n"] or 0
            if _fbn:
                lines.append(f"> 🎮 **反馈回路**：近 7 天你反馈 {_fbn} 次"
                             f"（↑{_fb['pos'] or 0} 提权 / ↓{_fb['neg'] or 0} 降速）——评分与信源已按此重排")
            else:
                lines.append("> 🎮 **反馈回路**：近 7 天 0 次反馈——闭环空转。看完随手 `digest --ack`，"
                             "一条就够让明天的排序变样")
        except Exception:
            pass
        lines.append("")

        # 规则④ 输出前自检：全历史去重核查 + 新鲜度声明（用户 2026-08-21 固化）
        all_picked_ids = {t["id"] for t, _ in
                          (leap_picks + main_picks + str_picks + novel_picks)} | {t["id"] for t in archive}
        ok, ndup = _self_check(all_picked_ids, reported)
        fresh = _freshness_stats(topics)
        if search:
            auto_tag = "（供给不足自动触发）" if search_auto else ""
            auto_stats = (f" · 新采集 {search_stats.get('new_raw', 0)} / 新建题 "
                          f"{search_stats.get('created', 0)}") if search_auto else ""
            search_note = f"✅ 已执行{auto_tag}（增量采集+实体化+评分{auto_stats}）"
        else:
            search_note = "未执行（`digest --search` 强制增量采集）"
        if ok:
            lines.append(f"> ✅ **自检**：今日 {len(all_picked_ids)} 条全部为新信息（与历史 0 重复）· "
                         f"近 7 天新入库 {fresh['fresh_7d']}/{fresh['total']} · 主动搜索：{search_note}")
        else:
            lines.append(f"> ⚠️ **自检**：发现 {ndup} 条与历史已报道重复（legacy 映射差异致漏网）——"
                         "已排除规则未全覆盖，建议 `digest --search` 补充新库存")
        lines.append("")

        # 规则① 全历史去重：今日报道并入只增集合，明天起不再出现
        reported |= {str(i) for i in all_picked_ids}
        _save_reported(conn, reported)

        out_path = REPORT_DIR / f"信息差简报_{date_str}.md"
        out_path.write_text("\n".join(lines), encoding="utf-8")

        # 记录今日 picks（防重复 + --ack/--skip 定位；新格式为 topic_ids 数组）
        def _slot(picks: list[tuple[dict, str]]) -> dict:
            return {
                "topic_ids": [t["id"] for t, _ in picks],
                "legacy_ids": [(t.get("legacy_id") or t["id"]) for t, _ in picks],
                "titles": [t["title"] for t, _ in picks],
            }

        entry = {
            "leap": _slot(leap_picks),
            "real_leap": real_leap,
            "main": _slot(main_picks),
            "stranger": _slot(str_picks),
            "real_stranger": real_stranger,
            "novel": _slot(novel_picks),
            "real_novel": real_novel,
        }
        history[date_str] = entry
        _save_history(conn, history)
        conn.execute(
            "INSERT INTO t_audit_log (profile_id, actor, action, target_type, target_id, detail)"
            " VALUES (?, 'system', 'digest', 'report', ?, ?)",
            (PROFILE_DEFAULT, date_str,
             json.dumps({"leap": [t["id"] for t, _ in leap_picks],
                         "real_leap": real_leap,
                         "main": [t["id"] for t, _ in main_picks],
                         "stranger": [t["id"] for t, _ in str_picks],
                         "novel": [t["id"] for t, _ in novel_picks],
                         "real_stranger": real_stranger, "real_novel": real_novel},
                        ensure_ascii=False)),
        )
        conn.commit()
        # 心跳：简报是唯一日常产品，生成成功 = 系统活着（doctor/缺勤警示的判定依据）
        set_config(conn, "radar_heartbeat",
                   datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"))
        print(f"[digest] 已生成: {out_path}")
        print(f"  认知跃迁 {len(leap_picks)} 条（强信号 {real_leap}）: " + " | ".join(
            f"{t['legacy_id'] or t['id']}({_growth_score(t):.2f})" for t, _ in leap_picks))
        print(f"  该动手 {len(main_picks)} 条: " + " | ".join(
            f"{t['legacy_id'] or t['id']}({t.get('personal_score')})" for t, _ in main_picks))
        print(f"  陌生视界 {len(str_picks)} 条（真·跨圈层 {real_stranger}）: " + " | ".join(
            f"{t['legacy_id'] or t['id']}(fit {t.get('identity_fit')})" for t, _ in str_picks))
        print(f"  今日新奇 {len(novel_picks)} 条（真·新奇 {real_novel}）: " + " | ".join(
            f"{t['legacy_id'] or t['id']}(nov {t.get('novelty_score')})" for t, _ in novel_picks))
        return str(out_path)
    finally:
        conn.close()


def apply_pick_feedback(target: str, feedback: str, date_str: str | None = None) -> dict:
    """对指定日期 digest 的 pick 打反馈（默认今日）。target: main / stranger / novel。

    批量版：一个席位含 SEAT_SIZE 条，反馈应用到席内全部 topic（兼容旧单条格式）。
    """
    date_str = date_str or _local_date()
    conn = get_connection()
    try:
        history = _load_history(conn)
        entry = history.get(date_str) or {}
        pick = entry.get(target) or {}
        ids = pick.get("topic_ids") or []
        if not ids and pick.get("topic_id"):
            ids = [pick["topic_id"]]
        if not ids:
            raise ValueError(f"{date_str} 的 digest 尚未生成或缺少 {target} 位，先跑 digest 再反馈")
        if feedback not in feedback_engine.POSITIVE | feedback_engine.NEGATIVE:
            raise ValueError(f"未知反馈: {feedback}")
        results = []
        for tid in ids:
            res = feedback_engine.apply_feedback(conn, int(tid), feedback, f"digest:{feedback}:{target}")
            results.append(res)
        first = results[0]
        first["applied"] = len(results)
        return first
    finally:
        conn.close()


def record_did(seat: str, n: int, date_str: str | None = None) -> dict:
    """P2-1 行动闭环：`digest --did N` 记录你真实动手了某席第 N 条（1-based）。

    审查判决："0 次行动不是漏斗问题，是根本没给过动作"——给了动作就要能记账。
    act 是 L0 可验证奖励的最强正信号（interaction.REWARD=1.0），落 t_interaction；
    与 --ack（主观表态，走 t_feedback）互补，构成"说了"与"做了"两本账。
    """
    import interaction
    date_str = date_str or _local_date()
    conn = get_connection()
    try:
        history = _load_history(conn)
        pick = (history.get(date_str) or {}).get(seat) or {}
        ids = pick.get("topic_ids") or []
        if not ids and pick.get("topic_id"):
            ids = [pick["topic_id"]]
        if not ids:
            raise ValueError(f"{date_str} 的 digest 尚未生成或 {seat} 席为空，先跑 digest 再记账")
        if not (1 <= n <= len(ids)):
            raise ValueError(f"序号超界：{seat} 席今日共 {len(ids)} 条，--did 取 1~{len(ids)}")
        title = (pick.get("titles") or [""])[n - 1]
        res = interaction.record_event(conn, ids[n - 1], "act",
                                       reason=f"digest:{date_str}:{seat}#{n}")
        return {"seat": seat, "n": n, "title": title, "topic_id": res.get("topic_id")}
    finally:
        conn.close()


def record_item_feedback(topic_id: int, fb: str) -> dict:
    """P2-7 条目级反馈：`digest --fb <topic_id> useful|noise|dead`。

    审查判决："反馈入口要嵌进条目"——席位级 --ack 是批量表态，条目级 --fb 定位到
    单条（useful=有用 / noise=无关 / dead=路径失效→已失效）。dead 额外把复核窗口
    提前（负反馈路径），由 feedback_engine 统一驱动信源重排。
    """
    mapping = {"useful": "useful", "noise": "noise", "dead": "已失效"}
    if fb not in mapping:
        raise ValueError(f"未知反馈类型: {fb}（可选 useful / noise / dead）")
    conn = get_connection()
    try:
        return feedback_engine.apply_feedback(conn, int(topic_id), mapping[fb],
                                              f"digest:--fb:{fb}")
    finally:
        conn.close()


def main():
    # GBK 加固（2026-09-29 P3）：radar/scheduled_mode/welfare_enrich 已挂，
    # 本独立入口（python scripts/digest.py 直跑、输出重定向下）此前仍会 GBK 崩。
    import db as _db
    _db.force_utf8_stdio()
    ap = argparse.ArgumentParser(description="每日信息差简报（单用户认知负荷解药）")
    ap.add_argument("--date", default=None, help="YYYY-MM-DD（默认今天）")
    ap.add_argument("--rescore", action="store_true", help="生成前先重算评分")
    ap.add_argument("--search", action="store_true",
                    help="生成前强制增量采集+实体化+评分（规则②主动搜索）")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--ack", nargs="?", const="main", choices=["leap", "main", "stranger", "novel"],
                   help="标记今日 pick 有用（默认 main）")
    g.add_argument("--skip", nargs="?", const="main", choices=["leap", "main", "stranger", "novel"],
                   help="标记今日 pick 无关（默认 main）")
    ap.add_argument("--did", type=int, default=None,
                    help="记录真实动手了第 N 条（1-based，act 最强正信号）")
    ap.add_argument("--seat", default="main", choices=["leap", "main", "stranger", "novel"],
                    help="--did 的席位（默认 main）")
    ap.add_argument("--fb", nargs=2, metavar=("TOPIC_ID", "USEFUL|NOISE|DEAD"), default=None,
                    help="条目级反馈：对单条话题打 useful（有用）/ noise（无关）/ dead（路径失效）")
    ap.add_argument("--moat", action="store_true",
                    help="护城河闸门：只推有获取成本的条目（过墙通道/论坛API/手动勘探），"
                         "公共可搜内容不进简报（交回 AI HOT/搜索）")
    ap.add_argument("--board", action="store_true",
                    help="改出 🐑 羊毛总榜（多次全流程跑出来的累计全景存货；日常默认=日报）")
    ap.add_argument("--legacy", action="store_true",
                    help="改出旧四席精选简报（默认已换 🐑 羊毛日报，2026-09-30 定稿）")
    args = ap.parse_args()

    if args.fb:
        try:
            res = record_item_feedback(args.fb[0], args.fb[1].lower())
        except ValueError as e:
            print(f"[digest] 条目反馈失败: {e}")
            return
        print(f"[digest] ✅ 条目反馈已生效：{res['topic']}「{res['title'][:30]}」→ {res['action']}")
        for s in res.get("sources_touched", []):
            print(f"  信源 {s.get('name')}: 优先级 {s.get('priority')} · 间隔 {s.get('interval')}min"
                  + (" · 🚫 连续3次负反馈→自动冷却" if "自动冷却" in str(s.get("note", "")) else ""))
        if res.get("keyword_suggestions"):
            print(f"  反向挖掘候选新信源关键词: {', '.join(res['keyword_suggestions'])}")
        return

    if args.did is not None:
        try:
            res = record_did(args.seat, args.did, args.date)
        except ValueError as e:
            print(f"[digest] 行动记账失败: {e}")
            return
        print(f"[digest] ✅ 已记账：{res['seat']}席#{res['n']}「{res['title'][:30]}」"
              f"→ act 事件（topic_id={res['topic_id']}）")
        return

    if args.ack or args.skip:
        fb = "useful" if args.ack else "noise"
        target = args.ack or args.skip
        try:
            res = apply_pick_feedback(target, fb, args.date)
        except ValueError as e:
            print(f"[digest] 反馈失败: {e}")
            return
        n = res.get("applied", 1)
        print(f"[digest] 反馈已生效: {target} 席 {n} 条 → {res['action']}（示例: {res['topic']} {res['title'][:30]}）")
        if res["keyword_suggestions"]:
            print(f"  反向挖掘候选新信源关键词: {', '.join(res['keyword_suggestions'])}")
        return

    if args.legacy:
        path = generate(args.date, rescore=args.rescore, search=args.search, moat_only=args.moat)
    elif args.board:
        path = generate_ledger(args.date, rescore=args.rescore, search=args.search)
    else:
        path = generate_daily(args.date, rescore=args.rescore, search=args.search)
    print(f"[digest] 路径: {path}")


if __name__ == "__main__":
    main()
