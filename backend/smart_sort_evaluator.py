"""Shared priority and additive-points evaluation for Smart Sort."""

from dataclasses import dataclass
import math
import operator
from numbers import Real
from typing import Callable, Iterable


CODEC_RANK = {
    "av1": 5,
    "hevc": 4,
    "h265": 4,
    "vp9": 3,
    "h264": 2,
    "avc": 2,
    "vp8": 1,
    "mpeg2video": 0,
    "mpeg2": 0,
}

_PROBE_CRITERIA = frozenset(
    {"resolution", "bitrate", "framerate", "video_codec", "audio_channels"}
)
_BOOLEAN_CRITERIA = {
    "custom_streams": "is_custom",
    "catchup": "is_catchup",
    "failed": "failed",
    "black_screen": "black_screen",
    "low_fps": "low_fps",
    "low_bitrate": "low_bitrate",
    "unstable": "unstable",
    "stalled": "stalled",
}
_STREAM_METADATA_CRITERIA = frozenset(
    {"m3u_priority", "custom_streams", "catchup"}
)
# How streams that tie on every chosen criterion are ordered (bead ghevq,
# GH #1065): keep the channel's current order (the default since build
# 0.18.2-0147), or ascending stream ID (the rule before 0147).
TIE_ORDER_CURRENT = "current_order"
TIE_ORDER_STREAM_ID = "stream_id"
TIE_ORDERS = (TIE_ORDER_CURRENT, TIE_ORDER_STREAM_ID)
# Default order of the Priority health categories (first = sorted higher
# among deprioritized streams).
DEFAULT_FAILED_STREAM_SORT_ORDER = (
    "failed", "black_screen", "low_fps", "low_bitrate", "unstable", "stalled",
)
# Categories added after ``failed_stream_sort_order`` was first stored: a
# saved order without one gets it appended, so it still has a rank.
APPENDED_HEALTH_CATEGORIES = ("low_bitrate", "unstable", "stalled")
_DEFAULT_HEALTH_RANK = {
    category: index for index, category in enumerate(DEFAULT_FAILED_STREAM_SORT_ORDER)
}
_HEALTH_REASON_LABELS = {
    "black_screen": "black screen",
    "low_fps": "low FPS",
    "low_bitrate": "low bitrate",
    "unstable": "unstable playback",
    "stalled": "stalled during bitrate sample",
    "failed": "failed",
    "timeout": "timed out",
    "pending": "pending",
    "not_probed": "not probed",
}
_COMPARATORS: dict[str, Callable[[Real, Real], bool]] = {
    "==": operator.eq,
    "=": operator.eq,
    "eq": operator.eq,
    "!=": operator.ne,
    "ne": operator.ne,
    ">": operator.gt,
    "gt": operator.gt,
    ">=": operator.ge,
    "gte": operator.ge,
    "<": operator.lt,
    "lt": operator.lt,
    "<=": operator.le,
    "lte": operator.le,
}


@dataclass(frozen=True)
class StreamFacts:
    """Source-independent facts consumed by both Smart Sort modes."""

    stream_id: int
    probe_succeeded: bool = False
    probe_stats_available: bool = True
    resolution_height: int | float | None = None
    video_bitrate: int | float | None = None
    bitrate: int | float | None = None
    # True when the bitrates were measured in media time by the probe
    # (StreamStats.bitrate_media_seconds IS NOT NULL); False for ffprobe
    # metadata, no value, or a row stored before GH-1029.
    bitrate_measured: bool = False
    framerate: int | float | None = None
    video_codec: str | None = None
    m3u_priority: int | float | None = None
    audio_channels: int | float | None = None
    is_custom: bool | None = None
    is_catchup: bool | None = None
    failed: bool | None = None
    black_screen: bool | None = None
    low_fps: bool | None = None
    low_bitrate: bool | None = None
    unstable: bool | None = None
    # The probe's bitrate sample stalled (StreamStats.is_stalled, GH-1056).
    stalled: bool | None = None


def append_health_categories(order: Iterable[str]) -> list[str]:
    """``order`` with every category in APPENDED_HEALTH_CATEGORIES it lacks."""
    order = list(order)
    return order + [category for category in APPENDED_HEALTH_CATEGORIES if category not in order]


@dataclass(frozen=True)
class PointRule:
    """One validated points-mode comparison supplied by a caller."""

    criterion: str
    operator: str
    value: object
    points: int


def get_codec_rank(codec_name: str | None) -> int:
    """Return the legacy codec rank, including aliases and unknown-as-zero."""
    rank = _known_codec_rank(codec_name)
    return rank if rank is not None else 0


def _known_codec_rank(codec_name: object) -> int | None:
    if not isinstance(codec_name, str):
        return None
    return CODEC_RANK.get(codec_name.lower())


