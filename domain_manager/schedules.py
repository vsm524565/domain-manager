"""Check schedules: five-field cron, site checks, previews.

Semantics adapted from InfraGuard domain-monitor/schedule.sh and the check
names and defaults from master/domain_setup.py (commit 8a300853), rewritten
in Python; no InfraGuard code is imported.

- Fields: minute hour day-of-month month day-of-week. Numbers only. Each
  field is a comma list of *, N or N-M, each with an optional /STEP; N/STEP
  means N to the field's maximum in steps.
- Day of week 0 and 7 are both Sunday.
- When both day fields are restricted (neither starts with *), a day
  matches if either matches (Vixie cron); otherwise both must match.
- Wall-clock times in the site's timezone: a time skipped by a DST change
  never runs; a repeated time runs twice (two different UTC instants).
"""

import datetime as dt
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

CHECKS = ("dns", "https", "tls", "http", "mail_dns", "registration")
DEFAULT_SCHEDULES = {
    "dns": "* * * * *",
    "https": "* * * * *",
    "tls": "0 * * * *",
    "http": "15 * * * *",
    "mail_dns": "30 * * * *",
    "registration": "0 9 * * *",
}
ALWAYS_ON = ("https",)
HORIZON_DAYS = 2922          # 8 Gregorian years: every Feb 29 / weekday combination recurs
MONTH_DAYS = {1: 31, 2: 29, 3: 31, 4: 30, 5: 31, 6: 30, 7: 31, 8: 31, 9: 30, 10: 31, 11: 30, 12: 31}
MAX_LENGTH = 100
FIELDS = (("minute", 0, 59), ("hour", 0, 23), ("day of month", 1, 31), ("month", 1, 12),
          ("day of week", 0, 7))
ITEM_RE = re.compile(r"(\*|\d{1,2}(?:-\d{1,2})?)(?:/(\d{1,2}))?")
UTC = dt.timezone.utc


class ScheduleError(ValueError):
    pass


class Cron:
    """A compiled schedule."""

    def __init__(self, minutes, hours, doms, months, dows, day_and):
        self.minutes, self.hours, self.doms = minutes, hours, doms
        self.months, self.dows, self.day_and = months, dows, day_and

    def possible(self):
        """Whether any calendar date can ever match. With OR day logic a weekday
        always recurs; with AND, some listed day of month must exist in some
        listed month (Feb 29 counts). Weekdays need no check: within 28 years
        every valid date falls on every weekday."""
        if not self.day_and:
            return True
        return any(day <= MONTH_DAYS[month] for month in self.months for day in self.doms)

    def day_matches(self, date):
        if date.month not in self.months:
            return False
        dom = date.day in self.doms
        dow = (date.isoweekday() % 7) in self.dows
        return (dom and dow) if self.day_and else (dom or dow)


def _field(spec, low, high, name):
    values = set()
    for item in spec.split(","):
        match = ITEM_RE.fullmatch(item)
        if not match:
            raise ScheduleError(f"{name}: '{item}' is not *, N or N-M with an optional /STEP")
        base, step = match.group(1), match.group(2)
        if base == "*":
            start, end = low, high
        elif "-" in base:
            start, end = (int(x) for x in base.split("-"))
            if start > end:
                raise ScheduleError(f"{name}: range {base} is reversed")
        else:
            start = int(base)
            end = high if step is not None else start
        if not (low <= start <= high and low <= end <= high):
            raise ScheduleError(f"{name}: {item} is outside {low}-{high}")
        stride = int(step) if step is not None else 1
        if stride < 1:
            raise ScheduleError(f"{name}: step must be at least 1")
        values.update(range(start, end + 1, stride))
    return frozenset(values)


def compile_cron(expression):
    if not isinstance(expression, str):
        raise ScheduleError("must be text")
    text = " ".join(expression.split())
    if not text or "\n" in expression or len(expression) > MAX_LENGTH:
        raise ScheduleError(f"must be one line of at most {MAX_LENGTH} characters")
    parts = text.split(" ")
    if len(parts) != 5:
        raise ScheduleError("must have five fields: minute hour day-of-month month day-of-week")
    sets = [_field(p, low, high, name) for p, (name, low, high) in zip(parts, FIELDS)]
    dows = frozenset(d % 7 for d in sets[4])
    day_and = parts[2].startswith("*") or parts[4].startswith("*")
    cron = Cron(sets[0], sets[1], sets[2], sets[3], dows, day_and)
    if not cron.possible():
        raise ScheduleError("never runs: no listed day of month exists in a listed month")
    return cron


