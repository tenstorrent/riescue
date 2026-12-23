# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""Attribute-domain resolution: which region serves each :class:`~riescue.riemap.request.Need`.

A member (a page, a page-table frame or a root frame) states what it needs from one or
more :class:`~riescue.riemap.request.AttrDomain` s. :func:`resolve` binds every member to a
region: an existing :class:`~riescue.riemap.request.Host`, a region created earlier for an
equal need, or a new one counted against each domain's budget. Nothing is placed here; the
builder turns the plan into ``region`` / ``within`` / needs-region declarations the
allocator already places.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, FrozenSet, Hashable, Iterable, List, Mapping, Optional, Sequence, Tuple

import riescue.lib.enums as RV
from riescue.lib.rand import RandNum
from riescue.riemap.errors import ConstraintConflict, FailureParticipant, FailurePhase, phrase
from riescue.riemap.labels import Label
from riescue.riemap.request import AttrDomain, Host, MemoryRegion, Need


class MemberKind(Enum):
    """How a member sits in its region."""

    PAGE = "page"  #: placed inside one region, as ``AddrSpec.region``
    SPAN_PAGE = "span_page"  #: its span lies in one region per domain, as needs-regions
    FRAME = "frame"  #: page-table memory: drawn ``within`` the region, in DRAM


class NeedFailure(Enum):
    """Why no region can serve a need."""

    CONTRADICTION = "contradiction"  #: its cube leaves a field no value
    NO_LABEL = "no_label"  #: no legal label satisfies its cube
    EXHAUSTED = "exhausted"  #: the domain's budget is spent


class DomainConflict(ConstraintConflict):
    """A need no existing region serves and no new region can.

    ``member`` is the declaration's key, ``fields`` the fields of the cube at fault (empty
    when only their combination is).
    """

    def __init__(self, member: Any, domain: AttrDomain, need: Need, failure: NeedFailure, why: str, fields: Tuple[str, ...]):
        assert domain.space is not None
        wanted = domain.space.describe(need.cube)
        super().__init__(
            f"no region of an attribute domain can serve a need for {wanted}: {why}",
            phase=FailurePhase.DECLARATION,
            reason=phrase(member, " needs ", wanted, " from ", domain, ", but ", why),
            participants=(FailureParticipant(member, "needs the region"), FailureParticipant(domain, "attribute domain")),
            context={"wanted": wanted, "fields": tuple(fields)},
        )
        self.member = member
        self.domain = domain
        self.need = need
        self.failure = failure
        self.fields = tuple(fields)


@dataclass(frozen=True, eq=False)
class Member:
    """One declaration with needs, as the builder sees it.

    ``key`` is the page, the :class:`~riescue.riemap.request.PTNode`, or ``(space, g-level
    or None)`` of a root frame. ``footprint`` is the bytes a need without a ``size`` places,
    ``align`` the member's alignment and ``bits`` the address width it can reach.
    """

    key: Any
    kind: MemberKind
    needs: Mapping[AttrDomain, Need]
    footprint: int
    align: int
    bits: int
    qualifiers: FrozenSet[RV.AddressQualifiers] = frozenset()


@dataclass(frozen=True, eq=False)
class PlannedRegion:
    """A region the resolution bound members to.

    ``labels`` holds the region's label in every domain it is in, ``options`` the option its
    needs carried there. ``host`` is the existing region it is, else it is ``created``.
    ``members`` are member keys in the order they were bound.
    """

    region: MemoryRegion
    labels: Mapping[AttrDomain, Label]
    created: bool
    host: Optional[Host]
    options: Mapping[AttrDomain, Hashable]
    members: Tuple[Any, ...]
    # A host's members stay out of these: other hosts of its domain that overlap it without covering it
    shadows: Tuple[Tuple[int, int], ...]

    @property
    def size(self) -> int:
        return self.region.size


@dataclass(frozen=True, eq=False)
class PlacedRegion(PlannedRegion):
    """A :class:`PlannedRegion` with the base the solve gave it."""

    base: int


class DomainPlan:
    """What :func:`resolve` decided: every region, in creation order, and each member's."""

    def __init__(self, regions: Sequence[PlannedRegion], kinds: Mapping[Any, MemberKind]):
        self.regions: Tuple[PlannedRegion, ...] = tuple(regions)
        #: Kind of every member bound to a region.
        self.kinds: Mapping[Any, MemberKind] = dict(kinds)
        self._of: Dict[Tuple[Any, AttrDomain], PlannedRegion] = {}
        for planned in self.regions:
            for member in planned.members:
                for domain in planned.labels:
                    self._of.setdefault((member, domain), planned)

    def domain_regions(self, domain: AttrDomain) -> Tuple[PlannedRegion, ...]:
        """The regions of ``domain`` that serve a need, hosts included, in creation order."""
        return tuple(planned for planned in self.regions if domain in planned.labels)

    def region_of(self, member: Any, domain: AttrDomain) -> Optional[PlannedRegion]:
        """The region serving ``member``'s need in ``domain``; None for a dropped join or no need."""
        return self._of.get((member, domain))

    def created(self, domain: AttrDomain) -> int:
        """How many regions the plan creates in ``domain``."""
        return sum(1 for planned in self.regions if planned.created and domain in planned.labels)