def _number(value: object) -> Real | None:
    if isinstance(value, bool) or not isinstance(value, Real):
        return None
    if isinstance(value, int):
        return value
    if not math.isfinite(value):
        return None
    return value


def _bitrate(facts: StreamFacts) -> Real | None:
    video_bitrate = _number(facts.video_bitrate)
    if video_bitrate:
        return video_bitrate
    return _number(facts.bitrate)


def bitrate_rank(measured: bool, video_bitrate: object, bitrate: object) -> tuple[int, Real]:
    """Bitrate ordering key, larger is better: measured first, then the rate.

    A media-time measurement (GH-1029) is an average; ffprobe metadata is
    often a declared peak, so the two are not comparable. Every measured
    stream ranks above every unmeasured one; within each group streams
    compare on video bitrate, falling back to overall bitrate (review P-3).
    Shared by the Bitrate criterion and the Channel Pipeline ``smart_sort``
    tie-breaker.
    """
    video = _number(video_bitrate)
    value = video if video else _number(bitrate)
    return (1 if measured else 0, value or 0)


def _priority_key_parts(
    facts: StreamFacts,
    criterion: str,
    *,
    include_probe_facts: bool,
) -> tuple[Real, ...]:
    """Negated key components for one criterion (ascending sort, best first)."""
    if criterion == "bitrate":
        if not include_probe_facts:
            return (0, 0)
        measured, value = bitrate_rank(facts.bitrate_measured, facts.video_bitrate, facts.bitrate)
        return (-measured, -value)
    return (-_priority_value(facts, criterion, include_probe_facts=include_probe_facts),)


def _priority_value(
    facts: StreamFacts,
    criterion: str,
    *,
    include_probe_facts: bool,
) -> Real:
    if criterion in _PROBE_CRITERIA and not include_probe_facts:
        return 0
    if criterion == "resolution":
        return _number(facts.resolution_height) or 0
    if criterion == "bitrate":
        return _bitrate(facts) or 0
    if criterion == "framerate":
        return _number(facts.framerate) or 0
    if criterion == "video_codec":
        return get_codec_rank(facts.video_codec)
    if criterion == "m3u_priority":
        return _number(facts.m3u_priority) or 0
    if criterion == "audio_channels":
        return _number(facts.audio_channels) or 0
    if criterion == "custom_streams":
        return 1 if facts.is_custom is True else 0
    if criterion == "catchup":
        return 1 if facts.is_catchup is True else 0
    return 0


def health_deprioritization_category(
    facts: StreamFacts,
    *,
    strategy: str,
    deprioritize_failed: bool,
    deprioritize_black_screen: bool,
    deprioritize_low_fps: bool,
    deprioritize_low_bitrate: bool = False,
    deprioritize_unstable: bool = False,
    deprioritize_stalled: bool = False,
) -> str | None:
    """Return the canonical Priority health category used before criteria.

    A stall is checked right after a failed probe: a stream whose delivery
    stopped is the stronger verdict on a stream that also reads low quality.
    """
    if strategy != "priority" or not deprioritize_failed:
        return None
    if facts.failed is True or not facts.probe_stats_available:
        return "failed"
    if deprioritize_stalled and facts.stalled is True:
        return "stalled"
    if deprioritize_black_screen and facts.black_screen is True:
        return "black_screen"
    if deprioritize_low_fps and facts.low_fps is True:
        return "low_fps"
    if deprioritize_low_bitrate and facts.low_bitrate is True:
        return "low_bitrate"
    if deprioritize_unstable and facts.unstable is True:
        return "unstable"
    return None


def health_deprioritization_reason(
    facts: StreamFacts,
    category: str | None,
    probe_status: object,
) -> str | None:
    """Preserve a truthful operator reason within the canonical category."""
    if category is None:
        return None
    if category != "failed":
        return category
    if not facts.probe_stats_available:
        return "not_probed"
    if probe_status in ("failed", "timeout", "pending"):
        return probe_status
    return "failed"


def health_deprioritization_label(reason: str) -> str:
    """Return a human-readable audit label for a health reason."""
    return _HEALTH_REASON_LABELS.get(reason, reason)


def _health_bucket(
    facts: StreamFacts,
    failed_rank: dict[str, int],
    *,
    deprioritize_failed: bool,
    deprioritize_black_screen: bool,
    deprioritize_low_fps: bool,
    deprioritize_low_bitrate: bool,
    deprioritize_unstable: bool,
    deprioritize_stalled: bool,
) -> int | None:
    category = health_deprioritization_category(
        facts,
        strategy="priority",
        deprioritize_failed=deprioritize_failed,
        deprioritize_black_screen=deprioritize_black_screen,
        deprioritize_low_fps=deprioritize_low_fps,
        deprioritize_low_bitrate=deprioritize_low_bitrate,
        deprioritize_unstable=deprioritize_unstable,
        deprioritize_stalled=deprioritize_stalled,
    )
    if category is None:
        return None
    return failed_rank.get(category, _DEFAULT_HEALTH_RANK[category])


