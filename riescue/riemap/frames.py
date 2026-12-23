# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""Page-table frame planning inside the RieMap placement search.

:class:`FramePlanner` is the search's demand source (:mod:`riescue.riemap.demand`). It
inserts every mapping into one journaled :class:`~riescue.riemap.layout.TopologyPlan` as
soon as both its pages are placed. A pointer PTE the plan gains is a node that needs a
frame: the first sharer placed creates its decision, whose variants are the node's
legal pagesizes ordered by the sharers known when the search reaches it. A pagesize's
legality is hard for every later sharer, while a later sharer's preference never moves a
decided frame. A placed VS frame adds the synthetic G-stage mapping of its GPA, whose
own nodes become further decisions.

All planner state lives behind one :class:`~riescue.riemap.journal.Journal`, so the
search undoes a failed branch's inserts and frames with the branch.
"""

import dataclasses
import functools
from dataclasses import dataclass
from typing import Any, Callable, Dict, FrozenSet, Iterable, List, Mapping as TypingMapping, Optional, Set, Tuple, Union

import riescue.lib.enums as RV
from riescue.lib.rand import RandNum
from riescue.riemap import resolve
from riescue.riemap.allocator import ClaimKind, PlacementRequest, PlacementVariant, SpanClaim
from riescue.riemap.demand import Demand, Expansion, Rejection
from riescue.riemap.errors import FailureKind, FailurePhase, FailureSite, PlanningExhausted, RieMapError, Text, conflict_error, frame_label, phrase
from riescue.riemap.journal import MISSING, SET, Journal
from riescue.riemap.layout import IntentProvenance, NodeKey, TopologyConflict, TopologyPlan, node_path
from riescue.riemap.request import LEAF, AddrSpec, Choice, Mapping, MemoryRegion, Page, PTGPage, PTNode, Space, Stage, resolve_common_choice

#: A secure frame's physical and GPA address bit.
_SECURE_BIT = 1 << 55

_PTG_HINT = "Make the PTGPage declarations of mappings that share a page-table node agree, or keep the mappings in different nodes."
_WITHIN_HINT = "Mappings sharing a page-table node must declare the same within; declare it on every sharer, or keep the mappings in different nodes."


def canonical_va(raw: int, space_mode: RV.RiscvPagingModes, twostage: bool, g_mode: RV.RiscvPagingModes, gstage_source: bool = False) -> int:
    """Canonical form of a source page's drawn address.

    A paging-enabled space sign-extends its VA; a bare (DISABLE) VS space that still
    walks a G-stage means the "VA" is really a GPA and is zero-extended to the G-stage
    input width; a bare single-stage space leaves the value untouched (VA == PA).

    A g-stage source space (``gstage_source``: a Stage.G domain, whether the guest
    walks it directly or it is the two-stage target of a VS walk; ``space_mode`` is
    the hgatp mode) draws a GPA, not a VA -- it is zero-extended to that g-stage
    input width, never sign-extended.
    """
    if gstage_source:
        return resolve.make_canonical_gpa(raw, space_mode)
    if space_mode != RV.RiscvPagingModes.DISABLE:
        return resolve.make_canonical_va(raw, space_mode)
    if twostage:
        return resolve.make_canonical_gpa(raw, g_mode)
    return raw


def canonical_pa(raw: int, twostage: bool, g_mode: RV.RiscvPagingModes) -> int:
    """Canonical form of a destination page's drawn address: a GPA is zero-extended to
    the G-stage width in a two-stage walk, a physical address is left as-is."""
    if twostage:
        return resolve.make_canonical_gpa(raw, g_mode)
    return raw


def declared_node_at(mapping: Mapping, level: int) -> Optional[PTNode]:
    """The declared :class:`PTNode` for ``mapping`` at ``level`` (the ``LEAF`` sentinel
    resolved to the mapping's own leaf level), or ``None`` if undeclared."""
    node = mapping.pt_nodes.get(level)
    if node is None and level == RV.RiscvPageSizes.pt_leaf_level(mapping.src.pagesize):
        node = mapping.pt_nodes.get(LEAF)
    return node


def invalid_pointer(mapping: Mapping, level: int) -> bool:
    """Whether ``mapping`` declares its level-``level`` pointer PTE invalid (a scalar ``v=0``).

    Every address beneath such a pointer faults, so only mappings declaring the same may share it."""
    if level <= RV.RiscvPageSizes.pt_leaf_level(mapping.src.pagesize):
        return False
    node = mapping.pt_nodes.get(level)
    if node is None:
        return False
    v = node.attrs.get("v")
    return v is not None and not isinstance(v, Choice) and int(v) == 0


def legal_pagesizes(declarations: List[Any]) -> Tuple[RV.RiscvPageSizes, ...]:
    """Every pagesize legal under all ``declarations``: the :func:`resolve_common_choice`
    winner first, then the rest largest first, so each step down the list is finer
    geometry. No declaration means 4 KiB."""

    if not declarations:
        return (RV.RiscvPageSizes.S4KB,)
    winner = resolve_common_choice(declarations)
    seed = declarations[0]
    candidates = seed.options if isinstance(seed, Choice) else (seed,)
    distinct = dict.fromkeys(declarations)
    legal = [candidate for candidate in candidates if all(declaration.allows(candidate) if isinstance(declaration, Choice) else declaration == candidate for declaration in distinct)]
    rest = sorted((candidate for candidate in legal if candidate != winner), key=RV.RiscvPageSizes.memory, reverse=True)
    return (winner, *rest)


def _leaf_pin(ptg: PTGPage, pagesize: RV.RiscvPageSizes) -> Optional[Page]:
    """The consumer frame ``ptg`` pins for the g-stage leaf table of a ``pagesize`` frame."""
    node = ptg.pt_nodes.get(RV.RiscvPageSizes.pt_leaf_level(pagesize)) or ptg.pt_nodes.get(LEAF)
    return node.page if node is not None and isinstance(node.page, Page) else None


#: A node's placement domain as its sharers must agree on it: its frame's regions, and
#: per g-level key the regions of the g-stage frames translating it.
WithinKey = Tuple[FrozenSet[MemoryRegion], Tuple[Tuple[Any, FrozenSet[MemoryRegion]], ...]]

_NO_WITHIN: WithinKey = (frozenset(), ())


def within_g_key(key: Any) -> Tuple[int, int]:
    """A sortable form of a ``PTGPage.pt_nodes`` key."""
    return (1, 0) if key is LEAF else (0, key)


def within_key(node: Optional[PTNode]) -> WithinKey:
    """The :data:`WithinKey` ``node`` declares; a pinned frame declares its page's own ``within``."""
    if node is None:
        return _NO_WITHIN
    page = node.page
    if isinstance(page, Page):
        return (frozenset(page.addr.within), ()) if page.addr.within else _NO_WITHIN
    g_within: Tuple[Tuple[Any, FrozenSet[MemoryRegion]], ...] = ()
    if isinstance(page, PTGPage):
        g_within = tuple((key, frozenset(g_node.within)) for key, g_node in sorted(page.pt_nodes.items(), key=lambda item: within_g_key(item[0])) if g_node.within)
    if not node.within and not g_within:
        return _NO_WITHIN
    return (frozenset(node.within), g_within)


def declares_within(mapping: Mapping) -> bool:
    """Whether any node of ``mapping`` declares a ``within``."""
    return any(within_key(node) != _NO_WITHIN for node in mapping.pt_nodes.values())


def _options(declaration: Union[RV.RiscvPageSizes, Choice]) -> Tuple[RV.RiscvPageSizes, ...]:
    """The pagesizes ``declaration`` allows, in its declared order."""
    return declaration.options if isinstance(declaration, Choice) else (declaration,)


@functools.lru_cache(maxsize=None)
def _allowed(declaration: Union[RV.RiscvPageSizes, Choice]) -> FrozenSet[RV.RiscvPageSizes]:
    return frozenset(_options(declaration))


def frame_binding(
    frame: Page,
    twostage: bool,
    g_mode: RV.RiscvPagingModes,
    allocated: Optional[int],
    destinations: Iterable[Page],
    address_of: Callable[[Page], Optional[int]],
    secure_tagged: Callable[[Page, Optional[int]], Optional[int]],
) -> Tuple[int, int]:
    """The pointer/root input address and physical table backing of a concrete frame
    placed at ``allocated``; ``destinations`` are the destinations of the mappings whose
    source is ``frame``, placed at ``address_of``. A physical address of a secure page
    carries bit 55 (``secure_tagged``); a GPA never does."""

    if allocated is None:
        raise RuntimeError("page-table frame was not allocated")
    if twostage and frame.space.stage is not Stage.G:
        raise ValueError("a concrete VS page-table frame must be a Stage.G Page " "with an explicit GPA-to-HPA mapping; use " "PTGPage(identity=True) for a RieMap-generated identity frame")
    if frame.space.stage is not Stage.G:
        physical = secure_tagged(frame, allocated)
        assert physical is not None
        return physical, physical
    input_addr = canonical_pa(allocated, twostage, g_mode)
    backings = {backing for backing in (secure_tagged(destination, address_of(destination)) for destination in destinations) if backing is not None}
    if not backings:
        raise ValueError("VS page-table frame has no explicit GPA-to-HPA mapping")
    if len(backings) != 1:
        raise ValueError("VS page-table frame has multiple physical backings")
    return input_addr, backings.pop()


@dataclass(frozen=True)
class FrameContext:
    """What the planner reads from its builder, fixed once geometry is resolved."""

    phys: Space
    physical_addr_bits: int
    #: The declared mappings, in declaration order.
    mappings: Tuple[Mapping, ...]
    #: Every declared mapping touching each page, as source or destination.
    mappings_of: TypingMapping[Page, Tuple[Mapping, ...]]
    #: Each source space's table-bearing walk targets, primary first.
    gspaces: TypingMapping[Space, Tuple[Space, ...]]
    #: The construction seq of the first generated frame; later frames count up.
    first_seq: int
    #: Whether any mapping declares a node ``within``; without one, sharers skip the check.
    uses_within: bool = False

    @classmethod
    def build(cls, phys: Space, physical_addr_bits: int, mappings: Iterable[Mapping], gspaces: TypingMapping[Space, Tuple[Space, ...]], first_seq: int) -> "FrameContext":
        mappings = tuple(mappings)
        mappings_of: Dict[Page, List[Mapping]] = {}
        for mapping in mappings:
            mappings_of.setdefault(mapping.src, []).append(mapping)
            if mapping.dst is not mapping.src:
                mappings_of.setdefault(mapping.dst, []).append(mapping)
        uses_within = any(declares_within(mapping) for mapping in mappings)
        return cls(phys, physical_addr_bits, mappings, {page: tuple(touching) for page, touching in mappings_of.items()}, dict(gspaces), first_seq, uses_within)

    def walk(self, space: Space) -> Tuple[bool, RV.RiscvPagingModes]:
        """(two-stage, g-stage mode) of ``space``'s primary walk."""
        gspaces = self.gspaces.get(space, ())
        return (True, gspaces[0].paging_mode) if gspaces else (False, RV.RiscvPagingModes.DISABLE)


@dataclass(frozen=True)
class FramePlan:
    """The frames of a finished search, for emission."""

    #: Each planned node's ``(input address, physical backing, secure)``.
    frames: Dict[NodeKey, Tuple[int, int, bool]]
    pagesizes: Dict[NodeKey, RV.RiscvPageSizes]
    topology: TopologyPlan


@dataclass(frozen=True)
class _Slot:
    """A slot a frame variant takes in a pinned g-stage leaf table."""

    table: Tuple[Space, int, int]
    index: int
    lo: int
    field_mask: int


@dataclass(frozen=True)
class _Build:
    """How a frame request was materialized, read back when a variant is placed."""

    secure: bool
    gspace: Optional[Space]
    identity: bool
    ptg_template: Optional[PTGPage]
    variants: Tuple[PlacementVariant, ...]
    #: The slot each of ``variants`` takes, by variant index.
    slots: Tuple[Optional[_Slot], ...]


@dataclass(frozen=True)
class _Placed:
    """A placed generated frame."""

    pagesize: RV.RiscvPageSizes
    input_base: int
    backing_base: int
    secure: bool
    identity: bool
    slot: Optional[_Slot]


class FramePlanner:
    """The demand source that plans every page-table node frame; see the module docstring."""

    def __init__(self, context: FrameContext):
        self._context = context
        self.journal = Journal()
        self._topology = TopologyPlan(journal=self.journal)
        #: Mappings inserted into the topology.
        self._inserted: Set[Mapping] = set()
        #: The node path of each live conditional mapping.
        self._paths: Dict[Mapping, Tuple[NodeKey, ...]] = {}
        #: Live sharers per node.
        self._live: Dict[NodeKey, int] = {}
        #: Each node's sharers, and their PTGPage declarations, in join order.
        self._members: Dict[NodeKey, List[Mapping]] = {}
        self._ptgs: Dict[NodeKey, List[PTGPage]] = {}
        #: Pagesizes every sharer's declaration allows, and the sharers that narrowed it.
        self._domain: Dict[NodeKey, FrozenSet[RV.RiscvPageSizes]] = {}
        self._narrowers: Dict[NodeKey, List[Mapping]] = {}
        #: The sharers' identity, and the sharer that declared it first.
        self._identity: Dict[NodeKey, Tuple[bool, Mapping]] = {}
        #: Whether the sharers declare the node's pointer PTE invalid, and the first sharer.
        self._invalid: Dict[NodeKey, Tuple[bool, Mapping]] = {}
        #: The sharers' ``within``, its first declarer's region order, and that declarer.
        self._within: Dict[NodeKey, Tuple[WithinKey, Tuple[MemoryRegion, ...], Mapping]] = {}
        #: Bumped whenever a node gains a declaration its frame request reads.
        self._versions: Dict[NodeKey, int] = {}
        #: Per legal pagesize, the g-stage leaf table a sharer pins and that sharer.
        self._pins: Dict[NodeKey, Dict[RV.RiscvPageSizes, Tuple[Page, Mapping]]] = {}
        #: The consumer frame a node is pinned to, and the sharer that pinned it.
        self._concrete: Dict[NodeKey, Page] = {}
        self._pinners: Dict[NodeKey, Mapping] = {}
        #: The generated frame page of each node with a decision, and how it was placed.
        self._frames: Dict[NodeKey, Page] = {}
        self._placed: Dict[NodeKey, _Placed] = {}
        #: Taken slots of each pinned g-stage leaf table, and the frame taking each.
        self._slots: Dict[Tuple[Space, int, int], Dict[int, Page]] = {}
        #: The node whose frame requires each (G space, GPA) translation.
        self._requirers: Dict[Tuple[Space, int], NodeKey] = {}
        #: Declared mappings whose source is placed before their destination, by the
        #: nodes their walk will join.
        self._expected: Dict[NodeKey, List[Mapping]] = {}
        # Not journaled: identities that outlive a branch harmlessly.
        self._frame_keys: Dict[Page, NodeKey] = {}
        self._synthetic: Dict[Mapping, Page] = {}
        self._builds: Dict[Page, _Build] = {}
        #: A frame's provisional request and build, when they need no slot, with the
        #: declaration version they were built from.
        self._provisional: Dict[Page, Tuple[int, Tuple[PlacementRequest, _Build]]] = {}
        self._seq = context.first_seq
        #: Names for the frame pages, node keys and synthetic mappings this planner made.
        self.labels: Dict[Any, Text] = {}
        # Scratch of one begin/place call, reset when it returns: each touched node's
        # liveness before it, and the pending decisions it turned over to a consumer frame.
        self._touched: Dict[NodeKey, bool] = {}
        self._adopted: List[NodeKey] = []

    # -- the demand-source interface ---------------------------------------------

    def mark(self) -> int:
        return self.journal.mark()

    def undo(self, mark: int) -> None:
        self.journal.undo(mark)

    def release(self, mark: int) -> None:
        self.journal.release(mark)

    def begin(self, resolved: TypingMapping[Page, int]) -> Expansion:
        """Insert every declared mapping placed before the search."""
        try:
            for mapping in self._context.mappings:
                rejection = self._offer(mapping, resolved, {})
                if rejection is None and mapping.src in resolved and mapping not in self._inserted:
                    rejection = self._expect(mapping, resolved, {})
                if rejection is not None:
                    return Expansion(rejection=rejection)
            return self._expansion(resolved)
        finally:
            self._touched = {}
            self._adopted = []

    def place(self, bundle: TypingMapping[Page, int], variant: Optional[PlacementVariant], resolved: TypingMapping[Page, int]) -> Expansion:
        """Record ``bundle``'s placement (a frame's, with its ``variant``) and insert every
        mapping it completes."""
        try:
            for page in bundle:
                key = self._frame_keys.get(page)
                if key is not None and variant is not None and self._frames.get(key) is page:
                    rejection = self._place_frame(key, page, variant, resolved, bundle)
                    if rejection is not None:
                        return Expansion(rejection=rejection)
            for page in bundle:
                for mapping in self._context.mappings_of.get(page, ()):
                    rejection = self._offer(mapping, resolved, bundle)
                    if rejection is None and mapping.src is page and mapping not in self._inserted:
                        rejection = self._expect(mapping, resolved, bundle)
                    if rejection is not None:
                        return Expansion(rejection=rejection)
            return self._expansion(resolved)
        finally:
            self._touched = {}
            self._adopted = []

    def waits_for(self, demand: Demand, resolved: TypingMapping[Page, int]) -> Optional[Page]:
        """A page ``demand`` must wait for: an unplaced g-stage leaf table its sharers pin,
        or the destination of an expected sharer, which joins once that is placed."""
        key = self._frame_keys[demand.request.page]
        expected = next((mapping.dst for mapping in self._expected.get(key, ()) if mapping not in self._inserted), None)
        if expected is not None:
            return expected
        pins = self._pins.get(key)
        if not pins:
            return None
        domain = self._domain[key]
        return next((page for size, (page, _pinner) in pins.items() if size in domain and page not in resolved), None)

    def fresh_windows(self, key: NodeKey, page: Page) -> List[Tuple[int, int]]:
        """The ``[start, end)`` windows of ``page``'s draw where it would create a node at
        ``key``'s level afresh, asked when ``key``'s frame decision failed: everywhere
        outside the other live nodes there.

        A frame decision's request does not depend on its node's prefix, so when the node
        ``page`` created fails, a node it creates anywhere else fails too. Nothing when
        ``page`` is not a source walked in ``key``'s space."""
        space = key.space
        if page.space is not space or not any(mapping.src is page for mapping in self._context.mappings_of.get(page, ())):
            return []
        mode = space.paging_mode
        lo = RV.RiscvPagingModes.index_bits(mode, key.level)[1]
        width = RV.RiscvPagingModes.index_bits(mode, RV.RiscvPagingModes.max_levels(mode) - 1)[0] + 1
        live = sorted({node.prefix for node, count in self._live.items() if count > 0 and node.space is space and node.level == key.level and node != key})
        windows: List[Tuple[int, int]] = []
        start = 0
        for prefix in live:
            if prefix << lo > start:
                windows.append((start, prefix << lo))
            start = (prefix + 1) << lo
        if start < 1 << width:
            windows.append((start, 1 << width))
        return windows

    def materialize(self, demand: Demand, resolved: TypingMapping[Page, int], rng: RandNum) -> Union[PlacementRequest, Rejection]:
        """The frame request of ``demand`` for the sharers known now; its secure placement
        is drawn from ``rng``, the searching branch's stream."""
        key = self._frame_keys[demand.request.page]
        # A frame confined to regions is not drawn from secure memory.
        secure = not self._frame_within(key) and rng.with_probability_of(key.space.secure_pt_probability)
        provisional = self._provisional.get(demand.request.page)
        if not secure and provisional is not None and provisional[0] == self._versions.get(key, 0):
            # No sharer declared anything since, so the provisional request is the request.
            built: Union[Tuple[PlacementRequest, _Build], Rejection] = provisional[1]
        else:
            built = self._request(key, demand.request.page, demand.request.seq, resolved, secure)
        if isinstance(built, Rejection):
            return built
        request, build = built
        self._builds[request.page] = build
        label = frame_label(key.level, key.space, [mapping.src for mapping in self._members.get(key, ())])
        self.labels[key] = label
        backed = any(variant.companions for variant in request.variants)
        self.labels[request.page] = phrase("host-physical backing of ", label) if backed else label
        for variant in request.variants:
            for companion in variant.companions:
                self.labels[companion.page] = label
        return request

    def finish(self, resolved: TypingMapping[Page, int]) -> Optional[Rejection]:
        """Check the complete plan: every VS frame has a G-stage declaration and every
        required translation survives."""
        for key in self._frames:
            if self._context.gspaces.get(key.space) and not self._ptgs.get(key):
                error = TopologyConflict(
                    f"VS page-table frame {key} has no explicit " "G-stage translation declaration",
                    mappings=self._members.get(key, ()),
                    node_keys=(key,),
                    retriable=False,
                    kind=FailureKind.MISSING_GSTAGE_TRANSLATION,
                    summary="A VS-stage page-table frame has no G-stage translation.",
                    reason="The hardware must translate every VS page-table frame GPA while walking vsatp, but no PTGPage or explicit mapping describes this frame.",
                    site=FailureSite(space=key.space, level=key.level, table_prefix=key.prefix),
                    hints=("Attach a PTGPage declaration to the VS node, or explicitly map the frame GPA into the target G-stage space.",),
                )
                return Rejection((), error.summary_message, error, fatal=True)
        topology = self._topology
        uncovered = topology.uncovered_required_addresses()
        if not uncovered:
            return None
        owners: Dict[Any, None] = {}
        for space, addresses in uncovered.items():
            for address in addresses:
                requirer = self._requirers.get((space, address))
                frame = self._frames.get(requirer) if requirer is not None else None
                if frame is not None:
                    owners.setdefault(frame)
        implicated = [mapping for mapping in topology.suppressed_mappings if mapping.src.space in uncovered]
        for mapping in implicated:
            for winner in topology.suppressed_by[mapping]:
                owners.update(dict.fromkeys(self._pages(winner)))
        return self._coverage_rejection(uncovered, implicated, tuple(owners))

    def _coverage_rejection(self, uncovered: TypingMapping[Space, Iterable[int]], implicated: Iterable[Mapping], owners: Tuple[Any, ...], redraw: bool = True) -> Rejection:
        """The REQUIRED_TRANSLATION rejection of ``uncovered`` structural addresses."""
        details = ", ".join(f"{space!r}: {[hex(value) for value in sorted(values)]}" for space, values in uncovered.items())
        error = TopologyConflict(
            f"required structural addresses are not translated: {details}",
            mappings=implicated,
            retriable=True,
            kind=FailureKind.REQUIRED_TRANSLATION,
            summary="Page-table frames required by a translation walk became unreachable.",
            reason="Resolving another declaration suppressed every leaf that could translate the listed structural addresses.",
            context={"uncovered": details},
            hints=("Separate the conflicting address spans or provide explicit translations for the listed page-table frames.",),
        )
        return Rejection(owners, error.summary_message, error, redraw=redraw)

    def explain_failure(self, request: Any, error: RieMapError) -> RieMapError:
        """``error`` reworded as a frame planning failure when ``request`` is a frame."""
        build = self._builds.get(request.page) if isinstance(request, PlacementRequest) else None
        if build is None:
            return error
        geometries = sorted({(variant.payload.name, addr.and_mask) for variant in build.variants for addr in (variant.addr, *(companion.addr for companion in variant.companions))})
        described = ", ".join(f"{name} (and_mask 0x{mask:x})" for name, mask in geometries)
        cause = error.summary_message
        message = f"structural frame placement failed for geometries {described}: {cause}"
        summary = "RieMap could not place the intermediate page-table frames required by the resolved leaves."
        hints = ("Relax the frame page-size/alignment choices or free capacity in the G-stage input and physical address pools.",)
        explanation = error.explanation
        if explanation is None:
            translated = PlanningExhausted(
                message,
                kind=FailureKind.FRAME_PLANNING,
                phase=FailurePhase.PLANNING,
                summary=summary,
                reason=cause,
                context={"frame_geometries": described},
                hints=hints,
            )
        else:
            if explanation.capacity:
                explanation = dataclasses.replace(explanation, capacity={**explanation.capacity, "unit": "frames"})
            translated = conflict_error(
                explanation,
                kind=FailureKind.FRAME_PLANNING,
                phase=FailurePhase.PLANNING,
                error_cls=PlanningExhausted,
                message=message,
                summary=summary,
                context={"frame_geometries": described},
                hints=hints,
            )
        translated.__cause__ = error
        return translated

    def plan(self, resolved: TypingMapping[Page, int], secure_tagged: Callable[[Page, Optional[int]], Optional[int]]) -> FramePlan:
        """The frames of the finished search, its pages at ``resolved``; ``secure_tagged`` adds bit 55 to a secure destination."""
        frames: Dict[NodeKey, Tuple[int, int, bool]] = {}
        pagesizes: Dict[NodeKey, RV.RiscvPageSizes] = {}
        for key, frame in self._concrete.items():
            twostage, g_mode = self._context.walk(key.space)
            destinations = (mapping.dst for mapping in self._context.mappings_of.get(frame, ()) if mapping.src is frame)
            input_addr, backing_addr = frame_binding(frame, twostage, g_mode, resolved.get(frame), destinations, resolved.get, secure_tagged)
            frames[key] = (input_addr, backing_addr, bool(backing_addr & _SECURE_BIT))
            pagesizes[key] = legal_pagesizes([ptg.pagesize for ptg in self._ptgs.get(key, ())])[0]
        for key, placed in self._placed.items():
            frames[key] = (placed.input_base, placed.backing_base, placed.secure)
            pagesizes[key] = placed.pagesize
        return FramePlan(frames, pagesizes, self._topology.finalize())

    # -- inserting mappings ------------------------------------------------------

    def _offer(self, mapping: Mapping, resolved: TypingMapping[Page, int], bundle: TypingMapping[Page, int]) -> Optional[Rejection]:
        """Insert ``mapping`` once both its pages are placed."""
        if mapping in self._inserted:
            return None
        src = bundle.get(mapping.src)
        if src is None:
            src = resolved.get(mapping.src)
        dst = bundle.get(mapping.dst)
        if dst is None:
            dst = resolved.get(mapping.dst)
        if src is None or dst is None:
            return None
        space = mapping.src.space
        twostage, g_mode = self._context.walk(space)
        address = canonical_va(src, space.paging_mode, twostage, g_mode, gstage_source=space.stage is Stage.G)
        return self._insert(mapping, address, dst, IntentProvenance.EXPLICIT, resolved, bundle)

    def _insert(self, mapping: Mapping, address: int, target: int, provenance: IntentProvenance, resolved: TypingMapping[Page, int], bundle: TypingMapping[Page, int]) -> Optional[Rejection]:
        journal = self.journal
        journal.add(self._inserted, mapping)
        try:
            events = self._topology.insert(mapping, address, target, provenance)
        except TopologyConflict as exc:
            return self._topology_rejection(exc, bundle)
        live = self._live
        touched = self._touched
        paths = self._paths
        for suppressed in events.suppressed:
            # The inserted mapping has no path yet: it never joined its nodes.
            path = paths.get(suppressed)
            if path is not None:
                for key in path:
                    touched.setdefault(key, True)
                    journal.set(live, key, live[key] - 1)
        if provenance.conditional and events.path:
            # Only a conditional mapping can lose its slots, or win them back, later.
            journal.set(paths, mapping, events.path)
        for restored in events.restored:
            rejection = self._enter(restored, paths[restored], resolved, bundle, restored=True)
            if rejection is not None:
                return rejection
        for suppressed in events.suppressed:
            rejection = self._lost_translation(suppressed, bundle)
            if rejection is not None:
                return rejection
        if mapping in self._topology.suppressed_mappings or not events.path:
            return None
        return self._enter(mapping, events.path, resolved, bundle)

    def _enter(self, mapping: Mapping, path: Tuple[NodeKey, ...], resolved: TypingMapping[Page, int], bundle: TypingMapping[Page, int], restored: bool = False) -> Optional[Rejection]:
        """Count live ``mapping`` as a sharer of every node on its ``path``; a ``restored``
        one rejoins only the nodes that forgot it while it was suppressed."""
        journal = self.journal
        live = self._live
        touched = self._touched
        log = journal.log
        for key in path:
            count = live.get(key, 0)
            touched.setdefault(key, count > 0)
            if log is not None:
                log.extend((SET, live, key, count if count else MISSING))
            live[key] = count + 1
            if restored and mapping in self._members.get(key, ()):
                continue
            rejection = self._join(key, mapping, resolved, bundle)
            if rejection is not None:
                return rejection
        return None

    def _expect(self, mapping: Mapping, resolved: TypingMapping[Page, int], bundle: TypingMapping[Page, int]) -> Optional[Rejection]:
        """Refuse a source whose mapping its walk's nodes would refuse once its destination
        is placed; else note the mapping as their expected sharer.

        Only a node an explicit sharer keeps live is checked: its constraints only
        tighten until ``mapping`` joins, while a node of conditional sharers may be retracted.
        """
        space = mapping.src.space
        twostage, g_mode = self._context.walk(space)
        src = bundle.get(mapping.src)
        address = canonical_va(resolved[mapping.src] if src is None else src, space.paging_mode, twostage, g_mode, gstage_source=space.stage is Stage.G)
        journal = self.journal
        for key in node_path(space, address, mapping.src.pagesize):
            members = self._members.get(key)
            if members is not None and any(member not in self._synthetic for member in members):
                rejection = self._join(key, mapping, resolved, bundle, commit=False)
                if rejection is not None:
                    return rejection
            expected = self._expected.get(key)
            if expected is None:
                journal.set(self._expected, key, [mapping])
            else:
                journal.append(expected, mapping)
        return None

    def _lost_translation(self, suppressed: Mapping, bundle: TypingMapping[Page, int]) -> Optional[Rejection]:
        """The rejection of a suppressed frame identity whose GPA an explicit leaf now
        translates elsewhere: no later placement can restore it."""
        frame = self._synthetic.get(suppressed)
        if frame is None:
            return None
        space, address = suppressed.src.space, suppressed.src.addr.exact
        assert address is not None, "a frame identity's source is its frame's GPA"
        leaf = self._topology.contradicting_leaf(space, address)
        if leaf is None:
            return None
        owners = tuple(dict.fromkeys((frame, *(page for winner in leaf.mappings for page in self._pages(winner)))))
        return self._coverage_rejection({space: (address,)}, (suppressed,), owners, redraw=any(owner in bundle for owner in owners))

    def _clear(self, key: NodeKey) -> None:
        """Forget a node that lost its last sharer; a later sharer starts it afresh."""
        journal = self.journal
        tables = (self._members, self._ptgs, self._domain, self._narrowers, self._pins, self._identity, self._invalid, self._within, self._versions)
        for table in (*tables, self._concrete, self._pinners, self._frames, self._placed):
            if key in table:
                journal.delete(table, key)

    def _join(self, key: NodeKey, mapping: Mapping, resolved: TypingMapping[Page, int], bundle: TypingMapping[Page, int], commit: bool = True) -> Optional[Rejection]:
        """Add ``mapping`` as a live sharer of ``key``, refusing it when the node's frame
        cannot be legal for it; without ``commit``, only check."""
        journal = self.journal
        invalid = invalid_pointer(mapping, key.level)
        declared_invalid = self._invalid.get(key)
        if declared_invalid is not None and declared_invalid[0] != invalid:
            return self._join_rejection(key, mapping, bundle, f"sharers of planned node {key} disagree on whether its pointer PTE is invalid", (declared_invalid[1],))
        node = declared_node_at(mapping, key.level - 1)
        within: Optional[WithinKey] = None
        if self._context.uses_within:
            within = within_key(node)
            declared = self._within.get(key)
            if declared is not None and declared[0] != within:
                message = f"mappings sharing page-table node {key} must declare the same within"
                return self._join_rejection(key, mapping, bundle, message, (declared[2],), placed=key in self._placed, hint=_WITHIN_HINT)
        pinned = node.page if node is not None else None
        if isinstance(pinned, Page):
            concrete = self._concrete.get(key)
            if concrete is not None and pinned is not concrete:
                return self._join_rejection(key, mapping, bundle, f"conflicting pinned frames for planned node {key}", (self._pinners[key],))
            if key in self._placed:
                return self._join_rejection(key, mapping, bundle, f"planned node {key} already has a generated frame, so it cannot adopt a pinned one", placed=True)
            if concrete is None and commit:
                # The node's frame is the consumer's, so it needs no decision.
                journal.set(self._concrete, key, pinned)
                journal.set(self._pinners, key, mapping)
                if key in self._frames:
                    journal.delete(self._frames, key)
                    self._adopted.append(key)
        elif isinstance(pinned, PTGPage):
            rejection = self._join_ptg(key, mapping, pinned, resolved, bundle, commit)
            if rejection is not None or not commit:
                return rejection
        if not commit:
            return None
        if declared_invalid is None:
            journal.set(self._invalid, key, (invalid, mapping))
        if within is not None and key not in self._within:
            journal.set(self._within, key, (within, node.within if node is not None else (), mapping))
            if within != _NO_WITHIN:
                self._bump(key)
        members = self._members.get(key)
        if members is None:
            journal.set(self._members, key, [mapping])
        else:
            journal.append(members, mapping)
        return None

    def _join_ptg(self, key: NodeKey, mapping: Mapping, ptg: PTGPage, resolved: TypingMapping[Page, int], bundle: TypingMapping[Page, int], commit: bool = True) -> Optional[Rejection]:
        """Add ``ptg`` to ``key``'s declarations unless it contradicts them or the placed
        frame; without ``commit``, only check, and not against a pinned table still unplaced.

        A pagesize stays legal only while every sharer pinning its g-stage leaf table pins
        the same one."""
        journal = self.journal
        domain = self._domain.get(key)
        allowed = _allowed(ptg.pagesize)
        joint = allowed if domain is None else domain if domain <= allowed else domain & allowed
        pins = self._pins.get(key)
        declared = [(size, page) for size in _options(ptg.pagesize) if size in joint for page in (_leaf_pin(ptg, size),) if page is not None] if ptg.pt_nodes else ()
        clashes: Dict[RV.RiscvPageSizes, Mapping] = {}
        if declared and pins:
            for size, page in declared:
                held = pins.get(size)
                if held is not None and held[0] is not page:
                    clashes[size] = held[1]
            if clashes:
                joint = joint - frozenset(clashes)
        if not joint:
            reason = "pin different g-stage leaf tables" if clashes else "have no common legal pagesize"
            return self._join_rejection(key, mapping, bundle, f"sharers of planned frame {key} {reason}", (*self._narrowers.get(key, ()), *clashes.values()))
        identity = self._identity.get(key)
        if identity is not None and identity[0] != ptg.identity and key not in self._concrete:
            return self._join_rejection(key, mapping, bundle, f"sharers of planned frame {key} disagree on whether it is identity-mapped", (identity[1],))
        placed = self._placed.get(key)
        if placed is not None:
            # The frame's variants came from its sharers' declarations, its identity from
            # the first sharer to declare one, and its slot from the table pinned for it.
            if placed.pagesize not in joint:
                return self._join_rejection(
                    key, mapping, bundle, f"planned frame {key} is a {placed.pagesize.name} frame, which {ptg.pagesize} does not allow", (*self._narrowers.get(key, ()), *clashes.values()), placed=True
                )
            if placed.identity != ptg.identity:
                setter = (identity[1],) if identity is not None else ()
                return self._join_rejection(
                    key, mapping, bundle, f"planned frame {key} is already placed {'with' if placed.identity else 'without'} an identity G-stage translation", setter, placed=True
                )
            if not self._fits_table(key, ptg, placed, resolved) and (commit or _leaf_pin(ptg, placed.pagesize) in resolved):
                return self._join_rejection(key, mapping, bundle, f"planned frame {key} does not sit in the g-stage leaf table its new sharer pins", placed=True)
        if not commit:
            return None
        if domain != joint:
            journal.set(self._domain, key, joint)
            narrowers = self._narrowers.get(key)
            if narrowers is None:
                narrowers = []
                journal.set(self._narrowers, key, narrowers)
            for narrower in (*dict.fromkeys(clashes.values()), mapping):
                if narrower not in narrowers:
                    journal.append(narrowers, narrower)
        for size, page in declared:
            if size in joint and (pins is None or size not in pins):
                if pins is None:
                    pins = {}
                    journal.set(self._pins, key, pins)
                journal.set(pins, size, (page, mapping))
        if identity is None:
            journal.set(self._identity, key, (ptg.identity, mapping))
        ptgs = self._ptgs.get(key)
        if ptgs is None:
            journal.set(self._ptgs, key, [ptg])
        else:
            journal.append(ptgs, ptg)
        self._bump(key)
        return None

    def _frame_within(self, key: NodeKey) -> Tuple[MemoryRegion, ...]:
        """The regions ``key``'s generated frame must lie within."""
        declared = self._within.get(key)
        return declared[1] if declared is not None else ()

    def _bump(self, key: NodeKey) -> None:
        self.journal.set(self._versions, key, self._versions.get(key, 0) + 1)

    def _fits_table(self, key: NodeKey, ptg: PTGPage, placed: _Placed, resolved: TypingMapping[Page, int]) -> bool:
        """Whether ``placed`` sits where ``ptg``'s pinned g-stage leaf table needs it."""
        page = _leaf_pin(ptg, placed.pagesize)
        if page is None:
            return True
        if placed.slot is not None:
            return resolved.get(page) == placed.slot.table[1]
        gspaces = self._context.gspaces.get(key.space, ())
        if not gspaces:
            return True
        # Without a slot the frame fits only where ``_slot`` would not have needed one.
        hi, lo = RV.RiscvPagingModes.index_bits(gspaces[0].paging_mode, RV.RiscvPageSizes.pt_leaf_level(placed.pagesize))
        field_mask = ((1 << (hi - lo + 1)) - 1) << lo
        return RV.RiscvPageSizes.address_mask(placed.pagesize) & field_mask != field_mask

    def _expansion(self, resolved: TypingMapping[Page, int]) -> Expansion:
        """The decisions the touched nodes gained or lost."""
        demands: List[Demand] = []
        retracted: List[NodeKey] = list(self._adopted)
        for key, was_live in self._touched.items():
            if self._live.get(key, 0) > 0:
                if key not in self._concrete and key not in self._frames:
                    demands.append(self._demand(key, resolved))
            elif was_live:
                self._clear(key)
                retracted.append(key)
        return Expansion(tuple(demands), tuple(retracted))

    def _demand(self, key: NodeKey, resolved: TypingMapping[Page, int]) -> Demand:
        """A new decision for ``key``'s frame; its request is provisional, without slots."""
        frame = Page(space=self._context.phys, pagesize=RV.RiscvPageSizes.S4KB)
        self.journal.set(self._frames, key, frame)
        self._frame_keys[frame] = key
        causes = tuple(dict.fromkeys(self._origin(mapping) for mapping in self._members.get(key, ())))
        self._seq += 1
        built = self._request(key, frame, self._seq, resolved, False, slotted=False)
        if isinstance(built, Rejection):
            raise AssertionError("a frame placed without slots always has a variant")
        if key not in self._pins:
            self._provisional[frame] = (self._versions.get(key, 0), built)
        return Demand(key, built[0], causes)

    def _origin(self, mapping: Mapping) -> Page:
        """The placed page whose move moves ``mapping``'s source: a synthetic mapping's
        frame, else its own source."""
        return self._synthetic.get(mapping) or mapping.src

    def _pages(self, mapping: Mapping) -> Tuple[Page, ...]:
        """The placed pages ``mapping`` stands for: a synthetic mapping's frame, else its own."""
        frame = self._synthetic.get(mapping)
        return (frame,) if frame is not None else (mapping.src, mapping.dst)

    def _topology_rejection(self, exc: TopologyConflict, bundle: TypingMapping[Page, int]) -> Rejection:
        owners = tuple(dict.fromkeys(page for mapping in exc.mappings for page in self._pages(mapping)))
        redraw = any(page in bundle for page in owners)
        return Rejection(owners, exc.summary_message.splitlines()[0], exc, fatal=not self._movable(exc), redraw=redraw)

    def _join_rejection(
        self, key: NodeKey, mapping: Mapping, bundle: TypingMapping[Page, int], message: str, culprits: Iterable[Mapping] = (), placed: bool = False, hint: str = _PTG_HINT
    ) -> Rejection:
        """Refuse ``mapping`` as a sharer of ``key``, blaming the sharers whose declarations
        it contradicts (``culprits``) and, when ``placed``, the node's frame for its
        variant: no other address of that frame would accept ``mapping``."""
        joiner = self._origin(mapping)
        frame = (self._frames[key],) if placed else ()
        owners = tuple(dict.fromkeys((*frame, *(self._origin(culprit) for culprit in culprits), joiner)))
        error = TopologyConflict(
            message,
            mappings=(mapping,),
            node_keys=(key,),
            retriable=True,
            kind=FailureKind.CONSTRAINT,
            summary="A mapping cannot share a page-table frame whose geometry it does not allow.",
            reason=message,
            site=FailureSite(space=key.space, level=key.level, table_prefix=key.prefix),
            hints=(hint,),
        )
        variant = (self._frames[key], self._placed[key].pagesize) if placed else None
        return Rejection(owners, message, error, redraw=joiner in bundle, variant=variant)

    def _movable(self, exc: TopologyConflict) -> bool:
        """Whether moving some implicated declaration can remove ``exc``: a synthetic
        mapping moves with its frame; otherwise ``exc`` must be retriable, and a free
        source page moves unless it drags every other implicated source with it (an
        OffsetFrom/SameAs family keeps its layout)."""
        if any(mapping in self._synthetic for mapping in exc.mappings):
            return True
        if not exc.retriable:
            return False
        srcs = [mapping.src for mapping in exc.mappings]
        if not srcs:
            return True
        implicated = set(srcs)
        for root in srcs:
            if root.addr.exact is not None or root.addr.relation is not None:
                continue
            others = [page for page in implicated if page is not root]
            if not others or any(root not in _ancestors(other) for other in others):
                return True
        return False

    # -- frames --------------------------------------------------------------------

    def _slot(self, key: NodeKey, gspace: Space, pagesize: RV.RiscvPageSizes, mask: int, resolved: TypingMapping[Page, int]) -> Tuple[Optional[_Slot], Optional[str], Tuple[Page, ...]]:
        """The lowest free slot a ``pagesize`` frame of ``key`` takes in the g-stage leaf
        table its sharers pin, as (slot, rejection, frames holding the table's slots). No
        pinned table, or one its alignment already indexes, takes none."""
        g_leaf = RV.RiscvPageSizes.pt_leaf_level(pagesize)
        pin = self._pins.get(key, {}).get(pagesize)
        if pin is None:
            return None, None, ()
        pinned_base = resolved.get(pin[0])
        if pinned_base is None:
            raise RuntimeError("pinned g-stage leaf frame was not allocated")
        hi, lo = RV.RiscvPagingModes.index_bits(gspace.paging_mode, g_leaf)
        field_mask = ((1 << (hi - lo + 1)) - 1) << lo
        if mask & field_mask != field_mask:
            return None, None, ()
        table = (gspace, pinned_base, g_leaf)
        occupied = self._slots.get(table, {})
        index = next((candidate for candidate in range(1 << (hi - lo + 1)) if candidate not in occupied), None)
        if index is None:
            return None, "aliased g-stage leaf frame is over-packed", tuple(occupied.values())
        return _Slot(table=table, index=index, lo=lo, field_mask=field_mask), None, ()

    def _request(self, key: NodeKey, frame: Page, seq: int, resolved: TypingMapping[Page, int], secure: bool, slotted: bool = True) -> Union[Tuple[PlacementRequest, _Build], Rejection]:
        """The request placing ``key``'s frame, one variant per legal pagesize; with
        ``slotted``, each variant takes the lowest free slot of its pinned g-stage table."""
        context = self._context
        ptgs = self._ptgs.get(key, [])
        gspaces = context.gspaces.get(key.space, ())
        gspace = gspaces[0] if gspaces else None
        identity = self._identity[key][0] if key in self._identity else True
        pagesizes = legal_pagesizes([ptg.pagesize for ptg in ptgs])
        domain = self._domain.get(key)
        if domain is not None and len(domain) < len(pagesizes):
            # A pin clash left some declared pagesizes illegal.
            pagesizes = tuple(pagesize for pagesize in pagesizes if pagesize in domain)
        qualifiers = {RV.AddressQualifiers.ADDRESS_SECURE if secure else RV.AddressQualifiers.ADDRESS_DRAM}
        within = self._frame_within(key)
        input_bits = context.physical_addr_bits
        if gspace is not None:
            # A VS frame's GPA must fit the G-stage input width whether or not
            # it is tied to the physical backing address.
            input_bits = min(input_bits, resolve.gpa_draw_bits(gspace.paging_mode))
        backing_claim = SpanClaim(addr_type=RV.AddressType.PHYSICAL, space=None, size=0x1000, kind=ClaimKind.BACKING, share_key=key)

        variants: List[PlacementVariant] = []
        slots: List[Optional[_Slot]] = []
        rejections: List[str] = []
        holders: Tuple[Page, ...] = ()
        for pagesize in pagesizes:
            # A PTGPage's per-g-level declarations describe the PTE bits of this
            # synthesized identity. They do not turn the frame into a runtime
            # pointer-PTE rewrite and therefore must not reserve the pointer's
            # full GPA span. RiescueD's modify_*pt path makes that stronger
            # request explicitly with Page.reserve_size.
            size = RV.RiscvPageSizes.memory(pagesize)
            mask = RV.RiscvPageSizes.address_mask(pagesize)
            or_mask = 0
            slot: Optional[_Slot] = None
            if slotted and gspace is not None and ptgs:
                slot, rejection, held = self._slot(key, gspace, pagesize, mask, resolved)
                if rejection is not None:
                    rejections.append(rejection)
                    holders = holders or held
                    continue
            input_claims = [SpanClaim(addr_type=RV.AddressType.LINEAR, space=target, size=size, kind=ClaimKind.STRUCTURAL, share_key=(ClaimKind.COVERAGE, target, "translation")) for target in gspaces]
            if slot is not None:
                mask &= ~slot.field_mask
                or_mask |= slot.index << slot.lo
                # A slot in the pinned table is unique only among the frames slotted into
                # it; any other GPA in the window reaches the same table through the same
                # pointer PTE. Claiming the whole window, which starts ``slot << lo`` bytes
                # below this frame, keeps its occupants exactly the slotted frames.
                input_claims.append(
                    SpanClaim(
                        addr_type=RV.AddressType.LINEAR,
                        space=gspace,
                        size=slot.field_mask + (1 << slot.lo),
                        kind=ClaimKind.STRUCTURAL,
                        share_key=(ClaimKind.COVERAGE, gspace, "translation"),
                        offset=-(slot.index << slot.lo),
                    )
                )
            if identity or gspace is None:
                variant = PlacementVariant(
                    size=0x1000,
                    addr=AddrSpec(and_mask=mask, or_mask=or_mask, bits=input_bits, qualifiers=qualifiers, within=within),
                    claims=(backing_claim, *input_claims),
                    payload=pagesize,
                )
            else:
                linear_input = PlacementRequest(
                    page=Page(space=gspace, pagesize=pagesize),
                    addr_type=RV.AddressType.LINEAR,
                    size=size,
                    addr=AddrSpec(and_mask=mask, or_mask=or_mask, bits=input_bits),
                    space_key=gspace,
                    claims=tuple(input_claims),
                )
                variant = PlacementVariant(
                    size=0x1000,
                    addr=AddrSpec(and_mask=RV.RiscvPageSizes.address_mask(pagesize), bits=context.physical_addr_bits, qualifiers=qualifiers, within=within),
                    claims=(backing_claim,),
                    companions=(linear_input,),
                    payload=pagesize,
                )
            variants.append(variant)
            slots.append(slot)
        if not variants:
            message = rejections[0]
            error = PlanningExhausted(
                f"structural frame placement failed for node {key}: {message}",
                kind=FailureKind.FRAME_PLANNING,
                summary="RieMap could not place the intermediate page-table frames required by the resolved leaves.",
                reason=message,
                hints=("Pin fewer frames into the shared g-stage leaf table, or allow a pagesize its alignment already indexes.",),
            )
            return Rejection(holders, message, error)
        first = variants[0]
        request = PlacementRequest(
            page=frame,
            addr_type=RV.AddressType.PHYSICAL,
            size=first.size,
            addr=first.addr,
            space_key=None,
            seq=seq,
            claims=first.claims,
            variants=tuple(variants),
            fallback_variant=min(range(len(variants)), key=lambda index: RV.RiscvPageSizes.memory(variants[index].payload)),
        )
        template = next((ptg for ptg in ptgs if any(isinstance(node.page, Page) for node in ptg.pt_nodes.values())), ptgs[0] if ptgs else None)
        return request, _Build(secure, gspace, identity, template, tuple(variants), tuple(slots))

    def _place_frame(self, key: NodeKey, frame: Page, variant: PlacementVariant, resolved: TypingMapping[Page, int], bundle: TypingMapping[Page, int]) -> Optional[Rejection]:
        """Record ``key``'s frame placed with ``variant`` and insert its synthetic G-stage
        identity mappings."""
        build = self._builds[frame]
        journal = self.journal
        slot = build.slots[next(index for index, option in enumerate(build.variants) if option is variant)]
        if slot is not None:
            occupied = self._slots.get(slot.table)
            if occupied is None:
                journal.set(self._slots, slot.table, {slot.index: frame})
            else:
                journal.set(occupied, slot.index, frame)
        pagesize = variant.payload
        backing_base = bundle[frame]
        input_base = bundle[variant.companions[0].page] if variant.companions else backing_base
        gpa_base = input_base & RV.RiscvPageSizes.address_mask(pagesize)
        hpa_base = backing_base & RV.RiscvPageSizes.address_mask(pagesize)
        # A secure frame's bytes live at HPA|bit55; only a physical input address carries it too.
        if build.secure:
            backing_base |= _SECURE_BIT
            if build.gspace is None:
                input_base |= _SECURE_BIT
        journal.set(self._placed, key, _Placed(pagesize, input_base, backing_base, build.secure, build.identity, slot))
        gspaces = self._context.gspaces.get(key.space, ())
        if not gspaces:
            return None
        effective_target = hpa_base | (_SECURE_BIT if build.secure else 0)
        identity_label = phrase("G-stage identity of ", self.labels.get(key) or f"page-table frame {key}")
        for target in gspaces:
            src = Page(space=target, pagesize=pagesize, addr=AddrSpec(exact=gpa_base))
            dst = Page(space=self._context.phys, pagesize=pagesize, addr=AddrSpec(exact=hpa_base))
            synthetic = Mapping(src=src, dst=dst, pt_nodes=(dict(build.ptg_template.pt_nodes) if build.ptg_template is not None else {}))
            self._synthetic[synthetic] = frame
            self.labels.update({synthetic: identity_label, src: identity_label, dst: phrase("host-physical target of the ", identity_label)})
            self._topology.require(target, gpa_base, effective_target)
            journal.set(self._requirers, (target, gpa_base), key)
            rejection = self._insert(synthetic, gpa_base, effective_target, IntentProvenance.SYNTHETIC_FRAME, resolved, bundle)
            if rejection is not None:
                return rejection
        return None


def _ancestors(page: Page) -> Set[Page]:
    """Every page ``page``'s relation chain derives it from."""
    found: Set[Page] = set()
    current = page
    seen: Set[Page] = set()
    while current not in seen:
        seen.add(current)
        relation = current.addr.relation
        if relation is None:
            break
        current = relation.target
        found.add(current)
    return found
