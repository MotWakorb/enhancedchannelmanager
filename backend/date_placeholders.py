"""
date_placeholders — shared ``{date...}`` / ``{today...}`` token expansion.

Single source of truth for the Channel Pipeline "Date Expansion in Regex"
feature (USER_GUIDE.md § "Date Expansion in Regex", contributed by
@lpukatch). Two call sites MUST apply the exact same expansion, in the
exact same routing, or a rule can pass one gate and fail the other
(bead enhancedchannelmanager-qa43j):

* **Runtime** — :class:`channel_pipeline_evaluator.ConditionEvaluator`
  expands the token before compiling/evaluating a condition's pattern
  against a stream (``_evaluate_regex``, ``_evaluate_contains``,
  ``_evaluate_channel_exists_name``, ``_evaluate_channel_exists_regex``).
* **Write-time validation** — ``regex_lint.lint_conditions_json`` (the
  save-time 422 gate) and ``channel_pipeline_schema.Condition.validate``
  (the save-time 400 gate) both compile a condition's regex value via
  ``safe_regex`` *before* persisting a rule. Prior to this module, both
  compiled the RAW value — a documented, runtime-supported token like
  ``{date+3d}`` is not valid raw regex (``{...}`` is quantifier syntax),
  so every save-time gate rejected it even though the evaluator handles
  it correctly at run time. The fix is expanding here too, not loosening
  ``safe_regex`` — see ``docs/style_guide.md#regex``.

Only the four Channel Pipeline regex-flavored condition types
(``stream_name_matches``, ``stream_group_matches``, ``tvg_id_matches``,
``channel_exists_matching``) and the two non-regex-but-still-expanded
value types (``stream_name_contains``-style substring compares and
``channel_exists_with_name``) go through this expansion. The
Normalization-rule ``regex`` condition type does NOT — normalization has
no date-expansion feature at runtime, so a raw ``{date+3d}`` there is
correctly rejected as invalid regex on both sides of the gate.

Malformed tokens (``{date+}``, ``{dat}``) are intentionally NOT
special-cased: the expansion regex simply fails to match them, so they
pass through unexpanded — exactly as at runtime — and any downstream
compile step (lint or ``safe_regex.compile``) fails on them exactly as
the runtime ``safe_regex.search`` call would. That is correct: a pattern
that would never successfully match at runtime should not be
save-able either.
"""

from __future__ import annotations

import re
import time
from datetime import datetime, timedelta

import safe_regex

# Recognizes ``{date}``, ``{today}``, ``{date+N}``, ``{date+Nd}``,
# ``{date+Nw}``, ``{date-N}``, and any of those with a trailing
# ``:FORMAT`` (e.g. ``{date+3d:%d %b}``). This is a module-literal raw
# string (not user-supplied) — the ``safe_regex.sub`` wrapping below is
# defense-in-depth because the *text* being substituted into is
# user-supplied (bd-eio04.15).
_DATE_TOKEN_PATTERN = r"\{(?:date|today)([+-]\d+[dw]?)?(:[^}]+)?\}"

# Cap on the day-offset range a ``{date+N}``/``{date-N}`` token expands
# into, to prevent unbounded regex-alternation generation. Also
# documented in USER_GUIDE.md § "Date Expansion in Regex".
MAX_DATE_RANGE_DAYS = 90


def _has_gnu_strftime() -> bool:
    try:
        return datetime(2000, 1, 2, 13).strftime("%Q|%k|%P|%^B") == "%Q|13|pm|JANUARY"
    except ValueError:
        return False


_GNU_STRFTIME = _has_gnu_strftime()
# Disjoint repetitions, with no user-supplied regex or backtracking alternatives.
_FORMAT_DIRECTIVE = re.compile(r"%([-_0^#]*)([0-9]*)([EO]?)(.)?", re.DOTALL)
_ERA_DIRECTIVES = frozenset("%CPRTXYZcnprstuxyz")
_ALTERNATE_DIRECTIVES = frozenset("%BCGHIMPRSTUVWZbdeghjklmnprstuwyz")


class _OutputTooLarge(Exception):
    """A padded field cannot fit CPython's strftime buffer, so the result is empty."""


