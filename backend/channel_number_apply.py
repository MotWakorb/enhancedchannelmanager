"""The order channel-number writes go in, and how a half-finished run is put back.

Bead ``enhancedchannelmanager-ic884.3``.

WHAT THE UPSTREAM API CAN AND CANNOT DO, measured rather than assumed. The
live Dispatcharr 0.28.x schema (``GET /api/schema/?format=json``, HTTP 200,
~717KB, fetched 2026-08-15) contains ZERO occurrences of ``If-Match``,
``If-None-Match``, ``If-Unmodified-Since``, ``ETag`` or ``412``, and neither
``Channel`` nor ``PatchedChannel`` carries a version or modified-at field.
There is no conditional update and no revision token to compare, not even
client side. Every channel number is therefore changed by its own unguarded
``PATCH``, one channel at a time, and a run of them is a sequence of
independent writes with no all-or-nothing behaviour available at any layer.

So this module does two things that are possible, and claims nothing that is
not:

1. :func:`order_numbering_writes` chooses an order in which no channel is moved
   onto a number another channel in the same plan has not yet left. Where the
   plan contains a genuine cycle — the two-channel swap is the smallest one —
   no such order exists, and the cycle is REPORTED rather than papered over:
   breaking it puts two channels on one number for the duration of one write.

   That transient sharing is legal upstream. ``channel_number`` is declared as
   a NON-UNIQUE float, Dispatcharr's release notes state duplicates are
   permitted, and the same-group ``clean()`` on the model is never reached
   because DRF serializers do not call ``full_clean()`` (measured on bead
   ``enhancedchannelmanager-ic884.1``). Ordering therefore is not what makes a
   swap possible — a swap already works. What ordering buys is that every
   intermediate state the run passes through is one the operator would
   recognise, which is what makes the report in (2) readable when a run stops
   half way.

2. :class:`NumberingCompensator` records every numbering write that LANDED, so
   a run that then fails part way can write the earlier channels back to the
   numbers they held. This is repair after the fact, best effort:

   * a change another client makes between the failure and the repair is
     neither detected nor preserved, because there is nothing to detect it
     with;
   * a compensating write can itself fail, and then the only honest thing left
     is to say exactly which channel is sitting on which number and what the
     operator must do about it — :meth:`NumberingCompensator.recovery_steps`.

   Every compensating write is a landed upstream write like any other and goes
   through ``OperationLedger.record_write`` with its journal row, so it is
   counted and auditable on the same terms as the write it is undoing (see
   ``backend/bulk_commit_accounting.py``, rule 7).

Slot comparison is the canonical one ``channel_number.py`` defines and
``channel_number_plan.py`` uses, so ``7`` and ``7.0`` are one number, ``7.1``
is a different one, and the two magnitude regimes either side of ``2**53``
cannot be confused for each other.

Tests: ``backend/tests/unit/test_channel_number_apply.py`` and
``backend/tests/routers/test_ic884_3_numbering_compensation.py``.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from typing import Any, Iterable, Optional, Sequence

from channel_number import (
    channel_number_ticks,
    format_channel_number,
    is_on_tenths_grid,
)

__all__ = [
    "NumberingCompensator",
    "NumberingOrder",
    "NumberingWrite",
    "numbers_match_baseline",
    "order_numbering_writes",
    "same_channel_number",
]


# Mirrors ``_EXACT_INTEGER_FLOOR`` in ``channel_number_plan.py`` and
# ``EXACT_INTEGER_FLOOR`` in ``frontend/src/utils/channelNumberPlan.ts``.
_EXACT_INTEGER_FLOOR = 2.0**53


def _slot_key(value: Any) -> Optional[str]:
    """The slot ``value`` occupies, or ``None`` for "no slot at all".

    ``None`` is unassigned, which is not a slot: two unnumbered channels do not
    share anything, so an unassigned value never matches, including another
    unassigned value. A string rather than a number so the two magnitude
    regimes cannot collide.
    """
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number):
        return None
    if abs(number) >= _EXACT_INTEGER_FLOOR:
        return f"x{number!r}"
    # The one tick rule, half to even (bead enhancedchannelmanager-0l16v).
    return f"t{channel_number_ticks(number)}"


def same_channel_number(a: Any, b: Any) -> bool:
    """Whether two channel numbers are the same number, canonically."""
    slot_a = _slot_key(a)
    return slot_a is not None and slot_a == _slot_key(b)


def numbers_match_baseline(current: Any, baseline: Any) -> bool:
    """Is ``current`` still the number a caller recorded as ``baseline``?

    The one comparison every numbering baseline check makes, in the bulk-commit
    executor, ``POST /api/channels/assign-numbers`` and ``PATCH
    /api/channels/{id}``. Mirrors ``numbersAgree`` in
    ``frontend/src/utils/channelNumberConcurrency.ts``, so the browser's
    pre-read and ECM's own check reach the same answer.

    * ``None`` is "no number", and here it is a recorded value like any other:
      two unassigned readings match. That is deliberately NOT
      :func:`same_channel_number`, which calls ``None`` different from
      everything because two unnumbered channels do not collide.
    * Both on the tenths grid: :func:`same_channel_number`, so ``7`` matches
      ``7.0`` and arithmetic dust (``0.7 + 0.1``) matches ``0.8``.
    * Either off the grid (bead ``enhancedchannelmanager-caulm``): exact
      equality. A tenths comparison would put ``8.25`` and ``8.2`` on one tick
      and miss a third party moving an off-grid channel to its rounding
      neighbour. Nothing ECM writes is off the grid, so such a value is one
      somebody read back verbatim, and JSON round-trips a float exactly.
    """
    if current is None or baseline is None:
        return current is None and baseline is None
    if not (is_on_tenths_grid(current) and is_on_tenths_grid(baseline)):
        if isinstance(current, bool) or isinstance(baseline, bool):
            return False
        if not isinstance(current, (int, float)) or not isinstance(baseline, (int, float)):
            return False
        return current == baseline
    return same_channel_number(current, baseline)


@dataclass(frozen=True)
class NumberingWrite:
    """One channel moving from one number to another.

    ``before`` is the number the channel held before the run began, and
    ``after`` the number the run puts it on. Either may be ``None`` — a channel
    with no number, or a number being cleared.

    ``after_known`` is False when Dispatcharr chose ``after`` and ECM did not
    read it back; ``after`` is then ``None`` and means nothing. ``before_known``
    is the same for ``before``, which happens on a compensating write that
    starts from such a number.
    """

    channel_id: int
    name: str
    before: Optional[float]
    after: Optional[float]
    before_known: bool = True
    after_known: bool = True
    #: On a compensation step that was NOT written: the channel whose current
    #: number is this step's target, so writing it would have put two channels
    #: on one number. See :meth:`NumberingCompensator.blocked_steps`.
    held_by: Optional["NumberingWrite"] = field(default=None, compare=False, repr=False)

    @property
    def moves(self) -> bool:
        """Does this write change anything?

        A number ECM never observed cannot be shown to already hold the
        target, so it counts as a change.
        """
        if not (self.before_known and self.after_known):
            return True
        if self.before is None and self.after is None:
            return False
        if self.before is None or self.after is None:
            return True
        return not same_channel_number(self.before, self.after)

    def inverse(self) -> "NumberingWrite":
        """The write that puts this one back."""
        return NumberingWrite(
            channel_id=self.channel_id,
            name=self.name,
            before=self.after,
            after=self.before,
            before_known=self.after_known,
            after_known=self.before_known,
        )


@dataclass(frozen=True)
class NumberingOrder:
    """An order to write a numbering plan in, and what could not be ordered."""

    #: Every submitted write, exactly once, in the order to send them.
    writes: tuple[NumberingWrite, ...]
    #: Channel ids of each cycle that had to be broken, ascending within a
    #: cycle and by first member between cycles. Each cycle costs one
    #: transient shared number for the duration of a single write.
    cycles: tuple[tuple[int, ...], ...]


def order_numbering_writes(
    writes: Sequence[NumberingWrite],
) -> NumberingOrder:
    """Order ``writes`` so a channel is moved onto a number only once its
    previous holder has left, and name the cycles where that is impossible.

    Terminates on every input by construction: each pass either emits at least
    one write whose dependencies are all satisfied, or, when none is available,
    walks out from the earliest remaining write to a cycle and emits the
    earliest-submitted MEMBER of that cycle. Both branches emit at least one
    write and neither can emit a write twice, so the remaining set strictly
    shrinks on every pass, the loop runs at most ``len(writes)`` times, and
    every write is emitted exactly once. The walk itself terminates because it
    only ever steps to a position that is still remaining and there are
    finitely many of those, so it must revisit one.

    The only writes that land on a number the plan has not vacated are the
    cycle breaks — one per cycle, each a member of the cycle it breaks.
    Enforced by ``assert_ordering_invariant`` in
    ``backend/tests/unit/test_channel_number_apply.py``, exhaustively over
    every plan shape that fits in four channels and four numbers.

    Ties are broken by the submitted order, so the result is deterministic and
    a plan with no dependencies at all comes back untouched.
    """
    pending = list(writes)
    if not pending:
        return NumberingOrder(writes=(), cycles=())

    # Which writes are LEAVING each slot. More than one is possible: the lineup
    # may already have had several channels on a number (ic884.1 declined to
    # enforce uniqueness), and every one of them has to move before the slot is
    # genuinely free.
    leaving: dict[str, list[int]] = {}
    for position, write in enumerate(pending):
        if not write.moves:
            continue
        slot = _slot_key(write.before)
        if slot is None:
            continue
        leaving.setdefault(slot, []).append(position)

    # ``blockers[w]`` are the positions that must be written before ``w``.
    blockers: dict[int, set[int]] = {position: set() for position in range(len(pending))}
    blocking: dict[int, set[int]] = {position: set() for position in range(len(pending))}
    for position, write in enumerate(pending):
        slot = _slot_key(write.after)
        if slot is None:
            continue
        for holder in leaving.get(slot, ()):
            if holder == position:
                continue
            blockers[position].add(holder)
            blocking[holder].add(position)

    remaining = list(range(len(pending)))
    ordered: list[NumberingWrite] = []
    cycles: list[tuple[int, ...]] = []

    def release(position: int) -> None:
        for dependent in blocking[position]:
            blockers[dependent].discard(position)
        remaining.remove(position)
        ordered.append(pending[position])

    while remaining:
        ready = [position for position in remaining if not blockers[position]]
        if ready:
            for position in ready:
                release(position)
            continue

        # Nothing is ready, so every remaining write is waiting on another one.
        # Walk from the earliest remaining write until the walk repeats a
        # position: the repeat is where the cycle starts, and everything the
        # walk passed through BEFORE it is a chain leading into the cycle
        # rather than part of it.
        #
        # THE BREAK GOES ON A MEMBER OF THE CYCLE THE WALK FOUND, never on the
        # write the walk started from. Releasing a chain node instead leaves
        # the cycle whole — so a second forced release is still needed to break
        # it — and moves that node onto a number the write that was going to
        # vacate it has not vacated, which is the one thing this ordering
        # exists to prevent. The earliest-submitted member is the break, which
        # is the start itself whenever the start is in the cycle, so a plan
        # that is nothing but a cycle is ordered exactly as before.
        seen: list[int] = []
        cursor = remaining[0]
        while cursor not in seen:
            seen.append(cursor)
            # Any blocker still remaining continues the walk; the lowest keeps
            # it deterministic. ``blockers`` never names a released position —
            # ``release`` discards it from every dependent — so on this branch,
            # where no remaining position is free of blockers, this is always
            # non-empty and the walk cannot leave ``remaining``.
            cursor = min(blockers[cursor] & set(remaining))
        cycle = seen[seen.index(cursor):]
        cycles.append(tuple(sorted(pending[position].channel_id for position in cycle)))
        release(min(cycle))

    cycles.sort()
    return NumberingOrder(writes=tuple(ordered), cycles=tuple(cycles))


def target_holder(
    step: NumberingWrite, holders: Iterable[NumberingWrite]
) -> Optional[NumberingWrite]:
    """The channel that stays put on the number ``step`` would write.

    Used up front by :meth:`NumberingCompensator.blocked_steps` and again by
    the bulk-commit executor as compensating writes fail at runtime (bead
    ``enhancedchannelmanager-hjtln.1``): a channel whose own compensating
    write failed stays on the number it is on, and moving another channel
    onto that number would put two channels on it.

    Args:
        step: A compensating write: ``after`` is the number it would write.
        holders: Writes of channels that stay where they are; each one's
            ``before`` is the number it is on now.

    Returns:
        The first holder, other than ``step``'s own channel, whose current
        number is ``step``'s target, or ``None``. A ``None`` target is not a
        number, so nothing holds it.
    """
    if step.after is None:
        return None
    return next(
        (holder for holder in holders
         if holder.channel_id != step.channel_id
         and same_channel_number(holder.before, step.after)),
        None,
    )


class NumberingCompensator:
    """Every channel number a run has actually changed, and how to put it back.

    NOT A TRANSACTION, and it cannot be made one: see the module docstring for
    the measured absence of any conditional update in Dispatcharr 0.28.x. What
    it offers is a compensating write per landed change, replayed newest first,
    and — when one of those writes fails too — an exact, deterministic
    instruction per channel that is still in the wrong place.

    The two facts it needs are recorded at the two moments they are known:
    :meth:`record_landed` the instant an upstream numbering write returns, and
    :meth:`record_failed` when one does not. It is the pairing of the two that
    makes :attr:`half_applied` true, which is the only condition under which
    compensating is the right thing to do — a run in which every numbering
    write landed has nothing to put back, and a run in which none did has
    nothing to put back either.
    """

    __slots__ = ("_landed", "_failed", "_first_before", "_first_before_unread")

    def __init__(self) -> None:
        #: Landed numbering writes in the order they landed.
        self._landed: list[NumberingWrite] = []
        #: Numbering writes the run intended and did not land.
        self._failed: list[NumberingWrite] = []
        #: The number each channel held BEFORE this run touched it. Recorded
        #: once, because the second write's ``before`` is this run's own doing
        #: and restoring to it would leave the operator's lineup changed.
        self._first_before: dict[int, Optional[float]] = {}
        #: Channels whose number before this run ECM never read (bead
        #: ``enhancedchannelmanager-dbfeq``). Their ``_first_before`` is
        #: ``None`` and means nothing: it is NOT "the channel had no number".
        self._first_before_unread: set[int] = set()

    # -- recording ---------------------------------------------------------

    def record_landed(
        self,
        *,
        channel_id: int,
        name: str,
        before: Optional[float],
        after: Optional[float],
        after_known: bool = True,
        before_known: bool = True,
    ) -> None:
        """An upstream numbering write returned. Note what it changed.

        ``after_known=False`` records a write whose resulting number
        Dispatcharr chose and ECM has not read back. ``before_known=False``
        records a write to a channel whose previous number ECM never read, so
        ``before`` is meaningless; such a channel is never written back, see
        :meth:`unrestorable_steps`.
        """
        if channel_id not in self._first_before:
            self._first_before[channel_id] = before if before_known else None
            if not before_known:
                self._first_before_unread.add(channel_id)
        self._landed.append(
            NumberingWrite(
                channel_id=channel_id, name=name, before=before, after=after,
                after_known=after_known,
            )
        )

    def record_failed(
        self, *, channel_id: int, name: str, intended: Optional[float]
    ) -> None:
        """A numbering write this run meant to make did not land."""
        self._failed.append(
            NumberingWrite(
                channel_id=channel_id,
                name=name,
                before=self._first_before.get(channel_id),
                after=intended,
            )
        )

    # -- reading -----------------------------------------------------------

    @property
    def landed(self) -> tuple[NumberingWrite, ...]:
        return tuple(self._landed)

    @property
    def failed(self) -> tuple[NumberingWrite, ...]:
        return tuple(self._failed)

    @property
    def half_applied(self) -> bool:
        """Did part of this run's numbering land while part of it did not?"""
        return bool(self._landed) and bool(self._failed)

    def compensation_steps(self) -> list[NumberingWrite]:
        """The writes that put the landed changes back, newest change first.

        One per channel, whatever the run wrote to it — a channel moved twice
        is restored to the number it held BEFORE the run, never to the
        intermediate value this run itself put there. A write that changed
        nothing contributes no step: sending a PATCH that restores the value
        already in place would add a failure surface and record a change that
        never happened.

        Empty unless :attr:`half_applied`. A run whose numbering all landed is
        the run the operator asked for.

        NEWEST FIRST IS NOT ARBITRARY. What landed is a PREFIX of the order
        :func:`order_numbering_writes` chose, in which no channel was moved onto
        a number another write in the plan had not yet vacated. Walking that
        prefix backwards is therefore an order in which no channel is moved back
        onto a number another compensating write has not yet vacated: the safe
        order, run in reverse, is a safe order. Restoring in landing order would
        put channels back on numbers their neighbours had not yet left.

        One case breaks that reasoning: a channel written twice gets one step,
        at its NEWEST position, which can come before the step that vacates
        its target. So the newest-first list is then put through
        :func:`order_numbering_writes`, which leaves a safe order untouched
        except that it may move an independent step earlier, and puts a
        waiting step after the one it waits on (bead
        ``enhancedchannelmanager-hjtln.1``). The executor relies on this: a
        failed step is seen before any step targeting its number, which
        :func:`target_holder` then refuses. A cycle still costs one transient
        shared number, as on the way forward; if the write that would end it
        fails, that channel's recovery step is what separates the two.

        A channel whose previous number ECM never read contributes no step
        either: writing ``None`` there would clear a number it may well have
        had (bead ``enhancedchannelmanager-dbfeq``). It is reported by
        :meth:`unrestorable_steps` instead.

        Nor does a step whose target number is held by a channel that stays
        where it is: writing it would put two channels on one number. Those are
        :meth:`blocked_steps`.
        """
        return self._partition()[0]

    def blocked_steps(self) -> list[NumberingWrite]:
        """Compensation steps NOT written, because their target is taken.

        A channel ECM cannot put back (:meth:`unrestorable_steps`) stays on the
        number this run gave it. A step that would move another channel back
        onto that number would leave the two sharing it, so the step is not
        written and that channel stays where it is too (dbfeq review S1). It
        then holds ITS current number, which can block a further step, so this
        is closed over: B blocked by A can block D. Each returned step carries
        ``held_by``, the write of the channel holding its target. Newest first,
        like :meth:`compensation_steps`.

        Only a holder whose current number ECM knows can be detected. One left
        on a number Dispatcharr chose and ECM has not read back blocks nothing,
        because there is no number to compare.
        """
        return self._partition()[1]

    def _partition(self) -> tuple[list[NumberingWrite], list[NumberingWrite]]:
        """``(steps to write, steps blocked by a channel that stays put)``."""
        candidates = self._restore_candidates()
        holders = [step for step in self.unrestorable_steps() if step.before_known]
        blocked: dict[int, NumberingWrite] = {}
        changed = True
        while changed:
            changed = False
            for step in candidates:
                if step.channel_id in blocked:
                    continue
                holder = target_holder(step, holders)
                if holder is None:
                    continue
                blocked[step.channel_id] = replace(step, held_by=holder)
                if step.before_known:
                    holders.append(step)
                changed = True
        # Newest first, then the same dependency order the forward plan uses,
        # so the step vacating a number is written before any step targeting
        # it. A channel written twice can otherwise come out ahead of the
        # step it waits on (hjtln.1), and the executor would see that step
        # fail only after the duplicate was written.
        writable = list(order_numbering_writes(
            [step for step in candidates if step.channel_id not in blocked]
        ).writes)
        return writable, [blocked[s.channel_id] for s in candidates if s.channel_id in blocked]

    def _restore_candidates(self) -> list[NumberingWrite]:
        """Every restore that would put a known earlier number back."""
        if not self.half_applied:
            return []
        steps: list[NumberingWrite] = []
        seen: set[int] = set()
        for write in reversed(self._landed):
            if write.channel_id in seen:
                continue
            seen.add(write.channel_id)
            if write.channel_id in self._first_before_unread:
                continue
            restore = NumberingWrite(
                channel_id=write.channel_id,
                name=write.name,
                before=write.after,
                after=self._first_before.get(write.channel_id),
                before_known=write.after_known,
            )
            if not restore.moves:
                continue
            steps.append(restore)
        return steps

    def unrestorable_steps(self) -> list[NumberingWrite]:
        """The landed changes that cannot be put back, newest first.

        One per channel whose number before this run ECM never read. ``before``
        is the number the run left it on (``before_known`` says whether ECM
        knows even that), and ``after_known`` is False because there is no
        target: ECM does not know what to restore. Nothing is written for these
        channels; each goes into :meth:`recovery_steps` so the operator is told.

        Empty unless :attr:`half_applied`, like :meth:`compensation_steps`.
        """
        if not self.half_applied:
            return []
        steps: list[NumberingWrite] = []
        seen: set[int] = set()
        for write in reversed(self._landed):
            if write.channel_id in seen:
                continue
            seen.add(write.channel_id)
            if write.channel_id not in self._first_before_unread:
                continue
            steps.append(NumberingWrite(
                channel_id=write.channel_id,
                name=write.name,
                before=write.after,
                after=None,
                before_known=write.after_known,
                after_known=False,
            ))
        return steps

    def recovery_steps(
        self, unrepaired: Iterable[tuple[NumberingWrite, Any]]
    ) -> list[dict]:
        """The exact remaining step per channel the repair could not finish.

        ``unrepaired`` pairs a step from :meth:`compensation_steps` or
        :meth:`unrestorable_steps` with why it did not go through. The result
        is operator-facing and deliberately prescriptive: it names the channel,
        the number it is sitting on now, the number it should be on, and the
        one action that closes the gap. An operator reading it has everything
        needed to finish the job by hand, which is the whole substitute for the
        guarantee that does not exist.

        A step with no known target (``after_known`` False) names none:
        ``targetNumber`` is left out, because ``null`` would claim the channel
        had no number, and the text says ECM does not know.

        A step from :meth:`blocked_steps` names the channel holding its target,
        and that channel's own entry names the one it kept out, so neither
        entry reads as complete on its own.
        """
        unrepaired = list(unrepaired)
        kept_out: dict[int, list[NumberingWrite]] = {}
        for step, _ in unrepaired:
            if step.held_by is not None:
                kept_out.setdefault(step.held_by.channel_id, []).append(step)

        def held_note(channel_id: int) -> str:
            return "".join(
                f' "{other.name}" (channel {other.channel_id}) was left on '
                f"{format_channel_number(other.before)} rather than moved back onto "
                f"{format_channel_number(other.after)}, so the two would not share "
                "a number."
                for other in kept_out.get(channel_id, ())
            )

        report: list[dict] = []
        for step, error in unrepaired:
            if step.held_by is not None:
                holder = step.held_by
                why = (
                    "whose earlier number ECM never read, is now on"
                    if not holder.after_known
                    else "which could not be moved back either, is still on"
                )
                entry = {"channelId": step.channel_id, "channelName": step.name}
                if step.before_known:
                    entry["currentNumber"] = step.before
                left = (
                    f"this run left it on {format_channel_number(step.before)}"
                    if step.before_known
                    else "this run moved it to a number ECM has not read back"
                )
                entry.update(
                    targetNumber=step.after,
                    step=(
                        f'Set "{step.name}" (channel {step.channel_id}) back to '
                        f"channel number {format_channel_number(step.after)} by hand "
                        f"once that number is free; {left}. ECM did not move it back "
                        f'because "{holder.name}" (channel {holder.channel_id}), '
                        f"{why} {format_channel_number(holder.before)}."
                        + held_note(step.channel_id)
                    ),
                    error=str(error),
                )
                report.append(entry)
                continue
            if not step.after_known:
                current = (
                    f"This run left it on {format_channel_number(step.before)}."
                    if step.before_known
                    else "This run moved it to a number ECM has not read back."
                )
                entry = {"channelId": step.channel_id, "channelName": step.name}
                if step.before_known:
                    entry["currentNumber"] = step.before
                entry.update(
                    step=(
                        f'ECM cannot put "{step.name}" (channel {step.channel_id}) '
                        "back: it never read the channel number the channel held "
                        "before this run, so it does not know what to restore. "
                        f"{current} Set it to the number it should have by hand."
                        + held_note(step.channel_id)
                    ),
                    error=str(error),
                )
                report.append(entry)
                continue
            if step.before_known:
                where = f"left on {format_channel_number(step.before)}"
                left = f"this run left it on {format_channel_number(step.before)}"
            else:
                where = "moved to a number ECM has not read back"
                left = "this run moved it to a number ECM has not read back"
            if step.after is None:
                instruction = (
                    f'Clear the channel number on "{step.name}" (channel '
                    f"{step.channel_id}), which this run {where}; it "
                    "had no number before."
                )
            else:
                target = format_channel_number(step.after)
                instruction = (
                    f'Set "{step.name}" (channel {step.channel_id}) back to '
                    f"channel number {target}; {left}."
                    # A failed write can keep another channel out (hjtln.1).
                    + held_note(step.channel_id)
                )
            entry: dict = {"channelId": step.channel_id, "channelName": step.name}
            # Left out rather than null, which would say "no number".
            if step.before_known:
                entry["currentNumber"] = step.before
            entry.update(
                targetNumber=step.after, step=instruction, error=str(error),
            )
            report.append(entry)
        return report
