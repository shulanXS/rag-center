"""Resolve employee business dates. Never silently discard an expressed date."""

import calendar
import re
from datetime import date, timedelta


class ClarifyDate(ValueError):
    pass


def travel_window(question, supplied, today):
    windows = []

    def point(value):
        windows.append((value, value))

    def absolute(match):
        point(date(*map(int, match.groups())))
        return " "

    remaining = re.sub(r"(?<!\d)(20\d\d)-(\d{1,2})-(\d{1,2})(?!\d)", absolute, question)
    remaining = re.sub(r"(20\d\d)年(\d{1,2})月(\d{1,2})[日号]", absolute, remaining)

    def relative_month(m):
        start = today.replace(day=1)
        if m[1] in ("下个月", "下月"):
            start = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
        if m[2]:
            point(start.replace(day=int(m[2])))
        else:
            windows.append(
                (start, start.replace(day=calendar.monthrange(start.year, start.month)[1]))
            )
        return " "

    remaining = re.sub(r"(下个月|下月|这个月|本月)(?:(\d{1,2})[日号])?", relative_month, remaining)

    def month_day(m):
        month, day = map(int, m.groups())
        year = supplied.year if supplied else today.year
        candidate = date(year, month, day)
        if candidate < today and not supplied:
            raise ClarifyDate("请确认所指日期的年份。")
        point(candidate)
        return " "

    remaining = re.sub(r"(\d{1,2})月(\d{1,2})[日号]", month_day, remaining)

    def week(m):
        weekday = "一二三四五六日"
        start = (
            today
            - timedelta(days=today.weekday())
            + timedelta(weeks={"上": -1, "本": 0, "这": 0, "下": 1}[m[1]])
        )
        if m[2]:
            point(start + timedelta(days=weekday.index(m[2].replace("天", "日"))))
        else:
            windows.append((start, start + timedelta(days=6)))
        return " "

    remaining = re.sub(r"(上|本|这|下)(?:周|星期)([一二三四五六日天])?", week, remaining)
    for word, offset in [("今天", 0), ("明天", 1), ("后天", 2), ("昨天", -1)]:
        if word in remaining:
            point(today + timedelta(days=offset))
            remaining = remaining.replace(word, " ")
    if (
        re.search(
            r"\d+[年月日号]|明年|去年|上个月|月底|月初|周末|星期|节后|假期后|周[一二三四五六日]",
            remaining,
        )
        and not supplied
    ):
        raise ClarifyDate("请提供含年份的准确业务日期。")
    if not windows:
        return (supplied or today,) * 2
    if len(set(windows)) > 1 and not re.search(r"至|到|期间|~|—", question):
        raise ClarifyDate("请明确业务日期")
    start = min(w[0] for w in windows)
    end = max(w[1] for w in windows)
    if supplied:
        if not start <= supplied <= end:
            raise ClarifyDate("表单日期与问题中的日期不一致，请确认。")
        return supplied, supplied
    return start, end
