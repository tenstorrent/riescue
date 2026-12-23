# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""Symbolic page-table topology planning.

This module contains no allocator or walker state.  It derives the
intermediate page-table nodes a set of placed source addresses requires, so the
frame planner (:mod:`riescue.riemap.frames`) can turn those nodes into placement
decisions before any PTE is emitted.

A :class:`TopologyPlan` grows one mapping at a time (:meth:`TopologyPlan.insert`) and
records every change in its :class:`~riescue.riemap.journal.Journal`, so a search can
insert the mappings of a tentative placement and undo them when the placement fails.
"""

import functools
import heapq
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, Iterable, List, Optional, Tuple, Union

import riescue.lib.enums as RV
from riescue.riemap import resolve
from riescue.riemap.errors import ConstraintConflict, FailureKind, FailureParticipant, FailurePhase, FailureSite
from riescue.riemap.journal import APPEND, RESTORE, Journal
from riescue.riemap.request import Mapping, Page, Space, Stage


@dataclass(frozen=True)
class NodeKey:
    """Identity of one shared pointer PTE / child-table frame."""

    space: Space
    level: int
    prefix: int


class IntentProvenance(Enum):
    """Why a mapping participates in the topology."""

    EXPLICIT = "explicit"
    SYNTHETIC_FRAME = "synthetic-frame"
    SYNTHETIC_LEAF_TARGET = "synthetic-leaf-target"

    @property
    def conditional(self) -> bool:
        """Whether an explicit declaration may supersede this intent."""

        return self is not _EXPLICIT


_EXPLICIT = IntentProvenance.EXPLICIT


@dataclass(frozen=True)
class LeafSpan:
    """One canonical, page-aligned architectural leaf interval."""

    space: Space
    start: int
    end: int
    pagesize: RV.RiscvPageSizes
    level: int

    @classmethod
    def from_address(
        cls,
        space: Space,
        address: int,
        pagesize: RV.RiscvPageSizes,
    ) -> "LeafSpan":
        normalized = _source_address(space, address)
        size = RV.RiscvPageSizes.memory(pagesize)
        start = normalized & ~(size - 1)
        return cls(
            space=space,
            start=start,
            end=start + size,
            pagesize=pagesize,
            level=RV.RiscvPageSizes.pt_leaf_level(pagesize),
        )

    def overlaps(self, other: "LeafSpan") -> bool:
        return self.space is other.space and self.start < other.end and other.start < self.end


@dataclass(frozen=True)
class LeafContract:
    """Everything that must agree for two declarations to share one leaf PTE.

    ``target`` and ``pagesize`` decide whether two claims describe the same leaf, and
    :meth:`TopologyPlan.insert` derives them itself. The remaining fields are only compared
    when a caller supplies contracts explicitly, and they must describe *effective* PTE state:
    two declarations may spell the same leaf differently (one stating a default the other
    omits), so filling ``attrs`` from raw declared attrs would reject a legal alias.
    """

    target: Optional[int]
    pagesize: RV.RiscvPageSizes
    attrs: Tuple[Tuple[str, Any], ...] = ()
    pinned_frames: Tuple[Tuple[int, int], ...] = ()
    secure: Optional[bool] = None


@dataclass(frozen=True, eq=False)
class LeafIntent:
    """Normalized leaf declaration consumed by :class:`TopologyPlan`."""

    mapping: Mapping
    span: LeafSpan
    contract: LeafContract
    provenance: IntentProvenance = IntentProvenance.EXPLICIT


class TopologyConflict(ConstraintConflict):
    """A page-table contradiction with enough ownership data for search."""

    def __init__(
        self,
        message: str,
        *,
        mappings: Iterable[Mapping] = (),
        node_keys: Iterable[NodeKey] = (),
        retriable: bool = False,
        kind: FailureKind = FailureKind.CONSTRAINT,
        summary: Optional[str] = None,
        reason: Optional[str] = None,
        participants: Iterable[FailureParticipant] = (),
        site: Optional[FailureSite] = None,
        context: Optional[Dict[str, Any]] = None,
        hints: Iterable[str] = (),
    ):
        self.mappings = tuple(dict.fromkeys(mappings))
        self.node_keys = tuple(dict.fromkeys(node_keys))
        self.retriable = retriable
        super().__init__(
            message,
            kind=kind,
            phase=FailurePhase.TOPOLOGY,
            summary=summary,
            reason=reason,
            participants=participants or (FailureParticipant(mapping, "mapping") for mapping in self.mappings),
            site=site,
            context=context,
            hints=hints,
        )


@dataclass(frozen=True)
class RootKey:
    """The one root table belonging to an address space."""

    space: Space


@dataclass(frozen=True)
class LogicalTable:
    """One logical table reached by an address-prefix walk."""

    space: Space
    level: int
    prefix: int


@dataclass(frozen=True)
class SlotKey:
    """One PTE slot in one logical table."""

    table: LogicalTable
    index: int


@dataclass
class LeafClaim:
    """Resolved leaf intent for one or more equivalent declarations.

    The claim is explicit when any of its declarations is, whichever came first."""

    mappings: List[Mapping]
    intent: LeafIntent
    merged_provenance: Optional[IntentProvenance] = None

    def restore(self, merged_provenance: Optional[IntentProvenance], _unused: None) -> None:
        """Undo a merge's change to the joint provenance."""
        self.merged_provenance = merged_provenance

    @property
    def target(self) -> Optional[int]:
        return self.intent.contract.target

    @property
    def level(self) -> int:
        return self.intent.span.level

    @property
    def coverage(self) -> Tuple[int, int]:
        return (self.intent.span.start, self.intent.span.end)

    @property
    def identity(self) -> bool:
        return self.target == self.intent.span.start

    @property
    def provenance(self) -> IntentProvenance:
        return self.merged_provenance or self.intent.provenance