@dataclass(eq=False)
class _Draft:
    """A region while members are still being bound to it."""

    labels: Dict[AttrDomain, Label]
    options: Dict[AttrDomain, Hashable]
    host: Optional[Host] = None
    exact: Optional[int] = None
    members: List[Member] = field(default_factory=list)
    demands: List[int] = field(default_factory=list)

    @property
    def qualifiers(self) -> FrozenSet[RV.AddressQualifiers]:
        return frozenset(q for member in self.members if member.kind is not MemberKind.FRAME for q in member.qualifiers)

    def add(self, member: Member, demand: int) -> None:
        self.members.append(member)
        self.demands.append(demand)

    def region(self) -> MemoryRegion:
        if self.host is not None:
            return self.host.region
        floor = max(domain.min_region for domain in self.labels)
        if self.exact is not None:
            size = self.exact
        else:
            size = sum(max(demand, member.align) for member, demand in zip(self.members, self.demands))
            # One spare frame per frame size, so the last frame of a size still has two candidate slots.
            size += sum({demand for member, demand in zip(self.members, self.demands) if member.kind is MemberKind.FRAME})
        size = _pow2(max(size, floor))
        return MemoryRegion(size=size, align=size, qualifiers=set(self.qualifiers))


def _pow2(value: int) -> int:
    return 1 << (value - 1).bit_length()