def _python_substitutions(value: datetime, fmt: str) -> str:
    """Apply datetime.strftime's own substitutions, as CPython 3.12 does before libc.

    CPython scans the format two characters at a time and replaces %z, %:z,
    %Z and %f itself; every other pair, including a stray flag, width or
    modifier such as '%E', is copied unchanged. So 'a%E%z' reaches libc as
    'a%E', and '%5%f' as '%5000000'. The time-zone name is %-escaped because
    libc still interprets the substituted text.
    """
    out = []
    i, end = 0, len(fmt)
    while i < end:
        ch = fmt[i]
        if ch != "%" or i + 1 == end:
            out.append(ch)
            i += 1
            continue
        code = fmt[i + 1]
        if code in "zZf":
            if code == "z":
                out.append(value.strftime("%z"))
            elif code == "Z":
                out.append((value.tzname() or "").replace("%", "%%"))
            else:
                out.append(f"{value.microsecond:06d}")
            i += 2
        elif code == ":" and i + 2 < end and fmt[i + 2] == "z":
            out.append(value.strftime("%:z"))
            i += 3
        else:
            out.append(fmt[i : i + 2])
            i += 2
    return "".join(out)


def _strftime_output_limit(fmt: str) -> int:
    """Longest result CPython 3.12's time.strftime returns for ``fmt``.

    It offers libc a 1024-byte buffer, doubling it until the buffer is at
    least 256 times the format's length; glibc output that does not fit
    comes back as an empty string.
    """
    needed = 256 * len(fmt.encode("utf-8", "surrogateescape"))
    size = 1024
    while size < needed:
        size += size
    return size - 1