@dataclass
class PointerClaim:
    """Resolved pointer intent leading to one child logical table."""

    mappings: List[Mapping]
    child: LogicalTable
    level: int
    identity: bool
    provenance: IntentProvenance = IntentProvenance.EXPLICIT
    #: The node the child table is, shared by every walk through it.
    key: Optional[NodeKey] = None

    def restore(self, identity: bool, provenance: IntentProvenance) -> None:
        """Undo a merge's change to the joint identity and provenance."""
        self.identity = identity
        self.provenance = provenance

    def join(self, mapping: Mapping, identity: bool, provenance: IntentProvenance, log: Optional[list]) -> None:
        """Add ``mapping``, a sharer of the same child table, recording the change in ``log``."""
        if log is not None:
            log.extend((RESTORE, self, self.identity, self.provenance, APPEND, self.mappings, 1, None))
        self.mappings.append(mapping)
        self.identity = self.identity and identity
        if not provenance.conditional:
            self.provenance = provenance


SlotClaim = Union[LeafClaim, PointerClaim]


def _leaf_intent(claim: Optional[SlotClaim]) -> Optional[LeafIntent]:
    return claim.intent if isinstance(claim, LeafClaim) else None


def _source_address(space: Space, address: int) -> int:
    """Normalize an address before using it as a page-table prefix or slot index.

    Structural identities originate in the physical allocator but are walked in a
    source space.  The walker interprets a Stage.G source as a zero-extended GPA
    and every other paged source as a canonical VA; topology must make exactly the
    same interpretation.
    """
    if space.stage is Stage.G:
        return resolve.make_canonical_gpa(address, space.paging_mode)
    if space.paging_mode != RV.RiscvPagingModes.DISABLE:
        return resolve.make_canonical_va(address, space.paging_mode)
    return address


