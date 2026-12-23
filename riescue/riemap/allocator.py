# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""Allocation: turning constraints into concrete, non-overlapping addresses.

:class:`BatchAllocationStrategy` is the order-independent **solver**. Given the whole
set of :class:`AllocRequest` s (one per declaration :class:`~riescue.riemap.request.Page`,
constructed by the builder after its geometry pass) and any
:class:`~riescue.riemap.request.MemoryRegion` s, :meth:`~BatchAllocationStrategy.solve_in_place`
places every region, resolves every relation (targets before dependents), and draws
every free address, guaranteeing all constraints hold. The order requests were added
is *not* significant: any order yields a valid result (the concrete addresses for a
given seed may differ between orders -- that is not part of the contract). Draw order
among ready candidates is instead driven by each request's ``seq`` (construction order,
assigned by the builder when a page is added) -- the only thing that makes the pick
order deterministic without names or ids.

With a ``demands`` source (:mod:`riescue.riemap.demand`), the same search also places
the decisions earlier placements create -- the builder's page-table frames -- from the
same ready heap, and backtracks and restarts across both. The search runs on an
explicit generator stack, keeps restart checkpoints for learned variant floors, and
undoes the source's journaled state with each failed branch.

``AllocRequest`` is internal engine plumbing, one per declaration ``Page``. It is
never exposed to a consumer; consumers read through ``AllocationResult``, keyed by
the declaration ``Page`` object itself.

The strategy is purely geometric -- it knows nothing about satp modes,
canonicalization, or g-stage. Callers (the builder, RiescueD, the JSON frontend)
prepare geometric constraints and post-process the result.
"""

import bisect
import dataclasses
import heapq
import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Dict, FrozenSet, Generator, Hashable, Iterable, List, Mapping, Optional, Sequence, Tuple

from sortedcontainers import SortedList

import riescue.lib.enums as RV
from riescue.lib.rand import RandNum

from riescue.riemap.addrgen import AddrGen
from riescue.riemap.addrgen.address_generator import ReservedSpan
from riescue.riemap.addrgen.address_range import address_range_set
from riescue.riemap.addrgen.exceptions import AddrGenError
from riescue.riemap.addrgen.types import AddressConstraint, ExcludedRegion
from riescue.riemap.demand import Demand, Expansion, Rejection
from riescue.riemap.conflict import (
    Blocker,
    Conflict,
    ConflictExplanation,
    OptionAttempt,
    Trail,
    analyze,
    backjump_level,
    explain,
    learn_floors,
    merge,
)
from riescue.riemap.errors import (
    AddressDomainEmpty,
    AddressSpaceExhausted,
    AllocationConflict,
    FailureKind,
    FailureParticipant,
    FailurePhase,
    PlanningExhausted,
    RieMapError,
    conflict_error,
    phrase,
)
from riescue.riemap.masked_bases import MaskedBases, choose_in_blocks, choose_in_windows, count_in_blocks, free_windows
from riescue.riemap.request import AddrSpec, AttrDomain, DerivedFrom, MemoryRegion, OffsetFrom, Page, SameAs, Space, Span

if TYPE_CHECKING:
    from riescue.riemap.frames import FramePlanner

log = logging.getLogger(__name__)

_DEFAULT_ALIGN_MASK = 0xFFFFFFFFFFFFF000
_FULL_MASK = 0xFFFFFFFFFFFFFFFF
_RESERVED_SPAN_OWNER = "reserved span"


class _SearchBudgetExhausted(Exception):
    pass


#: ``_try_option`` placed its root greedily.
_PLACED = object()
#: A candidate rejection whose cause is still to be read from the last claim check.
_UNNAMED = object()
#: ``_descend``'s candidate failed for its option's variant, so the option fails.
_REFUTED = object()


class ClaimKind(Enum):
    """Why a resolved base occupies an address-domain interval."""

    BACKING = "backing"
    ADDRESS = "address"
    COVERAGE = "coverage"
    STRUCTURAL = "structural"
    RESERVATION = "reservation"


@dataclass(frozen=True)
class SpanClaim:
    """One half-open span based at a placement's resolved address.

    A backing claim consumes bytes in the physical allocator. A coverage claim
    occupies a VA/GPA interval but consumes no physical memory. ``share_key`` is
    the only overlap authorization; relation ancestry alone grants none.
    """

    addr_type: RV.AddressType
    space: Optional[Space]
    size: int
    kind: ClaimKind
    share_key: Optional[Hashable] = None
    all_spaces: bool = False
    allow_partial_share: bool = False
    # Fixed leaf aliases may name a subrange of one declared physical/GPA
    # mapping.  This is narrower than ``allow_partial_share`` (used by
    # relation families): only containment is authorized.
    allow_contained_share: bool = False
    #: Signed distance from the resolved address to the START of the span. Negative when the
    #: span extends BELOW the placement -- an aligned window the placement sits
    #: at an offset inside, e.g. a frame slotted into a shared g-stage leaf table covers the
    #: whole GPA window that table spans, not just the bytes above its own slot.
    offset: int = 0
    #: When set, expand ``[value, value + size)`` to every aligned granule it touches:
    #: ``align_down(value, granule)`` .. ``align_up(value + size, granule)``. ``offset`` is
    #: ignored in that mode -- the containing span is computed from the placement itself.
    #: Must be a power of two.
    granule: Optional[int] = None

    def __post_init__(self) -> None:
        if self.granule is not None:
            if self.granule <= 0 or self.granule & (self.granule - 1):
                raise ValueError(f"SpanClaim.granule must be a positive power of two, got 0x{self.granule:x}")

    def span(self, value: int) -> Tuple[int, int]:
        """The half-open ``[start, end)`` this claim occupies for a placement at ``value``."""
        if self.granule is not None:
            start = value & ~(self.granule - 1)
            end_addr = value + self.size
            end = (end_addr + self.granule - 1) & ~(self.granule - 1)
            if end <= start:
                end = start + self.granule
            return start, end
        start = value + self.offset
        return start, start + self.size


@dataclass
class PlacementRequest:
    """One base address plus every domain span that base claims.

    Built by the builder after its geometry pass folds pagesize alignment / bit width
    into ``addr``. ``size`` is strictly the backing footprint; translated
    leaf/exclusive spans belong in ``claims``.
    """

    page: Page
    addr_type: RV.AddressType
    size: int
    addr: AddrSpec
    validation_size: Optional[int] = None
    # Byte alignment this placement must satisfy beyond its own pagesize. A destination
    # reached through a superpage leaf PTE is the case: its PPN has to be aligned to the
    # SOURCE page's size, which its own (possibly 4 KiB) pagesize cannot express. None
    # keeps plain pagesize alignment.
    align: Optional[int] = None
    # Per-space linear/GPA pool this request's linear draw comes from (None -> the
    # global linear pool). A PHYSICAL request carrying a space_key is an identity page:
    # it draws in the global physical pool but its value must also be reserved in that
    # linear space (dual reserve), so a free VA draw there cannot collide.
    space_key: Optional[Space] = None
    # Further linear spaces this PHYSICAL value occupies, beyond ``space_key``. A
    # consumer-pinned page-table ROOT frame is the case: it is declared in the
    # physical (or GPA) domain, but its span must also stay free of conflicting
    # coverage in the space it roots. Same treatment as ``space_key``: checked
    # before the draw commits and reserved after.
    extra_linear_spaces: Tuple[Space, ...] = ()
    # Construction order (assigned when the page was added to the builder), used as
    # the stable tiebreaker among equally-ready candidates.
    seq: int = 0
    allocated: Optional[int] = None
    claims: Tuple[SpanClaim, ...] = ()
    # Alternative geometries for this placement, most preferred first. Empty means the
    # request's own fields are its only geometry. See :class:`PlacementVariant`.
    variants: Tuple["PlacementVariant", ...] = ()
    # The variant the last-resort attempt starts from, its minimum geometry. None is the final variant.
    fallback_variant: Optional[int] = None
    # Bytes from the base ``page.span`` must stay within (the smallest leaf of its mapping
    # chain); None is the page's footprint.
    span_window: Optional[int] = None
    # The region per attribute domain ``page.span`` must lie in; None is ``page.needs``.
    needs: Mapping[AttrDomain, MemoryRegion] = field(default=None)  # type: ignore[assignment]
    # Spans of its ``region`` window the member may not be drawn in, and excluded sets it may not touch
    region_shadows: Tuple[Tuple[int, int], ...] = ()
    region_excluded: Tuple[Any, ...] = ()

    def __post_init__(self) -> None:
        if self.needs is None:
            self.needs = self.page.needs  # type: ignore[assignment]

    def linear_pools(self) -> Tuple[Space, ...]:
        """Every linear pool this request's value occupies *besides* the one it draws from.

        Empty for a LINEAR request -- that draw already reserves itself in its own pool. A
        PHYSICAL request draws in the global physical pool, so each pool listed here has to be
        cleared before the value is committed and reserved once it is (the identity contract)."""
        if self.addr_type != RV.AddressType.PHYSICAL:
            return ()
        pools = [] if self.space_key is None else [self.space_key]
        pools.extend(space for space in self.extra_linear_spaces if space not in pools)
        return tuple(pools)

    def span_claims(self) -> Tuple[SpanClaim, ...]:
        """Return explicit claims or derive the request's standard claims."""
        if self.claims:
            return self.claims
        coverage_size = max(
            self.size,
            self.validation_size or 0,
            RV.RiscvPageSizes.memory(self.page.pagesize),
        )
        relation = self.addr.relation
        default_share = relation.target if relation is not None else self.page
        own_kind = ClaimKind.BACKING if self.addr_type == RV.AddressType.PHYSICAL else ClaimKind.COVERAGE
        own_size = self.size if own_kind is ClaimKind.BACKING else coverage_size
        claims = [
            SpanClaim(
                addr_type=self.addr_type,
                space=self.space_key,
                size=own_size,
                kind=own_kind,
                share_key=default_share,
                allow_partial_share=relation is not None,
            )
        ]
        if self.addr_type == RV.AddressType.PHYSICAL and coverage_size > self.size:
            claims.append(
                SpanClaim(
                    addr_type=RV.AddressType.PHYSICAL,
                    space=None,
                    size=coverage_size,
                    kind=ClaimKind.COVERAGE,
                    share_key=default_share,
                    allow_partial_share=relation is not None,
                )
            )
        claims.extend(
            SpanClaim(
                addr_type=RV.AddressType.LINEAR,
                space=space,
                size=coverage_size,
                kind=ClaimKind.COVERAGE,
                share_key=default_share,
                allow_partial_share=relation is not None,
            )
            for space in self.linear_pools()
        )
        return tuple(claims)


@dataclass(frozen=True)
class PlacementVariant:
    """One legal geometry of a :class:`PlacementRequest` with a choice.

    The search tries a request's variants in order and backtracks into them: a
    variant that cannot be placed, or whose placement leads to a conflict, gives way
    to the next. A request with variants must be a free root: no exact address, no
    relation, no region, and no other request related to it.

    ``companions`` are further free placements that exist only with this variant
    (the linear input of a non-identity page-table frame, whose backing is the
    request itself); they are drawn and checked together with it. ``payload`` is the
    caller's decision value (for a page-table frame, its g-stage pagesize), returned
    in :attr:`SolveResult.choices`. ``page``, when set, lends its pagesize to the
    variant's alignment and default coverage; the placement stays keyed by the
    request's own page.
    """

    size: int
    addr: AddrSpec
    claims: Tuple[SpanClaim, ...] = ()
    align: Optional[int] = None
    validation_size: Optional[int] = None
    page: Optional[Page] = None
    companions: Tuple["PlacementRequest", ...] = ()
    payload: Any = None


# Concise name used by the builder and direct solver tests.
AllocRequest = PlacementRequest


def _effective_and_mask(spec: AddrSpec) -> int:
    # Callers write alignment masks as ``~(size - 1)``, which is negative in Python
    # because there is no width to truncate against. Fold into the 64-bit address
    # domain here so downstream constraint validation sees a real address mask.
    mask = spec.and_mask if spec.and_mask is not None else _DEFAULT_ALIGN_MASK
    return mask & _FULL_MASK


def _has_sparse_domain(spec: AddrSpec) -> bool:
    """Whether ``spec`` admits only a scattered subset of its address width.

    An ordinary alignment mask clears a contiguous run of low bits, so its legal bases
    are every aligned address -- densely reachable, and a greedy neighbour that takes
    one leaves the rest. A mask that clears bits *inside* the width (index-field pinning,
    a consumer's hand-written mask) instead admits a handful of scattered bases, any one
    of which an unrelated greedy placement can be the only one to take.
    """
    bits = spec.bits if spec.bits is not None else 64
    width_mask = (1 << bits) - 1
    cleared = (_effective_and_mask(spec) & width_mask) ^ width_mask
    # A contiguous low run satisfies cleared & (cleared + 1) == 0.
    return bool(cleared & (cleared + 1))


@dataclass
class SolveResult:
    """Addresses chosen by :meth:`BatchAllocationStrategy.solve_in_place`."""

    addresses: Dict[Page, int] = field(default_factory=dict)
    region_bases: Dict[MemoryRegion, int] = field(default_factory=dict)
    # The variant each request with variants was placed with.
    choices: Dict[Page, PlacementVariant] = field(default_factory=dict)
    # Offset of each ``page.span`` from its page's base.
    span_offsets: Dict[Page, int] = field(default_factory=dict)

    def address(self, page: Page) -> int:
        return self.addresses[page]


@dataclass
class SearchStats:
    """Counters of one solve, logged at debug level."""

    #: Options tried, one per root geometry attempted.
    options: int = 0
    #: Rollback branches entered.
    forks: int = 0
    #: Restarts with raised variant floors, the last-resort attempt included.
    restarts: int = 0
    #: Restart points kept.
    checkpoints: int = 0


@dataclass
class _SearchState:
    """What every branch of one solve shares."""

    backtracks: int
    #: The variant payloads each decision may no longer use, by decision key.
    floors: Dict[Hashable, FrozenSet[Any]] = field(default_factory=dict)
    stats: SearchStats = field(default_factory=SearchStats)
    #: The source of dynamic decisions, or None.
    demands: Any = None
    #: The heap order of the last dynamic decision, after every request's.
    serial: int = 0


@dataclass
class _Tables:
    """Lookup tables over the solve's requests, built once before the search."""

    requests: Tuple["PlacementRequest", ...]
    by_page: Mapping[Page, "PlacementRequest"]
    children: Dict[Page, List["PlacementRequest"]]
    variable_keys: Dict[Page, Tuple[int, int, int, int, int]]
    heap_order: Dict[Page, int]
    rollback_roots: set
    sparse_pages: set
    waiting: Dict[Page, List["PlacementRequest"]]


@dataclass(frozen=True, eq=False)
class _Dyn:
    """A dynamic decision live in a branch, with its ready-heap rank and order."""

    demand: Demand
    rank: Tuple[int, int, int, int, int]
    order: int
    sparse: bool


@dataclass
class _Branch:
    """The mutable state of one search branch."""

    resolved: Dict[Page, int]
    #: Variant index chosen per request with variants.
    chosen: Dict[Page, int]
    trail: Trail
    addrgen: AddrGen
    reservations: "_ReservationLedger"
    #: What each retired greedy candidate newly reserved in ``addrgen``.
    retired: List[ReservedSpan] = field(default_factory=list)
    #: Live dynamic decisions by key, and the materialized request of each placed one.
    dynamic: Dict[Hashable, _Dyn] = field(default_factory=dict)
    placed_dynamic: Dict[Page, "PlacementRequest"] = field(default_factory=dict)
    #: Dynamic decisions waiting for a page to be placed, by that page.
    waiting_dynamic: Dict[Page, List[_Dyn]] = field(default_factory=dict)
    #: Live unplaced dynamic decisions with a sparse domain.
    sparse_dynamic: int = 0
    #: Placed requests (and their variant) whose demand was retracted; their spans are
    #: released with the answer.
    retracted: List[Tuple["PlacementRequest", Optional[int]]] = field(default_factory=list)
    #: Every variant decision starts at its fallback variant: the last-resort attempt.
    minimum: bool = False

    def fork(self, addrgen: AddrGen) -> "_Branch":
        """A copy on ``addrgen`` whose changes do not reach this branch."""
        return _Branch(
            dict(self.resolved),
            dict(self.chosen),
            self.trail.branch(),
            addrgen,
            self.reservations.clone(),
            list(self.retired),
            dict(self.dynamic),
            dict(self.placed_dynamic),
            {page: list(waiting) for page, waiting in self.waiting_dynamic.items()},
            self.sparse_dynamic,
            list(self.retracted),
            self.minimum,
        )


@dataclass
class _Checkpoint:
    """A copy of a search frame to restart from, with the demand source's mark."""

    branch: _Branch
    ready: list
    remaining: int
    #: The trail level the copy was taken at.
    level: int
    mark: Optional[int]
    restarts: int = 0
    minimum: bool = False


@dataclass
class _Frame:
    """One search frame: a branch extended greedily, and its restart checkpoints."""

    branch: _Branch
    ready: list
    remaining: int
    #: The latest hard decision, which greedy placements are implied by.
    anchor: Optional[Page]
    checkpoints: List[_Checkpoint] = field(default_factory=list)
    #: Requests placed since the latest checkpoint.
    placed_since: int = 0


@dataclass
class _RootFailure:
    """What a root's failed options left behind for conflict analysis."""

    attempts: List[OptionAttempt] = field(default_factory=list)
    #: Blamed reservation owners, in the order first seen.
    owners: Dict[Any, None] = field(default_factory=dict)
    #: Owners a rejection blamed only for their variant, with its payload.
    variants: Dict[Any, Any] = field(default_factory=dict)
    #: ``(attempt position, request, is a root option)`` for each draw that ran out.
    exhausted: List[Tuple[int, "PlacementRequest", bool]] = field(default_factory=list)
    #: A cause went unrecorded, so every earlier level is to blame.
    chronological: bool = False
    #: Conflicts of this root's failed rollback branches, less its own level.
    propagated: Optional[Conflict] = None
    #: The error of the last rejection by the demand source.
    error: Optional[RieMapError] = None


@dataclass
class _Option:
    """One geometry of a root and the state of its candidate loop."""

    root: "PlacementRequest"
    #: The root's decision key: its page, or its demand's key.
    key: Hashable
    #: The variant index, or None for a root without variants.
    index: Optional[int]
    #: The root with that variant's geometry.
    req: "PlacementRequest"
    variant: Optional["PlacementVariant"]
    lookup: Mapping[Page, "PlacementRequest"]
    span: int
    #: How much of a rejected candidate a non-final option retires; None when final.
    retire_limit: Optional[int]
    causes: Tuple[Any, ...]
    dyn: Optional[_Dyn]
    failure: _RootFailure
    has_granule: bool
    greedy: bool
    retire_base_only: bool
    #: Where candidates are drawn: the branch's own generator for a greedy root.
    probe: AddrGen
    draw: AddressConstraint
    candidate_index: int = 0
    rejections: int = 0
    rejected_sigs: set = field(default_factory=set)
    blockers: Dict[Any, Blocker] = field(default_factory=dict)
    companion_retired: bool = False
    #: A ``region`` member's draw: the branch ledger it counts free windows in, and the
    #: bases and granule spans its candidates gave up.
    ledger: Optional["_ReservationLedger"] = None
    region_rejected: List[int] = field(default_factory=list)
    region_blocked: List[Tuple[int, int]] = field(default_factory=list)

    @property
    def companions(self) -> Tuple["PlacementRequest", ...]:
        return self.variant.companions if self.variant is not None else ()


