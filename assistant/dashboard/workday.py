"""判断某天是工作日还是节假日：国务院放假安排（含调休上班）优先，其余按周一到周五 / 周末。

安排每年 11 月左右公布下一年的，公布后在 OFF / WORK 里各补一年；没有数据的年份只按周末判断。
来源：国办发明电 2026 年（zhengceku/202511/content_7047091）、2027 年（zhengceku/202611/content_7085102）
"""
from datetime import date, timedelta

# 放假：年 -> [(开始, 结束), ...]，含首尾
OFF = {
    2026: [("01-01", "01-03"), ("02-15", "02-23"), ("04-04", "04-06"), ("05-01", "05-05"), ("06-19", "06-21"),
           ("09-25", "09-27"), ("10-01", "10-07")],
    2027: [("01-01", "01-03"), ("02-05", "02-13"), ("04-03", "04-05"), ("05-01", "05-05"), ("06-09", "06-09"),
           ("09-15", "09-15"), ("10-01", "10-07")],
}
# 调休：周末但要上班
WORK = {
    2026: ["01-04", "02-14", "02-28", "05-09", "09-20", "10-10"],
    2027: ["01-31", "02-14", "05-08", "09-26", "10-09"],
}


def _expand():
    off = set()
    for y, spans in OFF.items():
        for a, b in spans:
            d, end = date.fromisoformat(f"{y}-{a}"), date.fromisoformat(f"{y}-{b}")
            while d <= end:
                off.add(d)
                d += timedelta(days=1)
    return off, {date.fromisoformat(f"{y}-{x}") for y, days in WORK.items() for x in days}


_OFF, _WORK = _expand()


def is_workday(d):
    if d in _WORK:
        return True
    return d not in _OFF and d.weekday() < 5


def describe(d):
    """给设置页看的：今天按哪种日期算、有没有当年的放假安排"""
    return {"work": is_workday(d), "label": f"{d.month} 月 {d.day} 日 周{'一二三四五六日'[d.weekday()]}",
            "year": d.year, "known": d.year in OFF}