def _format_date(value: datetime, fmt: str) -> str:
    """Retain GNU date-format semantics on musl, including literal unknown codes.

    Keep the existing native path on GNU libc. Musl rejects unknown directives
    (and GNU extensions) by discarding the entire format, even its literal text.
    Render directives individually there: portable fields still use datetime,
    while GNU aliases, flags, padding and invalid-code literals are explicit.
    Recorded same-source baseline vectors cover this path in
    test_date_strftime_compat.py, including legitimate empty %z/%Z values.

    The musl path first applies CPython's own %z/%:z/%Z/%f substitution, then
    renders what glibc would receive, and returns an empty string where glibc's
    output would overflow CPython's buffer. A user-supplied width is never
    materialised beyond that limit.
    """
    if _GNU_STRFTIME:
        return value.strftime(fmt)

    fmt = _python_substitutions(value, fmt)
    limit = _strftime_output_limit(fmt)

    def pad(text: str, width: int, fill: str) -> str:
        if width > limit:
            raise _OutputTooLarge
        return text.rjust(width, fill)

    iso = value.isocalendar()
    yday = value.timetuple().tm_yday - 1
    sunday_based_weekday = (value.weekday() + 1) % 7
    # (number, default width, default padding). GNU leaves early years/centuries
    # unpadded unless an explicit width is supplied; musl defaults differ.
    numbers = {
        "C": (value.year // 100, 1, "0"),
        "d": (value.day, 2, "0"),
        "e": (value.day, 2, " "),
        "g": (iso.year % 100, 2, "0"),
        "G": (iso.year, 1, "0"),
        "H": (value.hour, 2, "0"),
        "I": (value.hour % 12 or 12, 2, "0"),
        "j": (value.timetuple().tm_yday, 3, "0"),
        "k": (value.hour, 2, " "),
        "l": (value.hour % 12 or 12, 2, " "),
        "m": (value.month, 2, "0"),
        "M": (value.minute, 2, "0"),
        "S": (value.second, 2, "0"),
        "u": (iso.weekday, 1, "0"),
        "U": ((yday + 7 - sunday_based_weekday) // 7, 2, "0"),
        "V": (iso.week, 2, "0"),
        "w": (sunday_based_weekday, 1, "0"),
        "W": ((yday + 7 - value.weekday()) // 7, 2, "0"),
        "y": (value.year % 100, 2, "0"),
        "Y": (value.year, 1, "0"),
    }

    def render(match):
        flags, width_text, modifier, code = match.groups()
        width = int(width_text) if width_text else 0
        padding_flag = next((flag for flag in reversed(flags) if flag in "_-0"), "")
        known = code is not None and (
            code in numbers or code in "%aAbBhcDdnprRstTxXzZPF"
        )
        if modifier == "E" and code not in _ERA_DIRECTIVES:
            known = False
        if modifier == "O" and code not in _ALTERNATE_DIRECTIVES:
            known = False
        if not known:
            # glibc applies '#' to %b/%h before it rejects the E modifier, so
            # that literal is uppercased too (%#Eb -> %#EB); every other code
            # checks the modifier first and keeps the literal's case.
            upper = "^" in flags or (
                "#" in flags and modifier == "E" and code in ("b", "h")
            )
            literal = match.group(0).upper() if upper else match.group(0)
            return pad(literal, width, "0" if padding_flag == "0" else " ")
        if code in numbers or code == "s":
            if code == "s":
                # glibc pads %s with spaces unless a flag says otherwise.
                number, default_width, padding = (
                    int(time.mktime(value.timetuple())),
                    1,
                    " ",
                )
            else:
                number, default_width, padding = numbers[code]
            if padding_flag == "-":
                default_width, padding = 0, " "
            elif padding_flag:
                padding = " " if padding_flag == "_" else "0"
            return pad(str(number), width or default_width, padding)
        if code == "%":
            result = "%"
        elif code == "P":
            result = value.strftime("%p").lower()
        elif code == "F":
            result = f"{value.year}-{value.month:02d}-{value.day:02d}"
        elif code == "c":
            result = value.strftime("%c")
            if value.year < 1000 and result.endswith(f"{value.year:04d}"):
                result = result[:-4] + str(value.year)
        else:
            result = value.strftime("%" + code)
        if "^" in flags and code != "P":
            result = result.upper()
        if "#" in flags:
            if code in "aAbBh":
                result = result.upper()
            elif code in "pZ":
                result = result.lower()
        if code == "z" or (not result and padding_flag == "-"):
            return result
        return pad(result, width, "0" if padding_flag == "0" else " ")

    try:
        rendered = _FORMAT_DIRECTIVE.sub(render, fmt)
    except _OutputTooLarge:
        return ""
    if len(rendered.encode("utf-8", "surrogateescape")) > limit:
        return ""
    return rendered


def expand_date_placeholders(text: str, allow_ranges: bool = True) -> str:
    """Expand ``{date...}``/``{today...}`` placeholders in ``text``.

    Args:
        text: Text with potential placeholders.
        allow_ranges: If True, offset placeholders like ``{date+3}``
            expand to a regex alternation group ``(d0|d1|d2|d3)``. If
            False, only bare ``{date}``/``{today}`` (optionally with a
            ``:FORMAT``) expand; offset tokens are left unexpanded.

    Supported formats:
        - ``{date}`` or ``{today}`` -> ``YYYY-MM-DD`` (today)
        - ``{date+N}`` -> today through today+N (inclusive range)
        - ``{date-N}`` -> today through today-N (inclusive range)
        - ``{date+Nd}`` -> same as ``{date+N}``, explicit "days" unit
        - ``{date+Nw}`` -> today through today+N weeks
        - ``{date:FORMAT}`` -> today formatted (e.g. ``{date:%d %b}``)

    Malformed tokens (unparseable offsets, missing digits) and,
    when ``allow_ranges=False``, offset tokens, are returned unchanged
    — the caller (evaluator at run time, or a lint/validate gate at
    save time) then attempts to compile/match the literal text, which
    fails consistently in both places.
    """
    if not text or not isinstance(text, str) or "{" not in text:
        return text

    def replace_match(match):
        offset_str = match.group(1)
        format_str = match.group(2)

        base_date = datetime.now()

        # Default unit is days
        unit = "d"
        val_str = None
        val = 0

        if offset_str:
            if not allow_ranges:
                return match.group(0)  # Don't expand ranges if not allowed

            val_str = offset_str
            # Check if specific unit provided (d=days, w=weeks)
            if offset_str[-1].lower() in ("d", "w"):
                unit = offset_str[-1].lower()
                val_str = offset_str[:-1]

            try:
                # Parse the numerical offset value
                val = int(val_str)
            except ValueError:
                return match.group(0)  # Return original if parsing fails

        # Remove colon from format string if present
        fmt = "%Y-%m-%d"
        if format_str:
            fmt = format_str[1:]  # Skip the ':'

        if val == 0:
            try:
                return _format_date(base_date, fmt)
            except ValueError:
                return match.group(0)

        # Range calculation
        days_to_add = val
        if unit == "w":
            days_to_add = val * 7

        # Cap the range to prevent huge regex generation
        if days_to_add > MAX_DATE_RANGE_DAYS:
            days_to_add = MAX_DATE_RANGE_DAYS
        elif days_to_add < -MAX_DATE_RANGE_DAYS:
            days_to_add = -MAX_DATE_RANGE_DAYS

        dates = []
        # range is exclusive at end, so we need +1 or -1 to include the target date
        step = 1 if days_to_add > 0 else -1
        end = days_to_add + step

        try:
            for i in range(0, end, step):
                d = base_date + timedelta(days=i)
                dates.append(_format_date(d, fmt))
            return f"({'|'.join(dates)})"
        except ValueError:
            return match.group(0)

    # bd-eio04.15 / enhancedchannelmanager-qa43j: route through safe_regex
    # for ReDoS protection. On timeout, safe_regex.sub returns ``text``
    # unchanged, matching the runtime degradation the evaluator already
    # relies on (placeholders simply aren't expanded).
    return safe_regex.sub(_DATE_TOKEN_PATTERN, replace_match, text)
