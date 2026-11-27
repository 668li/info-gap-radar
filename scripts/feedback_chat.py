"""
info-gap-radar · 聊天即反馈（2026-10-03 验收 §3）

问题：反馈通道早就有了（`radar.py feedback <#id> --value useful|noise`），
但用户要在对话里说一句「#12 赞 #7 拒」就得自己敲命令行——门槛比不反馈还高。

本文件只做一件事：把**中文自然语言指认**解析成 (topic, 判定词) 对，
然后调用**既有** feedback_engine.apply_feedback。不另立存储、不另立判定词表：
    · 判定词全部取自 feedback_engine.POSITIVE / NEGATIVE（中文枚举已在册）
    · 信源提权降权、条目沉底、金标血统全部走 apply_feedback 原链路
      （等价于用户自己敲 `python scripts/radar.py feedback <#id> --value ...`）

用法：
    python scripts/feedback_chat.py "#12 赞 #7 拒"
    python scripts/feedback_chat.py "#12 赞、#7 无关、#88 过期了" --dry-run
    echo "#12 赞" | python scripts/feedback_chat.py

零依赖，纯 stdlib。
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import feedback_engine  # noqa: E402

#: 中文判定词 → feedback_engine 枚举值。目标值一律是 feedback_engine
#: 自己的 POSITIVE/NEGATIVE 成员（apply_feedback 认这些词、库字段同源），
#: 本表只做「人话 → 既有枚举」的翻译，不新增判定语义。
VERB_WORDS: dict[str, tuple[str, ...]] = {
    "有用": ("赞", "有用", "好", "要", "留", "留了", "收了", "薅到了",
             "已领取", "捡到了", "香", "顶", "收藏"),
    "无关": ("拒", "拒绝", "不要", "没用", "无关", "垃圾", "骗", "骗人",
             "驳", "删", "烦", "跳过"),
    "已失效": ("失效", "过期", "过期了", "没了", "结束", "已结束", "领完了"),
}

#: 判定词 → 枚举值的反查表（长词优先匹配，「过期了」不能被「过期」抢走）
_VERB_TO_VALUE: list[tuple[str, str]] = sorted(
    ((verb, value) for value, verbs in VERB_WORDS.items() for verb in verbs),
    key=lambda kv: -len(kv[0]),
)

#: 一条指认 = #序号 + 紧跟的判定词（中间允许标点/空白）：
#: 「#12 赞」「#12：赞」「#12、赞」「#12赞」都算同一条。
_ITEM_RE = re.compile(r"#\s*(\d+)\s*[^#\n]{0,6}?("
                      + "|".join(re.escape(v) for v, _ in _VERB_TO_VALUE) + r")")


def parse_chat_feedback(text: str) -> list[dict]:
    """「#12 赞 #7 拒」→ [{topic, value, verb}, ...]；无法解析返回 []。

    只认「带 #序号的判定词」这种明确指认——宁可漏解析，也不能把
    「今天天气不错」判成有用。同一 #id 多次出现按首次生效（不重复落库）。
    """
    out: list[dict] = []
    seen: set[int] = set()
    for m in _ITEM_RE.finditer(str(text or "")):
        tid = int(m.group(1))
        if tid in seen:
            continue
        seen.add(tid)
        verb = m.group(2)
        value = next(val for verb, val in _VERB_TO_VALUE if verb == m.group(2))
        out.append({"topic": tid, "value": value, "verb": verb})
    return out


def run(text: str, conn=None, dry_run: bool = False) -> int:
    """解析并逐条落反馈。返回成功条数；conn 缺省开默认库连接（调用方负责关）。"""
    items = parse_chat_feedback(text)
    if not items:
        print(f"[feedback_chat] 没解析出指认：{text.strip()!r}")
        print('  写法：python scripts/feedback_chat.py "#12 赞 #7 拒"'
              '（判定词：赞/有用/薅到了 → 有用；拒/没用/无关 → 无关；过期/失效 → 已失效）')
        return 0
    owned = conn is None
    if owned:
        from db import get_connection
        conn = get_connection()
    n = 0
    try:
        for it in items:
            if dry_run:
                print(f"[feedback_chat] (dry-run) #{it['topic']} 「{it['verb']}」→ {it['value']}")
                continue
            try:
                res = feedback_engine.apply_feedback(
                    conn, it["topic"], it["value"], reason=f"chat:{it['verb']}")
            except ValueError as e:
                print(f"[feedback_chat] ❌ #{it['topic']} 跳过：{e}")
                continue
            n += 1
            print(f"[feedback_chat] ✅ #{res['topic']} {res['title'][:30]} → "
                  f"{it['value']}（{res['action']}"
                  f"{' · ' + res['item_action'] if res['item_action'] else ''}）")
            for s in res["sources_touched"]:
                print(f"    · {s['name'][:36]:36} priority={s['priority']} 间隔={s['interval']}min")
            if res["keyword_suggestions"]:
                print(f"    反向挖掘候选新信源关键词: "
                      f"{', '.join(res['keyword_suggestions'])}")
    finally:
        if owned:
            conn.close()
    return n


def build_arg_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="feedback_chat",
        description="聊天即反馈：解析「#12 赞 #7 拒」→ 既有 feedback 机制入库")
    ap.add_argument("text", nargs="?", default=None,
                    help="中文指认文本，如「#12 赞 #7 拒」；缺省从 stdin 读")
    ap.add_argument("--dry-run", action="store_true", help="只解析不落库")
    ap.add_argument("--db", default=None, help="指定库路径（测试/沙箱用）")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    text = args.text if args.text is not None else sys.stdin.read()
    conn = None
    if args.db:
        from db import get_connection
        conn = get_connection(args.db)
    try:
        n = run(text, conn=conn, dry_run=args.dry_run)
    finally:
        if conn is not None:
            conn.close()
    return 0 if n or args.dry_run else 1


if __name__ == "__main__":
    sys.exit(main())