@dataclass(frozen=True)
class InsertEvents:
    """What one :meth:`TopologyPlan.insert` did to the plan's node demands."""

    #: Node of every pointer PTE the inserted mapping's walk passes, top first.
    path: Tuple[NodeKey, ...] = ()
    #: Mappings this insert suppressed, the inserted one included when it lost.
    suppressed: Tuple[Mapping, ...] = ()
    #: Mappings this insert un-suppressed: the conditional leaf they lost to lost too.
    restored: Tuple[Mapping, ...] = ()


@dataclass
class TopologyPlan:
    """Complete logical PTE occupancy before any table is emitted.

    Before :meth:`finalize`, suppressed mappings still sit in the slots they claimed;
    only the finalized plan describes what is emitted.

    A mapping is suppressed while it has lost any slot. A loss to an explicit claim is
    final; a conditional pointer's loss to a conditional leaf covering it lasts only as
    long as that leaf does, and when the leaf loses the pointer is merged back. The
    finalized plan therefore does not depend on the order mappings are inserted in.
    """

    roots: Dict[Space, RootKey] = field(default_factory=dict)
    slots: Dict[SlotKey, SlotClaim] = field(default_factory=dict)
    suppressed_mappings: set[Mapping] = field(default_factory=set)
    intents: Dict[Mapping, LeafIntent] = field(default_factory=dict)
    required_translations: Dict[
        Space,
        Dict[int, Optional[int]],
    ] = field(default_factory=dict)
    #: The first declaration of each planned source Page and its leaf contract.
    seen_sources: Dict[Page, Tuple[Mapping, LeafContract]] = field(default_factory=dict, repr=False, compare=False)
    #: Per suppressed mapping, a mapping of each claim it lost a slot to, one per loss.
    suppressed_by: Dict[Mapping, Tuple[Mapping, ...]] = field(default_factory=dict, repr=False, compare=False)
    #: The slots each leaf intent was placed in, possibly since replaced.
    leaf_slots: Dict[LeafIntent, List[SlotKey]] = field(default_factory=dict, repr=False, compare=False)
    #: Per conditional leaf intent, the conditional pointers it displaced: their slot,
    #: claim, and the leaf mapping their loss names.
    covered: Dict[LeafIntent, List[Tuple[SlotKey, PointerClaim, Mapping]]] = field(default_factory=dict, repr=False, compare=False)
    journal: Journal = field(default_factory=Journal, repr=False, compare=False)
    #: Of the running insert: each mapping whose suppression changed, with whether it was
    #: suppressed before, and the displaced pointers to merge back.
    _flips: Dict[Mapping, bool] = field(default_factory=dict, init=False, repr=False, compare=False)
    _restores: List[Tuple[SlotKey, PointerClaim]] = field(default_factory=list, init=False, repr=False, compare=False)

    def reachable_mappings(self) -> set[Mapping]:
        """Mappings whose leaf is reachable from a planned root."""
        reachable: set[Mapping] = set()
        visited: set[LogicalTable] = set()
        claims_by_table: Dict[LogicalTable, List[SlotClaim]] = {}
        for key, claim in self.slots.items():
            claims_by_table.setdefault(key.table, []).append(claim)

        def walk(table: LogicalTable) -> None:
            if table in visited:
                return
            visited.add(table)
            for claim in claims_by_table.get(table, ()):
                if isinstance(claim, LeafClaim):
                    reachable.update(claim.mappings)
                else:
                    walk(claim.child)

        for space in self.roots:
            top = RV.RiscvPagingModes.max_levels(space.paging_mode) - 1
            if top >= 0:
                walk(LogicalTable(space, top, 0))
        return reachable

    def prune_orphan_pointers(self) -> None:
        """Drop pointer paths whose conditional leaves were suppressed."""

        while True:
            occupied_tables = {key.table for key in self.slots}
            doomed = [key for key, claim in self.slots.items() if isinstance(claim, PointerClaim) and claim.child not in occupied_tables]
            if not doomed:
                return
            for key in doomed:
                del self.slots[key]

    def finalize(self) -> "TopologyPlan":
        """Prune suppressed mappings once every mapping is inserted; returns the plan.

        Pruning is not journaled, so nothing may be undone past it."""
        self.prune_suppressed_mappings()
        return self

    def prune_suppressed_mappings(self) -> None:
        """Remove suppressed declarations from every descendant slot."""

        for key, claim in list(self.slots.items()):
            claim.mappings[:] = [mapping for mapping in claim.mappings if mapping not in self.suppressed_mappings]
            if not claim.mappings:
                del self.slots[key]
        self.prune_orphan_pointers()

    def _leaf_covers_pointer(
        self,
        leaf: LeafClaim,
        pointer: PointerClaim,
    ) -> bool:
        """Whether ``leaf`` makes every descendant translation redundant."""

        if leaf.target is None:
            return False
        for mapping in pointer.mappings:
            intent = self.intents.get(mapping)
            if intent is None or intent.contract.target is None:
                return False
            if not (leaf.intent.span.start <= intent.span.start and intent.span.end <= leaf.intent.span.end):
                return False
            expected = leaf.target + (intent.span.start - leaf.intent.span.start)
            if intent.contract.target != expected:
                return False
        return True

    def uncovered_required_addresses(self) -> Dict[Space, set[int]]:
        """Required structural addresses not translated by any surviving leaf.

        Before :meth:`finalize`, a leaf all of whose declarations are suppressed does
        not survive."""

        uncovered: Dict[Space, set[int]] = {}
        suppressed = self.suppressed_mappings
        for space, translations in self.required_translations.items():
            claims = sorted(
                (
                    claim
                    for claim in self.slots.values()
                    if isinstance(claim, LeafClaim) and claim.intent.span.space is space and not (suppressed and all(mapping in suppressed for mapping in claim.mappings))
                ),
                key=lambda claim: claim.intent.span.start,
            )
            # Sweep the addresses in order, keeping the claims whose span covers the
            # current address on a heap keyed by span end.
            active: List[Tuple[int, int, LeafClaim]] = []
            next_claim = 0
            missing = set()
            for address in sorted(translations):
                while next_claim < len(claims) and claims[next_claim].intent.span.start <= address:
                    claim = claims[next_claim]
                    heapq.heappush(active, (claim.intent.span.end, next_claim, claim))
                    next_claim += 1
                while active and active[0][0] <= address:
                    heapq.heappop(active)
                expected_target = translations[address]
                if not any(claim.target is not None and (expected_target is None or claim.target + (address - claim.intent.span.start) == expected_target) for _end, _order, claim in active):
                    missing.add(address)
            if missing:
                uncovered[space] = missing
        return uncovered

    def require(self, space: Space, address: int, target: Optional[int]) -> None:
        """Require a surviving leaf to translate ``address`` in ``space`` to ``target``
        (to anything when None)."""
        translations = self.required_translations.get(space)
        if translations is None:
            self.journal.set(self.required_translations, space, {address: target})
        else:
            self.journal.set(translations, address, target)

    def contradicting_leaf(self, space: Space, address: int) -> Optional[LeafClaim]:
        """The explicit leaf ``address``'s walk ends at, when it translates ``address``
        other than ``required_translations`` requires. No later insert displaces it."""
        expected = self.required_translations.get(space, {}).get(address)
        address = _source_address(space, address)
        table = LogicalTable(space, RV.RiscvPagingModes.max_levels(space.paging_mode) - 1, 0)
        for _level, lo, index_mask, _prefix_mask in _walk_levels(space.paging_mode):
            claim = self.slots.get(SlotKey(table, (address >> lo) & index_mask))
            if isinstance(claim, PointerClaim):
                table = claim.child
                continue
            if claim is None or claim.provenance.conditional or expected is None:
                return None
            if claim.target is not None and claim.target + (address - claim.intent.span.start) == expected:
                return None
            return claim
        return None

    @staticmethod
    def _is_movable(claim: SlotClaim) -> bool:
        return any(mapping.src.addr.exact is None and mapping.src.addr.relation is None for mapping in claim.mappings)

    def _set_slot(self, key: SlotKey, claim: SlotClaim) -> None:
        if self.slots.get(key) is claim:
            return
        journal = self.journal
        journal.set(self.slots, key, claim)
        if isinstance(claim, LeafClaim):
            placed = self.leaf_slots.get(claim.intent)
            if placed is None:
                journal.set(self.leaf_slots, claim.intent, [key])
            else:
                journal.append(placed, key)

    def _lose(self, mappings: Iterable[Mapping], winner: Mapping) -> None:
        """Record that ``mappings`` lost a slot to the claim of ``winner``."""
        journal = self.journal
        for mapping in mappings:
            winners = self.suppressed_by.get(mapping, ())
            journal.set(self.suppressed_by, mapping, (*winners, winner))
            if not winners:
                journal.add(self.suppressed_mappings, mapping)
                self._flips.setdefault(mapping, False)

    def _regain(self, mappings: Iterable[Mapping], winner: Mapping) -> None:
        """Withdraw one loss of each of ``mappings`` to ``winner``'s claim."""
        journal = self.journal
        for mapping in mappings:
            winners = list(self.suppressed_by[mapping])
            winners.remove(winner)
            if winners:
                journal.set(self.suppressed_by, mapping, tuple(winners))
                continue
            journal.delete(self.suppressed_by, mapping)
            journal.discard(self.suppressed_mappings, mapping)
            self._flips.setdefault(mapping, True)

    def _suppress(self, key: SlotKey, claim: SlotClaim, winner: SlotClaim) -> None:
        """Remove every slot contributed by one conditional intent, which lost to
        ``winner``; ``key`` is the slot ``claim`` was merged at, which holds it if it is a
        placed pointer. The pointers a lost leaf displaced are merged back."""

        self._lose(claim.mappings, winner.mappings[0])
        slots = self.slots
        journal = self.journal
        if isinstance(claim, LeafClaim):
            intent = claim.intent
            doomed = [placed for placed in dict.fromkeys(self.leaf_slots.get(intent, ())) if _leaf_intent(slots.get(placed)) is intent]
            victims = self.covered.get(intent)
            if victims is not None:
                journal.delete(self.covered, intent)
                for slot, pointer, leaf in victims:
                    self._regain(pointer.mappings, leaf)
                    self._restores.append((slot, pointer))
        else:
            doomed = [key] if slots.get(key) is claim else []
        for doomed_key in doomed:
            journal.delete(slots, doomed_key)

    def _cover(self, key: SlotKey, leaf: LeafClaim, pointer: PointerClaim) -> None:
        """Let conditional ``leaf`` displace the conditional ``pointer`` it covers at ``key``."""
        journal = self.journal
        self._lose(pointer.mappings, leaf.mappings[0])
        victims = self.covered.get(leaf.intent)
        if victims is None:
            journal.set(self.covered, leaf.intent, [(key, pointer, leaf.mappings[0])])
        else:
            journal.append(victims, (key, pointer, leaf.mappings[0]))
        self._set_slot(key, leaf)

    def _prefer_explicit(
        self,
        key: SlotKey,
        prior: SlotClaim,
        claim: SlotClaim,
    ) -> bool:
        """Apply explicit-over-conditional precedence.

        Returns true when precedence completely handled the merge.
        """

        prior_conditional = prior.provenance.conditional
        claim_conditional = claim.provenance.conditional
        if prior_conditional == claim_conditional:
            return False
        if prior_conditional:
            self._suppress(key, prior, claim)
            self._set_slot(key, claim)
        else:
            self._suppress(key, claim, prior)
        return True

    def _conflict(
        self,
        message: str,
        key: SlotKey,
        prior: SlotClaim,
        claim: SlotClaim,
        *,
        kind: FailureKind,
        summary: str,
        reason: str,
        hints: Iterable[str] = (),
    ) -> TopologyConflict:
        mappings = [*prior.mappings, *claim.mappings]
        participants = []
        for role, slot_claim in (("existing", prior), ("incoming", claim)):
            if isinstance(slot_claim, LeafClaim):
                target = slot_claim.target
                description = f"{slot_claim.intent.span.pagesize.name} leaf covers " f"[0x{slot_claim.intent.span.start:x}, 0x{slot_claim.intent.span.end:x})"
                if target is not None:
                    description += f" and maps to 0x{target:x}"
            else:
                size = 1 << RV.RiscvPagingModes.index_bits(slot_claim.child.space.paging_mode, slot_claim.level)[1]
                description = f"pointer to a level-{slot_claim.child.level} table is required for " f"a finer mapping inside this 0x{size:x}-byte slot"
            participants.extend(FailureParticipant(mapping, role, description) for mapping in slot_claim.mappings)
        return TopologyConflict(
            message,
            mappings=mappings,
            node_keys=(
                NodeKey(
                    space=key.table.space,
                    level=key.table.level,
                    prefix=key.table.prefix,
                ),
            ),
            retriable=self._is_movable(prior) or self._is_movable(claim),
            kind=kind,
            summary=summary,
            reason=reason,
            participants=participants,
            site=FailureSite(
                space=key.table.space,
                level=key.table.level,
                slot=key.index,
                table_prefix=key.table.prefix,
            ),
            hints=hints,
        )

    def merge_slot(self, key: SlotKey, claim: SlotClaim) -> None:
        prior = self.slots.get(key)
        if prior is None:
            self._set_slot(key, claim)
            return
        log = self.journal.log
        if isinstance(prior, LeafClaim) and isinstance(claim, LeafClaim):
            if prior.intent.span == claim.intent.span and prior.intent.contract == claim.intent.contract:
                if log is not None:
                    log.extend((RESTORE, prior, prior.merged_provenance, None, APPEND, prior.mappings, len(claim.mappings), None))
                prior.mappings.extend(claim.mappings)
                if prior.provenance.conditional and not claim.provenance.conditional:
                    prior.merged_provenance = claim.provenance
                return
            if self._prefer_explicit(key, prior, claim):
                return
            raise self._conflict(
                f"two distinct pages resolve to VA in " f"{key.table.space!r}; conflicting leaves at " f"level-{key.table.level} slot 0x{key.index:x}",
                key,
                prior,
                claim,
                kind=FailureKind.LEAF_LEAF,
                summary="Two different leaf mappings require the same page-table entry.",
                reason="A PTE slot can describe only one leaf address span, target, and attribute contract.",
                hints=("Move one mapping, or make the mappings use the same source span and destination.",),
            )
        if isinstance(prior, PointerClaim) and isinstance(
            claim,
            PointerClaim,
        ):
            if prior.child == claim.child:
                if log is not None:
                    log.extend((RESTORE, prior, prior.identity, prior.provenance, APPEND, prior.mappings, len(claim.mappings), None))
                prior.mappings.extend(claim.mappings)
                prior.identity = prior.identity and claim.identity
                if not claim.provenance.conditional:
                    prior.provenance = claim.provenance
                return
            if self._prefer_explicit(key, prior, claim):
                return
            raise self._conflict(
                f"conflicting pointers in {key.table.space!r} " f"level-{key.table.level} slot 0x{key.index:x}",
                key,
                prior,
                claim,
                kind=FailureKind.POINTER_POINTER,
                summary="One page-table entry is required to point at two different child tables.",
                reason="Mappings sharing a parent slot must also share the same lower-level table.",
                hints=("Move one address into a different parent slot, or remove contradictory pinned child frames.",),
            )
        if isinstance(prior, LeafClaim) != isinstance(claim, LeafClaim):
            leaf = prior if isinstance(prior, LeafClaim) else claim
            pointer = claim if isinstance(claim, PointerClaim) else prior
            assert isinstance(leaf, LeafClaim)
            assert isinstance(pointer, PointerClaim)
            if self._prefer_explicit(key, prior, claim):
                return
            pointer_is_conditional = all(self.intents[mapping].provenance.conditional for mapping in pointer.mappings)
            if pointer_is_conditional and self._leaf_covers_pointer(
                leaf,
                pointer,
            ):
                self._cover(key, leaf, pointer)
                return
            raise self._conflict(
                f"leaf/pointer conflict in {key.table.space!r} " f"level-{key.table.level} slot 0x{key.index:x}: " f"{prior!r} vs {claim!r}",
                key,
                prior,
                claim,
                kind=FailureKind.LEAF_POINTER,
                summary="A coarse leaf and a finer mapping require the same page-table entry.",
                reason=("The coarse mapping ends the walk at this level, while the finer mapping " "requires the same PTE to point to a lower-level table; one PTE cannot be both."),
                hints=(
                    "Split the coarse mapping into leaves no larger than the finer mapping.",
                    "Alternatively, move the finer mapping outside the coarse leaf's address span.",
                ),
            )
        raise AssertionError("unhandled topology claim combination")

    def insert(
        self,
        mapping: Mapping,
        address: int,
        target: Optional[int],
        provenance: IntentProvenance = IntentProvenance.EXPLICIT,
        contract: Optional[LeafContract] = None,
    ) -> InsertEvents:
        """Merge every walk slot of ``mapping``, its source at ``address`` and its
        destination at ``target`` (None while unplaced), into the plan.

        A repeated source Page installs one leaf, so its repeats must agree on that leaf
        and add nothing. Without ``contract`` only the destination and pagesize are
        compared; attribute agreement belongs to the layers that can see effective PTE
        state. Raises :class:`TopologyConflict` part way through, so a caller that keeps
        the plan after a failed insert must undo to a journal mark taken before it.
        """

        src = mapping.src
        if contract is None:
            contract = LeafContract(target=target, pagesize=src.pagesize)
        journal = self.journal
        prior = self.seen_sources.get(src)
        if prior is not None:
            prior_mapping, prior_contract = prior
            if prior_contract.target != contract.target:
                raise TopologyConflict(
                    f"source page maps to a different destination: " f"{prior_contract.target!r} versus {contract.target!r}",
                    mappings=(prior_mapping, mapping),
                    kind=FailureKind.DUPLICATE_SOURCE,
                    summary="One source page is mapped to two different destinations.",
                    reason="A source page installs one leaf PTE, so all declarations for it must agree on the target.",
                    context={"first_target": prior_contract.target, "second_target": contract.target},
                    hints=("Use separate source Page objects, or make both declarations target the same destination.",),
                )
            if prior_contract != contract:
                raise TopologyConflict(
                    f"source page is declared twice in {src.space!r} with conflicting leaf " f"contracts: {prior_contract!r} versus {contract!r}",
                    mappings=(prior_mapping, mapping),
                    kind=FailureKind.DUPLICATE_SOURCE,
                    summary="Duplicate declarations disagree on the leaf PTE contract.",
                    reason="One source page cannot install two page sizes, attributes, security states, or pinned-frame layouts.",
                    context={"first_contract": prior_contract, "second_contract": contract},
                    hints=("Make the duplicate declarations identical, or use separate source Page objects.",),
                )
            return InsertEvents()
        journal.set(self.seen_sources, src, (mapping, contract))
        space = src.space
        mode = space.paging_mode
        levels = RV.RiscvPagingModes.max_levels(mode)
        if mode == RV.RiscvPagingModes.DISABLE or levels == 0:
            return InsertEvents()
        if space not in self.roots:
            journal.set(self.roots, space, RootKey(space))
        address = _source_address(space, address)
        top = levels - 1
        leaf = RV.RiscvPageSizes.pt_leaf_level(src.pagesize)
        intent = LeafIntent(mapping=mapping, span=LeafSpan.from_address(space, address, src.pagesize), contract=contract, provenance=provenance)
        journal.set(self.intents, mapping, intent)
        if leaf > top:
            return InsertEvents()
        identity = target == address
        slots = self.slots
        path: List[NodeKey] = []
        flips = self._flips = {}
        restores = self._restores = []
        try:
            table = LogicalTable(space, top, 0)
            for level, lo, index_mask, prefix_mask in _walk_levels(mode):
                slot = SlotKey(table, (address >> lo) & index_mask)
                if level == leaf:
                    slot_indices = range(slot.index & ~0xF, (slot.index & ~0xF) + 16) if src.pagesize == RV.RiscvPageSizes.S64KB else (slot.index,)
                    for slot_index in slot_indices:
                        self.merge_slot(SlotKey(table, slot_index), LeafClaim(mappings=[mapping], intent=intent))
                    break
                child_prefix = (address >> lo) & prefix_mask
                prior_claim = slots.get(slot)
                if isinstance(prior_claim, PointerClaim):
                    child = prior_claim.child
                    if child.prefix == child_prefix and child.level == level - 1 and child.space is space:
                        # merge_slot's same-child merge, without building the claim.
                        prior_claim.join(mapping, identity, provenance, journal.log)
                        path.append(prior_claim.key or NodeKey(space, level, child_prefix))
                        table = child
                        continue
                child = LogicalTable(space, level - 1, child_prefix)
                key = NodeKey(space, level, child_prefix)
                path.append(key)
                self.merge_slot(slot, PointerClaim(mappings=[mapping], child=child, level=level, identity=identity, provenance=provenance, key=key))
                table = child
            while restores:
                self.merge_slot(*restores.pop(0))
            suppressed = self.suppressed_mappings
            return InsertEvents(
                tuple(path),
                tuple(flipped for flipped, was in flips.items() if not was and flipped in suppressed),
                tuple(flipped for flipped, was in flips.items() if was and flipped not in suppressed),
            )
        finally:
            self._flips = {}
            self._restores = []


