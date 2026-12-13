"""Resolve spoken deadlines ("by Friday", "end of next week", "in two weeks") to real dates, relative to the
meeting date. Deterministic rules first; dateparser as a fallback. Returns None when it cannot be sure."""
import re
from datetime import date, timedelta

import dateparser

WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
NUMS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "a": 1, "an": 1}


def _next_weekday(base: date, wd: int, strictly_after: bool = True) -> date:
    days = (wd - base.weekday()) % 7
    if days == 0 and strictly_after:
        days = 7
    return base + timedelta(days=days)


def resolve_due(phrase: str | None, meeting_day: date) -> date | None:
    if not phrase:
        return None
    p = phrase.lower().strip()
    p = re.sub(r"^(by|before|on|until|no later than|due|for)\s+", "", p)
    p = re.sub(r"\b(the|this coming)\b\s*", "", p).strip(" .,")
    friday_this_week = meeting_day + timedelta(days=(4 - meeting_day.weekday()) % 7)

    if p in ("today", "end of day", "eod", "end of today", "tonight"):
        return meeting_day
    if p in ("tomorrow", "end of tomorrow"):
        return meeting_day + timedelta(days=1)
    if p in ("end of week", "eow", "end of this week", "this week", "week's end"):
        return friday_this_week
    if p in ("end of next week", "next week"):
        return friday_this_week + timedelta(days=7)
    if p in ("early next week", "start of next week", "beginning of next week"):
        return _next_weekday(meeting_day, 0)
    if p in ("end of month", "end of this month", "this month"):
        nxt = (meeting_day.replace(day=28) + timedelta(days=4))
        return nxt - timedelta(days=nxt.day)
    if p in ("end of next month", "next month"):
        first_next = (meeting_day.replace(day=28) + timedelta(days=4)).replace(day=1)
        nxt = first_next.replace(day=28) + timedelta(days=4)
        return nxt - timedelta(days=nxt.day)
    m = re.match(r"^in\s+(\d+|one|two|three|four|five|six|a|an)\s+(day|week|month)s?$", p)
    if m:
        n = int(m.group(1)) if m.group(1).isdigit() else NUMS[m.group(1)]
        return meeting_day + {"day": timedelta(days=n), "week": timedelta(weeks=n), "month": timedelta(days=30 * n)}[m.group(2)]
    m = re.match(r"^(next|this)?\s*(" + "|".join(WEEKDAYS) + r")(?:'s)?(?:\s+(?:eod|end of day|morning|afternoon))?$", p)
    if m:
        wd = WEEKDAYS.index(m.group(2))
        if m.group(1) == "next":
            # "next Friday" = the Friday of next week
            return _next_weekday(meeting_day - timedelta(days=meeting_day.weekday()) + timedelta(days=7), wd, strictly_after=False)
        return _next_weekday(meeting_day, wd)
    m = re.match(r"^end of (" + "|".join(WEEKDAYS) + ")$", p)
    if m:
        return _next_weekday(meeting_day, WEEKDAYS.index(m.group(1)))
    # explicit dates: "March 3rd", "3/14", "2026-12-20", "the 15th"
    parsed = dateparser.parse(p, settings={"RELATIVE_BASE": _dt(meeting_day), "PREFER_DATES_FROM": "future",
                                           "DATE_ORDER": "MDY", "RETURN_AS_TIMEZONE_AWARE": False})
    if parsed and parsed.date() >= meeting_day - timedelta(days=1):
        return parsed.date()
    return None


def _dt(d: date):
    from datetime import datetime
    return datetime(d.year, d.month, d.day, 12)
