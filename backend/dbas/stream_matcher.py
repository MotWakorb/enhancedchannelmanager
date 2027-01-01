"""4-tier stream matcher for DBAS Phase-2 channel restore (PURE function).

This module implements the stream-matching fallback ladder that the channels
importer (bead ``enhancedchannelmanager-0i2vt.14``, integration umbrella) runs
when re-attaching an archived channel's embedded streams to the streams that
already exist on the *destination* Dispatcharr instance.

Bead: ``enhancedchannelmanager-al6e3`` (split 3/4 of ``0i2vt.14``).

WHY a pure function. The matcher is the hardest, most correctness-sensitive
piece of the channels importer, and the epic success signal is a ">99% match
rate" assertion over a production-shaped seed snapshot (bead
``enhancedchannelmanager-zqtjj``). To unit-test the matching *logic* exhaustively
without a live Dispatcharr instance, the matcher does ZERO I/O: the caller
fetches the destination instance's streams (``get_streams``) and passes them in
as ``candidates``. Same inputs → same output, deterministic, no global state, no
network, no DB. The live ">99%" signal is a SEPARATE integration test that
depends on the seeded test instance (``zqtjj``) — see the module-level NOTE.

----------------------------------------------------------------------------
THE 4-TIER LADDER (strongest signal first; first tier that hits wins)
----------------------------------------------------------------------------

A Dispatcharr stream's *identity* is its upstream URL — a stream literally IS a
playable URL with a display name, ingested from an M3U provider
(``m3u_account``). This is the key difference from the ADR-008 *channel* dedup
matcher (``backend/services/dedup_matcher.py``), which is name-first because a
*channel* is a human-named container. A *stream* is URL-first. The ladder is
therefore ordered by how strongly each signal proves "this destination stream
is the same upstream stream the archive recorded":

* **Tier 1 — EXACT URL.** The archived stream's ``url`` equals a destination
  stream's ``url`` (case-sensitive; a URL path/query is case-significant).
  This is the canonical stream identity — the same provider serving the same
  endpoint. Strongest possible signal; never a false positive.

* **Tier 2 — EXACT NAME + SAME PROVIDER.** Same display name (after the shared
  conservative normalization) AND same ``m3u_account`` provider id. Covers the
  common case where a provider rotated its stream URLs (token refresh, CDN
  hostname change) but kept the channel line-up stable: the URL no longer
  matches (Tier 1 missed) but "same name from the same provider" is a high-
  confidence same-stream signal. Among the candidates that satisfy the tier, a
  candidate whose RAW ``name`` is byte-identical to the archived stream's RAW
  ``name`` is PREFERRED over one that only matches after case-folding — see
  "RAW-NAME PREFERENCE" below.

* **Tier 3 — EXACT NORMALIZED NAME (any provider).** Same normalized display
  name, regardless of provider. Covers a cross-provider migration (the operator
  restored onto an instance whose M3U accounts are different ids / different
  providers, but carry an equivalently-named stream). Looser than Tier 2 — the
  provider is not pinned — so it sits below it. Carries the same RAW-NAME
  PREFERENCE as Tier 2.

* **Tier 4 — FUZZY NORMALIZED NAME.** ``token_set_ratio`` of the normalized
  names ≥ :data:`STREAM_FUZZY_FLOOR`. Last resort before giving up: catches
  minor name drift (quality-tag reorder, punctuation, ``HD`` vs ``FHD``) that
  exact-normalized comparison misses. Reuses the exact RapidFuzz scorer and the
  ReDoS-hardened LOCALS normalizer the ADR-008 dedup matcher already ships, so
  the two matchers cannot drift on normalization.

* **MISS (Tier 0).** No tier hit. The matcher returns ``(MatchTier.MISS, None)``.
  The caller's custom-stream fallback (bead ``enhancedchannelmanager-ahygg``)
  takes over: it synthesizes a custom-stream M3U account for the orphan and
  logs a WARN so operators see when the heuristic fires. That synthesis is NOT
  this bead — this bead only *reports* the miss.

----------------------------------------------------------------------------
RAW-NAME PREFERENCE INSIDE THE EXACT-NAME TIERS (bead ``…-ixdaw``, drill run 4)
----------------------------------------------------------------------------

:func:`_normalized_name` case-folds, so two destination streams whose names
differ ONLY in capitalisation are indistinguishable to Tiers 2 and 3. Drill run
4 (2026-08-05) measured the consequence on a real channel seeded with

    ``'TX | DALLAS | PBS KERA'`` (id 102) and ``'TX | Dallas | PBS KERA'`` (id 101)

on the same provider: BOTH archived slots satisfied Tier 2 against BOTH
candidates, the lowest-id tie-break handed both of them **101**, and id 102 — a
byte-identical name match for the first slot — sat unused. Downstream that costs
the channel a stream, or (unguarded) a duplicate id in the channel PATCH that
Dispatcharr rejects with ``unique_channel_stream``.

So, WITHIN each exact-name tier: among the candidates that already satisfy that
tier's predicate (for Tier 2 that includes the same-provider condition), if any
have ``candidate["name"] == stream["name"]`` EXACTLY, the selection is restricted
to those. The lowest-id tie-break then applies inside whichever set was selected.

This is strictly an improvement, never a behaviour change:

* no candidate is a raw-name match → the selected set is unchanged and the
  result is byte-identical to the pre-fix behaviour;
* exactly one is → it is unambiguously the right stream;
* several are → the existing lowest-id tie-break still decides, so the function
  stays deterministic and order-independent.

The tier NUMBER is unaffected: a raw-name hit inside Tier 2 is still Tier 2. The
ladder's tier integers are public contract and are asserted by the tests.

----------------------------------------------------------------------------
A REDACTED URL IS NOT AN IDENTITY (bead ``…-1td94``, live on 0.29.0 2026-08-20)
----------------------------------------------------------------------------

The ladder's first principle — "a stream IS a playable URL" — has a corollary the
original ladder did not state, and a credential redactor then walked straight
into. Bead ``…-msqf7`` rewrites the credential PATH SEGMENTS of an Xtream Codes
stream URL rather than dropping the address, so what the archive carries is::

    http://provider:9191/live/***REDACTED***/***REDACTED***/53.ts

That string is not a weaker identity. It is the RECORD THAT AN IDENTITY WAS
REMOVED — and two records of an absence are byte-equal to each other. The
placeholder ``custom_stream_fallback`` synthesizes from the archived record
inherits the same string, so the placeholder became a perfect Tier-1 match for
the record that produced it, permanently outranking the real stream that arrives
later once the operator re-credentials the replica::

    archived RAW url       -> tier=1 match_id=118   (real stream)
    archived REDACTED url  -> tier=1 match_id=7     (the placeholder itself)

53 of the replica's 59 channels sat on match_id=7 and fetched HTTP 404. Closing
Tier 1 alone only moved the wrong answer one rung down: Tiers 2–4 admitted both
rows on an identical name and the lowest-id tie-break still chose the dead one,
because the placeholder was created first. So the rule is stated in two places
and both are needed:

* a SENTINEL-BEARING archived url does not participate in Tier 1 at all;
* inside EVERY tier, a candidate that can serve outranks one that cannot
  (:func:`_select_in_tier`) — deprioritized, never excluded, so a cycle with no
  live stream yet still re-finds its own placeholder instead of synthesizing a
  second one beside it.

Neither changes which tier fires, so spike ``xp6mp`` ruling 1b and bead
``…-efvyg``'s Tier-3 floor for sync are untouched. "Can serve" is
:func:`credential_sentinel.url_can_serve`, the one predicate every site in this
subsystem asks the question through; the sentinel string itself is ``…-msqf7``'s
to define and is never spelled out here.

----------------------------------------------------------------------------
A NAME DOES NOT CROSS BETWEEN CUSTOM AND PROVIDER (bead ``…-mkhk1``)
----------------------------------------------------------------------------

A custom stream is an address the operator typed in, under Dispatcharr's locked
``custom`` account (``is_custom: true``). Its name says nothing about which
provider feed, if any, carries the same content. A DBAS restore onto an empty
Dispatcharr 0.35.1 measured the consequence: the channel whose only stream was
the custom ``Synthetic Local Weather`` came back holding the provider stream
``Synthetic News``, because the two names share a word and ``token_set_ratio``
put them above the floor. The run reported ``success`` and said nothing.

So the NAME tiers (2, 3 and 4) only pair streams of the same kind: custom with
custom, provider with provider. Tier 1 is exempt, because an equal address is
the same feed. ECM's own restore placeholders are created under the synthetic
restore account and Dispatcharr marks them ``is_custom: false``, so they stay
on the provider side, where their archived streams came from. A custom stream
the ladder cannot place is the caller's to handle; the channels importer leaves
it off the channel and names it in the report rather than inventing one.

SOURCING NOTE (read the report / bead comment for the full provenance trail):
the repo has **no pre-written 4-tier *stream* ladder** to copy — ``0i2vt.14``
refers to "sub-spike output" that was never committed as a doc or bead, and the
DBAS threat model / restore-contracts docs are silent on matching mechanics.
This ladder is therefore *derived*, not invented blindly: every primitive it
uses (the conservative + LOCALS normalizers, the ``token_set_ratio`` scorer,
the lowest-id tie-break, the ReDoS posture) is reused verbatim from the shipped,
reviewed ADR-008 dedup matcher. The tier *ordering* (URL > name+provider >
name > fuzzy > miss) is the defensible choice for stream identity and is flagged
as a confirm-me item for the code reviewer / PO in the bead report.

----------------------------------------------------------------------------
DETERMINISM CONTRACT
----------------------------------------------------------------------------

* PURE: no I/O, no DB, no network, no global mutable state.
* NO INPUT MUTATION: neither ``stream`` nor any ``candidates`` element is
  modified; the function only reads.
* DETERMINISTIC TIE-BREAK: within the winning tier, if several candidates tie,
  the candidate with the **lowest integer ``id``** wins. Mirrors the ADR-008
  dedup matcher's lowest-id rule (there the id is a UUID string; here a
  Dispatcharr stream id is an int, so it is a numeric min). Same inputs always
  produce the same ``(tier, id)`` regardless of candidate list order. In the
  exact-name tiers the tie-break runs over the raw-name-preferred subset when
  one exists (see RAW-NAME PREFERENCE) — still a pure, order-independent min.

Conventions (``docs/style_guide.md``): ``int, Enum`` with self-describing
values; ``snake_case``; Google-style docstrings; lazy ``%`` logging; no bare
``re.*`` on dynamically-built patterns (this module builds no regex — it reuses
the dedup matcher's pre-compiled, ``nosemgrep``-annotated patterns).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from enum import IntEnum

# Reuse the shipped ADR-008 matcher primitives rather than re-implementing them
# (engineering-discipline: reuse before creating). ``_normalize`` is the ONE
# shared, ReDoS-hardened name cleaner; ``NameCleanMode`` selects its
# aggressiveness; ``fuzz.token_set_ratio`` is the exact scorer the dedup path
# uses. Importing these guarantees the stream matcher and the channel dedup
# matcher cannot drift on normalization or scoring.
from rapidfuzz import fuzz

from credential_sentinel import url_can_serve
from services.dedup_matcher import NameCleanMode, _normalize

logger = logging.getLogger(__name__)


class MatchTier(IntEnum):
    """Which rung of the 4-tier ladder produced a match (or MISS).

    Self-describing values usable directly as the public ``tier`` return: a
    caller / log line / test reads ``MatchTier.EXACT_URL`` without needing extra
    context. Ordered by signal strength — the ``IntEnum`` integer value IS the
    tier number the bead's contract speaks of (``match_stream -> (tier:int, …)``)
    so ``int(MatchTier.EXACT_URL) == 1``. ``MISS`` is ``0``: "no tier hit", a
    falsy sentinel that reads naturally as "below tier 1".
    """

    MISS = 0
    EXACT_URL = 1
    EXACT_NAME_SAME_PROVIDER = 2
    EXACT_NORMALIZED_NAME = 3
    FUZZY_NORMALIZED_NAME = 4


# Minimum ``token_set_ratio`` (normalized to [0.0, 1.0]) a Tier-4 fuzzy pair
# must reach to be admitted as a match. Set to the same value as the ADR-008
# dedup ``CONFIDENCE_FLOOR`` (0.60) deliberately: it is the project's vetted,
# defense-in-depth floor for "this fuzzy name pair is the same thing", so the
# stream matcher does not introduce a second, divergent fuzzy threshold. A
# stream restore is operator-trusted input (ADR-012 D11) and a Tier-4 miss is
# *safe* — it falls through to the custom-stream account, not to a wrong
# attachment — so the floor need not be stricter than the dedup floor.
#
# Defined locally (not imported from ``confidence_constants``) so the two floors
# can diverge later by an explicit edit + test change rather than silently
# coupling the stream-restore policy to the live-dedup policy. If they should be
# unified, that is an ADR addendum, not a hidden import.
STREAM_FUZZY_FLOOR: float = 0.60


def _stream_id(candidate: Mapping) -> int | None:
    """Return a candidate stream's integer ``id``, or ``None`` if unusable.

    A candidate with no ``id`` (or a non-int id) cannot be returned as a match
    target — the caller needs a concrete destination id to attach — so such a
    candidate is silently skipped by every tier. Defensive against a malformed
    archive/candidate; never raises.
    """
    raw = candidate.get("id")
    if isinstance(raw, bool):  # bool is an int subclass — reject explicitly.
        return None
    if isinstance(raw, int):
        return raw
    return None


def _normalized_name(record: Mapping) -> str:
    """Conservatively-normalized display name of a stream record.

    Reuses the ADR-008 ``_normalize`` (CONSERVATIVE mode: NFC → strip a leading
    ``N | `` channel-number prefix → lowercase → strip) so exact-name tiers
    compare on the same canonical form the rest of the system uses. Returns
    ``""`` for a missing/blank name (an un-matchable empty string).
    """
    name = record.get("name")
    if not isinstance(name, str) or not name:
        return ""
    return _normalize(name, mode=NameCleanMode.CONSERVATIVE)


def _provider_id(record: Mapping) -> object:
    """Return a stream record's provider (``m3u_account``) id, or ``None``.

    Used only for the Tier-2 same-provider equality. Returned as-is (int id on
    real data) so two records match iff their providers are equal AND present;
    a ``None`` provider never equals another ``None`` for matching purposes —
    the Tier-2 check guards against that explicitly.
    """
    return record.get("m3u_account")


def _is_custom(record: Mapping) -> bool:
    """Whether a stream record says it is a custom stream (``is_custom: true``)."""
    return record.get("is_custom") is True


def archived_stream_is_custom(
    stream: Mapping, custom_account_ids: frozenset[int] = frozenset()
) -> bool:
    """Whether an ARCHIVED stream was a custom stream on the source.

    Bead ``…-mkhk1``. The backup records ``is_custom`` from this release on; an
    archive written earlier does not, so a stream archived under one of the
    source's locked ``custom`` accounts (``custom_account_ids``, read from the
    archive's M3U accounts) counts as custom too. Either signal is enough.

    Args:
        stream: The archived stream record.
        custom_account_ids: The SOURCE ids of the archive's locked M3U accounts.

    Returns:
        True when the archived stream was a custom stream.
    """
    if _is_custom(stream):
        return True
    account = stream.get("m3u_account")
    if isinstance(account, bool) or not isinstance(account, int):
        return False
    return account in custom_account_ids


def match_stream(
    stream: Mapping,
    candidates: Sequence[Mapping],
    *,
    allow_fuzzy: bool = True,
    stream_is_custom: bool | None = None,
) -> tuple[int, int | None]:
    """Match one archived ``stream`` against destination ``candidates``.

    PURE. Runs the 4-tier ladder (see the module docstring) and returns the
    first tier that hits, with the destination stream id it matched. Performs
    no I/O — ``candidates`` are the destination instance's existing streams,
    already fetched by the caller.

    Args:
        stream: The archived stream record from the backup artifact. Read for
            ``url`` (Tier 1), ``name`` (Tiers 2–4), and ``m3u_account``
            (Tier 2). A Mapping (dict) — never mutated.
        candidates: The destination instance's existing streams, each a Mapping
            carrying at least ``id`` plus the same fields. Never mutated. May be
            empty (→ MISS). Order does not affect the result (deterministic
            tie-break).
        allow_fuzzy: Whether Tier-4 fuzzy (``token_set_ratio``) matching is
            permitted. ``True`` (default) keeps the full 4-tier ladder — the
            DBAS one-shot archive restore behaviour. ``False`` FLOORS the ladder
            at Tier-3 exact-normalized: a Tier-4 fuzzy candidate is NOT admitted
            and the call returns ``MISS`` instead. The cross-instance sync path
            (epic ``i39wu``, spike ``xp6mp`` ruling 1b) passes ``allow_fuzzy``
            from the per-``SyncTarget`` ``fuzzy_stream_matching`` flag (default
            off) so a continuous sync does not let a fuzzy name guess silently
            shadow a real stream on every cycle.
        stream_is_custom: Whether the archived ``stream`` is a custom stream.
            ``None`` (default) reads the record's own ``is_custom``. A caller
            holding an archive passes :func:`archived_stream_is_custom`, which
            also recognises an archive written before the flag was recorded.
            The NAME tiers (2-4) only admit candidates of the same kind: see
            "A NAME DOES NOT CROSS BETWEEN CUSTOM AND PROVIDER" below.

    Returns:
        ``(tier, match_id)`` where ``tier`` is the :class:`MatchTier` integer of
        the winning rung (``1``–``4``) and ``match_id`` is the destination
        stream id, OR ``(MatchTier.MISS, None)`` == ``(0, None)`` when no tier
        hits (empty candidates, or every tier missed). ``MatchTier`` is an
        ``IntEnum`` so the returned value satisfies the ``tier: int`` contract
        directly.

    Tie-break:
        Within the winning tier, the candidate with the lowest integer ``id``
        wins. Deterministic regardless of ``candidates`` order.
    """
    if not candidates:
        return (MatchTier.MISS, None)

    # DERIVED TIER ORDER (bead 1zwmr, confirmed correct):
    # T1 EXACT_URL > T2 EXACT_NAME_SAME_PROVIDER > T3 EXACT_NORMALIZED_NAME > T4 FUZZY >= 0.60
    # Sub-spike 0i2vt.14 referenced this ordering but was NEVER committed as a doc or bead.
    # This ordering is derived from the stream-is-URL-first identity principle (see module
    # docstring "SOURCING NOTE") and locked by unit tests in tests/dbas/test_stream_matcher.py.

    # ---- Tier 1: EXACT URL (case-sensitive — a URL is case-significant). ----
    # A REDACTED url is excluded here, and that exclusion is the whole of bead
    # ``…-1td94``'s identity half: it is not a weaker identity, it is the ABSENCE
    # of one, and comparing two absences for equality manufactures a perfect
    # match out of nothing. See "A REDACTED URL IS NOT AN IDENTITY" above. The
    # candidate side needs no guard: ``stream_url`` is servable here, so a
    # sentinel-bearing candidate cannot be equal to it.
    stream_url = stream.get("url")
    if isinstance(stream_url, str) and url_can_serve(stream_url):
        match_id = _lowest_id_where(
            candidates,
            lambda c: c.get("url") == stream_url,
        )
        if match_id is not None:
            return (MatchTier.EXACT_URL, match_id)

    # From here on only candidates of the archived stream's own kind are
    # considered (bead ``…-mkhk1``, module docstring). Tier 1 above is exempt:
    # an equal address is the same feed whoever owns the row.
    if stream_is_custom is None:
        stream_is_custom = _is_custom(stream)
    candidates = [c for c in candidates if _is_custom(c) == stream_is_custom]
    if not candidates:
        return (MatchTier.MISS, None)

    # Normalize the archived stream's name ONCE; reused by Tiers 2–4.
    norm_stream_name = _normalized_name(stream)

    # A stream with no usable name can only match on URL (Tier 1, already
    # tried). Skip the name-based tiers — they would compare against "".
    if not norm_stream_name:
        return (MatchTier.MISS, None)

    # The archived stream's RAW (un-normalized) name. Within the exact-name
    # tiers a candidate carrying this name byte-for-byte beats one that only
    # matches after case-folding — see the module docstring's "RAW-NAME
    # PREFERENCE" section (bead …-ixdaw). ``norm_stream_name`` is non-empty here,
    # so ``name`` is necessarily a non-empty ``str``.
    raw_stream_name = stream.get("name")

    # ---- Tier 2: EXACT NORMALIZED NAME + SAME PROVIDER. ----
    stream_provider = _provider_id(stream)
    if stream_provider is not None:
        match_id = _select_in_tier(
            candidates,
            lambda c: (
                _provider_id(c) == stream_provider
                and _normalized_name(c) == norm_stream_name
            ),
            raw_name=raw_stream_name,
        )
        if match_id is not None:
            return (MatchTier.EXACT_NAME_SAME_PROVIDER, match_id)

    # ---- Tier 3: EXACT NORMALIZED NAME (any provider). ----
    match_id = _select_in_tier(
        candidates,
        lambda c: _normalized_name(c) == norm_stream_name,
        raw_name=raw_stream_name,
    )
    if match_id is not None:
        return (MatchTier.EXACT_NORMALIZED_NAME, match_id)

    # ---- Tier 4: FUZZY NORMALIZED NAME (>= STREAM_FUZZY_FLOOR). ----
    # Floored off for the sync path (allow_fuzzy=False, ruling 1b): a fuzzy name
    # guess is not admitted; the call returns MISS so the orphan falls through to
    # the custom-stream fallback rather than silently attaching a wrong stream.
    if not allow_fuzzy:
        return (MatchTier.MISS, None)

    # SERVABLE FIRST, same rule as :func:`_select_in_tier` applies to Tiers 2–3:
    # a dead candidate is considered only when nothing that can actually stream
    # reaches the floor. Expressed as two passes rather than folded into the
    # scoring, because servability is not a better SCORE — it is a filter applied
    # ahead of the score, and mixing the two would let a barely-admissible live
    # name beat a much closer live one.
    best_id = _best_fuzzy_id(candidates, norm_stream_name, servable_only=True)
    if best_id is None:
        best_id = _best_fuzzy_id(candidates, norm_stream_name, servable_only=False)
    if best_id is not None:
        return (MatchTier.FUZZY_NORMALIZED_NAME, best_id)

    return (MatchTier.MISS, None)


def _best_fuzzy_id(
    candidates: Sequence[Mapping],
    norm_stream_name: str,
    *,
    servable_only: bool,
) -> int | None:
    """Highest-scoring Tier-4 candidate at or above the floor, lowest id on a tie.

    Iterates explicitly rather than reusing the filtering helpers: this is the
    only tier where candidates can score *differently*, so the winner is a best
    ``(score, id)`` rather than a min over an admitted set.

    Args:
        candidates: The destination streams to scan (never mutated).
        norm_stream_name: The archived stream's already-normalized name.
        servable_only: When True, skip any candidate whose ``url`` cannot serve
            (:func:`url_can_serve`) — the first of the two passes Tier 4 runs.

    Returns:
        The chosen ``id``, or ``None`` when no candidate reaches
        :data:`STREAM_FUZZY_FLOOR`.
    """
    best_score = STREAM_FUZZY_FLOOR
    best_id: int | None = None
    for candidate in candidates:
        cand_id = _stream_id(candidate)
        if cand_id is None:
            continue
        if servable_only and not url_can_serve(candidate.get("url")):
            continue
        norm_cand_name = _normalized_name(candidate)
        if not norm_cand_name:
            continue
        score = fuzz.token_set_ratio(norm_stream_name, norm_cand_name) / 100.0
        if score < STREAM_FUZZY_FLOOR:
            continue
        if best_id is None or score > best_score or (
            score == best_score and cand_id < best_id
        ):
            best_score = score
            best_id = cand_id
    return best_id


def _lowest_id_where(
    candidates: Sequence[Mapping],
    predicate,
) -> int | None:
    """Lowest integer ``id`` among candidates satisfying ``predicate``.

    The deterministic tie-break for the exact tiers (1–3): when several
    candidates match, the lowest stream id wins, independent of list order.
    Candidates with no usable integer id are skipped. Returns ``None`` when no
    candidate matches.

    Args:
        candidates: The destination streams to scan (never mutated).
        predicate: A callable ``Mapping -> bool`` selecting matching candidates.

    Returns:
        The minimum matching ``id``, or ``None`` if none match.
    """
    best: int | None = None
    for candidate in candidates:
        cand_id = _stream_id(candidate)
        if cand_id is None:
            continue
        if predicate(candidate) and (best is None or cand_id < best):
            best = cand_id
    return best


def _select_in_tier(
    candidates: Sequence[Mapping],
    predicate,
    *,
    raw_name,
) -> int | None:
    """Choose one candidate from those a tier admits: SERVABLE first, then raw name.

    The selection order inside a tier, strongest discriminator first:

    1. **Can it serve?** A candidate whose ``url`` is absent or carries the
       redaction sentinel cannot stream anything (:func:`url_can_serve`). If ANY
       admitted candidate can serve, the choice is made among those alone.
    2. **Byte-identical raw name** (bead ``…-ixdaw``), inside whichever set step
       1 left.
    3. **Lowest integer id**, inside whichever set step 2 left.

    WHY SERVABILITY OUTRANKS THE RAW NAME. Both are tie-breaks among candidates
    the tier already considers the same stream, so neither changes WHICH tier
    fires. Between "spelled the same way" and "actually plays", playing wins:
    matching a dead row over a live one costs the channel its content, while
    matching the case-folded name of a live row costs nothing an operator can
    see. Bead ``…-1td94`` measured the alternative — placeholder id 7 and real
    stream id 118 both satisfied Tier 3, and the lowest-id rule handed back the
    dead one on every cycle, permanently.

    DEPRIORITIZED, NEVER EXCLUDED. When NOTHING admitted can serve, the dead
    candidate is still returned. That fallback is load-bearing: on a cycle where
    the operator has not yet re-entered their provider credentials there is no
    live stream to match, and a MISS would send the archived stream to the
    custom-stream fallback to synthesize a SECOND placeholder beside the first —
    then a third, once per unattended run, forever.

    Args:
        candidates: The destination streams to scan (never mutated).
        predicate: A callable ``Mapping -> bool`` — the tier's own admission test.
        raw_name: The archived stream's un-normalized ``name``.

    Returns:
        The chosen ``id``, or ``None`` if no candidate satisfies ``predicate``.
    """
    servable = _lowest_id_preferring_raw_name(
        candidates,
        lambda candidate: predicate(candidate) and url_can_serve(candidate.get("url")),
        raw_name=raw_name,
    )
    if servable is not None:
        return servable
    return _lowest_id_preferring_raw_name(candidates, predicate, raw_name=raw_name)


def _lowest_id_preferring_raw_name(
    candidates: Sequence[Mapping],
    predicate,
    *,
    raw_name,
) -> int | None:
    """:func:`_lowest_id_where`, but a byte-identical raw name wins first.

    The exact-name tiers (2 and 3) compare CASE-FOLDED names, so a destination
    pair differing only in capitalisation is one match to them. This helper
    resolves that ambiguity without touching the tier ladder: it scans the SAME
    candidates the tier's ``predicate`` admits, and if any of them carry
    ``raw_name`` byte-for-byte, the lowest id is taken from THAT subset only.
    Otherwise the lowest id across the whole admitted set is returned — exactly
    what :func:`_lowest_id_where` would have returned, so a run with no raw-name
    match is bit-identical to the pre-fix behaviour (bead ``…-ixdaw``).

    Args:
        candidates: The destination streams to scan (never mutated).
        predicate: A callable ``Mapping -> bool`` selecting matching candidates.
        raw_name: The archived stream's un-normalized ``name``. A non-``str``
            (or empty) value disables the preference and the helper degrades to
            :func:`_lowest_id_where`.

    Returns:
        The chosen ``id``, or ``None`` if no candidate satisfies ``predicate``.
    """
    prefer = isinstance(raw_name, str) and bool(raw_name)
    exact_best: int | None = None
    any_best: int | None = None
    for candidate in candidates:
        cand_id = _stream_id(candidate)
        if cand_id is None:
            continue
        if not predicate(candidate):
            continue
        if any_best is None or cand_id < any_best:
            any_best = cand_id
        if prefer and candidate.get("name") == raw_name:
            if exact_best is None or cand_id < exact_best:
                exact_best = cand_id
    return exact_best if exact_best is not None else any_best
