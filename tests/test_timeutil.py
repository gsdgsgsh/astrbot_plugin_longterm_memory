# -*- coding: utf-8 -*-
"""timeutil.py 自测：叙事时间锚定 / 日期校验。"""
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import timeutil  # noqa: E402

ANCHOR = datetime(2026, 11, 14, 12, 0, 0).timestamp()


def test_relative_days():
    assert timeutil.resolve_narrative_date("昨天", ANCHOR) == "2026-11-13"
    assert timeutil.resolve_narrative_date("前天", ANCHOR) == "2026-11-12"
    assert timeutil.resolve_narrative_date("大前天", ANCHOR) == "2026-11-11"
    assert timeutil.resolve_narrative_date("明天", ANCHOR) == "2026-11-15"
    assert timeutil.resolve_narrative_date("后天", ANCHOR) == "2026-11-16"
    assert timeutil.resolve_narrative_date("今天下午", ANCHOR) == "2026-11-14"


def test_weeks():
    # 2026-11-14 是周六
    assert timeutil.resolve_narrative_date("下周五", ANCHOR) == "2026-11-20"
    assert timeutil.resolve_narrative_date("上周三", ANCHOR) == "2026-11-04"
    assert timeutil.resolve_narrative_date("本周一", ANCHOR) == "2026-11-09"
    assert timeutil.resolve_narrative_date("周三", ANCHOR) == "2026-11-11"


def test_absolute_dates():
    assert timeutil.resolve_narrative_date("2024年3月5日", ANCHOR) == "2024-03-05"
    assert timeutil.resolve_narrative_date("2024-03-05", ANCHOR) == "2024-03-05"
    assert timeutil.resolve_narrative_date("2024年3月", ANCHOR) == "2024-03"
    assert timeutil.resolve_narrative_date("7月21日", ANCHOR) == "2026-07-21"
    assert timeutil.resolve_narrative_date("12月1日", ANCHOR) == "2026-12-01"


def test_month_year_and_relative_numbers():
    assert timeutil.resolve_narrative_date("上个月", ANCHOR) == "2026-10"
    assert timeutil.resolve_narrative_date("下个月", ANCHOR) == "2026-12"
    assert timeutil.resolve_narrative_date("去年", ANCHOR) == "2025"
    assert timeutil.resolve_narrative_date("明年", ANCHOR) == "2027"
    assert timeutil.resolve_narrative_date("三天前", ANCHOR) == "2026-11-11"
    assert timeutil.resolve_narrative_date("两周后", ANCHOR) == "2026-11-28"


def test_roleplay_time_jumps():
    # 括号里的时间跳跃不应该被当成普通动作
    assert timeutil.resolve_narrative_date("（三天后）", ANCHOR) == "2026-11-17"
    assert timeutil.resolve_narrative_date("(次日)", ANCHOR) == "2026-11-15"
    assert timeutil.resolve_narrative_date("（第二天）", ANCHOR) == "2026-11-15"
    assert timeutil.resolve_narrative_date("【时间跳转：一周后】", ANCHOR) == "2026-11-21"
    assert timeutil.extract_time_hint("她关上门（三天后）") == "三天后"
    assert timeutil.extract_time_hint("（她笑了一下）") == ""


def test_story_anchor_overrides_real_time():
    # 故事时间已经跳到 2020-01-01 时，“三天后”应以故事时间为锚点
    assert timeutil.resolve_narrative_date(
        "三天后", ANCHOR, "2020-01-01") == "2020-01-04"
    assert timeutil.resolve_narrative_date(
        "次日", ANCHOR, "2020-01") == "2020-01-02"