def node_path(space: Space, address: int, pagesize: RV.RiscvPageSizes) -> Tuple[NodeKey, ...]:
    """The pointer nodes, top first, that a ``pagesize`` source of ``space`` at ``address``
    walks through: the path :meth:`TopologyPlan.insert` gives its mapping."""
    mode = space.paging_mode
    if mode == RV.RiscvPagingModes.DISABLE:
        return ()
    address = _source_address(space, address)
    leaf = RV.RiscvPageSizes.pt_leaf_level(pagesize)
    return tuple(NodeKey(space, level, (address >> lo) & prefix_mask) for level, lo, _index_mask, prefix_mask in _walk_levels(mode) if level > leaf)


@functools.lru_cache(maxsize=None)
def _walk_levels(mode: RV.RiscvPagingModes) -> Tuple[Tuple[int, int, int, int], ...]:
    """Per level, top first: ``(level, slot shift, slot mask, child-prefix mask)``."""

    levels = RV.RiscvPagingModes.max_levels(mode)
    top_hi = RV.RiscvPagingModes.index_bits(mode, levels - 1)[0]
    walk = []
    for level in range(levels - 1, -1, -1):
        hi, lo = RV.RiscvPagingModes.index_bits(mode, level)
        # A child's table prefix is its parent's child prefix only for contiguous fields.
        if level + 1 < levels and hi + 1 != RV.RiscvPagingModes.index_bits(mode, level + 1)[1]:
            raise AssertionError(f"{mode} index fields are not contiguous")
        walk.append((level, lo, (1 << (hi - lo + 1)) - 1, (1 << (top_hi - lo + 1)) - 1))
    return tuple(walk)