class _Resolver:
    def __init__(self, dram: Sequence[Tuple[int, int]], rng: RandNum):
        self._dram = tuple(dram)
        self._rng = rng
        self._drafts: List[_Draft] = []
        self._budget: Dict[AttrDomain, int] = {}
        self._host_drafts: Dict[Host, _Draft] = {}
        self._host_left: Dict[Host, int] = {}
        self._shared: Dict[tuple, _Draft] = {}

    # -- binding --

    def bind(self, member: Member) -> None:
        for domain, need in member.needs.items():
            assert domain.space is not None
            empty = domain.space.empty_fields(need.cube)
            if empty:
                raise DomainConflict(member.key, domain, need, NeedFailure.CONTRADICTION, f"the need contradicts itself on {', '.join(empty)}", empty)
        if member.kind is MemberKind.SPAN_PAGE:
            for domain in member.needs:
                self._bind(member, (domain,))
        else:
            self._bind(member, tuple(member.needs))

    def _bind(self, member: Member, domains: Tuple[AttrDomain, ...]) -> None:
        needs = [member.needs[domain] for domain in domains]
        demand = max(need.size if need.size is not None else member.footprint for need in needs)
        exact = None
        if len(domains) == 1 and needs[0].exact_size is not None:
            exact = _pow2(max(needs[0].exact_size, domains[0].min_region))
        if len(domains) == 1:
            draft = self._host_for(member, domains[0], needs[0], demand, exact)
            if draft is not None:
                draft.add(member, demand)
                return
        key = None
        if exact is None and all(need.share is not None for need in needs):
            key = (tuple((domain, need.cube, need.option, need.share) for domain, need in zip(domains, needs)), member.qualifiers if member.kind is not MemberKind.FRAME else frozenset(), member.kind)
            draft = self._shared.get(key)
            if draft is not None:
                draft.add(member, demand)
                return
        draft = self._create(member, domains, needs, exact)
        draft.add(member, demand)
        if key is not None:
            self._shared[key] = draft

    def _host_for(self, member: Member, domain: AttrDomain, need: Need, demand: int, exact: Optional[int]) -> Optional[_Draft]:
        """The first host of ``domain`` that can serve ``need``, with the bytes taken out of what it has left."""
        space = domain.space
        assert space is not None
        taken = exact if exact is not None else demand
        for host in domain.hosts:
            region = host.region
            assert region.base is not None
            draft = self._host_drafts.get(host)
            label = draft.labels[domain] if draft is not None else host.label
            if label is None:
                label = next((candidate for candidate in (host.legal or domain.legal) if space.satisfies(candidate, need.cube)), None)
                if label is None:
                    continue
            elif not space.satisfies(label, need.cube):
                continue
            if host.option != need.option:
                continue
            if region.size != exact if exact is not None else region.size < demand:
                continue
            left = self._host_left.get(host, region.size)
            if left < taken or region.base + taken > 1 << member.bits:
                continue
            if member.kind is MemberKind.FRAME and not any(lo <= region.base and region.base + region.size <= hi for lo, hi in self._dram):
                continue
            self._host_left[host] = left - taken
            if draft is None:
                draft = self._host_drafts[host] = _Draft(labels={domain: label}, options={domain: host.option}, host=host)
                self._drafts.append(draft)
            return draft
        return None

    def _create(self, member: Member, domains: Tuple[AttrDomain, ...], needs: List[Need], exact: Optional[int]) -> _Draft:
        labels: Dict[AttrDomain, Label] = {}
        for domain, need in zip(domains, needs):
            space = domain.space
            assert space is not None
            if self._budget.setdefault(domain, domain.budget) <= 0:
                raise DomainConflict(member.key, domain, need, NeedFailure.EXHAUSTED, "no existing region serves it and no region is left to create", ())
            label = next((candidate for candidate in domain.legal if space.satisfies(candidate, need.cube)), None)
            if label is None:
                blocked = tuple(f.name for index, f in enumerate(space.fields) if need.cube[index] != f.full and not any((need.cube[index] >> candidate[index]) & 1 for candidate in domain.legal))
                what = f"no legal label has the requested {', '.join(blocked)}" if blocked else "no legal label has this combination of fields"
                raise DomainConflict(member.key, domain, need, NeedFailure.NO_LABEL, f"no existing region serves it and {what}", blocked)
            labels[domain] = label
        for domain in domains:
            self._budget[domain] -= 1
        draft = _Draft(labels=labels, options={domain: need.option for domain, need in zip(domains, needs)}, exact=exact)
        self._drafts.append(draft)
        return draft

    def join(self, member: Member) -> None:
        """Bind a ``join`` member to a random created region whose labels satisfy its cubes, if any."""
        candidates = []
        for draft in self._drafts:
            if draft.host is not None or draft.exact is not None or any(domain not in member.needs for domain in draft.labels):
                continue
            if any(domain.space is None or not domain.space.satisfies(label, member.needs[domain].cube) for domain, label in draft.labels.items()):
                continue
            if any(other.kind is MemberKind.SPAN_PAGE for other in draft.members):
                continue
            if member.kind is MemberKind.FRAME and draft.qualifiers - {RV.AddressQualifiers.ADDRESS_DRAM}:
                continue
            candidates.append(draft)
        if not candidates:
            return
        draft = self._rng.random_entry_in(candidates)
        draft.add(member, max(need.size if need.size is not None else member.footprint for domain, need in member.needs.items() if domain in draft.labels))

    def _shadows(self, draft: _Draft) -> Tuple[Tuple[int, int], ...]:
        """Where another host's label applies inside ``draft``'s host: a labelled or claimed host that overlaps it without covering it."""
        host = draft.host
        if host is None:
            return ()
        (domain,) = draft.labels
        lo, hi = host.region.base, host.region.base + host.region.size
        spans = []
        for other in domain.hosts:
            if other is host or (other.label is None and other not in self._host_drafts):
                continue
            start, end = other.region.base, other.region.base + other.region.size
            if start < hi and lo < end and not (start <= lo and hi <= end):
                spans.append((max(lo, start), min(hi, end)))
        return tuple(sorted(spans))

    def plan(self) -> DomainPlan:
        regions = [
            PlannedRegion(
                region=draft.region(),
                labels=dict(draft.labels),
                created=draft.host is None,
                host=draft.host,
                options=dict(draft.options),
                members=tuple(member.key for member in draft.members),
                shadows=self._shadows(draft),
            )
            for draft in self._drafts
        ]
        return DomainPlan(regions, {member.key: member.kind for draft in self._drafts for member in draft.members})


def resolve(members: Iterable[Member], dram: Sequence[Tuple[int, int]], rng: RandNum) -> DomainPlan:
    """Bind every member, in the order given, then the ``join`` members.

    ``dram`` holds the ``[start, end)`` ranges a page-table frame may lie in; ``rng`` picks
    the region a ``join`` member rides in.
    """
    resolver = _Resolver(dram, rng)
    joins: List[Member] = []
    for member in members:
        joining = [need.join for need in member.needs.values()]
        if any(joining):
            if not all(joining):
                raise ValueError("a member's needs are all join or none is")
            joins.append(member)
        else:
            resolver.bind(member)
    for member in joins:
        resolver.join(member)
    return resolver.plan()
