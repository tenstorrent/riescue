# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""Conflict analysis for the RieMap placement search.

The search keeps a :class:`Trail` of its decisions (a root placed at a choice point,
with the variant it used) and of the placements each decision implied (relation
children, greedy placements, companions). When a request cannot be placed, the
reservations that blocked it are resolved through the trail to the decisions that
caused them. The search then jumps back to the deepest such decision instead of the
most recent one, learns option floors for blamed placements that have no choice point
of their own (restarting from a checkpoint taken before them), and, when nothing
revisable remains, reports the conflict as the set of
declarations whose constraints contradict each other.

This module holds the data and the analysis only; the search in
:mod:`riescue.riemap.allocator` drives it.
"""

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Dict, FrozenSet, Hashable, Iterable, List, Mapping, Optional, Tuple

from riescue.riemap.request import MemoryRegion, Page

if TYPE_CHECKING:
    from riescue.riemap.errors import RieMapError

#: ``Conflict.target_level`` when no revisable decision is to blame.
NO_DECISION = -1


@dataclass(frozen=True)
class Decision:
    """A choice point on the trail: ``page`` placed at ``value`` using variant ``variant``.

    ``soft`` marks a greedy placement that chose a non-final variant. It has no choice
    point to jump back to, so blaming it raises its option floor and restarts the search
    from an earlier checkpoint. ``key`` identifies the decision across restarts (its page,
    or the node a page-table frame is planned for); ``payloads`` are its request's
    variant payloads in order, which identify the variants across restarts even when the
    request is rebuilt; ``causes`` are the trail objects whose placement created or
    constrains it.
    """

    level: int
    page: Page
    value: int
    variant: int = 0
    soft: bool = False
    key: Hashable = None
    payloads: Tuple[Any, ...] = ()
    causes: Tuple[Any, ...] = ()


@dataclass(frozen=True)
class Placement:
    """Why ``page`` holds its address: the decision that placed it, or why it cannot move.

    ``reason`` is the root whose decision placed this page (itself for a decision), or
    None when the placement is not revisable; ``fixed`` then says why, e.g. "pinned",
    "region" or "reserved span". ``causes`` are further trail objects the placement
    depends on, blamed with it.
    """

    page: Page
    level: int
    reason: Optional[Page]
    relation: Optional[str] = None
    fixed: Optional[str] = None
    causes: Tuple[Any, ...] = ()


@dataclass(frozen=True)
class SoftBlame:
    """A blamed soft decision: ``key``, whose variants had ``payloads``."""

    key: Hashable
    level: int
    payloads: Tuple[Any, ...]


@dataclass
class Trail:
    """Decisions and placements of one search branch.

    A branch copies the trail (:meth:`branch`) the same way it copies its resolved
    addresses, so a backtrack discards the branch's entries with it.

    Level 0 holds no decision; the n-th :meth:`decide` opens level n, so
    ``decisions[level - 1].level == level``. ``placements`` is keyed by the placed
    object: a :class:`Page`, or a :class:`MemoryRegion` the search placed.
    """

    decisions: List[Decision] = field(default_factory=list)
    placements: Dict[Any, Placement] = field(default_factory=dict)

    @property
    def level(self) -> int:
        """The current decision level; 0 before the first decision."""
        return len(self.decisions)

    def branch(self) -> "Trail":
        """A copy whose later entries do not affect this trail."""
        return Trail(list(self.decisions), dict(self.placements))

    def decide(
        self,
        page: Page,
        value: int,
        variant: int = 0,
        soft: bool = False,
        *,
        key: Hashable = None,
        payloads: Tuple[Any, ...] = (),
        causes: Tuple[Any, ...] = (),
    ) -> Decision:
        """Open the next level with ``page`` placed at ``value``; the page is its own reason.

        ``key`` defaults to ``page``."""
        decision = Decision(self.level + 1, page, value, variant, soft, page if key is None else key, payloads, causes)
        self.decisions.append(decision)
        self.placements[page] = Placement(page, decision.level, reason=page)
        return decision

    def imply(
        self,
        page: Any,
        reason: Optional[Page],
        relation: Optional[str] = None,
        fixed: Optional[str] = None,
        causes: Tuple[Any, ...] = (),
    ) -> Placement:
        """Record ``page`` as placed by ``reason``'s decision, or as fixed when ``reason`` is None.

        ``reason`` may itself be implied; resolution follows the chain to a decision.
        ``causes`` are blamed along with the placement.
        """
        if reason is None and fixed is None and not causes:
            fixed = "fixed"
        placement = Placement(page, self.level, reason, relation, fixed, causes)
        self.placements[page] = placement
        return placement

    def decision_at(self, level: int) -> Optional[Decision]:
        """The decision that opened ``level``, or None for level 0 or a level not on this trail."""
        if 1 <= level <= len(self.decisions):
            return self.decisions[level - 1]
        return None

    def latest_choice_level(self) -> int:
        """The level of the most recent non-soft decision, ``NO_DECISION`` when there is none."""
        for decision in reversed(self.decisions):
            if not decision.soft:
                return decision.level
        return NO_DECISION


@dataclass(frozen=True)
class Blocker:
    """One reservation that rejected a candidate: ``owner`` holds ``span`` in its domain."""

    owner: Any
    span: Tuple[int, int]
    addr_type: Any = None
    space: Any = None
    kind: Any = None
    share_key: Optional[Hashable] = None
    #: The attribute domain whose regions may not overlap, when the clash is between needs-regions.
    domain: Any = None


@dataclass(frozen=True)
class OptionAttempt:
    """How one variant of the failing request was tried and why it failed.

    ``outcome`` is a short statement, e.g. "no free 1 GiB-aligned base in the window"
    or "every candidate was blocked"; ``blockers`` are the reservations that did it.
    """

    variant: int
    payload: Any
    outcome: str
    candidates_tried: int = 0
    blockers: Tuple[Blocker, ...] = ()


@dataclass(frozen=True)
class ConflictExplanation:
    """Why a request could not be placed, in terms of the declarations involved.

    ``failing`` is the request (a ``PlacementRequest``); ``attempts`` covers each of its
    variants; ``blockers`` is the minimized set of reservations that caused the failure
    and ``chains`` gives, per blocker owner, the reason chain back to a decision or a
    fixed cause. ``capacity`` holds counting facts ("frames needing a 1 GiB window",
    "free 1 GiB bases") and ``kind`` classifies the conflict for hints. ``error``, when
    set, is the failure to report as it is.
    """

    failing: Any
    attempts: Tuple[OptionAttempt, ...] = ()
    blockers: Tuple[Blocker, ...] = ()
    chains: Mapping[Any, Tuple[str, ...]] = field(default_factory=dict)
    capacity: Mapping[str, Any] = field(default_factory=dict)
    kind: str = "unsatisfiable"
    error: Optional["RieMapError"] = None


@dataclass(frozen=True)
class Conflict:
    """A failed search subtree: where to jump back to and what was blamed.

    ``target_level`` is the deepest blamed decision level (``NO_DECISION`` when none);
    ``levels`` are all blamed decision levels, merged as the conflict propagates;
    ``soft`` are blamed greedy placements whose option floors can be raised;
    ``explanation`` describes the conflict for error reporting; and ``nogoods`` are
    ``(cause, windows)`` pairs: ``cause``'s placement created a dynamic decision that
    failed, and would create one failing alike anywhere in the ``[start, end)``
    ``windows``, so the level that decided ``cause`` redraws it outside them. ``variants``
    are ``(page, payload)`` pairs: ``page``'s decision fails with that variant wherever it
    is drawn, so its level moves on to its next variant. Both hold only at the level the
    conflict targets.
    """

    target_level: int
    levels: FrozenSet[int] = frozenset()
    soft: FrozenSet[SoftBlame] = frozenset()
    explanation: Optional[ConflictExplanation] = None
    nogoods: FrozenSet[Tuple[Any, Tuple[Tuple[int, int], ...]]] = frozenset()
    variants: FrozenSet[Tuple[Any, Any]] = frozenset()


@dataclass(frozen=True)
class _Resolution:
    """Where one owner's reason chain ends.

    Exactly one of ``decision`` (a revisable or soft decision), ``fixed`` (why it cannot
    move) or ``unknown`` (why the trail cannot say) is set. ``steps`` are the chain's
    rendered links, owner first; ``causes`` are the further owners its links name.
    """

    steps: Tuple[str, ...]
    decision: Optional[Decision] = None
    fixed: Optional[str] = None
    unknown: Optional[str] = None
    causes: Tuple[Any, ...] = ()


def _label(obj: Any, trail: Trail) -> str:
    placement = trail.placements.get(obj) if _hashable(obj) else None
    if placement is not None and placement.reason is obj:
        decision = trail.decision_at(placement.level)
        if decision is not None and decision.page is obj:
            return f"{type(obj).__name__} at 0x{decision.value:x}"
    if isinstance(obj, MemoryRegion) and obj.base is not None:
        return f"MemoryRegion at 0x{obj.base:x}"
    return type(obj).__name__


def _hashable(obj: Any) -> bool:
    try:
        hash(obj)
    except TypeError:
        return False
    return True


def _created_by(causes: Tuple[Any, ...], trail: Trail) -> str:
    return "created by placement of " + ", ".join(_label(cause, trail) for cause in causes)


def _resolve(owner: Any, trail: Trail) -> _Resolution:
    """Follow ``owner``'s placement reasons to the deciding decision or a fixed cause."""
    steps: List[str] = []
    causes: List[Any] = []
    seen = set()
    current = owner
    while True:
        placement = trail.placements.get(current) if _hashable(current) else None
        if placement is None:
            if isinstance(current, MemoryRegion) and current.base is not None:
                cause = "region"
                steps.append(f"fixed: {cause} at 0x{current.base:x}")
                return _Resolution(tuple(steps), fixed=cause, causes=tuple(causes))
            if isinstance(current, (Page, MemoryRegion)):
                why = f"{type(current).__name__} not on the trail"
            else:
                why = f"unknown owner {current!r}"
            steps.append(why)
            return _Resolution(tuple(steps), unknown=why, causes=tuple(causes))
        if placement.causes:
            causes.extend(placement.causes)
        if placement.reason is None:
            steps.append(f"fixed: {placement.fixed}" if placement.fixed is not None else _created_by(placement.causes, trail))
            return _Resolution(tuple(steps), fixed=placement.fixed, causes=tuple(causes))
        if placement.reason is current:
            decision = trail.decision_at(placement.level)
            if decision is None or decision.page is not current:
                why = f"decision at level {placement.level} not on the trail"
                steps.append(why)
                return _Resolution(tuple(steps), unknown=why, causes=tuple(causes))
            how = "placed greedily" if decision.soft else "placed by decision"
            steps.append(f"{how} at level {decision.level} ({_label(current, trail)}, variant {decision.variant})")
            if decision.causes:
                causes.extend(decision.causes)
                steps.append(_created_by(decision.causes, trail))
            return _Resolution(tuple(steps), decision=decision, causes=tuple(causes))
        seen.add(current)
        relation = placement.relation or "placement"
        steps.append(f"implied by {relation} of {_label(placement.reason, trail)}")
        if placement.causes:
            steps.append(_created_by(placement.causes, trail))
        current = placement.reason
        if current in seen:
            why = "reason cycle"
            steps.append(why)
            return _Resolution(tuple(steps), unknown=why, causes=tuple(causes))