@dataclass
class _Answer:
    """A complete placement on one search path."""

    branch: _Branch
    tables: _Tables

    def requests(self) -> List["PlacementRequest"]:
        """The solve's requests, then the placed dynamic decisions."""
        return [*self.tables.requests, *self.branch.placed_dynamic.values()]


@dataclass(eq=False)
class _Reservation:
    """One span the solver has placed, tagged with the request/region that produced it.

    Recorded for everything the solver reserves so a relation-derived span can be
    checked for collision against unrelated owners.
    ``space`` is the conflict key: the per-space pool for a linear span, ``None`` for a
    physical one (physical is always the single global pool). ``owner`` is the
    declaration object (a ``Page`` or ``MemoryRegion``) that placed this span, or the
    ``_RESERVED_SPAN_OWNER`` sentinel for a caller-reserved span.
    """

    owner: Any
    addr_type: RV.AddressType
    space: Optional[Space]
    start: int
    end: int  # exclusive
    kind: ClaimKind = ClaimKind.RESERVATION
    share_key: Optional[Hashable] = None
    allow_contained_share: bool = False
    # Caller-reserved spans live in the global pool, which every per-space pool
    # inherits, so they conflict in any space of their addr_type.
    all_spaces: bool = False
    # A rejected greedy candidate kept off-limits: ``owner`` is the root that rejected
    # it and ``cause`` the owner of the reservation that did.
    retired: bool = False
    cause: Any = None
    # The attribute domain of a needs-region; None regions exclude everything.
    domain: Optional[AttrDomain] = None


@dataclass
class _NeedsPlan:
    """How each ``Page.needs`` region of one solve relates to its member pages."""

    domain: Dict[MemoryRegion, AttrDomain] = field(default_factory=dict)
    members: Dict[MemoryRegion, List["PlacementRequest"]] = field(default_factory=dict)
    #: Floating regions that contain the page, largest first.
    outer: Dict[Page, List[MemoryRegion]] = field(default_factory=dict)
    fixed: Dict[Page, List[MemoryRegion]] = field(default_factory=dict)
    #: Floating regions inside the page, largest first.
    interior: Dict[Page, List[MemoryRegion]] = field(default_factory=dict)
    fixed_by_domain: Dict[AttrDomain, List[MemoryRegion]] = field(default_factory=dict)
    #: Regions recorded in the ledger only: nested inside another, or inside their page.
    ledger_only: set = field(default_factory=set)
    #: Pages whose physical claims sit in an AddrGen-reserved outer region.
    hosted: set = field(default_factory=set)
    #: Base of every placed floating needs-region.
    bases: Dict[MemoryRegion, int] = field(default_factory=dict)
    #: Needs-regions of every page of the solve that has any.
    needs: Dict[Page, Tuple[MemoryRegion, ...]] = field(default_factory=dict)
    _own: Dict[Page, FrozenSet[MemoryRegion]] = field(default_factory=dict)

    def regions(self) -> List[MemoryRegion]:
        return list(self.domain)

    @staticmethod
    def span(req: "PlacementRequest") -> Span:
        """The page's span, or its whole footprint."""
        return req.page.span if req.page.span is not None else Span(size=req.page.footprint, offset=0)

    def own(self, page: Page) -> FrozenSet[MemoryRegion]:
        """Needs-regions of ``page`` and of the relation targets it derives from."""
        if not self.domain:
            return frozenset()
        cached = self._own.get(page)
        if cached is not None:
            return cached
        regions: set = set()
        seen: set = set()
        current: Optional[Page] = page
        while current is not None and current not in seen:
            seen.add(current)
            regions.update(self.needs.get(current, ()))
            relation = current.addr.relation
            current = relation.target if relation is not None else None
        own = self._own[page] = frozenset(regions)
        return own

    @classmethod
    def build(cls, requests: Iterable["PlacementRequest"]) -> "_NeedsPlan":
        plan = cls()
        kinds: Dict[MemoryRegion, set] = {}
        for req in requests:
            page = req.page
            if not req.needs:
                continue
            if req.addr_type is not RV.AddressType.PHYSICAL:
                raise ValueError(f"Page.needs applies to physical pages only: {page!r}")
            span = cls.span(req)
            for domain, region in req.needs.items():
                if plan.domain.setdefault(region, domain) != domain:
                    raise ValueError(f"needs-region (size 0x{region.size:x}) sits under two attribute domains")
                if region.size < span.size:
                    raise ValueError(f"needs-region (size 0x{region.size:x}) is smaller than the page's span (size 0x{span.size:x})")
                plan.members.setdefault(region, []).append(req)
                if region.base is not None:
                    plan.fixed.setdefault(page, []).append(region)
                    if region not in plan.fixed_by_domain.setdefault(domain, []):
                        plan.fixed_by_domain[domain].append(region)
                    continue
                kind = "outer" if region.size >= page.footprint else "interior"
                kinds.setdefault(region, set()).add(kind)
                (plan.outer if kind == "outer" else plan.interior).setdefault(page, []).append(region)
        for region, kind in kinds.items():
            if len(kind) > 1:
                raise ValueError(f"needs-region (size 0x{region.size:x}) contains one member page and lies inside another")
            if kind == {"interior"} and len(plan.members[region]) > 1:
                raise ValueError(f"needs-region (size 0x{region.size:x}) lies inside a page, so it cannot serve {len(plan.members[region])} pages")
        for table in (plan.outer, plan.interior):
            for regions in table.values():
                regions.sort(key=lambda region: -region.size)
        return plan


class _SpanGrid:
    """Spans bucketed on one address grid of ``1 << bits`` byte cells."""

    def __init__(self, bits: int) -> None:
        self.bits = bits
        self.cells: Dict[int, List[_Reservation]] = {}
        #: Populated cell ids, so a wide query visits only cells that hold spans.
        self.populated = SortedList()

    def add(self, reservation: _Reservation, first: int, last: int) -> None:
        cells = self.cells
        for cell in range(first, last + 1):
            spans = cells.get(cell)
            if spans is None:
                cells[cell] = [reservation]
                self.populated.add(cell)
            else:
                spans.append(reservation)

    def collect(self, lo: int, hi: int, found: List[_Reservation]) -> None:
        first = lo >> self.bits
        last = (max(hi, lo + 1) - 1) >> self.bits
        cells = self.cells
        if first == last:
            found.extend(cells.get(first, ()))
            return
        # A span registered in several of the cells this query crosses would be returned
        # once per cell; callers tolerate duplicates but there is no reason to pay for them.
        seen = set()
        crossed = range(first, last + 1) if last - first < _SpanIndex._WIDE_CELLS else self.populated.irange(first, last)
        for cell in crossed:
            for reservation in cells.get(cell, ()):
                if reservation not in seen:
                    seen.add(reservation)
                    found.append(reservation)

    def merge(self, other: "_SpanGrid") -> None:
        """Append ``other``'s spans cell by cell, as if each had been added here in turn."""
        cells = self.cells
        for cell, spans in other.cells.items():
            mine = cells.get(cell)
            if mine is None:
                cells[cell] = list(spans)
                self.populated.add(cell)
            else:
                mine.extend(spans)

    def clone(self) -> "_SpanGrid":
        cloned = _SpanGrid(self.bits)
        cloned.cells = {cell: list(spans) for cell, spans in self.cells.items()}
        cloned.populated = SortedList(self.populated)
        return cloned


class _SpanIndex:
    """Spans of one conflict key, bucketed on a hierarchy of address grids.

    A span lives in the finest grid where it crosses at most :attr:`_WIDE_CELLS` cells, so
    a page-sized query sees only the spans near it at every scale -- not every superpage
    or region span of the key. A query walks only the populated cells it crosses in each
    grid. Callers still apply the exact ``lo < end and start < hi`` test, so this is a
    filter, not a promise: a cell may hand back a neighbour that does not actually overlap.
    """

    # 64 KiB cells at the finest grid, each coarser grid 64x wider.
    _LEVEL_BITS = (16, 22, 28, 34, 40, 46, 52, 58)
    _WIDE_CELLS = 8

    def __init__(self) -> None:
        self._grids: Dict[int, _SpanGrid] = {}

    def add(self, reservation: _Reservation) -> None:
        end = max(reservation.end, reservation.start + 1) - 1
        for bits in self._LEVEL_BITS:
            first = reservation.start >> bits
            last = end >> bits
            if last - first < self._WIDE_CELLS or bits == self._LEVEL_BITS[-1]:
                grid = self._grids.get(bits)
                if grid is None:
                    grid = self._grids[bits] = _SpanGrid(bits)
                grid.add(reservation, first, last)
                return

    def overlapping(self, lo: int, hi: int) -> List[_Reservation]:
        """Every span that may overlap ``[lo, hi)``."""
        found: List[_Reservation] = []
        for grid in self._grids.values():
            grid.collect(lo, hi, found)
        return found

    def merge(self, other: "_SpanIndex") -> None:
        for bits, grid in other._grids.items():
            mine = self._grids.get(bits)
            if mine is None:
                mine = self._grids[bits] = _SpanGrid(bits)
            mine.merge(grid)

    def clone(self) -> "_SpanIndex":
        cloned = _SpanIndex()
        cloned._grids = {bits: grid.clone() for bits, grid in self._grids.items()}
        return cloned


class _ReservationLedger:
    """Owner-tagged placed spans, indexed by their conflict key so a relation-derived
    value is checked only against reservations that can actually collide with it.

    A span conflicts with a query ``(addr_type, space)`` iff it has the same ``addr_type``
    and either the same conflict ``space`` or ``all_spaces`` (a caller-reserved span, which
    lives in the global pool every per-space pool inherits). The flat scan this replaces
    was O(reservations) per check -- quadratic once PT-node pinning grows the ledger.
    ``all_spaces`` implies ``space is None`` (only the reserved-span seed sets it), so the
    two buckets never overlap. Within a key, :class:`_SpanIndex` narrows the scan by address.

    A ledger made by :meth:`overlay` stores only its own spans and also reports its
    parent's, so a trial placement can be checked without copying the parent.
    """

    def __init__(self, parent: "Optional[_ReservationLedger]" = None) -> None:
        self._by_type_space: Dict[Tuple[RV.AddressType, Optional[Space]], _SpanIndex] = {}
        self._all_spaces_by_type: Dict[RV.AddressType, _SpanIndex] = {}
        self._parent = parent

    def overlay(self) -> "_ReservationLedger":
        """An empty ledger layered on this one; its ``add``s never reach this ledger."""
        return _ReservationLedger(parent=self)

    def add(self, reservation: _Reservation) -> None:
        if reservation.all_spaces:
            index = self._all_spaces_by_type.setdefault(reservation.addr_type, _SpanIndex())
        else:
            index = self._by_type_space.setdefault((reservation.addr_type, reservation.space), _SpanIndex())
        index.add(reservation)

    def merge(self, overlay: "_ReservationLedger") -> None:
        """Adopt the spans an :meth:`overlay` of this ledger (or of one it was cloned from) added."""
        for key, index in overlay._by_type_space.items():
            self._by_type_space.setdefault(key, _SpanIndex()).merge(index)
        for key, index in overlay._all_spaces_by_type.items():
            self._all_spaces_by_type.setdefault(key, _SpanIndex()).merge(index)

    def overlapping(self, addr_type: RV.AddressType, space: Optional[Space], lo: int, hi: int) -> List[_Reservation]:
        """Every reservation that may collide with ``[lo, hi)`` in ``(addr_type, space)``."""
        found = self._parent.overlapping(addr_type, space, lo, hi) if self._parent is not None else []
        same_space = self._by_type_space.get((addr_type, space))
        if same_space is not None:
            found += same_space.overlapping(lo, hi)
        all_spaces = self._all_spaces_by_type.get(addr_type)
        if all_spaces is not None:
            found += all_spaces.overlapping(lo, hi)
        return found

    def clone(self) -> "_ReservationLedger":
        cloned = _ReservationLedger(parent=self._parent)
        cloned._by_type_space = {key: index.clone() for key, index in self._by_type_space.items()}
        cloned._all_spaces_by_type = {key: index.clone() for key, index in self._all_spaces_by_type.items()}
        return cloned


# -- strategy -------------------------------------------------------------


class AllocationStrategy(ABC):
    """Pluggable placement policy: resolve a whole batch of requests at once."""

    @abstractmethod
    def solve_in_place(
        self,
        requests: List[AllocRequest],
        regions: List[MemoryRegion],
        addrgen: AddrGen,
        rng: RandNum,
        reserved_spans: Optional[List[Tuple[RV.AddressType, int, int]]] = None,
        *,
        rollback_pages: Optional[Iterable[Page]] = None,
        demands: "Optional[FramePlanner]" = None,
    ) -> "SolveResult":
        """Place every region/request on ``addrgen``, satisfying all constraints; order-independent.

        The caller owns ``addrgen`` and must discard it if the solve raises.
        ``reserved_spans`` are (addr_type, start, size) spans the caller already
        reserved on the pools; they are off-limits to relation-derived values.
        ``rollback_pages`` are extra free roots placed as rollback branches, not
        greedily, so a rejected assignment can try another candidate. ``demands`` is the source
        of decisions that earlier placements create (see :mod:`riescue.riemap.demand`),
        placed in the same search.
        """