def _current_order_tie_key(
    streams: list[StreamFacts],
    current_order: Iterable[int] | None,
    tie_order: str = TIE_ORDER_CURRENT,
) -> Callable[[StreamFacts], tuple[int, ...]]:
    """Final tie-break for streams equal on every chosen criterion.

    ``tie_order`` is the ``stream_sort_tie_order`` setting (bead ghevq):

    * ``"current_order"`` (default, GH #1065): tied streams keep their current
      relative order, so an admin's manual reorder survives a re-sort.
      ``current_order`` is the channel's stream list; when omitted, the order
      of ``streams`` is the current order (every caller passes the channel's
      list as-is). A stream with no current position sorts after the
      positioned streams it ties with, then by ascending stream ID.
    * ``"stream_id"``: tied streams are ordered by ascending stream ID, the
      rule before build 0.18.2-0147; ``current_order`` is ignored.

    Either way the result is a pure function of (criteria, stream facts,
    tie order, current order). An unknown ``tie_order`` raises ``ValueError``.
    """
    if tie_order == TIE_ORDER_STREAM_ID:
        return lambda facts: (facts.stream_id,)
    if tie_order != TIE_ORDER_CURRENT:
        raise ValueError(f"Unknown Smart Sort tie order: {tie_order!r}")
    order = (
        [facts.stream_id for facts in streams]
        if current_order is None
        else list(current_order)
    )
    position: dict[int, int] = {}
    for index, stream_id in enumerate(order):
        position.setdefault(stream_id, index)
    unpositioned = len(order)
    return lambda facts: (position.get(facts.stream_id, unpositioned), facts.stream_id)


def _priority_sort_key(
    facts: StreamFacts,
    criteria: tuple[str, ...],
    failed_rank: dict[str, int],
    *,
    deprioritize_failed: bool,
    deprioritize_black_screen: bool,
    deprioritize_low_fps: bool,
    deprioritize_low_bitrate: bool,
    deprioritize_unstable: bool,
    deprioritize_stalled: bool,
) -> tuple:
    """Build the lexicographic health-then-criteria key (ties broken by caller)."""
    bucket = _health_bucket(
        facts,
        failed_rank,
        deprioritize_failed=deprioritize_failed,
        deprioritize_black_screen=deprioritize_black_screen,
        deprioritize_low_fps=deprioritize_low_fps,
        deprioritize_low_bitrate=deprioritize_low_bitrate,
        deprioritize_unstable=deprioritize_unstable,
        deprioritize_stalled=deprioritize_stalled,
    )
    include_probe_facts = facts.probe_succeeded or bucket is not None
    criterion_key = tuple(
        part
        for criterion in criteria
        for part in _priority_key_parts(
            facts,
            criterion,
            include_probe_facts=include_probe_facts,
        )
    )
    health_key = (0, 0) if bucket is None else (1, bucket)
    return health_key + criterion_key


def sort_streams_by_priority(
    streams: Iterable[StreamFacts],
    criteria: Iterable[str],
    *,
    deprioritize_failed: bool = True,
    deprioritize_black_screen: bool = True,
    deprioritize_low_fps: bool = True,
    deprioritize_low_bitrate: bool = False,
    deprioritize_unstable: bool = False,
    deprioritize_stalled: bool = False,
    failed_stream_sort_order: Iterable[str] | None = None,
    current_order: Iterable[int] | None = None,
    tie_order: str = TIE_ORDER_CURRENT,
) -> list[int]:
    """Sort normalized facts using current priority-mode semantics.

    Final ties follow ``tie_order``; see :func:`_current_order_tie_key`.
    """
    streams = list(streams)
    tie_key = _current_order_tie_key(streams, current_order, tie_order)
    criteria = tuple(criteria)
    fail_order = append_health_categories(
        failed_stream_sort_order
        if failed_stream_sort_order is not None
        else DEFAULT_FAILED_STREAM_SORT_ORDER
    )
    failed_rank = {category: index for index, category in enumerate(fail_order)}
    return [
        facts.stream_id
        for facts in sorted(
            streams,
            key=lambda facts: _priority_sort_key(
                facts,
                criteria,
                failed_rank,
                deprioritize_failed=deprioritize_failed,
                deprioritize_black_screen=deprioritize_black_screen,
                deprioritize_low_fps=deprioritize_low_fps,
                deprioritize_low_bitrate=deprioritize_low_bitrate,
                deprioritize_unstable=deprioritize_unstable,
                deprioritize_stalled=deprioritize_stalled,
            )
            + tie_key(facts),
        )
    ]