def _resolve_all(owners: Iterable[Any], trail: Trail) -> Tuple[FrozenSet[int], FrozenSet[SoftBlame], bool]:
    """(blamed levels, blamed soft decisions, whether any owner was unknown).

    Each owner's causes are resolved too. A soft decision contributes a
    :class:`SoftBlame`, not its level; a fixed cause contributes nothing."""
    levels = set()
    soft = set()
    unknown = False
    pending = list(owners)
    seen = set()
    while pending:
        owner = pending.pop()
        if _hashable(owner):
            if owner in seen:
                continue
            seen.add(owner)
        resolution = _resolve(owner, trail)
        pending.extend(resolution.causes)
        decision = resolution.decision
        if decision is None:
            unknown = unknown or resolution.unknown is not None
        elif decision.soft:
            soft.add(SoftBlame(decision.key, decision.level, decision.payloads))
        else:
            levels.add(decision.level)
    return frozenset(levels), frozenset(soft), unknown


def _target(levels: FrozenSet[int]) -> int:
    return max(levels) if levels else NO_DECISION


def analyze(
    owners: Iterable[Any],
    trail: Trail,
    explanation: Optional[ConflictExplanation] = None,
    *,
    chronological: bool = False,
) -> Conflict:
    """Build the conflict for a request that failed every variant.

    An owner the trail cannot account for, or ``chronological`` (a cause the caller could
    not name), blames every non-soft decision. The search then steps
    back one level at a time, and a level exhausted after that step still blames the
    levels below it, so no jump skips a real cause. Blaming only the latest decision
    would not: once that level is exhausted, nothing would name the earlier ones.

    With no owners and no unnamed cause, nothing is blamed.
    """
    levels, soft, unknown = _resolve_all(owners, trail)
    if unknown or chronological:
        levels = levels | {decision.level for decision in trail.decisions if not decision.soft}
    return Conflict(_target(levels), levels, soft, explanation)