def normalize_expression(expression):
    return " ".join(expression.split())


def timezone(name):
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_+\-]+(?:/[A-Za-z0-9_+\-]+)*", name) \
            or len(name) > 64:
        raise ScheduleError("must be an IANA zone such as Europe/London")
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise ScheduleError(f"zone {name} is not available on this server") from None


def _instants(local_naive, zone):
    """UTC instants for one wall-clock time: none if skipped, two if repeated."""
    found = []
    for fold in (0, 1):
        aware = local_naive.replace(tzinfo=zone, fold=fold)
        utc = aware.astimezone(UTC)
        back = utc.astimezone(zone).replace(tzinfo=None)
        if back == local_naive and utc not in found:
            found.append(utc)
    return sorted(found)


def next_runs(cron, zone, after, count):
    """Up to `count` UTC instants strictly after `after` (aware), within the horizon.
    Bounded by days: a schedule that never matches costs HORIZON_DAYS day checks."""
    runs = []
    start_day = after.astimezone(zone).date()
    for offset in range(HORIZON_DAYS + 1):
        day = start_day + dt.timedelta(days=offset)
        if not cron.day_matches(day):
            continue
        # Every instant of this local date, sorted by UTC before truncating: on
        # a DST fold the repeated hour's second pass (fold=1) comes after all
        # first-pass minutes, not interleaved with them.
        instants = sorted(instant for hour in cron.hours for minute in cron.minutes
                          for instant in _instants(dt.datetime(day.year, day.month, day.day, hour, minute), zone)
                          if instant > after)
        runs.extend(instants[:count - len(runs)])
        if len(runs) >= count:
            return runs
    return runs


def preview(expression, zone_name, count=3, after=None):
    """(normalized expression, [ISO strings with the zone's offset]). Impossible
    schedules raise ScheduleError; a valid schedule with no run inside the
    window returns an empty list (see api-contract: no_run_within_window)."""
    zone = timezone(zone_name)
    cron = compile_cron(expression)
    after = after or dt.datetime.now(UTC)
    runs = next_runs(cron, zone, after, count)
    return normalize_expression(expression), [r.astimezone(zone).isoformat() for r in runs]


def validate_checks(raw, zone_name, errors):
    """A complete checks object -> {name: {enabled, schedule}}; problems go to errors."""
    if not isinstance(raw, dict):
        errors.setdefault("checks", []).append("must be an object with all six checks")
        return None
    names = set(raw)
    if names != set(CHECKS):
        missing = sorted(set(CHECKS) - names)
        unknown = sorted(names - set(CHECKS))
        errors.setdefault("checks", []).append(
            "must contain exactly " + ", ".join(CHECKS)
            + (f"; missing {', '.join(missing)}" if missing else "")
            + (f"; unknown {', '.join(unknown)}" if unknown else ""))
        return None
    result = {}
    for name in CHECKS:
        entry, path = raw[name], f"checks.{name}"
        if not isinstance(entry, dict) or set(entry) != {"enabled", "schedule"}:
            errors.setdefault(path, []).append("must be {\"enabled\": bool, \"schedule\": str}")
            continue
        if type(entry["enabled"]) is not bool:
            errors.setdefault(path, []).append("enabled must be true or false")
            continue
        if name in ALWAYS_ON and not entry["enabled"]:
            errors.setdefault(path, []).append(f"{name} cannot be disabled")
            continue
        try:
            compile_cron(entry["schedule"])
            normalized = normalize_expression(entry["schedule"])
        except ScheduleError as error:
            errors.setdefault(path, []).append(f"schedule {error}")
            continue
        result[name] = {"enabled": entry["enabled"], "schedule": normalized}
    return result if len(result) == len(CHECKS) else None


def defaults():
    return {name: {"enabled": True, "schedule": DEFAULT_SCHEDULES[name]} for name in CHECKS}