class BatchAllocationStrategy(AllocationStrategy):
    """The collect-everything-then-place-at-once policy and order-independent solver."""

    _BACKTRACK_BUDGET = 8192
    # A region candidate is drawn from the exact set of free masked bases, so a
    # _claims_fit rejection means an external (structural/backing) conflict rather
    # than a bad guess. A handful is expected; a flood is a real conflict, and the
    # legal set can be large enough that "retry until it runs out" is no bound.
    _REGION_REJECTION_BUDGET = 64
    # Rejected candidates a non-final variant may see before the next variant is tried.
    # They do not spend the backtrack budget.
    _VARIANT_REJECTION_CAP = 64
    # Rejected draws of one companion before its leader candidate is rejected instead.
    _COMPANION_REJECTION_CAP = 16
    # Checkpoint restarts with raised variant floors before the last-resort fallback attempt.
    _RESTART_CAP = 16
    # Blockers kept per option in a conflict explanation.
    _EXPLAINED_BLOCKERS = 16
    # Region bases of the current solve, for ``within`` windows.
    _region_bases: Mapping[MemoryRegion, int] = MappingProxyType({})
    #: Each floating region the search places, and the page keying its decision.
    _region_pages: Mapping[MemoryRegion, Page] = MappingProxyType({})
    _region_of: Mapping[Page, MemoryRegion] = MappingProxyType({})
    # Needs-region plan and span offsets of the current solve.
    _needs: _NeedsPlan = _NeedsPlan()
    _span_results: Dict[Page, int] = {}
    _solve_regions: List[MemoryRegion] = []

    @staticmethod
    def _clone_addrgen(addrgen: AddrGen) -> AddrGen:
        """Clone mutable pools while preserving identity-based Space keys."""
        return addrgen.clone()

    # ---- order-independent solver --------------------------

    def solve_in_place(
        self,
        requests: List[AllocRequest],
        regions: List[MemoryRegion],
        addrgen: AddrGen,
        rng: RandNum,
        reserved_spans: Optional[List[Tuple[RV.AddressType, int, int]]] = None,
        *,
        rollback_pages: Optional[Iterable[Page]] = None,
        demands: "Optional[FramePlanner]" = None,
    ) -> SolveResult:
        """Solve directly on the caller's ``addrgen``, which holds exactly the answer's spans afterwards."""
        result, answer = self._solve_transaction(
            requests,
            regions,
            addrgen,
            rng,
            reserved_spans,
            rollback_pages=rollback_pages,
            demands=demands,
        )
        # The winning branch already holds every reservation: either it searched the
        # caller's addrgen directly, or it holds a clone of it the caller takes over.
        if answer.branch.addrgen is not addrgen:
            addrgen.adopt_state(answer.branch.addrgen)
        self._place_late_interiors(answer, result, rng)
        self._draw_spans(answer.requests(), result, rng)
        self._release_retirements(answer, self._solve_regions, result, addrgen)
        self._publish_allocated(answer, result)
        # A needs member the search placed as a region member was solved as a copy of the caller's request.
        for req in requests:
            if req.allocated is None and req.page in result.addresses:
                req.allocated = result.addresses[req.page]
        return result

    def _release_retirements(self, answer: "_Answer", regions: List[MemoryRegion], result: SolveResult, addrgen: AddrGen) -> None:
        """Free the winning branch's retired candidates and retracted decisions, keeping every winning span."""
        branch = answer.branch
        if not branch.retired and not branch.retracted:
            return
        freed = address_range_set()
        chosen = {req.page: index for req, index in branch.retracted if index is not None}
        retracted = ((addr_type, space_key, start, size) for addr_type, start, size, space_key in self._winning_spans([req for req, _ in branch.retracted], [], result, chosen))
        for addr_type, space_key, start, size in (*branch.retired, *retracted):
            addrgen.release_memory(addr_type, start, size, space_key=space_key)
            freed.add((start, start + size - 1))
        # A span reserved after a retirement may share its bytes, so restore those.
        for addr_type, start, size, space_key in self._winning_spans(answer.requests(), regions, result, answer.branch.chosen):
            if freed.overlap((start, start + size - 1)):
                addrgen.reserve_memory(addr_type, start, size, space_key=space_key)

    @staticmethod
    def _publish_allocated(answer: "_Answer", result: SolveResult) -> None:
        """Write each placed request's address, companions included, to ``allocated``."""
        for req in answer.requests():
            req.allocated = result.addresses[req.page]
        for variant in result.choices.values():
            for companion in variant.companions:
                companion.allocated = result.addresses[companion.page]

    def _solve_transaction(
        self,
        requests: List[AllocRequest],
        regions: List[MemoryRegion],
        addrgen: AddrGen,
        rng: RandNum,
        reserved_spans: Optional[List[Tuple[RV.AddressType, int, int]]],
        *,
        rollback_pages: Optional[Iterable[Page]] = None,
        demands: "Optional[FramePlanner]" = None,
    ) -> Tuple[SolveResult, "_Answer"]:
        result = SolveResult()
        self._region_bases = result.region_bases
        self._span_results = result.span_offsets
        self._last_claim_conflict = ""
        self._last_claim_explanation = ""
        self._last_claim_owner: Any = None
        self._last_claim_blocker: Optional[_Reservation] = None
        self._last_dead_end = None
        self._needs = _NeedsPlan()
        self._solve_regions = list(regions)
        # Every span placed so far, owner-tagged, so a relation-derived value can be
        # rejected when it is placed on an unrelated allocation. Caller-reserved spans
        # seed the ledger so derived values cannot be placed on them either. The ledger
        # indexes by conflict key so an overlap check scans only collidable spans.
        reservations = _ReservationLedger()
        for addr_type, start, size in reserved_spans or []:
            reservations.add(_Reservation(owner=_RESERVED_SPAN_OWNER, addr_type=addr_type, space=None, start=start, end=start + size, all_spaces=True))
        log.info("Solving %d page allocations across %d region(s)", len(requests), len(regions))

        trail = Trail()
        trail.imply(_RESERVED_SPAN_OWNER, None, fixed="reserved span")
        branch = _Branch(result.addresses, {}, trail, addrgen, reservations)
        state = _SearchState(backtracks=self._BACKTRACK_BUDGET, demands=demands, serial=len(requests))
        self.stats = state.stats
        try:
            answer = self._drive(self._solve(state, requests, frozenset(rollback_pages or ()), branch, regions, result.region_bases, rng))
        except _SearchBudgetExhausted as exc:
            detail = f": {self._last_dead_end}" if self._last_dead_end else ""
            raise PlanningExhausted(
                f"allocation search budget exhausted after " f"{self._BACKTRACK_BUDGET} backtracks{detail}",
                kind=FailureKind.SEARCH_EXHAUSTED,
                phase=FailurePhase.PLANNING,
                summary="RieMap reached its bounded backtracking limit before proving success or impossibility.",
                reason=self._last_dead_end,
                context={"backtrack_budget": self._BACKTRACK_BUDGET},
                hints=(
                    "Inspect the last dead end below before increasing the search budget.",
                    "Reduce interacting masks, relations, or large alignment constraints; another seed may also find a layout.",
                ),
            ) from exc
        finally:
            log.debug("Search: %s, %d backtracks left", state.stats, state.backtracks)
        if isinstance(answer, Conflict):
            raise self._conflict_error(state, answer, sum(1 for req in requests if req.page not in branch.resolved))
        rng.rand.setstate(answer.branch.addrgen.rng.rand.getstate())
        result.addresses.update(answer.branch.resolved)
        for region, page in self._region_pages.items():
            result.region_bases[region] = result.addresses.pop(page)
        for page, index in answer.branch.chosen.items():
            req = answer.tables.by_page.get(page) or answer.branch.placed_dynamic[page]
            result.choices[page] = req.variants[index]
        return result, answer

    def _unsatisfiable(self, unresolved: int) -> AllocationConflict:
        detail = f": {self._last_dead_end}" if self._last_dead_end else ""
        return AllocationConflict(
            f"unsatisfiable allocation constraints ({unresolved} unresolved page(s)){detail}",
            kind=FailureKind.UNSATISFIABLE,
            phase=FailurePhase.ALLOCATION,
            summary="No address assignment satisfies all declared allocation constraints.",
            reason=self._last_dead_end,
            context={"unresolved_pages": unresolved},
            hints=("Relax the constraint identified by the last dead end, or separate the conflicting address families.",),
        )

    def _setup(
        self,
        requests: List[AllocRequest],
        rollback_pages: frozenset,
        branch: _Branch,
        regions: Iterable[MemoryRegion],
        region_bases: Dict[MemoryRegion, int],
        rng: RandNum,
    ) -> Tuple[_Tables, list, int]:
        """Place the pins, forced chains and regions; build the search tables.

        Returns the tables, the ready heap and the number of requests left to search.
        """
        resolved, addrgen, reservations, trail = branch.resolved, branch.addrgen, branch.reservations, branch.trail
        by_page = {r.page: r for r in requests}
        self._validate_variants(requests, by_page)

        # Reserve every pinned (exact, non-relation) address before any free draw --
        # including a floating region -- can steal a pinned slot.
        self._place_pins(requests, resolved, addrgen, reservations, trail)
        # Exact-rooted relation chains are just as immovable as their pinned root.
        # Reserve them before floating regions, otherwise a region may occupy a
        # forced descendant and turn a feasible layout into an immediate conflict.
        self._resolve_ready_forced(requests, resolved, by_page, addrgen, reservations, trail)
        requests, searched = self._search_needs_regions(requests)
        self._needs = _NeedsPlan.build(req for req in requests if req.addr.region is None or req.addr.region not in searched)
        self._needs.needs = {req.page: tuple(req.needs.values()) for req in requests if req.needs}
        regions = self._unique_regions([*regions, *searched, *self._needs.regions()])
        self._solve_regions = regions
        requests = [*requests, *self._region_requests(requests, regions)]
        by_page = {r.page: r for r in requests}
        if regions or any(r.addr.region is not None for r in requests):
            region_bases.update(self._place_region_members(requests, regions, resolved, by_page, addrgen, reservations, rng, trail))
        self._validate_within(requests)

        children: Dict[Page, List[AllocRequest]] = {}
        for r in requests:
            if r.addr.relation is not None:
                children.setdefault(r.addr.relation.target, []).append(r)
        variable_keys = {req.page: self._variable_key(self._concretize(req, 0) if req.variants else req, children) for req in requests}
        heap_order = {req.page: position for position, req in enumerate(requests)}
        # Dynamic decisions take serials after the caller's requests; region decisions sort before them.
        heap_order.update((page, -1 - index) for index, page in enumerate(self._region_pages.values()))
        # A sparse domain has few reachable bases and no way to signal that to the MRV
        # estimate, which cannot see memory-segment bounds. While one is unresolved, every
        # other root stays a rollback point instead of committing greedily on top of the
        # only base the sparse request could have used.
        sparse_pages = {req.page for req in requests if any(_has_sparse_domain(addr) for addr in self._request_addrs(req))}
        rollback_roots: set = set()
        for req in requests:
            if not (isinstance(req.addr.relation, DerivedFrom) and req.addr.relation.random_mask):
                continue
            page = req.addr.relation.target
            seen: set = set()
            while page not in seen and page in by_page:
                seen.add(page)
                rollback_roots.add(page)
                parent = by_page[page].addr.relation
                if parent is None:
                    break
                page = parent.target
        rollback_roots.update(rollback_pages)
        rollback_roots.update(self._region_pages.values())
        waiting: Dict[Page, List[AllocRequest]] = {}
        ready = []
        for req in requests:
            relation = req.addr.relation
            if relation is None and req.addr.exact is None and req.page not in resolved:
                # Regions decide in their fixed heap order, so the last one a draw needs is placed last.
                undecided = [self._region_pages[region] for region in self._domain_regions(req.addr) if region in self._region_pages]
                if undecided:
                    waiting.setdefault(max(undecided, key=lambda page: (variable_keys[page], heap_order[page])), []).append(req)
                    continue
                ready.append((variable_keys[req.page], heap_order[req.page], req))
            elif isinstance(relation, DerivedFrom) and relation.random_mask:
                if relation.target in resolved:
                    ready.append((variable_keys[req.page], heap_order[req.page], req))
                else:
                    waiting.setdefault(relation.target, []).append(req)
        heapq.heapify(ready)
        tables = _Tables(
            requests=tuple(req for req in requests if req.page not in self._region_of),
            by_page=by_page,
            children=children,
            variable_keys=variable_keys,
            heap_order=heap_order,
            rollback_roots=rollback_roots,
            sparse_pages=sparse_pages,
            waiting=waiting,
        )
        remaining = sum(1 for req in requests if req.page not in resolved)
        return tables, ready, remaining

    @staticmethod
    def _search_needs_regions(requests: List[AllocRequest]) -> Tuple[List[AllocRequest], List[MemoryRegion]]:
        """Floating needs-regions the search can place like any floating region, and their members as region members.

        That is every needs-region whose member pages need nothing else and lie wholly inside it: its
        base becomes a decision a conflict can backjump to, and its members are drawn inside it by the
        search. A region sharing a page with another needs-region, lying inside its page, or holding a
        page with a span or with variants, stays with :class:`_NeedsPlan`.
        """
        members: Dict[MemoryRegion, List[AllocRequest]] = {}
        domains: Dict[MemoryRegion, set] = {}
        for req in requests:
            for domain, region in req.needs.items():
                members.setdefault(region, []).append(req)
                domains.setdefault(region, set()).add(domain)

        def plain(req: AllocRequest, region: MemoryRegion) -> bool:
            page = req.page
            return len(req.needs) == 1 and page.span is None and not req.variants and req.addr_type is RV.AddressType.PHYSICAL and region.size >= page.footprint

        searched = {region: reqs for region, reqs in members.items() if region.base is None and len(domains[region]) == 1 and all(plain(req, region) for req in reqs)}
        if not searched:
            return requests, []
        region_of = {req.page: region for region, reqs in searched.items() for req in reqs}
        moved = [dataclasses.replace(req, addr=dataclasses.replace(req.addr, region=region_of[req.page])) if req.page in region_of else req for req in requests]
        return moved, list(searched)

    def _region_requests(self, requests: List[AllocRequest], regions: List[MemoryRegion]) -> List[AllocRequest]:
        """One search decision per floating region that is not a needs-region: its base.

        The region's members, and the ``within`` draws naming it, wait for it. Its ledger
        spans stay owned by the region, which the trail records as implied by the decision.
        """
        self._region_pages = {}
        self._region_of = {}
        member_bits = self._region_member_bits(requests)
        decided = []
        for region in regions:
            if region.base is not None or region in self._needs.domain:
                continue
            page = Page(space=Space(paging_mode=RV.RiscvPagingModes.DISABLE), reserve_size=region.size)
            bits = min(region.bits or 64, member_bits.get(region, 64))
            spec = AddrSpec(and_mask=~(region.align - 1) & _FULL_MASK, bits=bits, qualifiers=set(region.qualifiers))
            decided.append(AllocRequest(page=page, addr_type=RV.AddressType.PHYSICAL, size=region.size, addr=spec, align=region.align, seq=len(requests) + len(decided)))
            self._region_pages[region] = page
            self._region_of[page] = region
        return decided

    def _note_region(self, trail: Trail, page: Page, value: int) -> None:
        """Record a region decision's base, and the region as placed by it."""
        region = self._region_of.get(page)
        if region is not None:
            self._region_bases[region] = value
            trail.imply(region, page, relation="region base")

    @staticmethod
    def _request_addrs(req: AllocRequest) -> Tuple[AddrSpec, ...]:
        """The address specs ``req`` may be placed under: its variants' or its own."""
        return tuple(variant.addr for variant in req.variants) if req.variants else (req.addr,)

    @staticmethod
    def _validate_variants(requests: List[AllocRequest], by_page: Mapping[Page, AllocRequest]) -> None:
        """Requests with variants must be free roots nothing else is related to."""
        for req in requests:
            relation = req.addr.relation
            if relation is not None:
                target = by_page.get(relation.target)
                if target is not None and target.variants:
                    raise ValueError(f"{req.page!r} is related to {relation.target!r}, which has placement variants")
            if not req.variants:
                continue
            if req.fallback_variant is not None and not 0 <= req.fallback_variant < len(req.variants):
                raise ValueError(f"{req.page!r} has fallback variant {req.fallback_variant} of {len(req.variants)}")
            specs = [req.addr]
            for variant in req.variants:
                specs.append(variant.addr)
                for companion in variant.companions:
                    if companion.variants:
                        raise ValueError(f"companion {companion.page!r} of {req.page!r} has its own variants")
                    specs.append(companion.addr)
            if any(spec.exact is not None or spec.relation is not None or spec.region is not None for spec in specs):
                raise ValueError(f"{req.page!r} has placement variants, so it and its companions must be free roots " "(no exact address, relation or region)")

    def _validate_within(self, requests: List[AllocRequest]) -> None:
        """``within`` constrains physical draws only, and names fixed or placed regions."""
        for req in requests:
            for geometry in (req, *(companion for variant in req.variants for companion in variant.companions)):
                for spec in self._request_addrs(geometry):
                    if not spec.within:
                        continue
                    if geometry.addr_type is not RV.AddressType.PHYSICAL:
                        raise ValueError(f"{geometry.page!r} declares within, which applies to physical placements only")
                    if any(region.base is None and region not in self._solve_regions for region in spec.within):
                        raise ValueError("within names a floating region that is not among the solve's regions")

    @staticmethod
    def _domain_regions(spec: AddrSpec) -> Tuple[MemoryRegion, ...]:
        """The regions a draw of ``spec`` must lie in: its ``region``, else its ``within``."""
        return (spec.region,) if spec.region is not None else tuple(spec.within)

    def _within_windows(self, spec: AddrSpec) -> List[Tuple[MemoryRegion, int, int]]:
        """``(region, start, end)``, half-open, of each region ``spec`` must lie within."""
        windows = []
        for region in self._domain_regions(spec):
            base = region.base if region.base is not None else self._region_bases.get(region)
            if base is None:
                raise ValueError("within names a floating region that is not among the solve's regions")
            windows.append((region, base, base + region.size))
        return windows

    def _ensure_region_pools(self, addrgen: AddrGen, reservations: _ReservationLedger, spec: AddrSpec) -> None:
        """Give each floating region of ``spec.within`` a pool in ``addrgen``, holding what the ledger placed in it."""
        for region, lo, hi in self._within_windows(spec):
            if region.base is not None or addrgen.has_region_pool(region):
                continue
            addrgen.make_region_pool(region, lo, hi - lo, secure=RV.AddressQualifiers.ADDRESS_SECURE in region.qualifiers)
            for reserved in reservations.overlapping(RV.AddressType.PHYSICAL, None, lo, hi):
                start, end = max(lo, reserved.start), min(hi, reserved.end)
                if reserved.owner is region or reserved.kind is ClaimKind.COVERAGE or start >= end:
                    continue
                addrgen.reserve_in_region(region, start, end - start)

    def _generate(self, probe: AddrGen, req: AllocRequest, constraint: AddressConstraint) -> int:
        """Draw ``constraint`` for ``req``. A ``within`` draw tries its regions in random order:
        a floating one from its own pool, a fixed one from the physical pool inside its window,
        avoiding the exclusions :meth:`_window_exclusions` keeps for it. A floating region is
        placed clear of every exclusion, so its pool needs no check."""
        if not req.addr.within:
            return probe.generate_address(constraint=constraint, space_key=req.space_key)
        windows = self._within_windows(req.addr)
        if len(windows) > 1:
            probe.rng.shuffle(windows)
        for region, lo, hi in windows:
            try:
                if region.base is None:
                    return probe.generate_in_region(region, constraint)
                qualifiers = set(region.qualifiers) or constraint.qualifiers
                exclude = self._window_exclusions(req, probe, ((lo, hi),))
                return probe.generate_address(dataclasses.replace(constraint, start=lo, end=hi - 1, qualifiers=qualifiers, exclude=exclude))
            except AddrGenError:
                continue
        raise AddrGenError(f"no region of within has a free base for {constraint}")

    def _confining_windows(self, req: AllocRequest) -> List[Tuple[int, int]]:
        """The half-open windows a ``region`` or ``needs`` member's own draw is confined to.

        Those draws pick among a window's free bases without AddrGen, so :meth:`_claims_fit`
        rejects a base inside an exclusion and the search retires it like any other.
        """
        if req.addr.region is not None:
            return [(lo, hi) for _, lo, hi in self._within_windows(req.addr)]
        needs = self._needs
        page = req.page
        regions = (*needs.outer.get(page, ()), *needs.fixed.get(page, ()))
        bases = [(needs.bases.get(region, region.base), region.size) for region in regions]
        return [(base, base + size) for base, size in bases if base is not None]

    def _window_exclusions(self, req: AllocRequest, addrgen: AddrGen, windows: Sequence[Tuple[int, int]]) -> Tuple[ExcludedRegion, ...]:
        """Exclusions a draw of ``req`` confined to its placement ``windows`` (half-open) must avoid.

        Only physical-domain draws consult exclusions. One covering a whole window is dropped:
        the consumer chose that window (e.g. a region that IS an excluded decoy).
        """
        if req.addr_type not in (RV.AddressType.PHYSICAL, RV.AddressType.MEMORY):
            return ()
        return tuple(excluded for excluded in addrgen.exclusions(req.addr.exclude) if not any(excluded.covers(lo, hi - lo) for lo, hi in windows))

    def _place_pins(
        self,
        requests: List[AllocRequest],
        resolved: Dict[Page, int],
        addrgen: AddrGen,
        reservations: _ReservationLedger,
        trail: Trail,
    ) -> None:
        """Reserve every exact, non-relation request at its pinned address."""
        for req in requests:
            if req.addr.exact is None or req.addr.relation is not None:
                continue
            if not self._claims_fit(
                req,
                req.addr.exact,
                addrgen,
                reservations,
                allow_reserved=True,
            ):
                raise self._pin_error(req, trail)
            self._commit_claims(req, req.addr.exact, addrgen, reservations)
            resolved[req.page] = req.addr.exact
            trail.imply(req.page, None, fixed="pinned")

    def _pin_error(self, req: AllocRequest, trail: Trail) -> AllocationConflict:
        """The failure of ``req``'s exact placement, naming the reservation it collides with."""
        exact = req.addr.exact
        message = f"exact placement 0x{exact:x} has an incompatible backing or coverage claim: {self._last_claim_explanation or self._last_claim_conflict}"
        summary = "A page pinned to an exact address conflicts with another reservation or violates its geometry."
        context = {
            "address": exact,
            "required_size": req.size,
            "pagesize": req.page.pagesize.name,
            "claims": ", ".join(f"{claim.kind.value} span 0x{claim.size:x}" for claim in req.span_claims()),
            "collision": self._last_claim_explanation or self._last_claim_conflict,
        }
        hints = (
            "Move one exact address or shrink the overlapping reservation.",
            "Check that the address satisfies the page-size alignment and declared address width.",
        )
        reserved = self._last_claim_blocker
        if reserved is None:
            return AllocationConflict(
                message,
                kind=FailureKind.CLAIM_OVERLAP,
                phase=FailurePhase.ALLOCATION,
                summary=summary,
                reason=self._last_claim_explanation or self._last_claim_conflict,
                participants=(FailureParticipant(req.page, "pinned page", f"exact address 0x{exact:x}"),),
                context=context,
                hints=hints,
            )
        attempt = OptionAttempt(0, None, "the pinned address overlaps an existing reservation", 1, (self._blocker(reserved.owner, reserved),))
        explanation = dataclasses.replace(explain(req, (attempt,), trail), kind="pin", attempts=())
        return conflict_error(
            explanation,
            kind=FailureKind.CLAIM_OVERLAP,
            phase=FailurePhase.ALLOCATION,
            error_cls=AllocationConflict,
            message=message,
            summary=summary,
            context=context,
            hints=hints,
        )

    def _place_region_members(
        self,
        requests: List[AllocRequest],
        regions: List[MemoryRegion],
        resolved: Dict[Page, int],
        by_page: Mapping[Page, AllocRequest],
        addrgen: AddrGen,
        reservations: _ReservationLedger,
        rng: RandNum,
        trail: Trail,
    ) -> Dict[MemoryRegion, int]:
        """Place every region and every needs member; ``region`` members are left to the search."""
        region_bases = self._place_regions(regions, addrgen, reservations, requests, rng)
        for region in region_bases:
            trail.imply(region, None, fixed="region")
        needs = self._needs
        members = [r for r in requests if r.page not in resolved and (r.page in needs.outer or r.page in needs.fixed)]
        members.sort(key=lambda r: (-r.page.footprint, r.seq))
        for req in members:
            self._place_needs_member(req, region_bases, resolved, addrgen, reservations, rng, trail)

        # Resolve forced chains rooted at newly placed region members before any
        # free variable gets a chance to shadow them.
        self._resolve_ready_forced(requests, resolved, by_page, addrgen, reservations, trail)
        return region_bases

    @staticmethod
    def _unique_regions(regions: List[MemoryRegion]) -> List[MemoryRegion]:
        """``regions`` with repeated listings of the same declaration collapsed."""
        return list(dict.fromkeys(regions))

    @staticmethod
    def _concretize(req: AllocRequest, index: int) -> AllocRequest:
        """``req`` as a plain request with the geometry of its variant ``index``."""
        variant = req.variants[index]
        align = variant.align
        validation_size = variant.validation_size
        if variant.page is not None:
            pagesize = RV.RiscvPageSizes.memory(variant.page.pagesize)
            align = max(align or 0, pagesize)
            validation_size = max(validation_size or 0, pagesize)
        return dataclasses.replace(
            req,
            size=variant.size,
            addr=variant.addr,
            claims=variant.claims,
            align=align,
            validation_size=validation_size,
            variants=(),
        )

    def _winning_spans(self, requests: List[AllocRequest], regions: List[MemoryRegion], result: SolveResult, chosen: Mapping[Page, int]) -> Iterable[Tuple[RV.AddressType, int, int, Optional[Space]]]:
        """``(addr_type, start, size, space_key)`` of every span a solution reserves."""
        for region in self._unique_regions(regions):
            if region.base is None and region not in self._needs.ledger_only:
                yield RV.AddressType.PHYSICAL, result.region_bases[region], region.size, None
        region_pages = {r.page for r in requests if (r.addr.region is not None and r.addr.region.base is None) or r.page in self._needs.hosted}
        for req in requests:
            index = chosen.get(req.page)
            if index is None:
                yield from self._claim_spans(req, result.addresses[req.page], req.page in region_pages)
                continue
            yield from self._claim_spans(self._concretize(req, index), result.addresses[req.page], False)
            for companion in req.variants[index].companions:
                yield from self._claim_spans(companion, result.addresses[companion.page], False)

    @staticmethod
    def _claim_spans(req: AllocRequest, value: int, in_floating_region: bool) -> Iterable[Tuple[RV.AddressType, int, int, Optional[Space]]]:
        for claim in req.span_claims():
            if (in_floating_region and claim.kind is ClaimKind.BACKING) or (claim.kind is ClaimKind.COVERAGE and claim.addr_type == RV.AddressType.PHYSICAL):
                continue
            start, end = claim.span(value)
            yield claim.addr_type, start, end - start, claim.space

    @staticmethod
    def _is_fixed_relation(req: AllocRequest) -> bool:
        rel = req.addr.relation
        return rel is not None and not (isinstance(rel, DerivedFrom) and rel.random_mask)

    def _relation_value(self, req: AllocRequest, base: int) -> int:
        rel = req.addr.relation
        if isinstance(rel, SameAs):
            return base
        if isinstance(rel, OffsetFrom):
            return base + rel.delta
        if isinstance(rel, DerivedFrom) and not rel.random_mask:
            return ((base & rel.and_mask) ^ rel.not_mask) | rel.or_mask
        raise AddrGenError(f"relation on page is not fixed ({type(rel).__name__})")

    @staticmethod
    def _is_exact_alias(req: AllocRequest, by_page: Dict[Page, AllocRequest]) -> bool:
        """Return whether ``req`` is a SameAs chain rooted at an exact page."""
        current = req
        seen: set[Page] = set()
        while current.page not in seen:
            seen.add(current.page)
            if current.addr.exact is not None:
                return True
            if not isinstance(current.addr.relation, SameAs):
                return False
            current = by_page.get(current.addr.relation.target)
            if current is None:
                return False
        return False

    def _resolve_ready_forced(self, requests, resolved, by_page, addrgen, reservations, trail) -> None:
        """Commit forced descendants of roots which were placed before search."""
        progress = True
        while progress:
            progress = False
            for req in requests:
                if req.page in resolved or not self._is_fixed_relation(req):
                    continue
                target = req.addr.relation.target
                if target not in resolved:
                    continue
                value = self._relation_value(req, resolved[target])
                if not self._claims_fit(
                    req,
                    value,
                    addrgen,
                    reservations,
                    allow_reserved=self._is_exact_alias(req, by_page),
                ):
                    raise AllocationConflict(
                        f"relation placement 0x{value:x} overlaps already-reserved " f"backing or coverage: " f"{self._last_claim_conflict}",
                        kind=FailureKind.CLAIM_OVERLAP,
                        phase=FailurePhase.ALLOCATION,
                        summary="A relation forces a page onto an incompatible existing reservation.",
                        reason=self._last_claim_explanation or self._last_claim_conflict,
                        participants=(
                            FailureParticipant(req.page, "related page", f"forced address 0x{value:x}"),
                            FailureParticipant(target, "relation target"),
                        ),
                        context={"address": value, "relation": type(req.addr.relation).__name__},
                        hints=("Change the relation offset/mask, move its target, or authorize sharing only when both declarations describe the same object.",),
                    )
                self._commit_claims(req, value, addrgen, reservations)
                resolved[req.page] = value
                trail.imply(req.page, target, relation=type(req.addr.relation).__name__)
                progress = True

    def _variable_key(self, req: AllocRequest, children: Dict[Page, List[AllocRequest]]) -> Tuple[int, int, int, int]:
        """MRV approximation: few free bits, then larger fixed bundles/spans first."""
        bits = req.addr.bits if req.addr.bits is not None else 64
        free_bits = bin(_effective_and_mask(req.addr) & ((1 << bits) - 1)).count("1")
        if self._domain_regions(req.addr):
            span = sum(region.size for region in self._domain_regions(req.addr))
            free_bits = min(free_bits, bin(_effective_and_mask(req.addr) & ((1 << (span - 1).bit_length()) - 1)).count("1"))
        if req.addr.pinned:
            free_bits -= bits

        fixed_descendants = 0
        validation_span = self._validation_span(req)
        stack = [req.page]
        seen = set()
        while stack:
            page = stack.pop()
            if page in seen:
                continue
            seen.add(page)
            for child in children.get(page, ()):
                if self._is_fixed_relation(child):
                    fixed_descendants += 1
                    validation_span = max(
                        validation_span,
                        self._validation_span(child),
                    )
                    stack.append(child.page)
        return (
            -validation_span,
            free_bits,
            -fixed_descendants,
            req.seq,
        )

    def _bundle_values(self, root: AllocRequest, root_value: int, children) -> Dict[Page, int]:
        values = {root.page: root_value}
        queue = [root.page]
        while queue:
            page = queue.pop(0)
            for child in children.get(page, ()):
                if not self._is_fixed_relation(child):
                    continue
                if child.page in values:
                    raise AllocationConflict(
                        "unresolvable relations (cycle in fixed bundle)",
                        kind=FailureKind.RELATION_CYCLE,
                        phase=FailurePhase.ALLOCATION,
                        summary="Fixed address relations form a dependency cycle.",
                        reason="No page in the cycle has an independently placeable address from which the others can be derived.",
                        participants=(FailureParticipant(child.page, "cycle member"),),
                        hints=("Break the cycle by pinning or freely placing one root page.",),
                    )
                values[child.page] = self._relation_value(child, values[page])
                queue.append(child.page)
        return values

    def _validation_span(self, req: AllocRequest) -> int:
        """Largest declared footprint used only for MRV ordering.

        A granule affects fragmentation priority, but not the size requested from
        AddrGen: :meth:`_reservation_span` remains the ordinary contiguous draw.
        """
        return max(max(claim.size, claim.granule or 0) for claim in req.span_claims())

    def _reservation_span(self, req: AllocRequest) -> int:
        """Ordinary placement-domain footprint used to draw a candidate.

        Granule claims expand after the address is chosen. Inflating this draw size
        with their extent would force AddrGen to find a contiguous free window the
        size of a root slot (1 GiB / 512 GiB), which is unnecessary and can stall.
        """
        addr_type = req.addr_type
        # Same addr_type, so the conflict spaces match iff the type is physical or the spaces do.
        linear = addr_type == RV.AddressType.LINEAR
        space = req.space_key
        matching = [claim.size for claim in req.span_claims() if claim.granule is None and claim.addr_type == addr_type and (not linear or claim.space == space)]
        return max(matching, default=req.size)

    def _lineage_has_granule(self, root: AllocRequest, children: Dict[Page, List[AllocRequest]]) -> bool:
        """Whether ``root`` or any fixed descendant declares a granule claim."""
        stack = [root]
        seen: set[Page] = set()
        while stack:
            req = stack.pop()
            if req.page in seen:
                continue
            seen.add(req.page)
            if any(claim.granule is not None for claim in req.span_claims()):
                return True
            for child in children.get(req.page, ()):
                if self._is_fixed_relation(child):
                    stack.append(child)
        return False

    @staticmethod
    def _granule_claim_signatures(bundle: Dict[Page, int], by_page: Dict[Page, AllocRequest]) -> List[Tuple[Any, ...]]:
        """Resolved ``(domain, granule, start, end)`` signatures produced by ``bundle``."""
        signatures: List[Tuple[Any, ...]] = []
        for page, value in bundle.items():
            for claim in by_page[page].span_claims():
                if claim.granule is None:
                    continue
                start, end = claim.span(value)
                signatures.append((claim.addr_type, claim.space, claim.granule, start, end))
        return signatures

    def _invert_relation_interval(
        self,
        child: AllocRequest,
        parent_value: int,
        child_lo: int,
        child_hi: int,
    ) -> Optional[Tuple[int, int]]:
        """Map a child claim interval back onto the parent's address domain.

        Returns ``None`` when the relation is not invertible over the interval.
        """
        rel = child.addr.relation
        if isinstance(rel, SameAs):
            return child_lo, child_hi
        if isinstance(rel, OffsetFrom):
            return child_lo - rel.delta, child_hi - rel.delta
        if isinstance(rel, DerivedFrom) and not rel.random_mask:
            # value = ((base & and_mask) ^ not_mask) | or_mask
            # Invertible on bits where and_mask is set and or_mask does not force them.
            free = rel.and_mask & ~rel.or_mask
            sample = ((parent_value & rel.and_mask) ^ rel.not_mask) | rel.or_mask
            span = child_hi - child_lo
            power_of_two = span > 0 and (span & (span - 1)) == 0
            # A power-of-two granule interval legitimately varies in its low bits, including
            # bits forced by or_mask. Only non-free bits at/above the span must stay fixed;
            # those are the high granule bits the plan requires us to translate back.
            high_mask = ~(span - 1) if power_of_two else ~0
            if power_of_two and (high_mask & free) == 0:
                # Parent free bits cannot select among granules -- every parent maps into
                # the same low subspace. Refusing avoids a useless giant retirement.
                return None
            if (sample & ~free & high_mask) != (child_lo & ~free & high_mask):
                return None
            if ((child_hi - 1) & ~free & high_mask) != (child_lo & ~free & high_mask):
                return None
            # Parent bits in ``free`` track child bits after undoing not_mask.
            # child_bit = (parent_bit & and) ^ not  (for bits in free; or bits are forced)
            # parent_bit = child_bit ^ not   (on free bits)
            xor = rel.not_mask & free
            parent_lo = (parent_value & ~free) | ((child_lo ^ xor) & free)
            parent_hi = (parent_value & ~free) | ((child_hi ^ xor) & free)
            if parent_hi <= parent_lo and span > 0:
                # Forced low bits can make (child_hi ^ xor) & free collapse; preserve span.
                parent_hi = parent_lo + span
            if parent_hi <= parent_lo:
                return None
            return parent_lo, parent_hi
        return None

    def _retire_granule_preimages(
        self,
        probe: AddrGen,
        root: AllocRequest,
        root_value: int,
        bundle: Dict[Page, int],
        by_page: Dict[Page, AllocRequest],
        children: Dict[Page, List[AllocRequest]],
    ) -> None:
        """Exclude root candidates that would reproduce the bundle's granule claims.

        Claim spans are reserved in their own domains. Root-domain preimages are
        reserved in the draw pool; an identity PHYSICAL root with a linear space_key
        also dual-reserves through ``AddressType.MEMORY`` so the GPA pool and DRAM
        stay aligned without thrashing inside one granule.
        """
        for page, value in bundle.items():
            for claim in by_page[page].span_claims():
                if claim.granule is None:
                    continue
                start, end = claim.span(value)
                probe.reserve_memory(
                    claim.addr_type,
                    start,
                    end - start,
                    space_key=claim.space,
                )
        retire_type = RV.AddressType.MEMORY if root.addr_type == RV.AddressType.PHYSICAL and root.space_key is not None else root.addr_type
        for retire_start, retire_size in self._root_retire_intervals(root, root_value, bundle, by_page, children):
            probe.reserve_memory(
                retire_type,
                retire_start,
                retire_size,
                space_key=root.space_key,
            )

    def _root_retire_intervals(
        self,
        root: AllocRequest,
        root_value: int,
        bundle: Dict[Page, int],
        by_page: Dict[Page, AllocRequest],
        children: Dict[Page, List[AllocRequest]],
    ) -> List[Tuple[int, int]]:
        """Root-domain intervals that reproduce the bundle's granule claims.

        SameAs / OffsetFrom preimages are exact interval translations. Deterministic
        DerivedFrom preimages are retired when the granule bits remain invertible;
        otherwise raise an explicit unsupported-preimage error instead of probing
        thousands of root offsets that cannot clear the same child claim.
        """
        parent_of: Dict[Page, Page] = {}
        for parent, kids in children.items():
            for child in kids:
                if child.page in bundle and self._is_fixed_relation(child):
                    parent_of[child.page] = parent

        intervals: List[Tuple[int, int]] = []
        for page, value in bundle.items():
            for claim in by_page[page].span_claims():
                if claim.granule is None:
                    continue
                child_lo, child_hi = claim.span(value)
                lo, hi = child_lo, child_hi
                current = page
                while current != root.page:
                    parent = parent_of.get(current)
                    if parent is None:
                        raise AddrGenError(f"unsupported-preimage: cannot map granule claim " f"[{child_lo:#x}, {child_hi:#x}) for {page!r} back to " f"search root {root.page!r}")
                    child_req = by_page[current]
                    mapped = self._invert_relation_interval(child_req, bundle[parent], lo, hi)
                    if mapped is None:
                        rel = child_req.addr.relation
                        raise AddrGenError(
                            f"unsupported-preimage: granule claim "
                            f"[{child_lo:#x}, {child_hi:#x}) via {type(rel).__name__} "
                            f"on {current!r} is not invertible over a single root "
                            f"interval; refusing unbounded offset probing"
                        )
                    lo, hi = mapped
                    current = parent
                if hi > lo:
                    intervals.append((lo, hi - lo))
                else:
                    intervals.append((root_value, max(root.size, 1)))
        return intervals

    @staticmethod
    def _alignment(req: AllocRequest) -> int:
        """Byte alignment every placement of ``req`` must satisfy.

        A page is at least aligned to its own size. ``align`` adds geometry the page's own
        pagesize cannot express -- the destination of a superpage leaf PTE has to be aligned
        to the SOURCE page's size however small its own pagesize is.
        """
        pagesize_align = RV.RiscvPageSizes.memory(req.page.pagesize)
        if req.align is None:
            return pagesize_align
        return max(pagesize_align, req.align)

    def _claim_overlaps_addrgen(
        self,
        claim: SpanClaim,
        value: int,
        addrgen: AddrGen,
    ) -> bool:
        start, end = claim.span(value)
        size = end - start
        if claim.addr_type == RV.AddressType.PHYSICAL:
            return addrgen.physical_overlap(start, size)
        return addrgen.linear_overlap(start, size, claim.space)

    def _claim_overlaps_addrgen_outside(self, claim: SpanClaim, value: int, addrgen: AddrGen, own: FrozenSet[MemoryRegion]) -> bool:
        """:meth:`_claim_overlaps_addrgen`, ignoring the bytes of placed floating ``own`` needs-regions (reserved for the page)."""
        bases = self._needs.bases
        windows = sorted((bases[region], bases[region] + region.size) for region in own if region in bases)
        if not windows or claim.addr_type is not RV.AddressType.PHYSICAL:
            return self._claim_overlaps_addrgen(claim, value, addrgen)
        start, end = claim.span(value)
        return any(addrgen.physical_overlap(lo, hi - lo) for lo, hi in free_windows(start, end, windows))

    @staticmethod
    def _pinned_exact(page: Page) -> Optional[int]:
        """Exact address this page is pinned to, following a SameAs chain if needed."""
        current: Optional[Page] = page
        seen: set = set()
        while current is not None and current not in seen:
            seen.add(current)
            if current.addr.exact is not None:
                return current.addr.exact
            rel = current.addr.relation
            current = rel.target if isinstance(rel, SameAs) else None
        return None

    @staticmethod
    def _is_exact_duplicate(page: Page, owner: Any, claim: Optional["SpanClaim"] = None) -> bool:
        """Whether ``owner`` is another Page pinned to the same exact address.

        Same-space exact pins are duplicate declarations of one translation.
        Physical claims also treat cross-space exact pins as duplicates: MMIO is
        often declared both as a DISABLE/phys leaf and as an identity VA==PA
        mapping in a paging space, and the physical pool is global -- allocation
        cannot separate two pinned PAs. ``SameAs`` followers of an exact identity
        source inherit that pin. The topology plan (:class:`~riescue.riemap.layout.TopologyPlan`)
        remains the authority on whether their destinations agree.
        """
        if not isinstance(owner, Page) or owner is page:
            return False
        page_exact = BatchAllocationStrategy._pinned_exact(page)
        owner_exact = BatchAllocationStrategy._pinned_exact(owner)
        if page_exact is None or owner_exact != page_exact:
            return False
        if owner.space is page.space:
            return True
        return claim is not None and claim.addr_type == RV.AddressType.PHYSICAL

    @staticmethod
    def _span_contains(outer_start: int, outer_end: int, inner_start: int, inner_end: int) -> bool:
        return outer_start <= inner_start and inner_end <= outer_end

    def _claims_fit(
        self,
        req: AllocRequest,
        value: int,
        addrgen: AddrGen,
        reservations: _ReservationLedger,
        check_addrgen: bool = True,
        allow_reserved: bool = False,
    ) -> bool:
        """Check every backing/coverage claim at one candidate base."""
        bits = req.addr.bits if req.addr.bits is not None else 64
        within = self._domain_regions(req.addr)
        own = self._needs.own(req.page)
        self._last_claim_explanation = ""
        # The whole footprint has to fit, not only its base: a span running off the top of
        # the domain would be truncated by canonicalization into a different address.
        span = self._reservation_span(req)
        self._last_claim_owner = None
        self._last_claim_blocker = None
        if value < 0 or value + span > (1 << bits):
            self._last_claim_conflict = f"value 0x{value:x} (span 0x{span:x}) does not fit the declared {bits}-bit address domain"
            self._last_claim_explanation = self._last_claim_conflict
            return False
        alignment = self._alignment(req)
        if value & (alignment - 1):
            self._last_claim_conflict = f"value 0x{value:x} does not satisfy the required 0x{alignment:x} " f"alignment (pagesize {req.page.pagesize.name})"
            self._last_claim_explanation = self._last_claim_conflict
            return False
        windows = self._confining_windows(req)
        if windows:
            hit = next((excluded for excluded in self._window_exclusions(req, addrgen, windows) if excluded.overlaps(value, span)), None)
            if hit is not None:
                self._last_claim_conflict = f"value 0x{value:x} (span 0x{span:x}) lies in exclusion window {hit}"
                self._last_claim_explanation = self._last_claim_conflict
                return False
        for claim in req.span_claims():
            space = self._conflict_space(claim.addr_type, claim.space)
            lo, hi = claim.span(value)
            explained_overlap = False
            for reserved in reservations.overlapping(claim.addr_type, space, lo, hi):
                if not (lo < reserved.end and reserved.start < hi):
                    continue
                if allow_reserved and reserved.owner is _RESERVED_SPAN_OWNER:
                    explained_overlap = True
                    continue
                if reserved.owner in own:
                    continue
                in_domain = reserved.owner in within
                if in_domain and claim.addr_type is RV.AddressType.PHYSICAL and reserved.start <= lo and hi <= reserved.end:
                    explained_overlap = True
                    continue
                if self._is_exact_duplicate(req.page, reserved.owner, claim):
                    explained_overlap = True
                    continue
                same_share_key = claim.share_key is not None and reserved.share_key is not None and claim.share_key == reserved.share_key
                contained = self._span_contains(lo, hi, reserved.start, reserved.end) or self._span_contains(reserved.start, reserved.end, lo, hi)
                # STRUCTURAL ⊆ COVERAGE only. A coarse structural leaf that contains a
                # finer coverage claim is a leaf/pointer collision even if the frame opted
                # into contained sharing.
                structural_inside_coverage = (
                    claim.kind is ClaimKind.STRUCTURAL and claim.allow_contained_share and reserved.kind is ClaimKind.COVERAGE and self._span_contains(reserved.start, reserved.end, lo, hi)
                ) or (reserved.kind is ClaimKind.STRUCTURAL and reserved.allow_contained_share and claim.kind is ClaimKind.COVERAGE and self._span_contains(lo, hi, reserved.start, reserved.end))
                # A RESERVATION granule never admits a foreign STRUCTURAL frame: it owns a
                # pointer PTE's span that the runtime rewrites.
                granule_over_bare_reservation = (
                    claim.kind is ClaimKind.RESERVATION
                    and claim.granule is not None
                    and claim.allow_contained_share
                    and reserved.owner is _RESERVED_SPAN_OWNER
                    and self._span_contains(lo, hi, reserved.start, reserved.end)
                )
                shared = (
                    structural_inside_coverage
                    or granule_over_bare_reservation
                    or (
                        same_share_key
                        and (
                            (claim.kind is ClaimKind.COVERAGE and reserved.kind is ClaimKind.COVERAGE and lo == reserved.start and hi == reserved.end)
                            or claim.allow_partial_share
                            or ((claim.allow_contained_share or reserved.allow_contained_share) and contained)
                            or (claim.kind is not reserved.kind and ClaimKind.STRUCTURAL in {claim.kind, reserved.kind})
                            or (ClaimKind.STRUCTURAL not in {claim.kind, reserved.kind} and ClaimKind.COVERAGE not in {claim.kind, reserved.kind})
                        )
                    )
                )
                physical_coverage_vs_backing = claim.addr_type == RV.AddressType.PHYSICAL and {
                    claim.kind,
                    reserved.kind,
                } == {
                    ClaimKind.BACKING,
                    ClaimKind.COVERAGE,
                }
                linear_coverage_vs_address = claim.addr_type == RV.AddressType.LINEAR and {
                    claim.kind,
                    reserved.kind,
                } == {
                    ClaimKind.ADDRESS,
                    ClaimKind.COVERAGE,
                }
                if not shared and not physical_coverage_vs_backing and not linear_coverage_vs_address:
                    self._last_claim_explanation = (
                        f"The requested {claim.kind.value} span [0x{lo:x}, 0x{hi:x}) overlaps "
                        f"an existing {reserved.kind.value if reserved.kind is not None else 'reserved'} "
                        f"span [0x{reserved.start:x}, 0x{reserved.end:x})."
                    )
                    self._last_claim_conflict = self._last_claim_explanation
                    self._last_claim_owner = reserved.owner
                    self._last_claim_blocker = reserved
                    return False
                explained_overlap = True
            if check_addrgen and not explained_overlap and self._claim_overlaps_addrgen_outside(claim, value, addrgen, own):
                self._last_claim_explanation = f"The requested {claim.kind.value} span at 0x{value:x} overlaps memory already reserved in the address generator."
                self._last_claim_conflict = self._last_claim_explanation
                return False
        return True

    def _reserve_claim(
        self,
        owner: Any,
        claim: SpanClaim,
        value: int,
        addrgen: AddrGen,
        reservations: _ReservationLedger,
    ) -> None:
        start, end = claim.span(value)
        size = end - start
        if not (claim.kind is ClaimKind.COVERAGE and claim.addr_type == RV.AddressType.PHYSICAL):
            addrgen.reserve_memory(
                claim.addr_type,
                start,
                size,
                space_key=claim.space,
            )
        reservations.add(
            _Reservation(
                owner=owner,
                addr_type=claim.addr_type,
                space=self._conflict_space(claim.addr_type, claim.space),
                start=start,
                end=end,
                kind=claim.kind,
                share_key=claim.share_key,
                allow_contained_share=claim.allow_contained_share,
                all_spaces=claim.all_spaces,
            )
        )

    def _commit_claims(
        self,
        req: AllocRequest,
        value: int,
        addrgen: AddrGen,
        reservations: _ReservationLedger,
    ) -> None:
        for claim in req.span_claims():
            self._reserve_claim(req.page, claim, value, addrgen, reservations)

    def _commit_region_claims(
        self,
        req: AllocRequest,
        value: int,
        region: MemoryRegion,
        addrgen: AddrGen,
        reservations: _ReservationLedger,
    ) -> None:
        """Commit a region member the way :meth:`_winning_spans` lists it.

        A floating region has already claimed its whole window through AddrGen
        (:meth:`_place_regions`), so a member's physical span is recorded in the
        ledger only -- reserving it again would book the same bytes twice. A fixed
        region reserves nothing, so its members must reserve their own spans or
        AddrGen would keep offering those bytes to free draws for the rest of the
        solve, leaving the ledger to reject each one at the cost of a backtrack.
        """
        for claim in req.span_claims():
            if region.base is None and claim.addr_type is RV.AddressType.PHYSICAL:
                start, end = claim.span(value)
                reservations.add(
                    _Reservation(
                        owner=req.page,
                        addr_type=claim.addr_type,
                        space=self._conflict_space(claim.addr_type, claim.space),
                        start=start,
                        end=end,
                        kind=claim.kind,
                        share_key=claim.share_key,
                        allow_contained_share=claim.allow_contained_share,
                        all_spaces=claim.all_spaces,
                    )
                )
                continue
            self._reserve_claim(req.page, claim, value, addrgen, reservations)

    def _free_constraint(self, req: AllocRequest, resolved: Dict[Page, int], size: int) -> AddressConstraint:
        spec = req.addr
        rel = spec.relation
        mask = _effective_and_mask(spec)
        or_mask = spec.or_mask or 0
        partial_relation = isinstance(rel, DerivedFrom) and rel.random_mask != 0
        if partial_relation:
            base = resolved[rel.target]
            bits = spec.bits if spec.bits is not None else 64
            width_mask = (1 << bits) - 1
            requested_random_bits = rel.random_mask & width_mask
            random_bits = requested_random_bits & ~rel.or_mask
            fixed_value = ((((base & rel.and_mask) ^ rel.not_mask) & ~requested_random_bits) | rel.or_mask) & width_mask
            # Only random_mask bits remain drawable. Every other bit is fixed to
            # the deterministic derivation, with AddrSpec.or_mask applied last.
            or_mask = (fixed_value | or_mask) & width_mask
            mask = mask & random_bits & ~or_mask
            if mask == 0:
                # AddressConstraint rejects an empty mask. A forced-one bit is a
                # harmless carrier because pinned allocation removes it from the
                # free-bit set.
                mask = or_mask
            if mask == 0:
                raise AddrGenError("derived relation has no drawable bits after applying " "random_mask and alignment")
        region = spec.region
        # An unbound region leaves the window as None; 0 is a real bound, not "unset".
        fixed_region = region is not None and region.base is not None
        region_start = region.base if fixed_region else None
        region_end = region.base + region.size - 1 if fixed_region else None
        qualifiers = set(region.qualifiers) if region is not None and region.qualifiers else set(spec.qualifiers)
        return AddressConstraint(
            type=req.addr_type,
            bits=spec.bits if spec.bits is not None else 64,
            size=size,
            mask=mask,
            or_mask=or_mask,
            start=region_start,
            end=region_end,
            qualifiers=qualifiers,
            pinned=spec.pinned or partial_relation,
            exclude=spec.exclude,
        )

    def _bundle_fits(self, bundle, by_page, addrgen, reservations) -> Optional[_ReservationLedger]:
        """Validate all externally-conflicting spans before reserving any bundle member.

        Returns the overlay holding the bundle's spans, for :meth:`_commit_bundle`, or None."""
        pending = reservations.overlay()
        for page, value in bundle.items():
            req = by_page[page]
            if not self._claims_fit(req, value, addrgen, pending):
                return None
            if req.page in self._needs.interior and not self._interiors_fit(req, value, pending):
                self._note_interior_failure(req, value, pending)
                return None
            for claim in req.span_claims():
                start, end = claim.span(value)
                pending.add(
                    _Reservation(
                        owner=self._region_of.get(page, page),
                        addr_type=claim.addr_type,
                        space=self._conflict_space(
                            claim.addr_type,
                            claim.space,
                        ),
                        start=start,
                        end=end,
                        kind=claim.kind,
                        share_key=claim.share_key,
                        allow_contained_share=claim.allow_contained_share,
                        all_spaces=claim.all_spaces,
                    )
                )
        return pending

    def _commit_bundle(self, bundle, by_page, addrgen, reservations, pending: _ReservationLedger) -> None:
        """Commit a bundle ``_bundle_fits`` accepted: its overlay's spans join ``reservations``."""
        for page, value in bundle.items():
            req = by_page[page]
            # A floating region booked its whole window already (see _winning_spans).
            floating = req.addr.region is not None and req.addr.region.base is None
            for claim in req.span_claims():
                if floating and claim.addr_type is RV.AddressType.PHYSICAL:
                    continue
                if not (claim.kind is ClaimKind.COVERAGE and claim.addr_type == RV.AddressType.PHYSICAL):
                    start, end = claim.span(value)
                    addrgen.reserve_memory(claim.addr_type, start, end - start, space_key=claim.space)
        reservations.merge(pending)

    def _activate_waiting(self, tables: "_Tables", branch: "_Branch", bundle: Mapping[Page, int], ready: list) -> None:
        """Make ready every request and dynamic decision that was waiting for a page of ``bundle``."""
        waiting, keys, order = tables.waiting, tables.variable_keys, tables.heap_order
        for page in bundle:
            for req in waiting.get(page, ()):
                heapq.heappush(ready, (keys[req.page], order[req.page], req))
            for dyn in branch.waiting_dynamic.pop(page, ()):
                heapq.heappush(ready, (dyn.rank, dyn.order, dyn))

    @staticmethod
    def _brief(exc: BaseException) -> str:
        """The first line of ``exc``'s message, without its structured diagnostic."""
        text = exc.summary_message if isinstance(exc, RieMapError) else str(exc)
        return text.splitlines()[0] if text else type(exc).__name__

    def _charge(self, state: _SearchState) -> None:
        """Spend one backtrack from the solve's shared budget."""
        if state.backtracks == 0:
            raise _SearchBudgetExhausted()
        state.backtracks -= 1

    def _conflict(
        self,
        trail: Trail,
        owners: Iterable[Any],
        chronological: bool,
        explanation: Optional[ConflictExplanation],
    ) -> Conflict:
        """Blame ``owners``' deciding levels; an unnamed cause blames every hard decision."""
        return analyze(owners, trail, explanation, chronological=chronological)

    @staticmethod
    def _anchor(trail: Trail) -> Optional[Page]:
        """The page of the latest hard decision; greedy placements are implied by it."""
        decision = trail.decision_at(trail.latest_choice_level())
        return None if decision is None else decision.page

    @staticmethod
    def _drive(search: Generator[Any, Any, Any]) -> Any:
        """Run ``search`` to its return value on an explicit stack.

        A search generator descends into a rollback branch by yielding the branch's
        search; the descent's return value is sent back. Search depth is then bounded
        by memory, not by the interpreter's recursion limit."""
        stack = [search]
        value = None
        while True:
            try:
                descent = stack[-1].send(value)
            except StopIteration as stop:
                stack.pop()
                if not stack:
                    return stop.value
                value = stop.value
                continue
            stack.append(descent)
            value = None

    def _complete(self, state, tables, frame):
        """Finish a branch whose requests and dynamic decisions are all placed."""
        branch = frame.branch
        if state.demands is None:
            return _Answer(branch, tables)
        rejection = state.demands.finish(branch.resolved)
        if rejection is None:
            return _Answer(branch, tables)
        if rejection.fatal:
            raise rejection.error
        self._last_dead_end = rejection.outcome
        explanation = self._rejection_explanation(branch.trail, None, rejection)
        return self._conflict(branch.trail, rejection.owners, False, explanation)

    def _solve(self, state, requests, rollback_pages, branch, regions, region_bases, rng):
        """Place what is fixed before the search, then search the rest."""
        tables, ready, remaining = self._setup(requests, rollback_pages, branch, regions, region_bases, rng)
        if state.demands is not None:
            expansion = state.demands.begin(branch.resolved)
            if expansion.rejection is not None:
                # Nothing placed before the search can move.
                raise expansion.rejection.error
            remaining += self._expand(state, tables, branch, ready, expansion)
        return (yield from self._search(state, tables, branch, ready, remaining))

    def _conflict_error(self, state: _SearchState, conflict: Conflict, unresolved: int) -> RieMapError:
        """The error reporting ``conflict`` as the search's final failure."""
        explanation = conflict.explanation
        if explanation is None:
            return self._unsatisfiable(unresolved)
        if explanation.error is not None:
            error = explanation.error
        else:
            detail = f": {self._last_dead_end}" if self._last_dead_end else ""
            error = conflict_error(
                explanation,
                kind=FailureKind.UNSATISFIABLE,
                phase=FailurePhase.ALLOCATION,
                error_cls=AllocationConflict,
                message=f"unsatisfiable allocation constraints ({unresolved} unresolved page(s)){detail}",
                summary="No address assignment satisfies all declared allocation constraints.",
                context={"unresolved_pages": unresolved},
            )
        if state.demands is not None and explanation.failing is not None:
            error = state.demands.explain_failure(explanation.failing, error)
        return error

    # ---- the search ----------------------------------------------------------

    def _search(self, state, tables, branch, ready, remaining):
        """Place the ``remaining`` requests and dynamic decisions of ``branch``.

        Yields each rollback branch to :meth:`_drive`. Returns an :class:`_Answer`, or the
        :class:`Conflict` that ended this branch once no checkpoint of it can help.
        """
        frame = _Frame(branch, ready, remaining, self._anchor(branch.trail))
        while True:
            outcome = yield from self._extend(state, tables, frame)
            if not isinstance(outcome, Conflict) or not self._restart(state, frame, outcome):
                return outcome

    def _extend(self, state, tables, frame):
        """Place roots in ready order until the branch is complete or a root fails."""
        while True:
            if frame.remaining == 0:
                return self._complete(state, tables, frame)
            popped = self._pop(state, tables, frame)
            if popped is None:
                return self._conflict(frame.branch.trail, (), True, None)
            if isinstance(popped, Conflict):
                return popped
            item, root, key, causes, dyn = popped
            options = self._options(state, frame.branch, root, key)
            if len(options) > 1 and key not in tables.rollback_roots:
                self._checkpoint(state, frame, item)
            # A pinned mask can expose only a sparse set of candidates. The
            # free-bit MRV estimate cannot account for memory-segment bounds,
            # so an earlier pinned root may consume the only reachable slot of
            # a later one and must remain a rollback point.
            resolved = frame.branch.resolved
            sparse_pending = frame.branch.sparse_dynamic > (1 if dyn is not None and dyn.sparse else 0) or any(page is not root.page and page not in resolved for page in tables.sparse_pages)
            failure = _RootFailure()
            for index, req, retire_limit in options:
                state.stats.options += 1
                option = self._option(tables, frame, root, key, index, req, retire_limit, sparse_pending, causes, dyn, failure)
                outcome = yield from self._try_option(state, tables, frame, option)
                if outcome is None:
                    continue
                if outcome is _PLACED:
                    break
                return outcome
            else:
                return self._root_conflict(state, tables, frame.branch, options[-1][1], failure, dyn)

    def _pop(self, state, tables, frame):
        """The next root to place as ``(heap item, request, decision key, causes, dynamic entry)``.

        Skips placed requests and dead or waiting dynamic decisions. Returns None when
        nothing is ready, or the conflict of a dynamic decision that cannot materialize.
        """
        branch = frame.branch
        resolved = branch.resolved
        ready = frame.ready
        while ready:
            item = heapq.heappop(ready)
            entry = item[2]
            if not isinstance(entry, _Dyn):
                if entry.page not in resolved:
                    return item, entry, entry.page, (), None
                continue
            demand = entry.demand
            if branch.dynamic.get(demand.key) is not entry or demand.request.page in resolved:
                continue
            waiting = state.demands.waits_for(demand, resolved)
            if waiting is not None:
                branch.waiting_dynamic.setdefault(waiting, []).append(entry)
                continue
            request = state.demands.materialize(demand, resolved, branch.addrgen.rng)
            if isinstance(request, Rejection):
                if request.fatal:
                    raise request.error
                self._last_dead_end = request.outcome
                explanation = self._rejection_explanation(branch.trail, demand.request, request)
                conflict = self._conflict(branch.trail, (*request.owners, *demand.causes), False, explanation)
                return self._with_nogoods(state, conflict, demand, request.owners)
            return item, request, demand.key, demand.causes, entry
        return None

    def _options(self, state: _SearchState, branch: "_Branch", root: AllocRequest, key: Hashable) -> List[Tuple[Optional[int], AllocRequest, Optional[int]]]:
        """``(variant index, geometry, retire limit)`` of each option of ``root`` its floor
        allows; the last variant when it allows none."""
        variants = root.variants
        if not variants:
            return [(None, root, None)]
        last = len(variants) - 1
        first = (last if root.fallback_variant is None else root.fallback_variant) if branch.minimum else 0
        excluded = state.floors.get(key, frozenset())
        indices = [index for index in range(first, last + 1) if variants[index].payload not in excluded] or [last]
        options = [(index, self._concretize(root, index)) for index in indices]
        limits = self._variant_retire_limits([req for _, req in options])
        return [(index, req, limit) for (index, req), limit in zip(options, limits)]

    def _checkpoint(self, state: _SearchState, frame: "_Frame", item: tuple) -> None:
        """Keep a restart point before a greedy variant decision, whose heap ``item`` was
        just popped: the frame's first, then whenever the frame has placed a quarter as
        much again as is placed (at least 512)."""
        branch = frame.branch
        if frame.checkpoints and frame.placed_since < max(512, len(branch.resolved) // 4):
            return
        mark = state.demands.mark() if state.demands is not None else None
        ready = list(frame.ready)
        heapq.heappush(ready, item)
        frame.checkpoints.append(_Checkpoint(branch.fork(self._clone_addrgen(branch.addrgen)), ready, frame.remaining, branch.trail.level, mark))
        frame.placed_since = 0
        state.stats.checkpoints += 1

    def _restart(self, state: _SearchState, frame: "_Frame", conflict: Conflict) -> bool:
        """Restart ``frame`` from a checkpoint when ``conflict`` blames its greedy variant decisions.

        The checkpoint is the latest one before every blamed decision of the frame. The
        blamed decisions' floors rise one variant per restart, ``_RESTART_CAP`` times; then
        one last attempt starts every variant decision at its fallback variant.
        """
        checkpoints = frame.checkpoints
        if not checkpoints:
            return False
        levels = [blame.level for blame in conflict.soft if blame.level > checkpoints[0].level]
        if not levels:
            return False
        lowest = min(levels)
        while checkpoints[-1].level >= lowest:
            checkpoints.pop()
        checkpoint = checkpoints[-1]
        learned = learn_floors(dataclasses.replace(conflict, soft=frozenset(blame for blame in conflict.soft if blame.level > checkpoint.level)), state.floors)
        if learned != state.floors and checkpoint.restarts < self._RESTART_CAP:
            checkpoint.restarts += 1
        elif not checkpoint.minimum:
            checkpoint.minimum = True
        else:
            return False
        self._charge(state)
        state.stats.restarts += 1
        state.floors = learned
        if state.demands is not None:
            state.demands.undo(checkpoint.mark)
            checkpoint.mark = state.demands.mark()
        frame.branch = checkpoint.branch.fork(self._clone_addrgen(checkpoint.branch.addrgen))
        frame.branch.minimum = frame.branch.minimum or checkpoint.minimum
        frame.ready = list(checkpoint.ready)
        frame.remaining = checkpoint.remaining
        frame.placed_since = 0
        frame.anchor = self._anchor(frame.branch.trail)
        return True

    def _expand(self, state: _SearchState, tables: "_Tables", branch: "_Branch", ready: list, expansion: Optional[Expansion]) -> int:
        """Add ``expansion``'s demands to ``branch`` and drop its retracted ones; returns how
        many more decisions remain to be placed."""
        if expansion is None:
            return 0
        delta = 0
        for key in expansion.retracted:
            dyn = branch.dynamic.pop(key, None)
            if dyn is None:
                continue
            page = dyn.demand.request.page
            placed = branch.placed_dynamic.pop(page, None)
            if placed is None:
                delta -= 1
                branch.sparse_dynamic -= dyn.sparse
            else:
                # Its spans stay reserved until the answer is committed.
                branch.retracted.append((placed, branch.chosen.pop(page, None)))
        for demand in expansion.demands:
            req = demand.request
            state.serial += 1
            dyn = _Dyn(demand, self._variable_key(self._concretize(req, 0) if req.variants else req, tables.children), state.serial, any(_has_sparse_domain(addr) for addr in self._request_addrs(req)))
            branch.dynamic[demand.key] = dyn
            heapq.heappush(ready, (dyn.rank, dyn.order, dyn))
            delta += 1
            branch.sparse_dynamic += dyn.sparse
        return delta

    def _rejection_explanation(self, trail: Trail, failing: Any, rejection: Rejection) -> ConflictExplanation:
        attempt = OptionAttempt(0, None, rejection.outcome, 0, rejection.blockers)
        return dataclasses.replace(explain(failing, (attempt,), trail), error=rejection.error)

    def _root_conflict(self, state, tables, branch, failing, failure, dyn) -> Conflict:
        """The conflict of a root that failed every option, merged with its branches'
        conflicts. A dynamic root's causes are blamed with what blocked it."""
        owners = dict(failure.owners)
        attempts = list(failure.attempts)
        own = {failing.page}
        for position, req, _is_root in failure.exhausted:
            # An exhausted draw names no owner: blame everything placed in its window.
            # A within draw exhausted on its own is blocked by its regions; one whose candidates
            # were refused below keeps that refusal's explanation.
            windows = self._within_windows(req.addr) if failure.propagated is None else ()
            blockers: Dict[Any, Blocker] = {region: Blocker(region, (lo, hi), RV.AddressType.PHYSICAL) for region, lo, hi in windows}
            # A needs-region clash names its domain; the retired candidates it caused do not.
            blockers.update((blocker.owner, blocker) for blocker in attempts[position].blockers if blocker.domain is not None)
            for reserved in self._window_reservations(req, branch):
                for owner in self._reservation_owners(reserved, own):
                    owners.setdefault(owner)
                    if len(blockers) < self._EXPLAINED_BLOCKERS:
                        blockers.setdefault(owner, self._blocker(owner, reserved))
            if blockers:
                attempts[position] = dataclasses.replace(attempts[position], blockers=tuple(blockers.values()))
        # A variant blame holds only when nothing else blamed that owner's level.
        below = failure.propagated.levels if failure.propagated is not None else frozenset()
        variants = frozenset((owner, payload) for owner, payload in failure.variants.items() if owner not in owners and branch.trail.placements[owner].level not in below)
        owners.update(dict.fromkeys(failure.variants))
        roots = [req for _, req, is_root in failure.exhausted if is_root]
        capacity = self._capacity(tables, branch, roots) if len(roots) == len(attempts) else {}
        explanation = explain(failing, attempts, branch.trail, capacity=capacity)
        # A within draw's own regions only frame its exhaustion; a rejection still explains it.
        domain = {region for _, req, _ in failure.exhausted for region in self._domain_regions(req.addr)}
        if failure.error is not None and all(blocker.owner in domain for blocker in explanation.blockers):
            explanation = dataclasses.replace(explanation, error=failure.error)
        if roots and len(roots) == len(attempts) and all(self._domain_regions(req.addr) for req in roots) and explanation.error is None and failure.propagated is None:
            explanation = self._region_exhausted(explanation)
        if dyn is None:
            conflict = self._conflict(branch.trail, owners, failure.chronological, explanation)
        else:
            blocking = tuple(owners)
            owners.update(dict.fromkeys(dyn.demand.causes))
            conflict = self._conflict(branch.trail, owners, failure.chronological, explanation)
            if failure.propagated is None:
                # Every option failed on its own, not in a branch below it.
                conflict = self._with_nogoods(state, conflict, dyn.demand, blocking)
        if variants:
            conflict = dataclasses.replace(conflict, variants=variants)
        return conflict if failure.propagated is None else merge(conflict, failure.propagated)

    @staticmethod
    def _region_exhausted(explanation: ConflictExplanation) -> ConflictExplanation:
        """``explanation`` of a root whose every option ran out of ``within`` bases, as region exhaustion.

        Its blockers lead with the regions, so they are participants."""
        if not explanation.capacity:
            explanation = dataclasses.replace(explanation, kind="region")
        error = conflict_error(
            explanation,
            kind=FailureKind.REGION_EXHAUSTED,
            phase=FailurePhase.ALLOCATION,
            error_cls=AddressSpaceExhausted,
            summary="The regions this page must lie within have no free base left for it.",
            hints=("Enlarge the regions, add another region to within, or place fewer pages in them.",),
        )
        return dataclasses.replace(explanation, error=error)

    @staticmethod
    def _with_nogoods(state: _SearchState, conflict: Conflict, demand: Demand, blockers: Iterable[Any]) -> Conflict:
        """``conflict`` noting where each cause of the failed ``demand`` that did not also
        block it would create a demand failing alike, as its source says while the failed
        branch is still in place."""
        blocking = set(blockers)
        nogoods = set(conflict.nogoods)
        for cause in demand.causes:
            if cause not in blocking:
                windows = tuple(state.demands.fresh_windows(demand.key, cause))
                if windows:
                    nogoods.add((cause, windows))
        return dataclasses.replace(conflict, nogoods=frozenset(nogoods))

    def _avoid(self, option: "_Option", nogoods: Iterable[Tuple[Any, Tuple[Tuple[int, int], ...]]]) -> None:
        """Keep ``option``'s next candidates out of the windows where its root would create
        a dynamic decision failing like one it created did."""
        req = option.req
        lo, hi = self._feasible_window(req)
        for cause, windows in nogoods:
            if cause is not option.root.page:
                continue
            for start, end in windows:
                start, end = max(start, lo), min(end, hi)
                if start < end:
                    option.probe.reserve_memory(req.addr_type, start, end - start, space_key=req.space_key)

    @staticmethod
    def _blocker(owner: Any, reserved: "_Reservation") -> Blocker:
        return Blocker(owner, (reserved.start, reserved.end), reserved.addr_type, reserved.space, reserved.kind, reserved.share_key, reserved.domain)

    def _feasible_window(self, req: AllocRequest) -> Tuple[int, int]:
        """The half-open range ``req``'s draw may land in, ignoring memory segments."""
        if self._domain_regions(req.addr):
            windows = self._within_windows(req.addr)
            return min(lo for _, lo, _ in windows), max(hi for _, _, hi in windows)
        bits = req.addr.bits if req.addr.bits is not None else 64
        return (req.addr.or_mask or 0) & ((1 << bits) - 1), 1 << bits

    def _window_reservations(self, req: AllocRequest, branch: "_Branch") -> List["_Reservation"]:
        """Every reservation in ``req``'s draw domains that covers one of its candidate bases."""
        lo, hi = self._feasible_window(req)
        granule = self._base_granularity(req)
        span = self._reservation_span(req)
        domains = [(req.addr_type, self._conflict_space(req.addr_type, req.space_key))]
        domains.extend((RV.AddressType.LINEAR, space) for space in req.linear_pools())
        found = []
        seen = set()
        for addr_type, space in domains:
            windows = self._candidate_windows(req, addr_type, lo, hi, branch.addrgen)
            for reserved in branch.reservations.overlapping(addr_type, space, lo, hi):
                if reserved in seen or reserved.owner in self._domain_regions(req.addr):
                    continue
                # Bases ``b`` whose span [b, b + span) meets the reservation.
                first, last = reserved.start - span + 1, reserved.end - 1
                if any(self._has_aligned(max(first, start), min(last, end - span), granule) for start, end in windows):
                    seen.add(reserved)
                    found.append(reserved)
        return found

    @staticmethod
    def _dram_only(req: AllocRequest) -> bool:
        """Whether ``req`` draws physical addresses from DRAM only."""
        return (
            req.addr_type is RV.AddressType.PHYSICAL
            and not BatchAllocationStrategy._domain_regions(req.addr)
            and set(req.addr.qualifiers) <= {RV.AddressQualifiers.ADDRESS_DRAM, RV.AddressQualifiers.ADDRESS_SECURE}
        )

    def _candidate_windows(self, req: AllocRequest, addr_type: RV.AddressType, lo: int, hi: int, addrgen: AddrGen) -> List[Tuple[int, int]]:
        """``[lo, hi)``, cut to the ``within`` windows or, for a DRAM-only physical draw, to DRAM."""
        if addr_type is RV.AddressType.PHYSICAL and self._domain_regions(req.addr):
            return [(max(lo, start), min(hi, end)) for _, start, end in self._within_windows(req.addr)]
        if addr_type is not RV.AddressType.PHYSICAL or not self._dram_only(req):
            return [(lo, hi)]
        return [(max(lo, dram.start), min(hi, dram.start + dram.size)) for dram in addrgen.dram_ranges]

    @staticmethod
    def _has_aligned(first: int, last: int, granule: int) -> bool:
        """Whether ``[first, last]`` contains a multiple of ``granule``."""
        return last >= first and -(-first // granule) * granule <= last

    def _capacity(self, tables, branch, options: List[AllocRequest]) -> Dict[str, Any]:
        """Counting facts for a physical root whose every option ran out of free bases.

        ``needed`` counts the physical requests and live dynamic decisions whose every
        option needs bases at least as coarse as the failing root's finest option;
        ``available`` counts such bases inside DRAM and the root's window. Empty unless
        demand exceeds supply.
        """
        finest = min(options, key=self._base_granularity)
        granule = self._base_granularity(finest)
        domain = self._domain_regions(finest.addr)
        if not domain and not self._dram_only(finest):
            return {}
        span = self._reservation_span(finest)
        lo, hi = self._feasible_window(finest)
        windows = self._candidate_windows(finest, RV.AddressType.PHYSICAL, lo, hi, branch.addrgen)
        available = 0
        for start, end in windows:
            first = -(-start // granule) * granule
            last = end - span
            if last >= first:
                available += (last - first) // granule + 1
        needed = 0
        live = [dyn.demand.request for dyn in branch.dynamic.values() if dyn.demand.request.page not in branch.placed_dynamic]
        for req in (*tables.requests, *branch.placed_dynamic.values(), *live):
            if req.addr_type is not RV.AddressType.PHYSICAL:
                continue
            geometries = [self._concretize(req, index) for index in range(len(req.variants))] if req.variants else [req]
            if domain and not all(any(region in domain for region in self._domain_regions(geometry.addr)) for geometry in geometries):
                continue
            if min(self._base_granularity(geometry) for geometry in geometries) >= granule:
                needed += 1
        if needed <= available:
            return {}
        return {"needed": needed, "available": available, "unit": "placements", "granule": granule, "window": (lo, hi)}

    def _variant_retire_limits(self, options: List[AllocRequest]) -> List[Optional[int]]:
        """How much of a rejected candidate's span each option retires on a greedy root.

        A rejected candidate of a non-final option retires only as much as keeps it from
        being redrawn without costing the later options a base: the smaller of its own
        draw span and the finest granularity among the options after it. The final
        option (None) retires its whole span.
        """
        limits: List[Optional[int]] = [None] * len(options)
        finest: Optional[int] = None
        for position in range(len(options) - 1, 0, -1):
            granularity = self._base_granularity(options[position])
            finest = granularity if finest is None else min(finest, granularity)
            limits[position - 1] = min(self._reservation_span(options[position - 1]), finest)
        return limits

    def _base_granularity(self, req: AllocRequest) -> int:
        """Spacing of ``req``'s legal bases: its alignment or its mask's lowest free bit."""
        bits = req.addr.bits if req.addr.bits is not None else 64
        mask = _effective_and_mask(req.addr) & ((1 << bits) - 1)
        lowest = mask & -mask if mask else 1 << bits
        return max(self._alignment(req), lowest)

    @staticmethod
    def _reservation_owners(reserved: "_Reservation", own) -> List[Any]:
        """Who a reservation blames, leaving out ``own`` pages: a retirement blames its
        retiring root and the owner that rejected it."""
        owners = (reserved.owner, reserved.cause) if reserved.retired else (reserved.owner,)
        return [owner for owner in owners if owner is not None and owner not in own]

    def _note_rejection(self, failure: "_RootFailure", blockers: Dict[Any, Blocker], own) -> Any:
        """Record the reservation behind the last claim rejection; return its first owner."""
        reserved = self._last_claim_blocker
        if reserved is None:
            return None
        owners = self._reservation_owners(reserved, own)
        for owner in owners:
            failure.owners.setdefault(owner)
        if owners and len(blockers) < self._EXPLAINED_BLOCKERS:
            blockers.setdefault(owners[0], self._blocker(owners[0], reserved))
        return owners[0] if owners else None

    def _retire(self, branch: _Branch, req: AllocRequest, value: int, size: int, cause: Any, owner: Optional[Page] = None) -> None:
        """Retire a rejected greedy candidate of ``req`` in ``branch``, remembering who caused it.

        ``owner`` is the root the retirement blames; None is ``req`` itself. The branch
        records what it reserved so a committed answer can release it."""
        branch.retired.extend(branch.addrgen.reserve_memory(req.addr_type, value, size, space_key=req.space_key))
        branch.reservations.add(
            _Reservation(
                owner=req.page if owner is None else owner,
                addr_type=req.addr_type,
                space=self._conflict_space(req.addr_type, req.space_key),
                start=value,
                end=value + size,
                retired=True,
                cause=cause,
            )
        )

    def _record_bundle(self, trail: Trail, root: Page, bundle: Dict[Page, int], lookup, companions) -> None:
        """Record every bundle member other than ``root`` as implied by it."""
        if len(bundle) == 1:
            return
        companion_pages = {companion.page for companion in companions}
        for page in bundle:
            if page is root:
                continue
            relation = "companion" if page in companion_pages else type(lookup[page].addr.relation).__name__
            trail.imply(page, root, relation=relation)

    # ---- one option of a root ------------------------------------------------

    def _option(self, tables, frame, root, key, index, req, retire_limit, sparse_pending, causes, dyn, failure) -> "_Option":
        """The candidate loop state for placing ``root`` with geometry ``req`` (its variant ``index``, or itself)."""
        branch = frame.branch
        variant = root.variants[index] if index is not None else None
        span = self._reservation_span(req)
        constraint = self._free_constraint(req, branch.resolved, span)
        # Granule claims force the speculative path: rejected candidates must retire
        # whole containing spans without leaking those exclusions into committed pools.
        has_granule = self._lineage_has_granule(req, tables.children)
        greedy = key not in tables.rollback_roots and not req.addr.pinned and req.addr.region is None and not req.addr.within and not has_granule and not sparse_pending
        # Ordinary roots cannot make a later request unsatisfiable: pins were placed
        # first and fixed descendants are validated as one bundle. Draw those roots
        # without allocating, validate, then commit directly into this branch. Only
        # roots feeding a random relation retain the cloned rollback branch.
        # While any sparse free root is still pending, rejected free-root candidates
        # retire only ``_alignment(req)`` bytes so overlapping legal bases survive:
        # allocating the full span would erase neighbours the sparse request still needs.
        retire_base_only = sparse_pending and not has_granule and req.addr.region is None and not req.addr.within
        probe = branch.addrgen if greedy else self._clone_addrgen(branch.addrgen)
        for spec in (req.addr, *(companion.addr for companion in (variant.companions if variant is not None else ()))):
            if spec.within:
                self._ensure_region_pools(probe, branch.reservations, spec)
        return _Option(
            root=root,
            key=key,
            index=index,
            req=req,
            variant=variant,
            lookup=tables.by_page if index is None and dyn is None else {root.page: req},
            span=span,
            retire_limit=retire_limit,
            causes=causes,
            dyn=dyn,
            failure=failure,
            has_granule=has_granule,
            greedy=greedy,
            retire_base_only=retire_base_only,
            probe=probe,
            draw=dataclasses.replace(constraint, dont_allocate=True) if greedy or retire_base_only else constraint,
            ledger=branch.reservations if req.addr.region is not None else None,
        )

    def _try_option(self, state, tables, frame, option):
        """Draw candidates for ``option`` until one is placed.

        Returns ``_PLACED`` after a greedy commit into the frame, the outcome of a
        rollback branch to hand up, or None when the option fails (its attempt is
        recorded in ``option.failure``).
        """
        demands = state.demands
        while True:
            value = self._draw(option)
            if value is None:
                return None
            candidate = self._candidate(tables, frame.branch, option, value)
            if candidate is None:
                return None
            bundle, lookup, pending = candidate
            cause: Any = _UNNAMED
            expansion = mark = None
            if pending is not None and demands is not None:
                mark = demands.mark()
                expansion = demands.place(bundle, option.variant, frame.branch.resolved)
                if expansion.rejection is not None:
                    demands.undo(mark)
                    if expansion.rejection.fatal:
                        raise expansion.rejection.error
                    cause = self._note_placement_rejection(option, expansion.rejection, bundle)
                    if not expansion.rejection.redraw:
                        self._attempt(option, expansion.rejection.outcome)
                        return None
                    pending = None
            if pending is None:
                if not self._reject(state, tables, frame.branch, option, value, bundle, lookup, cause):
                    return None
                continue
            if option.greedy:
                if mark is not None:
                    demands.release(mark)
                self._commit_greedy(state, tables, frame, option, value, bundle, lookup, pending, expansion)
                return _PLACED
            outcome = yield from self._descend(state, tables, frame, option, value, bundle, lookup, pending, expansion, mark)
            if outcome is _REFUTED:
                return None
            if outcome is not None:
                return outcome

    def _attempt(self, option: "_Option", outcome: str) -> None:
        """Record how ``option`` failed."""
        option.failure.attempts.append(OptionAttempt(option.index or 0, None if option.variant is None else option.variant.payload, outcome, option.candidate_index, tuple(option.blockers.values())))

    def _draw(self, option: "_Option") -> Optional[int]:
        """The next candidate of ``option``, or None when none is left."""
        req = option.req
        try:
            if req.addr.region is not None:
                return self._draw_in_region(option)
            return self._generate(option.probe, req, option.draw)
        except AddressSpaceExhausted as exc:
            if req.addr.region is None:
                raise
            self._last_dead_end = f"request seq={req.seq}, size=0x{req.size:x}, type={req.addr_type.name}: {self._brief(exc)}"
            self._attempt(option, "every candidate was blocked" if option.candidate_index else "no free base satisfies its constraints")
            option.failure.exhausted.append((len(option.failure.attempts) - 1, req, True))
            option.failure.error = exc
            return None
        except AddressDomainEmpty as exc:
            # No placement made this option impossible, so it blames none: a root with no
            # other option fails at once instead of backjumping through unrelated levels.
            self._last_dead_end = f"request seq={req.seq}, size=0x{req.size:x}, type={req.addr_type.name}: {self._brief(exc)}"
            self._attempt(option, "its constraints admit no address")
            option.failure.error = AddressDomainEmpty(
                f"request seq={req.seq} admits no address: {self._brief(exc)}",
                summary="No address satisfies this request's width, masks and qualifiers, whatever else is placed.",
                reason=str(exc),
                participants=(FailureParticipant(req.page, "request"),),
                hints=("Widen the address bits, or drop a qualifier (e.g. secure) whose memory-map ranges lie outside them.",),
            )
            return None
        except AddrGenError as exc:
            self._last_dead_end = f"request seq={req.seq}, size=0x{req.size:x}, type={req.addr_type.name}: {self._brief(exc)}"
            self._attempt(option, "every candidate was blocked" if option.candidate_index else "no free base satisfies its constraints")
            option.failure.exhausted.append((len(option.failure.attempts) - 1, req, True))
            return None

    def _draw_in_region(self, option: "_Option") -> int:
        """The next candidate of a ``region`` member: a free base of its window, counted from the ledger."""
        req = option.req
        region = req.addr.region
        ((_, lo, hi),) = self._within_windows(req.addr)
        space = self._conflict_space(req.addr_type, req.space_key)
        occupied = sorted(
            [
                (max(lo, reserved.start), min(hi, reserved.end))
                for reserved in option.ledger.overlapping(req.addr_type, space, lo, hi)
                if reserved.owner is not region and reserved.kind is not ClaimKind.COVERAGE and reserved.start < hi and lo < reserved.end
            ]
            + option.region_blocked
            + [(max(lo, start), min(hi, end)) for start, end in req.region_shadows if start < hi and lo < end]
        )
        while True:
            value = self._place_in_region(req, lo, hi, occupied, option.region_rejected, option.probe.rng, size=option.span, regions=(region,))
            hit = next((excluded for excluded in req.region_excluded if excluded.overlaps(value, option.span)), None)
            if hit is None:
                return value
            interval = hit.interval()
            if interval is not None:
                bisect.insort(occupied, (max(lo, interval[0]), min(hi, interval[1])))
            else:
                option.region_rejected.append(value)

    def _give_up_region_candidate(self, option: "_Option", value: int, bundle, lookup) -> None:
        """Keep a failed candidate of a ``region`` member from being drawn again."""
        signatures = self._granule_claim_signatures(bundle, lookup) if option.has_granule else []
        if not signatures:
            option.region_rejected.append(value)
            return
        new_sigs = [sig for sig in signatures if sig not in option.rejected_sigs]
        if not new_sigs:
            raise AllocationConflict(
                f"region granule search made no progress for member (size 0x{option.req.size:x}) at 0x{value:x}: repeated claim signatures {signatures!r}; {self._last_claim_conflict}",
                kind=FailureKind.CLAIM_OVERLAP,
                phase=FailurePhase.ALLOCATION,
                summary="Every candidate in the current region granule repeats the same conflicting reservation.",
                reason=self._last_claim_explanation or self._last_claim_conflict,
                participants=(FailureParticipant(option.req.page, "region member"),),
                context={"candidate": value, "required_size": option.req.size, "claim_signatures": signatures},
                hints=("Move or enlarge the region, or relax the member's granule/alignment constraint.",),
            )
        option.rejected_sigs.update(new_sigs)
        for claim in option.req.span_claims():
            if claim.granule is not None:
                bisect.insort(option.region_blocked, claim.span(value))

    def _candidate(self, tables, branch, option, value):
        """``(bundle, lookup, pending)`` of ``option`` at ``value``; ``pending`` is the overlay
        of the bundle's spans, or None when they do not fit. None when a companion ran out."""
        bundle = self._bundle_values(option.req, value, tables.children)
        lookup = option.lookup
        pending = self._bundle_fits(bundle, lookup, branch.addrgen, branch.reservations)
        if pending is None or not option.companions:
            return bundle, lookup, pending
        drawn = self._draw_companions(option, branch, bundle)
        if isinstance(drawn, tuple):
            return drawn
        if drawn is None:
            # Every companion draw was rejected: reject this leader candidate instead.
            return bundle, lookup, None
        self._last_dead_end = f"request seq={option.req.seq} candidate 0x{value:x}: companion: {self._last_dead_end}"
        self._attempt(option, "a companion could not be placed")
        option.failure.exhausted.append((len(option.failure.attempts) - 1, drawn, False))
        return None

    def _note_placement_rejection(self, option: "_Option", rejection: Rejection, bundle: Mapping[Page, int]) -> Any:
        """Record a demand source's rejection of ``bundle``; return its first owner outside it."""
        failure = option.failure
        owners = [owner for owner in rejection.owners if owner not in bundle]
        variant = rejection.variant
        if variant is not None and variant[0] not in bundle:
            failure.variants[variant[0]] = variant[1]
        failure.owners.update(dict.fromkeys(owner for owner in owners if variant is None or owner is not variant[0]))
        for blocker in rejection.blockers:
            if len(option.blockers) < self._EXPLAINED_BLOCKERS:
                option.blockers.setdefault(blocker.owner, blocker)
        failure.error = rejection.error
        self._last_claim_conflict = rejection.outcome
        return owners[0] if owners else None

    def _reject(self, state, tables, branch, option, value, bundle, lookup, cause) -> bool:
        """Retire a rejected candidate of ``option``; False when the option gives up instead."""
        req = option.req
        self._last_dead_end = f"request seq={req.seq} candidate 0x{value:x}: " f"{self._last_claim_conflict or 'claim conflict'}"
        if cause is _UNNAMED:
            cause = self._note_rejection(option.failure, option.blockers, bundle)
        region = req.addr.region
        if region is not None:
            # A rejected base is unusable for this member only; the region's own budget
            # bounds the redraws without spending the search's.
            option.rejections += 1
            if option.rejections > self._REGION_REJECTION_BUDGET:
                self._attempt(option, f"{option.rejections} candidates rejected")
                option.failure.error = AllocationConflict(
                    f"region member (size 0x{req.size:x}, pagesize={req.page.pagesize.name}) had {option.rejections} candidates rejected in region "
                    f"(base 0x{self._within_windows(req.addr)[0][1]:x}, size 0x{region.size:x}): {self._last_claim_conflict}",
                    kind=FailureKind.CLAIM_OVERLAP,
                    phase=FailurePhase.ALLOCATION,
                    summary="Region candidates exist, but each conflicts with another address-domain claim.",
                    reason=self._last_claim_explanation or self._last_claim_conflict or "The region rejection budget was exhausted.",
                    participants=(FailureParticipant(req.page, "region member"), FailureParticipant(region, "region")),
                    context={"region_size": region.size, "required_size": req.size, "attempts": option.rejections},
                    hints=("Enlarge or move the region, or relax the member's mask, alignment, or overlapping structural claim.",),
                )
                return False
            self._give_up_region_candidate(option, value, bundle, lookup)
            option.candidate_index += 1
            return True
        if option.retire_limit is None:
            self._charge(state)
        else:
            # A non-final option gives way to the next one after a bounded number of
            # rejections, without spending the shared budget.
            option.rejections += 1
            if option.rejections > self._VARIANT_REJECTION_CAP:
                self._attempt(option, f"{option.rejections} candidates rejected")
                return False
        if option.has_granule:
            signatures = self._granule_claim_signatures(bundle, lookup)
            if signatures:
                new_sigs = [sig for sig in signatures if sig not in option.rejected_sigs]
                if not new_sigs:
                    raise AddrGenError(f"granule search made no progress for request seq={req.seq} " f"at 0x{value:x}: repeated claim signatures {signatures!r}; " f"{self._last_claim_conflict}")
                option.rejected_sigs.update(new_sigs)
                self._retire_granule_preimages(option.probe, req, value, bundle, lookup, tables.children)
            else:
                option.probe.reserve_memory(req.addr_type, value, option.span, space_key=req.space_key)
        elif option.retire_base_only:
            option.probe.reserve_memory(req.addr_type, value, self._alignment(req), space_key=req.space_key)
        elif option.greedy:
            self._retire(branch, req, value, option.span if option.retire_limit is None else option.retire_limit, cause)
        option.candidate_index += 1
        return True

    def _commit_greedy(self, state, tables, frame, option, value, bundle, lookup, pending, expansion) -> None:
        """Commit a fitting candidate of a greedy root into the frame's own branch."""
        branch = frame.branch
        root = option.root
        self._commit_bundle(bundle, lookup, branch.addrgen, branch.reservations, pending)
        branch.resolved.update(bundle)
        if option.index is not None:
            branch.chosen[root.page] = option.index
        if option.retire_limit is not None:
            # A later option remains: a soft decision.
            branch.trail.decide(root.page, value, option.index, soft=True, key=option.key, payloads=tuple(variant.payload for variant in root.variants), causes=option.causes)
        elif frame.anchor is None:
            branch.trail.imply(root.page, None, fixed="placed before any decision", causes=option.causes)
        else:
            branch.trail.imply(root.page, frame.anchor, relation="greedy placement", causes=option.causes)
        self._note_region(branch.trail, root.page, value)
        self._record_bundle(branch.trail, root.page, bundle, lookup, option.companions)
        self._activate_waiting(tables, branch, bundle, frame.ready)
        placed = len(bundle) - len(option.companions)
        frame.remaining -= placed - self._placed_dynamic(state, tables, branch, frame.ready, option, expansion)
        frame.placed_since += placed

    def _placed_dynamic(self, state, tables, branch, ready, option, expansion) -> int:
        """Record ``option``'s root as placed in ``branch`` and apply ``expansion``; returns
        how many more decisions remain to be placed."""
        dyn = option.dyn
        if dyn is not None:
            branch.placed_dynamic[option.root.page] = option.root
            branch.sparse_dynamic -= dyn.sparse
        return self._expand(state, tables, branch, ready, expansion)

    def _descend(self, state, tables, frame, option, value, bundle, lookup, pending, expansion, mark):
        """Search the rest of the branch with ``option`` placed at ``value``, as a rollback point.

        Yields the branch to :meth:`_drive`. Returns its outcome to hand up, None when
        the candidate failed and the option should draw another, or ``_REFUTED`` when the
        option's variant fails wherever it is drawn.
        """
        branch = frame.branch
        root = option.root
        req = option.req
        # The probe is an isolated rollback branch. Reuse it when it contains
        # only the winning reservation; otherwise replay the winner from the
        # pristine parent state without carrying rejected candidates forward.
        # A base-retiring probe is never reused: it has to survive this branch
        # unpolluted so the next candidate is drawn against the retirements only.
        if option.candidate_index == 0 and option.span == req.size and not option.has_granule and not option.retire_base_only and not option.companion_retired:
            child_addrgen = option.probe
        else:
            child_addrgen = self._clone_addrgen(branch.addrgen)
            child_addrgen.adopt_rng_stream(option.probe)
        child = branch.fork(child_addrgen)
        state.stats.forks += 1
        child_ready = list(frame.ready)
        self._commit_bundle(bundle, lookup, child_addrgen, child.reservations, pending)
        child.resolved.update(bundle)
        if option.index is not None:
            child.chosen[root.page] = option.index
        level = child.trail.decide(root.page, value, option.index or 0, key=option.key, payloads=tuple(variant.payload for variant in root.variants), causes=option.causes).level
        self._note_region(child.trail, root.page, value)
        self._record_bundle(child.trail, root.page, bundle, lookup, option.companions)
        self._activate_waiting(tables, child, bundle, child_ready)
        placed = len(bundle) - len(option.companions)
        remaining = frame.remaining - placed + self._placed_dynamic(state, tables, child, child_ready, option, expansion)
        outcome = yield self._search(state, tables, child, child_ready, remaining)
        if isinstance(outcome, _Answer):
            return outcome
        if mark is not None:
            state.demands.undo(mark)
        if outcome.target_level != level:
            # A conflict this decision did not cause: jump past it.
            return outcome
        self._charge(state)
        self._avoid(option, outcome.nogoods)
        # Nogoods hold only for their cause's own level.
        below = Conflict(backjump_level(outcome, level), outcome.levels - {level}, outcome.soft, outcome.explanation)
        failure = option.failure
        failure.propagated = below if failure.propagated is None else merge(failure.propagated, below)
        if option.variant is not None and (root.page, option.variant.payload) in outcome.variants:
            self._attempt(option, "a later sharer refuses this variant")
            return _REFUTED
        # A failure in the rollback branch means this candidate's whole branch is dead.
        # Retire its granule ownership from the probe so the next root draw cannot
        # reproduce the same claim.
        if req.addr.region is not None:
            self._give_up_region_candidate(option, value, bundle, lookup)
        elif option.has_granule:
            signatures = self._granule_claim_signatures(bundle, lookup)
            new_sigs = [sig for sig in signatures if sig not in option.rejected_sigs]
            if signatures and not new_sigs:
                raise AddrGenError(f"granule search made no progress after branch failure for " f"request seq={req.seq} at 0x{value:x}: repeated claim " f"signatures {signatures!r}")
            option.rejected_sigs.update(signatures)
            self._retire_granule_preimages(option.probe, req, value, bundle, lookup, tables.children)
        elif option.retire_base_only:
            option.probe.reserve_memory(req.addr_type, value, self._alignment(req), space_key=req.space_key)
        option.candidate_index += 1
        return None

    def _retire_companion(self, option: "_Option", branch: "_Branch", companion: AllocRequest, value: int, cause: Any) -> None:
        """Keep a rejected companion candidate from being drawn again."""
        option.companion_retired = True
        size = self._alignment(companion)
        if option.greedy:
            self._retire(branch, companion, value, size, cause, owner=option.root.page)
        else:
            option.probe.reserve_memory(companion.addr_type, value, size, space_key=companion.space_key)

    def _draw_companions(self, option: "_Option", branch: "_Branch", bundle: Dict[Page, int]):
        """Draw a variant's companions beside its leader and check them together.

        Each companion is redrawn up to ``_COMPANION_REJECTION_CAP`` times, each rejected
        base retired. Returns the extended ``(bundle, lookup, pending)``; the companion
        whose draw ran out; or None when a companion never fit, with its blockers
        recorded in ``option.failure``.
        """
        bundle = dict(bundle)
        lookup = dict(option.lookup)
        pending = None
        for companion in option.companions:
            span = self._reservation_span(companion)
            constraint = dataclasses.replace(self._free_constraint(companion, branch.resolved, span), dont_allocate=True)
            lookup[companion.page] = companion
            for _ in range(self._COMPANION_REJECTION_CAP):
                try:
                    value = self._generate(option.probe, companion, constraint)
                except AddrGenError as exc:
                    self._last_dead_end = f"companion seq={companion.seq}, size=0x{companion.size:x}, type={companion.addr_type.name}: {self._brief(exc)}"
                    return companion
                bundle[companion.page] = value
                pending = self._bundle_fits(bundle, lookup, branch.addrgen, branch.reservations)
                if pending is not None:
                    break
                self._last_dead_end = f"companion claim conflict: {self._last_claim_conflict or 'claim conflict'}"
                self._retire_companion(option, branch, companion, value, self._note_rejection(option.failure, option.blockers, bundle))
            else:
                return None
        return bundle, lookup, pending

    @staticmethod
    def _region_member_bits(requests: List[AllocRequest]) -> Dict[MemoryRegion, int]:
        """The tightest ``bits`` each region's members demand.

        A floating region is placed before its members, so a region drawn across the
        full physical width can land entirely above a member's addressable range --
        :meth:`_generate` then finds an empty domain and no free base, even
        though the region itself was legal. Folding the members' tightest ``bits``
        into the region draw keeps the whole window inside every member's domain. A
        ``within`` member counts for each region it names.
        """
        tightest: Dict[MemoryRegion, int] = {}
        for req in requests:
            if req.addr.bits is None:
                continue
            named = (req.addr.region, *req.addr.within) if req.addr.region is not None else req.addr.within
            for region in (*named, *req.needs.values()):
                current = tightest.get(region)
                tightest[region] = req.addr.bits if current is None else min(current, req.addr.bits)
        return tightest

    def _place_regions(
        self,
        regions: List[MemoryRegion],
        addrgen: AddrGen,
        reservations: _ReservationLedger,
        requests: Optional[List[AllocRequest]] = None,
        rng: Optional[RandNum] = None,
    ) -> Dict[MemoryRegion, int]:
        """Reserve fixed regions and place floating ones; return each region's base.

        Placed in construction order (the order they were added to the builder) --
        deterministic given a fixed construction sequence; a region has no id to sort
        by. A region's whole span is reserved (so nothing else is placed in it); members are
        drawn inside it by the search, from the region's pool.

        A floating region's draw width is the tighter of its own ``bits`` and its
        members' (:meth:`_region_member_bits`). A fixed region keeps its pinned base:
        it describes an existing range, so a member whose domain excludes that range
        is a contradiction to report, not a placement to move.

        Floating needs-regions that contain their pages follow, largest first
        (:meth:`_place_outer_region`); ones inside their page wait for it
        (:meth:`_place_interiors`).
        """
        bases: Dict[MemoryRegion, int] = {}
        member_bits = self._region_member_bits(requests or [])
        needs = self._needs
        for region in regions:
            if region.base is not None:
                bases[region] = region.base
            elif region not in needs.domain and region not in self._region_pages:
                align_mask = (~(region.align - 1)) & _FULL_MASK
                bits = region.bits or 64
                tightest = member_bits.get(region)
                if tightest is not None:
                    bits = min(bits, tightest)
                bases[region] = addrgen.generate_address(
                    constraint=AddressConstraint(
                        type=RV.AddressType.PHYSICAL,
                        bits=bits,
                        size=region.size,
                        mask=align_mask,
                        qualifiers=set(region.qualifiers),
                    )
                )
                # A floating region allocates new backing memory. A
                # fixed region instead describes an existing address range;
                # only its placed members reserve bytes within that range.
                self._record(
                    reservations,
                    region,
                    RV.AddressType.PHYSICAL,
                    None,
                    bases[region],
                    region.size,
                )
        order = {region: index for index, region in enumerate(regions)}
        plain = {region for req in requests or () for region in ((req.addr.region,) if req.addr.region is not None else ()) + tuple(req.addr.within)}
        outer = sorted({region for page_regions in needs.outer.values() for region in page_regions}, key=lambda region: (-region.size, order[region]))
        for region in outer:
            bases[region] = self._place_outer_region(region, bases, member_bits.get(region), addrgen, reservations, rng or addrgen.rng, region in plain)
        return bases

    _OUTER_REGION_DRAWS = 64

    def _place_outer_region(
        self,
        region: MemoryRegion,
        bases: Dict[MemoryRegion, int],
        member_bits: Optional[int],
        addrgen: AddrGen,
        reservations: _ReservationLedger,
        rng: RandNum,
        has_plain_members: bool = False,
    ) -> int:
        """Place a needs-region that contains its member pages.

        Every larger needs-region sharing a member page contains it too, so it nests inside
        them (ledger only), clear of same-domain and domain-less spans. Otherwise it is drawn
        from AddrGen. Each fixed needs-region of a member must keep room for its span. A
        region that also has ``region`` / ``within`` members cannot nest: those pages would
        land in a region they never asked for.
        """
        needs = self._needs
        domain = needs.domain[region]
        members = needs.members[region]
        bits = min(region.bits or 64, member_bits or 64)
        align = max([region.size, *(self._alignment(req) for req in members)])
        lo, hi = 0, 1 << bits
        hosts: List[MemoryRegion] = []
        for req in members:
            span = needs.span(req)
            for fixed in needs.fixed.get(req.page, ()):
                lo = max(lo, fixed.base - region.size + span.size)
                hi = min(hi, fixed.base + fixed.size + region.size - span.size)
            for other in needs.outer[req.page]:
                if other is not region and other in bases and other not in hosts:
                    hosts.append(other)
                    lo, hi = max(lo, bases[other]), min(hi, bases[other] + other.size)
        names = (region, *hosts, *(fixed for req in members for fixed in needs.fixed.get(req.page, ())))
        if hosts and has_plain_members:
            raise self._needs_error(
                f"a 0x{region.size:x} needs-region would nest inside a larger needs-region of its pages, but it also has region / within members that do not need it", names, domain=domain
            )
        if hosts:
            occupied = sorted(
                (reserved.start, reserved.end)
                for reserved in reservations.overlapping(RV.AddressType.PHYSICAL, None, lo, hi)
                if reserved.owner not in hosts and (reserved.domain is None or reserved.domain == domain) and reserved.kind is not ClaimKind.COVERAGE
            )
            occupied = sorted(occupied + self._fixed_domain_spans(domain, lo, hi))
            bases_domain = MaskedBases.for_span(_FULL_MASK, 0, align, bits)
            base = choose_in_windows(bases_domain, free_windows(lo, hi, occupied), region.size, rng) if bases_domain is not None and lo < hi else None
            if base is None:
                raise self._needs_error(f"no free 0x{align:x}-aligned base for a 0x{region.size:x} needs-region inside the regions that contain its pages", names, domain=domain)
            needs.ledger_only.add(region)
        else:
            if hi - lo < region.size:
                raise self._needs_error(f"a 0x{region.size:x} needs-region cannot reach the fixed needs-regions of its pages", names, domain=domain)
            constraint = AddressConstraint(
                type=RV.AddressType.PHYSICAL,
                bits=bits,
                size=region.size,
                mask=(~(align - 1)) & _FULL_MASK,
                qualifiers=set(region.qualifiers),
                start=lo if lo > 0 else None,
                end=hi - 1 if hi < 1 << bits else None,
            )
            clashing: List[int] = []
            try:
                for _ in range(self._OUTER_REGION_DRAWS):
                    try:
                        base = addrgen.generate_address(constraint=constraint)
                    except AddrGenError as exc:
                        pages = len(members)
                        raise self._needs_error(
                            f"no free 0x{align:x}-aligned base for a 0x{region.size:x} needs-region that contains {pages} page(s): {self._brief(exc)}",
                            names,
                            members,
                            domain=domain,
                        ) from exc
                    if not self._fixed_domain_spans(domain, base, base + region.size):
                        break
                    clashing.append(base)
                else:
                    raise self._needs_error(f"every draw of a 0x{region.size:x} needs-region overlapped a fixed region of the same domain", names, domain=domain)
            finally:
                for start in clashing:
                    addrgen.release_memory(RV.AddressType.PHYSICAL, start, region.size)
        reservations.add(_Reservation(owner=region, addr_type=RV.AddressType.PHYSICAL, space=None, start=base, end=base + region.size, domain=domain))
        needs.bases[region] = base
        return base

    def _fixed_domain_spans(self, domain: AttrDomain, lo: int, hi: int) -> List[Tuple[int, int]]:
        """Fixed needs-regions of ``domain`` overlapping ``[lo, hi)``."""
        return [(fixed.base, fixed.base + fixed.size) for fixed in self._needs.fixed_by_domain.get(domain, ()) if fixed.base < hi and lo < fixed.base + fixed.size]

    @staticmethod
    def _needs_error(message: str, regions: Iterable[Any], members: Iterable["PlacementRequest"] = (), domain: Optional[AttrDomain] = None) -> AddressSpaceExhausted:
        return AddressSpaceExhausted(
            message,
            kind=FailureKind.REGION_EXHAUSTED,
            phase=FailurePhase.ALLOCATION,
            summary="No placement satisfies every needs-region of a page.",
            reason=message if domain is None else phrase(message, " (attribute domain ", domain, ")"),
            participants=(
                *(FailureParticipant(region, "needs-region") for region in dict.fromkeys(regions)),
                *(FailureParticipant(req.page, "page that needs it") for req in members),
                *((FailureParticipant(domain, "attribute domain"),) if domain is not None else ()),
            ),
            hints=("Enlarge or move the fixed regions, or relax the span, page size or region sizes.",),
        )

    def _needs_window(self, req: AllocRequest, region_bases: Mapping[MemoryRegion, int]) -> Tuple[int, int]:
        """The ``[lo, hi)`` a needs member's footprint must be placed in."""
        needs = self._needs
        page = req.page
        span = needs.span(req)
        lo, hi = 0, 1 << (req.addr.bits if req.addr.bits is not None else 64)
        for region in needs.outer.get(page, ()):
            lo, hi = max(lo, region_bases[region]), min(hi, region_bases[region] + region.size)
        fixed = needs.fixed.get(page, ())
        if fixed:
            flo = max(region.base for region in fixed)
            fhi = min(region.base + region.size for region in fixed)
            if fhi - flo < span.size:
                raise self._needs_error(f"the fixed needs-regions of a page leave no room for its 0x{span.size:x}-byte span", fixed)
            if span.offset is not None:
                lo, hi = max(lo, flo - span.offset), min(hi, fhi - span.size - span.offset + page.footprint)
            else:
                lo, hi = max(lo, flo - (self._span_limit(req) - span.reach)), min(hi, fhi - span.size + page.footprint)
        if hi - max(lo, 0) < page.footprint:
            raise self._needs_error(f"the needs-regions of a page (footprint 0x{page.footprint:x}) leave no window for it", (*needs.outer.get(page, ()), *fixed))
        return max(lo, 0), hi

    def _place_needs_member(self, req, region_bases, resolved, addrgen, reservations, rng, trail) -> None:
        """Place a page inside its outer needs-regions and against its fixed ones, then its interiors and span."""
        needs = self._needs
        page = req.page
        own = needs.own(page)
        lo, hi = self._needs_window(req, region_bases)
        regions = (*needs.outer.get(page, ()), *needs.fixed.get(page, ()))
        rejected: List[int] = []
        while True:
            occupied = sorted(
                (reserved.start, reserved.end) for reserved in reservations.overlapping(RV.AddressType.PHYSICAL, None, lo, hi) if reserved.owner not in own and reserved.kind is not ClaimKind.COVERAGE
            )
            value = self._place_in_region(req, lo, hi, occupied, rejected, rng, size=page.footprint, regions=regions)
            placed = None
            if self._claims_fit(req, value, addrgen, reservations):
                placed = self._place_interiors(req, value, reservations, rng)
                if placed is None:
                    self._last_claim_conflict = "no span placement fits every needs-region at this base"
            if placed is not None:
                break
            rejected.append(value)
            if len(rejected) > self._REGION_REJECTION_BUDGET:
                raise AllocationConflict(
                    f"needs member (footprint 0x{page.footprint:x}) had {len(rejected)} candidates rejected in [0x{lo:x}, 0x{hi:x}): {self._last_claim_conflict}",
                    kind=FailureKind.CLAIM_OVERLAP,
                    phase=FailurePhase.ALLOCATION,
                    summary="Candidates inside the page's needs-regions exist, but each conflicts with another claim.",
                    reason=self._last_claim_explanation or self._last_claim_conflict,
                    participants=(FailureParticipant(page, "needs member"), *(FailureParticipant(region, "needs-region") for region in regions)),
                    context={"window_start": lo, "window_end": hi, "attempts": len(rejected)},
                    hints=("Enlarge the needs-regions or relax the page's span or alignment.",),
                )
        resolved[page] = value
        trail.imply(page, None, fixed="needs member")
        outer = needs.outer.get(page)
        if outer:
            needs.hosted.add(page)
        self._commit_region_claims(req, value, outer[0] if outer else needs.fixed[page][0], addrgen, reservations)
        self._commit_interiors(req, placed, region_bases, reservations)

    def _commit_interiors(self, req: AllocRequest, placed: Tuple[int, Dict[MemoryRegion, int]], region_bases: Dict[MemoryRegion, int], reservations: _ReservationLedger) -> None:
        offset, interiors = placed
        for region, base in interiors.items():
            region_bases[region] = base
            self._needs.bases[region] = base
            self._needs.ledger_only.add(region)
            reservations.add(_Reservation(owner=region, addr_type=RV.AddressType.PHYSICAL, space=None, start=base, end=base + region.size, domain=self._needs.domain[region]))
        if req.page.span is not None:
            self._span_results[req.page] = offset

    def _span_starts(self, req: AllocRequest, base: int, reservations: Optional[_ReservationLedger]) -> Tuple[Optional[MaskedBases], List[Tuple[int, int]], Optional[int]]:
        """Where ``req``'s span may start with the page at ``base``: legal starts, free windows, and the block it must not cross.

        Each interior needs-region is the NAPOT block of its size around the span, so the span
        stays inside one block of the smallest, inside the page, and clear of every block that
        overlaps another region of that interior's domain.
        """
        needs = self._needs
        page = req.page
        span = needs.span(req)
        lo, hi = base, base + self._span_limit(req) - (span.reach - span.size)
        for fixed in needs.fixed.get(page, ()):
            lo, hi = max(lo, fixed.base), min(hi, fixed.base + fixed.size)
        interiors = needs.interior.get(page, ())
        occupied: List[Tuple[int, int]] = []
        for region in interiors:
            size = region.size
            lo, hi = max(lo, -(-base // size) * size), min(hi, (base + req.size) // size * size)
            for start, end in self._domain_spans(needs.domain[region], base, base + req.size, reservations):
                occupied.append((start & ~(size - 1), -(-end // size) * size))
        starts = MaskedBases.for_span(span.and_mask if span.and_mask is not None else _FULL_MASK, span.or_mask, span.align)
        windows = list(free_windows(lo, hi, sorted(occupied))) if lo < hi else []
        return starts, windows, interiors[-1].size if interiors else None

    def _interiors_fit(self, req: AllocRequest, base: int, reservations: _ReservationLedger) -> bool:
        """Whether ``req`` placed at ``base`` leaves its span and interior needs-regions a placement."""
        starts, windows, block = self._span_starts(req, base, reservations)
        span = self._needs.span(req)
        if starts is None:
            return False
        if span.offset is not None:
            return self._pinned_span_fits(base + span.offset, span.size, starts, windows, block)
        return count_in_blocks(starts, windows, span.size, block) > 0

    @staticmethod
    def _pinned_span_fits(start: int, size: int, starts: MaskedBases, windows: List[Tuple[int, int]], block: Optional[int]) -> bool:
        if not starts.contains(start) or not any(lo <= start and start + size <= hi for lo, hi in windows):
            return False
        return block is None or (start & (block - 1)) + size <= block

    def _place_interiors(self, req: AllocRequest, base: int, reservations: Optional[_ReservationLedger], rng: RandNum) -> Optional[Tuple[int, Dict[MemoryRegion, int]]]:
        """The span offset and interior needs-region bases for ``req`` placed at ``base``, or None.

        NAPOT regions sharing a byte nest, so every interior is the block of its size around
        the span, which is drawn uniformly among every legal start.
        """
        starts, windows, block = self._span_starts(req, base, reservations)
        span = self._needs.span(req)
        if starts is None:
            return None
        if span.offset is not None:
            start: Optional[int] = base + span.offset
            if not self._pinned_span_fits(start, span.size, starts, windows, block):
                return None
        else:
            start = choose_in_blocks(starts, windows, span.size, block, rng)
            if start is None:
                return None
        return start - base, {region: start & ~(region.size - 1) for region in self._needs.interior.get(req.page, ())}

    def _domain_spans(self, domain: AttrDomain, lo: int, hi: int, reservations: Optional[_ReservationLedger]) -> List[Tuple[int, int]]:
        """Spans of other regions of ``domain`` overlapping ``[lo, hi)``."""
        return [(reserved.start, reserved.end) for reserved in self._domain_reservations(domain, lo, hi, reservations)]

    def _domain_reservations(self, domain: AttrDomain, lo: int, hi: int, reservations: Optional[_ReservationLedger]) -> List[_Reservation]:
        """Other regions of ``domain`` overlapping ``[lo, hi)``, fixed ones as synthetic reservations."""
        found = [
            _Reservation(owner=fixed, addr_type=RV.AddressType.PHYSICAL, space=None, start=fixed.base, end=fixed.base + fixed.size, domain=domain)
            for fixed in self._needs.fixed_by_domain.get(domain, ())
            if fixed.base < hi and lo < fixed.base + fixed.size
        ]
        if reservations is not None:
            found.extend(reserved for reserved in reservations.overlapping(RV.AddressType.PHYSICAL, None, lo, hi) if reserved.domain == domain)
        return found

    def _note_interior_failure(self, req: AllocRequest, base: int, reservations: _ReservationLedger) -> None:
        """Explain why ``req`` at ``base`` leaves its interior needs-regions no placement, blaming a clashing region."""
        span = self._needs.span(req)
        for region in self._needs.interior.get(req.page, ()):
            domain = self._needs.domain[region]
            for reserved in self._domain_reservations(domain, base, base + req.size, reservations):
                self._last_claim_explanation = (
                    f"Its 0x{region.size:x}-byte needs-region has no free block in the page at 0x{base:x}: "
                    f"another region of its attribute domain holds [0x{reserved.start:x}, 0x{reserved.end:x}), and regions of one domain may not overlap."
                )
                self._last_claim_conflict = self._last_claim_explanation
                self._last_claim_owner = reserved.owner
                self._last_claim_blocker = reserved
                return
        self._last_claim_explanation = (
            f"Its 0x{span.size:x}-byte span (align 0x{span.align:x}, and_mask {span.and_mask}, or_mask 0x{span.or_mask:x}) has no legal start "
            f"inside the page at 0x{base:x} that keeps it within its interior needs-regions."
        )
        self._last_claim_conflict = self._last_claim_explanation
        self._last_claim_owner = None
        self._last_claim_blocker = None

    def _place_late_interiors(self, answer: "_Answer", result: SolveResult, rng: RandNum) -> None:
        """Interiors (and spans) of needs pages the search placed freely, in construction order."""
        needs = self._needs
        for req in sorted(answer.requests(), key=lambda r: r.seq):
            if req.page not in needs.interior or all(region in result.region_bases for region in needs.interior[req.page]):
                continue
            placed = self._place_interiors(req, result.addresses[req.page], answer.branch.reservations, rng)
            # The search only kept bases _interiors_fit accepted
            assert placed is not None, f"no span placement fits the interior needs-regions of a page placed at 0x{result.addresses[req.page]:x}"
            self._commit_interiors(req, placed, result.region_bases, answer.branch.reservations)

    def _place_in_region(
        self,
        req: AllocRequest,
        lo: int,
        hi: int,
        taken: List[Tuple[int, int]],
        rejected: List[int],
        rng: RandNum,
        size: Optional[int] = None,
        regions: Tuple[MemoryRegion, ...] = (),
    ) -> int:
        """Choose uniformly among the free bases in ``[lo, hi)`` a region member's masks allow.

        Inside a region window, only the request's ``and_mask``, ``or_mask``, ``bits``,
        and the pagesize alignment :meth:`_claims_fit` requires apply -- not platform
        qualifiers, because the window is the consumer's placement domain. Callers filter
        the result against :meth:`_window_exclusions`. Alignment is folded in here rather than trusted from the caller's mask,
        so a request that reaches the solver without the builder's geometry pass still
        cannot produce a misaligned leaf. ``size`` (default ``req.size``) is the span that
        must fit a free window.

        Counting the legal bases per free window and un-ranking one draw keeps the
        cost proportional to the occupancy, not to the size of the region: walking
        aligned slots instead costs one step per slot (262144 for a 1 GiB region of
        4 KiB pages) and pays it again on every retry.
        """
        spec = req.addr
        size = req.size if size is None else size
        domain = MaskedBases.for_span(
            and_mask=_effective_and_mask(spec),
            or_mask=spec.or_mask or 0,
            alignment=self._alignment(req),
            bits=spec.bits,
        )
        if domain is not None:
            value = choose_in_windows(domain, free_windows(lo, hi, taken), size, rng, rejected)
            if value is not None:
                return value
        raise AddressSpaceExhausted(
            f"region window [0x{lo:x}, 0x{hi:x}) has no free base for member "
            f"(size 0x{size:x}, pagesize={req.page.pagesize.name}, reserve_size={req.page.reserve_size}, "
            f"space={req.page.space}, and_mask=0x{_effective_and_mask(spec):x}, or_mask=0x{spec.or_mask or 0:x}, "
            f"bits={spec.bits}); {len(taken)} span(s) placed, {len(rejected)} base(s) rejected",
            kind=FailureKind.REGION_EXHAUSTED,
            phase=FailurePhase.ALLOCATION,
            summary="The region has no remaining base that fits this member's size and address constraints.",
            reason="Every aligned base is occupied, rejected, excluded by the member's mask, or inside an exclusion window.",
            participants=(
                FailureParticipant(req.page, "unplaced member"),
                *(FailureParticipant(region, "exhausted region") for region in regions),
            ),
            context={
                "region_base": lo,
                "region_size": hi - lo,
                "required_size": size,
                "pagesize": req.page.pagesize.name,
                "and_mask": _effective_and_mask(spec),
                "or_mask": spec.or_mask or 0,
                "address_bits": spec.bits,
                "placed_spans": len(taken),
                "rejected_bases": len(rejected),
            },
            hints=(
                "Enlarge the region or reduce the number or size of its members.",
                "Relax the member's mask/alignment, or move already placed members to another region.",
            ),
        )

    @staticmethod
    def _span_limit(req: AllocRequest) -> int:
        """Bytes from ``req``'s base its span may address."""
        return req.span_window if req.span_window is not None else req.page.footprint

    def _draw_spans(self, requests: Iterable[AllocRequest], result: SolveResult, rng: RandNum) -> None:
        """Draw every span offset not drawn yet, in construction order."""
        for req in sorted(requests, key=lambda r: r.seq):
            if req.page.span is None or req.page in result.span_offsets:
                continue
            placed = self._place_interiors(req, result.addresses[req.page], None, rng)
            if placed is None:
                span = req.page.span
                raise ValueError(
                    f"span (size 0x{span.size:x}, offset {span.offset}, and_mask {span.and_mask}, or_mask 0x{span.or_mask:x}) "
                    f"has no legal start in the 0x{self._span_limit(req):x} bytes its page's mapping chain translates"
                )
            result.span_offsets[req.page] = placed[0]

    @staticmethod
    def _conflict_space(addr_type: RV.AddressType, space_key: Optional[Space]) -> Optional[Space]:
        """The pool key a span contends in: per-space for linear, global (None) for physical."""
        return space_key if addr_type == RV.AddressType.LINEAR else None

    def _record(self, reservations: _ReservationLedger, owner: Any, addr_type: RV.AddressType, space_key: Optional[Space], start: int, size: int) -> None:
        reservations.add(_Reservation(owner=owner, addr_type=addr_type, space=self._conflict_space(addr_type, space_key), start=start, end=start + size))