def test_holidays():
    # 2026-11-14：离圣诞节最近的是 2026-12-25
    assert timeutil.resolve_narrative_date("圣诞节", ANCHOR) == "2026-12-25"
    assert timeutil.resolve_narrative_date("平安夜", ANCHOR) == "2026-12-24"
    assert timeutil.resolve_narrative_date("2024年圣诞节", ANCHOR) == "2024-12-25"
    # 节日 + 相对偏移
    assert timeutil.resolve_narrative_date("平安夜次日", ANCHOR) == "2026-12-25"
    assert timeutil.resolve_narrative_date("圣诞节三天后", ANCHOR) == "2026-12-28"
    assert timeutil.resolve_narrative_date("圣诞节第二天", ANCHOR) == "2026-12-26"
    # 农历节日按最近的年份锚定
    assert timeutil.resolve_narrative_date("中秋节", ANCHOR) == "2026-09-25"
    assert timeutil.resolve_narrative_date("春节", ANCHOR) == "2027-02-06"
    # 角色扮演故事时间在 2025 年时，春节应锚到 2025 年
    assert timeutil.resolve_narrative_date(
        "春节", ANCHOR, "2025-01-01") == "2025-01-29"
    # 农历表扩展到 1900-2099
    assert timeutil.resolve_narrative_date("1900年春节", ANCHOR) == "1900-01-31"
    assert timeutil.resolve_narrative_date("2036年春节", ANCHOR) == "2036-01-28"
    assert timeutil.resolve_narrative_date("2099年春节", ANCHOR) == "2099-01-21"
    assert timeutil.resolve_narrative_date("2099年中秋节", ANCHOR) == "2099-09-29"
    assert timeutil.resolve_narrative_date("2050年中秋节", ANCHOR) == "2050-09-30"
    assert timeutil.resolve_narrative_date("元宵节", ANCHOR) == "2027-02-20"
    assert timeutil.resolve_narrative_date("七夕", ANCHOR) == "2026-08-19"
    assert timeutil.extract_time_hint("（圣诞节那天）") == "圣诞节那天"


def test_holiday_aliases_and_years():
    assert timeutil.resolve_narrative_date("过年", ANCHOR) == "2027-02-06"
    assert timeutil.resolve_narrative_date("大年三十", ANCHOR) == "2027-02-05"
    assert timeutil.resolve_narrative_date("八月十五", ANCHOR) == "2026-09-25"
    assert timeutil.resolve_narrative_date("圣诞", ANCHOR) == "2026-12-25"
    assert timeutil.resolve_narrative_date("明年圣诞节", ANCHOR) == "2027-12-25"
    assert timeutil.resolve_narrative_date("去年春节", ANCHOR) == "2025-01-29"
    assert timeutil.resolve_narrative_date("圣诞节前夜", ANCHOR) == "2026-12-24"
    assert timeutil.resolve_narrative_date("春节前三天", ANCHOR) == "2027-02-03"


def test_time_of_day_and_hints():
    assert timeutil.resolve_narrative_time("晚上八点") == "20:00"
    assert timeutil.resolve_narrative_time("下午3点20分") == "15:20"
    assert timeutil.resolve_narrative_time("没有时间") == ""
    assert timeutil.resolve_narrative_time("2026-12-25 23:50") == "23:50"
    assert timeutil.resolve_narrative_datetime("明天晚上八点", ANCHOR) == (
        "2026-11-15", "20:00")
    hints = timeutil.extract_time_hints("（三天后）到了；（一周后）离开")
    assert hints == ["三天后", "一周后"]
    assert timeutil.is_flashback("（回忆三年前）") is True
    assert timeutil.is_flashback("（三天后）") is False


def test_failures_and_normalize():
    assert timeutil.resolve_narrative_date("", ANCHOR) == ""
    assert timeutil.resolve_narrative_date("今天天气不错", ANCHOR) == "2026-11-14"
    assert timeutil.resolve_narrative_date("没有时间信息", ANCHOR) == ""
    # 损坏的时间戳不应抛异常（旧记忆导入/读取时可能遇到）
    assert timeutil.resolve_narrative_date("昨天", float("nan")) != ""
    assert timeutil.resolve_narrative_date("昨天", "bad") != ""
    assert timeutil.normalize_narrative_date("2026-11-14") == "2026-11-14"
    assert timeutil.normalize_narrative_date("2026-11") == "2026-11"
    assert timeutil.normalize_narrative_date("2026") == "2026"
    assert timeutil.normalize_narrative_date("2026-13-01") == ""
    assert timeutil.normalize_narrative_date("bad") == ""


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for fn in tests:
        try:
            fn()
            print(f"  ok   {fn.__name__}")
        except AssertionError as exc:
            failed += 1
            print(f"  FAIL {fn.__name__}: {exc}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  ERR  {fn.__name__}: {type(exc).__name__}: {exc}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