def _specificity(explanation: Optional[ConflictExplanation]) -> Tuple[int, int, int]:
    if explanation is None:
        return (-1, -1, -1)
    return (int(bool(explanation.blockers)), int(explanation.kind != "unsatisfiable"), int(explanation.error is not None))


def merge(conflict: Conflict, other: Conflict) -> Conflict:
    """Combine a propagated conflict with the one a level found on exhausting its own choices.

    Levels, soft pages, nogoods and variants are unioned. The explanation kept is the more specific one:
    one with blockers beats one without, then a classified kind beats "unsatisfiable",
    then one carrying an error beats one without, and a tie keeps ``conflict``'s (the propagated failure).
    """
    levels = conflict.levels | other.levels
    explanation = conflict.explanation
    if _specificity(other.explanation) > _specificity(explanation):
        explanation = other.explanation
    return Conflict(_target(levels), levels, conflict.soft | other.soft, explanation, conflict.nogoods | other.nogoods, conflict.variants | other.variants)


def backjump_level(conflict: Conflict, current_level: int) -> int:
    """The level to resume at: the deepest blamed decision below ``current_level``."""
    below = [level for level in conflict.levels if level < current_level]
    return max(below) if below else NO_DECISION


def learn_floors(conflict: Conflict, floors: Mapping[Hashable, FrozenSet[Any]]) -> Dict[Hashable, FrozenSet[Any]]:
    """Option floors after learning from ``conflict``: each blamed soft decision moves up one variant.

    A floor is the set of variant payloads a decision key may no longer use, so it means
    the same variants when the decision's request is rebuilt in another order. Moving up
    excludes the first payload still allowed, unless it is the last. Returns the
    unchanged floors when nothing blamed can move further, which tells the caller that
    learning made no progress.
    """
    learned = dict(floors)
    for blame in conflict.soft:
        excluded = learned.get(blame.key, frozenset())
        allowed = [payload for payload in blame.payloads if payload not in excluded]
        if len(allowed) > 1:
            learned[blame.key] = excluded | {allowed[0]}
    return learned


def explain(
    failing: Any,
    attempts: Iterable[OptionAttempt],
    trail: Trail,
    capacity: Optional[Mapping[str, Any]] = None,
) -> ConflictExplanation:
    """Minimize a failure into the declarations that contradict each other.

    Walks each blocker's owner back to its deciding declaration or fixed cause.
    Blockers are deduplicated by owner, first seen kept; ``attempts`` are kept as given.

    ``kind`` is "capacity" when ``capacity`` has facts, "overlap" when an owner is
    fixed, else "unsatisfiable".
    """
    attempts = tuple(attempts)
    capacity = dict(capacity or {})
    blockers: List[Blocker] = []
    chains: Dict[Any, Tuple[str, ...]] = {}
    fixed = False
    for attempt in attempts:
        for blocker in attempt.blockers:
            if blocker.owner in chains:
                continue
            resolution = _resolve(blocker.owner, trail)
            chains[blocker.owner] = resolution.steps
            fixed = fixed or resolution.fixed is not None
            blockers.append(blocker)
    if capacity:
        kind = "capacity"
    elif fixed:
        kind = "overlap"
    else:
        kind = "unsatisfiable"
    return ConflictExplanation(failing, attempts, tuple(blockers), chains, capacity, kind)