def _points_value(facts: StreamFacts, criterion: str) -> Real | bool | None:
    if criterion == "resolution":
        return _number(facts.resolution_height)
    if criterion == "bitrate":
        return _bitrate(facts)
    if criterion == "framerate":
        return _number(facts.framerate)
    if criterion == "video_codec":
        return _known_codec_rank(facts.video_codec)
    if criterion == "m3u_priority":
        return _number(facts.m3u_priority)
    if criterion == "audio_channels":
        return _number(facts.audio_channels)
    attribute = _BOOLEAN_CRITERIA.get(criterion)
    if attribute is None:
        return None
    value = getattr(facts, attribute)
    return value if type(value) is bool else None


def _rule_matches(facts: StreamFacts, rule: PointRule) -> bool:
    comparator = _COMPARATORS.get(rule.operator)
    if comparator is None:
        return False

    actual = _points_value(facts, rule.criterion)
    if actual is None:
        return False

    if rule.criterion in _BOOLEAN_CRITERIA:
        if type(rule.value) is not bool or rule.operator not in {"==", "=", "eq", "!=", "ne"}:
            return False
        return comparator(actual, rule.value)

    if rule.criterion == "video_codec":
        expected = _known_codec_rank(rule.value)
    else:
        expected = _number(rule.value)
    if expected is None:
        return False
    return comparator(actual, expected)


def evaluate_points(facts: StreamFacts, rules: Iterable[PointRule]) -> int:
    """Return the sum of every matching rule's signed points."""
    return sum(rule.points for rule in rules if _rule_matches(facts, rule))


def sort_streams_by_points(
    streams: Iterable[StreamFacts],
    rules: Iterable[PointRule],
    *,
    current_order: Iterable[int] | None = None,
    tie_order: str = TIE_ORDER_CURRENT,
) -> list[int]:
    """Sort by total points descending; equal totals follow ``tie_order``."""
    streams = list(streams)
    tie_key = _current_order_tie_key(streams, current_order, tie_order)
    rules = tuple(rules)
    return [
        facts.stream_id
        for facts in sorted(
            streams,
            key=lambda facts: (-evaluate_points(facts, rules),) + tie_key(facts),
        )
    ]


def stream_metadata_criteria(
    strategy: str,
    *,
    priority_criteria: Iterable[str] = (),
    point_rules: Iterable[PointRule] = (),
) -> frozenset[str]:
    """Return Dispatcharr-backed facts required by the selected strategy."""
    if strategy == "priority":
        criteria = priority_criteria
    elif strategy == "points":
        criteria = (rule.criterion for rule in point_rules)
    else:
        raise ValueError(f"Unknown Smart Sort strategy: {strategy!r}")
    return frozenset(criteria) & _STREAM_METADATA_CRITERIA


def sort_streams(
    streams: Iterable[StreamFacts],
    *,
    strategy: str,
    priority_criteria: Iterable[str] = (),
    point_rules: Iterable[PointRule] = (),
    deprioritize_failed: bool = True,
    deprioritize_black_screen: bool = True,
    deprioritize_low_fps: bool = True,
    deprioritize_low_bitrate: bool = False,
    deprioritize_unstable: bool = False,
    deprioritize_stalled: bool = False,
    failed_stream_sort_order: Iterable[str] | None = None,
    current_order: Iterable[int] | None = None,
    tie_order: str = TIE_ORDER_CURRENT,
) -> list[int]:
    """Dispatch normalized facts through the explicitly selected strategy.

    Equal streams follow ``tie_order`` (the ``stream_sort_tie_order``
    setting): ``"current_order"`` keeps ``current_order``, which defaults to
    the order of ``streams`` (GH #1065); ``"stream_id"`` orders them by
    ascending stream ID (bead ghevq).
    """
    if strategy == "points":
        return sort_streams_by_points(
            streams, point_rules, current_order=current_order, tie_order=tie_order
        )
    if strategy == "priority":
        return sort_streams_by_priority(
            streams,
            priority_criteria,
            deprioritize_failed=deprioritize_failed,
            deprioritize_black_screen=deprioritize_black_screen,
            deprioritize_low_fps=deprioritize_low_fps,
            deprioritize_low_bitrate=deprioritize_low_bitrate,
            deprioritize_unstable=deprioritize_unstable,
            deprioritize_stalled=deprioritize_stalled,
            failed_stream_sort_order=failed_stream_sort_order,
            current_order=current_order,
            tie_order=tie_order,
        )
    raise ValueError(f"Unknown Smart Sort strategy: {strategy!r}")
