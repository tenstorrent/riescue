# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""Translate RiescueD's parsed directives into riemap constraint inputs.

Turns parsed page mappings, random addresses and reserved-memory directives into the
neutral, reference-based constraint objects the
:class:`~riescue.riemap.builder.PageTableBuilder` consumes (:class:`~riescue.riemap.request.Space`,
:class:`~riescue.riemap.request.Page`, :class:`~riescue.riemap.request.Mapping`,
:class:`~riescue.riemap.request.MemoryRegion`, relations, reserved spans). Nothing here
allocates an address or builds a page table -- it only describes what must hold.

Allocation policy that stays in RiescueD (pagesize selection, private-map fan-out,
``modify_pt`` VA enlargement) is already resolved onto the parsed objects by the time
this runs; the translator reads those resolved fields.

RieMap's declarations are frozen, identity-based objects with no id/name fields -- a
consumer that needs a ``name -> object`` (or ``object -> name``) lookup keeps its own.
This module builds those constraints in two stages:

1. :class:`PageTableRequestBuilder` reads the parsed pool and builds *recipes* --
   RiescueD-owned intermediate dataclasses (:class:`_PageReq`, :class:`_AddrReq`) that
   describe a page/address's geometry using RiescueD's own string ids for cross
   references (``SameAs``/``OffsetFrom``/``DerivedFrom`` targets are ids at this stage,
   not yet objects), because a recipe may reference another recipe declared later in the
   test file.
2. :func:`build_page_tables` materializes those recipes into the real, frozen
   :class:`~riescue.riemap.request.Page` / :class:`~riescue.riemap.request.Mapping`
   objects the builder consumes (a topological pass resolves relation targets in
   whatever order they become ready, so recipe declaration order is not significant),
   drives the :class:`~riescue.riemap.builder.PageTableBuilder`, and packages the
   object-keyed :class:`Translation` the generator reads addresses back through.
"""

from __future__ import annotations

import dataclasses
from collections import deque
from functools import cached_property, lru_cache
from enum import Enum
from pathlib import Path
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Set, Tuple, Union

import riescue.lib.enums as RV
from riescue.lib.rand import RandNum
from riescue.dtest_framework.config.featmanager import gstage_active
from riescue.dtest_framework.parser import ParsedPageMapping, ParsedRandomAddress, PTE_SELECTORS, pte_key_name
from riescue.dtest_framework.page_maps import MapStage
from riescue.dtest_framework.lib.attr_region import NeedOwner
from riescue.riemap import resolve
from riescue.riemap.config import PagingParams
from riescue.riemap.builder import PageTableBuilder
from riescue.riemap.domains import DomainConflict, DomainPlan
from riescue.riemap.errors import RieMapError
from riescue.riemap.request import Choice, LEAF, AddrSpec, AttrDomain, DerivedFrom, Mapping, MemoryRegion, Need, OffsetFrom, Page, PTGPage, PTNode, Relation, SameAs, Space, Span, Stage, attrs_key
from riescue.riemap.result import AllocationResult

#: Every ``ParsedPageMapping`` PBMT knob. All default to None, so "not None" is exactly
#: "the test named it" -- what ``named_attrs`` used to answer.
_PBMT_PPM_FIELDS = tuple(f.name for f in dataclasses.fields(ParsedPageMapping) if f.name == "pbmt" or f.name.startswith("pbmt_"))


@dataclass
class SectionAddr:
    """A section side's address, threaded through contiguity layout symbolically.

    A section chain (``runtime`` + its pages, ``code`` + its pages, ...) is laid
    out by adding sizes to a running address. But RieMap -- not RiescueD -- chooses
    the actual base, so the running value is symbolic: ``OffsetFrom`` an anchor
    section by a byte ``offset``. Adding an int advances the offset, so the existing
    ``addr + size`` threading in ``handle_sections`` needs no change -- only the
    address *type* differs (int stays a pinned address; ``SectionAddr`` becomes an
    ``OffsetFrom`` relation)."""

    anchor: str
    offset: int = 0

    def __add__(self, n: int) -> "SectionAddr":
        return SectionAddr(self.anchor, self.offset + n)

    __radd__ = __add__


@dataclass
class _Placement:
    """How one side (VA or PA) of a section page is chosen: pinned, relative, or free."""

    exact: Optional[int] = None
    anchor: Optional[str] = None
    offset: int = 0


@dataclass
class SectionSpec:
    """One 4 KiB section page RiescueD declares -- allocated + mapped by RieMap.

    RiescueD's section layout (``add_section_handler``) emits one of these per
    page. ``phys``/``lin`` say how
    each side is placed (pinned to a fixed address, ``OffsetFrom`` an anchor section
    for contiguity, or freely chosen). ``skip_page_map`` pages get no translation (a
    bare physical address + a linker section whose VMA is its LMA) and so leave ``lin``
    empty -- only ``phys`` is placed; ``skip_linker`` pages get a
    translation but no linker section (page-table-only aliases). The remaining
    fields define attribute policy: ``iscode`` (executable leaf),
    ``always_super`` / ``always_user`` (the leaf U bit). ``gshadow_size`` reserves that many
    bytes of the default G space at an untranslated page's address (no mapping), so no
    guest GPA -- a linker VMA under bare VS -- lands on its VMA."""

    name: str
    phys_name: str
    size: int
    phys: _Placement
    lin: _Placement
    iscode: bool = False
    writable: bool = True
    always_super: bool = False
    always_user: bool = False
    skip_page_map: bool = False
    skip_linker: bool = False
    identity: bool = False
    gshadow_size: int = 0


# Sentinel space-name key (RiescueD-internal only) meaning "the engine's physical leaf
# domain" (``builder.phys``). Resolved to the real object once the builder exists.
_PHYS = "__phys"


# -- recipe-stage relations: RiescueD-side, string-id-keyed ----------------------
#
# A recipe relation mirrors one of riemap's :class:`SameAs` / :class:`OffsetFrom` /
# :class:`DerivedFrom`, but its ``target`` is a *recipe id string* (a forward
# reference to a page/address declared later in the test file), never a
# :class:`~riescue.riemap.request.Page`. RieMap only ever sees object references; the
# string id is RiescueD-internal bookkeeping and is converted to a real ``Page`` at
# the ``_materialize`` boundary. RieMap's ``Relation.target: Page`` is untouched.


@dataclass(frozen=True, eq=False)
class RecipeSameAs:
    """This recipe's address equals ``target``'s resolved address (``target`` a recipe id)."""

    target: str


@dataclass(frozen=True, eq=False)
class RecipeOffsetFrom:
    """This recipe's address equals ``target``'s resolved address plus ``delta``."""

    target: str
    delta: int = 0


@dataclass(frozen=True, eq=False)
class RecipeDerivedFrom:
    """``((target & and_mask) ^ not_mask) | or_mask`` of ``target``'s resolved address."""

    target: str
    and_mask: int = 0xFFFFFFFFFFFFFFFF
    or_mask: int = 0
    not_mask: int = 0
    random_mask: int = 0


RecipeRelation = Union[RecipeSameAs, RecipeOffsetFrom, RecipeDerivedFrom]


@dataclass(frozen=True, eq=False)
class RecipeAddrSpec:
    """A recipe-stage address spec: like :class:`AddrSpec`, but ``relation`` targets a recipe id.

    Converted to a real :class:`AddrSpec` (with a :class:`Page`-target relation) in
    :func:`_materialize`. Mirrors :class:`AddrSpec`'s fields so the conversion is a
    field-for-field copy plus the relation swap.
    """

    exact: Optional[int] = None
    and_mask: Optional[int] = None
    or_mask: Optional[int] = None
    bits: Optional[int] = None
    qualifiers: Set[RV.AddressQualifiers] = field(default_factory=set)
    region: Optional[MemoryRegion] = None
    relation: Optional[RecipeRelation] = None
    pinned: bool = False
    exclude: Optional[Tuple[Any, ...]] = None
    # Page-level, not AddrSpec: the page carrying them gets Page.needs / Page.span.
    needs: Optional[Dict[AttrDomain, Need]] = None
    span: Optional[Span] = None
    # The directive ``needs`` come from.
    owner: Optional[NeedOwner] = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "qualifiers", frozenset(self.qualifiers))
        if self.exclude is not None:
            object.__setattr__(self, "exclude", tuple(self.exclude))

    def to_addrspec(self, relation: Optional["Relation"]) -> AddrSpec:
        """Materialize into a real :class:`AddrSpec`, substituting the object-target relation."""
        return AddrSpec(
            exact=self.exact,
            and_mask=self.and_mask,
            or_mask=self.or_mask,
            bits=self.bits,
            qualifiers=set(self.qualifiers),
            region=self.region,
            relation=relation,
            pinned=self.pinned,
            exclude=None if self.exclude is None else tuple(self.exclude),
        )


# Base PTE attribute knobs carried straight through to the page request; the
# level/glevel expansions are recomputed by the builder's resolve layer.
_BASE_ATTRS = (*resolve.LEVEL_TYPES, "secure", "modify_pt")

# G-stage leaf/non-leaf forcing shorthand ({base}_{leaf|nonleaf}_g{leaf|nonleaf}).
# Carried through untouched; the builder's resolve layer materializes each into
# the concrete {base}_level{vs}_glevel{g} PTE key (skipping None-valued forms).
_GSTAGE_FORCING_ATTRS = tuple(resolve.GSTAGE_LEAF_NONLEAF_ATTRS)

# Single-/VS-stage per-level PTE forcing keys ({base}_level{n}).
_LEVEL_ATTRS = tuple(f"{base}_level{lvl}" for base in resolve.LEVEL_TYPES for lvl in resolve.LEVELS)


# -- recipes: RiescueD-owned, string-id-keyed intermediate description --------------
#
# A recipe's ``AddrSpec.relation`` may carry another recipe's *id* (a plain string) as
# its ``target`` rather than an object -- a forward reference that survives until
# materialization, since a recipe may reference one declared later in the test file.
# Real ``Page``/``Mapping`` objects always need an already-built target, so recipes are
# resolved into objects by :func:`_materialize` (a topological pass, ordered by
# readiness rather than by declaration order).


@dataclass
class _PageReq:
    """One page to map, fully described except for its not-yet-allocated addresses.

    ``attrs`` holds concrete attribute values (``v``, ``r``, level-specific
    forcing knobs, ...) as a neutral dict. The builder runs it through
    :mod:`riescue.riemap.resolve` to expand level-specific keys.
    ``gstage_vs_leaf_size`` / ``gstage_vs_nonleaf_size`` apply only to a page
    in a VS-stage space that walks a G-stage space.
    """

    page_id: str
    pagesize: RV.RiscvPageSizes
    attrs: Dict[str, Any] = field(default_factory=dict)
    # The subset of ``attrs``' g-stage forcing that the TEST actually asked for, expanded to the
    # same concrete ``{base}_level{vs}_glevel{g}`` keys. ``attrs`` cannot answer that question:
    # ``ParsedPageMapping`` hard-defaults the v/g/n/pbmt g-stage knobs (unlike the a/d/r/w/x/u
    # ones beside them, which are ``Optional[...] = None``), so every page carries all four
    # whether or not the test named them. Both feed the synthesized g-stage frame translations,
    # but differently: the full ``attrs`` is the DEFAULT matrix the walker seeds each from, while only a
    # real force belongs on a ``PTGPage``, because a PTGPage is a coloring-visible demand for a
    # frame of one's own (see :func:`_vs_gstage_pt_nodes`).
    gstage_forced_attrs: Dict[str, Any] = field(default_factory=dict)
    va: RecipeAddrSpec = field(default_factory=RecipeAddrSpec)
    pa: RecipeAddrSpec = field(default_factory=RecipeAddrSpec)
    gstage_vs_leaf_size: Optional[RV.RiscvPageSizes] = None
    gstage_vs_nonleaf_size: Optional[RV.RiscvPageSizes] = None
    gstage_vs_nonleaf_size_options: Tuple[RV.RiscvPageSizes, ...] = ()
    va_reserve_size: Optional[int] = None
    va_reserve_granule: Optional[int] = None
    pa_reserve_size: Optional[int] = None
    # modify_nonleaf_pt / modify_leaf_pt are PT-node-shape flags (not PTE bits), so they ride
    # here rather than in ``attrs``; modify_pt already rides in ``attrs`` (_BASE_ATTRS) for the
    # walker. Each says which g-stage walk the runtime rewrites a POINTER PTE in; exclusivity is
    # one G-stage level above that walk's leaf/frame geometry:
    # ``modify_nonleaf_pt`` the walk translating the frame holding this page's leaf VS-stage PTE,
    # ``modify_leaf_pt`` the walk translating this page's own GPA (the final g-stage walk).
    modify_nonleaf_pt: bool = False
    modify_leaf_pt: bool = False
    # Two-stage only. ``gpa`` is the GPA spec of a GPA owner; a relation target is a
    # page id (that page's GPA in the same G map) or an ``addr::`` window (its GPA window).
    # ``copy_of`` names the primary a same-page copy shares its GPA with; ``gpa_share`` is the
    # ``guest_phys_name`` every declarer of which shares one GPA.
    gpa: Optional[RecipeAddrSpec] = None
    # Bytes the owner's GPA reserves from its base, as ``pa_reserve_size`` does for its HPA: a
    # multi-page section's GPA window, so its pages' GPAs (and an alias section's) fall inside it.
    gpa_reserve_size: Optional[int] = None
    copy_of: Optional[str] = None
    gpa_share: Optional[str] = None
    # ``pma_*`` / ``pmp_*``: what each frame holding this page's PTEs needs, keyed
    # ``(level, None)`` (own walk), ``(None, glevel)`` (g-stage walk of its GPA, or the own
    # walk of a bare-VS page) or ``(level, glevel)`` (g-stage walk of its level-``level`` VS frame).
    pte_needs: Dict[Tuple[Optional[int], Optional[int]], "_FrameNeed"] = field(default_factory=dict)


@dataclass
class _AddrReq:
    """A bare address to allocate, with no page table (a ``;#random_addr`` directive)."""

    request_id: str
    addr_type: RV.AddressType = RV.AddressType.PHYSICAL
    size: int = 0x1000
    addr: RecipeAddrSpec = field(default_factory=RecipeAddrSpec)
    # Resolve an ``OffsetFrom`` against the anchor's VA rather than its PA. Set only for
    # the untranslated members of a mapped section block, whose layout the block's linear
    # cursor -- not its physical one -- defines. See :func:`_rewrite_pa_relation`.
    anchor_va: bool = False
    #: The G map a ``type=guest_physical`` address is drawn in (None: the physical / runtime-map domain).
    space_name: Optional[str] = None


@dataclass
class _BareAddrFacts:
    """Per-name page-mapping facts the bare ``addr::`` recipes need."""

    #: Bytes each name's window must own for its followers.
    window_need: Dict[str, int] = field(default_factory=dict)
    #: Widest ``modify_nonleaf_pt`` VS leaf-table span anchored at each lin_name.
    nonleaf_span: Dict[str, int] = field(default_factory=dict)
    #: Phys names a secure mapping roots at.
    secure_phys: Set[str] = field(default_factory=set)

    def widen(self, name: str, size: int) -> None:
        """Grow ``name``'s window need to at least ``size``."""
        if size > self.window_need.get(name, 0):
            self.window_need[name] = size


class _RoleKind(Enum):
    """What a synthesized page is: see :func:`_derived_label`."""

    FRAME = "frame"
    WINDOW = "window"
    DST = "dst"
    GPA = "gpa"
    ROOT = "root"  #: a pinned root frame; RieMap names the roots it binds itself


@dataclass(frozen=True)
class _DerivedRole:
    """What a page RiescueD synthesizes for another declaration is for, to name it in failures."""

    kind: _RoleKind
    owner: str  #: the owning request id, or the map name of a ROOT
    level: Optional[int] = None
    vs: bool = False  #: a frame of a VS-stage table
    backing: bool = False  #: the host-physical page backing the derived page


@dataclass
class _RawPageSpec:
    """A recipe for one materialized :class:`~riescue.riemap.request.Page`: which
    (RiescueD-named) space it lives in, its geometry, and its (possibly forward-
    referencing) address spec."""

    space_name: str
    pagesize: RV.RiscvPageSizes
    addr: RecipeAddrSpec
    reserve_size: Optional[int] = None
    reserve_granule: Optional[int] = None
    role: Optional[_DerivedRole] = None


@dataclass(frozen=True)
class _FrameNeed:
    """What one page-table frame needs from the attribute domains, and the directive asking."""

    needs: Dict[AttrDomain, Need]
    owner: NeedOwner


@dataclass
class _RawMapping:
    """A recipe for one materialized :class:`~riescue.riemap.request.Mapping`, by
    (not-yet-necessarily-built) page id."""

    src_id: str
    dst_id: str
    # Per-level forced PTE bits declared as pt_nodes so attr-aware coloring separates
    # conflicting siblings. Keyed by architectural level int (or the LEAF sentinel) in
    # the source's own stage; a PTNode's ``page``, when present, is a recipe page id
    # (resolved in _materialize).
    pt_nodes: Dict[Any, PTNode] = field(default_factory=dict)
    # PTNode frame page ids to pin (modify_pt / modify_nonleaf_pt exclusive PT nodes),
    # keyed by source-stage level (or the LEAF sentinel) -> recipe page id. Resolved to
    # Page objects in _materialize and folded into ``pt_nodes`` (so the level owns its
    # whole subtree, and -- for modify_pt -- a declared window addresses its frame).
    pt_node_frames: Dict[Any, str] = field(default_factory=dict)
    # The directive behind each node's ``needs``, keyed ``(pt_nodes key, PTGPage.pt_nodes key or None)``.
    need_owners: Dict[Tuple[Any, Any], NeedOwner] = field(default_factory=dict)


class _MappingList(List[_RawMapping]):
    """Recipe mappings in emission order, indexed by source id."""

    def __init__(self) -> None:
        super().__init__()
        self._by_src: Dict[str, _RawMapping] = {}

    def append(self, mapping: _RawMapping) -> None:
        super().append(mapping)
        self._by_src.setdefault(mapping.src_id, mapping)

    def by_src(self, src_id: str) -> _RawMapping:
        """The first mapping declared from ``src_id``."""
        return self._by_src[src_id]

    def find(self, src_id: str) -> Optional[_RawMapping]:
        return self._by_src.get(src_id)


@dataclass
class Translation:
    """Everything riemap needs to allocate + build, derived from a parsed test --
    the object-keyed read-back surface :func:`build_page_tables` returns alongside the
    :class:`~riescue.riemap.result.AllocationResult`.

    RieMap declarations carry no names of their own, so every map here is keyed by the
    declaration OBJECT the generator got back from the builder; the generator looks up
    its own symbol name from these maps rather than from a string id.
    """

    # Space -> the RiescueD map name it was declared for (runtime, G or user map).
    space_names: Dict[Space, str] = field(default_factory=dict)
    # Every page, PTNode and ``(space, g-level or None)`` root that declares needs -> the directive
    # asking; the keys ``AllocationResult.domain_regions`` lists as members.
    need_owners: Dict[Any, NeedOwner] = field(default_factory=dict)
    # VA/source Page -> (lin_name, phys_name) it stands for.
    page_names: Dict[Page, Tuple[str, str]] = field(default_factory=dict)
    # VA/source Page -> (map name it was built for, the parsed mapping it came from).
    page_source: Dict[Page, Tuple[str, ParsedPageMapping]] = field(default_factory=dict)
    # Bare (unmapped) Page -> the random_addr name it stands for, and its declared type
    # (a LINEAR bare address is sign-extended on read-back; PHYSICAL/GPA is not).
    addr_names: Dict[Page, str] = field(default_factory=dict)
    addr_types: Dict[Page, RV.AddressType] = field(default_factory=dict)
    # Section pages, in layout order: (spec, Page, is_page). ``is_page`` True means a
    # mapped page (address via ``address_of``); False means a bare skip_page_map
    # address (via ``address``). Read-back walks these in order to populate
    # ``random_addrs`` + ``pool.sections`` from the result.
    sections: List[Tuple["SectionSpec", Page, bool]] = field(default_factory=list)
    # Every materialized Page (mapped or bare, source or synthetic destination) whose
    # AddrSpec constrains it to a custom_region MemoryRegion.
    page_regions: Dict[Page, MemoryRegion] = field(default_factory=dict)
    # modify_pt PT-node read-back windows: the source (VA) Page a ``modify_pt`` mapping
    # was built from -> list of ``(level, window_va_page, frame_page)``. RiescueD walks
    # the source VA in its space, and for each level emits ``{lin}__pt_level{level}`` =
    # ``window_va + (pte_addr - frame_addr)`` (a writable VA aliasing that level's PTE
    # slot) plus ``{lin}__pt_level{level}__phys`` = the slot's backing HPA and, for a VS
    # map, ``{lin}__pt_level{level}__gpa`` = ``pte_addr``. The window is an ordinary
    # leaf mapping whose destination IS the pinned PT-node frame, so a runtime ld/sd
    # through it reads/writes the live page-table entry.
    pt_windows: Dict[Page, List[Tuple[int, Page, Page]]] = field(default_factory=dict)
    # Two-stage source Page (VS or bare-VS, incl. section pages) -> the Page holding its GPA
    # (the source itself under a bare VS-stage) and the Page holding its HPA. A single-stage
    # page is absent: ``address_of`` already gives its PA.
    page_gpa: Dict[Page, Page] = field(default_factory=dict)
    page_hpa: Dict[Page, Page] = field(default_factory=dict)


class PageTableRequestBuilder:
    """Build riemap recipes from a resolved parsed :class:`Pool`.

    The pool must already have been through pagesize resolution (RiescueD's
    ``randomize_pagesize`` fills ``final_pagesize`` / ``address_mask`` /
    ``phys_address_mask`` on each mapping). The translator does not run policy
    itself; it reads the resolved fields and emits constraints.
    """

    def __init__(self, pool, featmgr, rng=None):
        self.pool = pool
        self.featmgr = featmgr
        self.rng = rng
        self.pbmt_rng = RandNum(seed=rng.get_seed() ^ 0x50424D54) if rng is not None else None
        self.twostage = gstage_active(featmgr)
        self.virtualized = featmgr.env == RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED
        # ``addr::`` window id -> (and_mask, size) of its GPA window, for every window a GPA spec names.
        self.gpa_windows: Dict[str, Tuple[int, int]] = {}
        # Primary map of every section and of a mapping that names none.
        self.runtime_map = pool.runtime_map().name
        # VS map -> the G map it walks through (two-stage only).
        self.gmap_of: Dict[str, str] = {}
        # The HS satp mirror of the runtime map (two-stage only).
        self.hs_map: Optional[str] = None

        # -- built up by build() --
        self.spaces_by_name: Dict[str, Space] = {}
        self.regions_by_id: Dict[str, MemoryRegion] = {}
        self.regions: List[MemoryRegion] = []
        # Final declarations with needs (roots RiescueD declares itself) -> the directive asking,
        # and the same for a space's own root, keyed (space name, g-level or None).
        self.need_owners: Dict[Any, NeedOwner] = {}
        self.root_need_owners: Dict[Tuple[str, Optional[int]], NeedOwner] = {}
        # random_addr name -> the memory-map range name its custom_region= spec resolved to. A spec may
        # be a tag matching several ranges, so the choice is per address and has to be remembered.
        self._custom_region_choices: Dict[str, str] = {}
        self.reserved_spans: List[Tuple[RV.AddressType, int, int]] = []
        self.page_reqs_by_map: Dict[str, List[_PageReq]] = {}
        self.address_reqs: List[_AddrReq] = []
        # Unmapped G-space reservations over untranslated sections (SectionSpec.gshadow_size).
        self.gshadow_specs: Dict[str, "_RawPageSpec"] = {}
        # Page-request ids that are identity-mapped (VA == PA): identity sections. The
        # recipe -> Page conversion pins each one's destination ``SameAs`` it, which is
        # how the builder recognizes identity -- there is no identity flag on the request.
        self.identity_page_ids: set = set()
        # RiescueD-side naming, filled in as recipes are built; translated into the
        # object-keyed Translation once recipes are materialized into real Pages.
        self.names_by_id: Dict[str, Tuple[str, str]] = {}
        self.page_source_by_id: Dict[str, Tuple[str, ParsedPageMapping]] = {}
        self.addr_names_by_id: Dict[str, str] = {}
        self.addr_types_by_id: Dict[str, RV.AddressType] = {}
        # Section pages, in layout order: (spec, id, is_page).
        self.sections_raw: List[Tuple["SectionSpec", str, bool]] = []
        # Lazily-built classification of page-owned addr names (see _page_addr_domains):
        # name -> (domain, owner_page_id) where domain is "lin" or "phys" and owner_page_id
        # is the name's owning runtime-map page recipe id.
        self._page_addr_domain_cache: "Dict[str, Tuple[str, str]] | None" = None
        # Lazily-built page-id -> owning-map paging-mode / _PageReq maps, used to resolve a
        # page's PA/destination slot id at recipe-build time (mirrors build_page_tables).
        self._reqs_by_id_cache: "Dict[str, _PageReq] | None" = None
        self._mode_of_page_cache: "Dict[str, RV.RiscvPagingModes] | None" = None

    # -- top-level -----------------------------------------------------------

    def build(self) -> "PageTableRequestBuilder":
        """Produce the full recipe set for the parsed test (returns self for chaining).

        Covers paging config, VS/single + G-stage spaces
        (incl. private maps), page requests (fixed/free VA+PA, pagesize, g-stage
        page sizes, base attrs), aliases (SameAs on PA), bare address requests
        (fixed/free with masks/bits/secure/mmio qualifiers), and reserved spans.

        Also covers linked child pages (OffsetFrom on VA+PA -- a child sits at
        ``parent + offset`` in both spaces), derived random addresses -- buddies
        (OffsetFrom(+size)), fully-deterministic derivations (DerivedFrom), and
        partial-select derivations (DerivedFrom with ``random_mask`` -- selected bits
        pinned to the source, unselected bits drawn free) -- ``pma_*`` / ``pmp_*`` addresses
        (``Page.needs``: RieMap picks the region), and custom_region addresses -- both bare and *page* VA/PA (a
        fixed MemoryRegion per resolved memory-map range, named or tagged, the physical
        address/PA constrained ``in_region``). A linear custom_region stays a no-op (it
        constrains only physical draws).

        The paging-disabled VA==PA identity is deliberately *not* a per-request
        relation: it follows from ``paging_mode == DISABLE`` (generator sets
        ``phys_addr = lin_addr``), so the builder collapses each page's PA onto its
        VA under a paging-disabled configuration when it runs the solver.
        """
        self._build_spaces()
        self._build_custom_regions()
        self._build_page_requests()
        self._build_section_requests()
        self._build_address_requests()
        self._build_reserved_spans()
        self._resolve_gstage_forcing()
        return self

    # -- config --------------------------------------------------------------

    def _space_env(self) -> Dict[str, Any]:
        """Per-space paging environment copied off FeatMgr for each space.

        ``secure_pt_probability`` is gated on secure mode HERE, not in riemap: riemap owns
        the *allocation* policy (only the allocator can pick which memory pool an
        auto-allocated page-table frame comes from) and honors whatever probability it is
        handed, while "am I even in secure mode" is the consumer's own state. A consumer not
        in secure mode simply passes 0.
        """
        fm = self.featmgr
        return dict(
            priv_mode=fm.priv_mode,
            secure_pt_probability=fm.secure_pt_probability if fm.secure_mode else 0,
        )

    # -- spaces --------------------------------------------------------------

    def _map_names(self) -> List[str]:
        """Every first-stage (VS/single) map: the runtime map, then the rest by name."""
        return self.pool.first_stage_map_names()

    def _paging_mode_for_map(self, map_name: str) -> RV.RiscvPagingModes:
        return self.pool.get_page_map(map_name).paging_mode

    def _g_mode_for_map(self, map_name: str) -> RV.RiscvPagingModes:
        """Paging mode of the G map ``map_name`` walks through (``paging_g_mode`` when single-stage)."""
        gmap = self.gmap_of.get(map_name)
        return self._paging_mode_for_map(gmap) if gmap is not None else self.featmgr.paging_g_mode

    def _check_gpa_width(self, what: str, gpa: int, map_name: str) -> None:
        """Reject a fixed GPA wider than the input of the G map ``map_name`` walks through."""
        g_mode = self._g_mode_for_map(map_name)
        bits = resolve.gpa_draw_bits(g_mode)
        if gpa >> bits:
            raise ValueError(f"{what} fixes GPA 0x{gpa:x}, wider than the {bits}-bit GPA space of the {g_mode.name.lower()} G-stage")

    def _build_spaces(self) -> None:
        """Declare the mapping-engine spaces RiescueD needs.

        Every first-stage map is one VA space, ``Stage.VS`` when the test is two-stage (it
        walks into its bound G map) or ``Stage.SINGLE`` otherwise. When two-stage, every G map
        is a ``Stage.G`` space mapping GPAs to independently drawn HPAs: the VS tree's GPAs, or
        the guest's own addresses when the VS stage is bare (the guest walks hgatp directly).
        The engine's own physical
        leaf domain (``builder.phys``) is where single-stage / bare-VS PA/HPA pages live;
        RiescueD mints no leaf space of its own.
        """
        env = self._space_env()
        vs_stage = Stage.VS if self.twostage else Stage.SINGLE
        for map_name in self._map_names():
            info = self.pool.get_page_map(map_name)
            self.spaces_by_name[map_name] = Space(paging_mode=info.paging_mode, stage=vs_stage, **env)
            self.page_reqs_by_map[map_name] = []
            if self.twostage:
                assert info.gstage is not None, f"two-stage map {map_name} has no G map"
                self.gmap_of[map_name] = info.gstage
        if self.twostage:
            # Identity is declared per mapping (see _emit_page_mapping), not on the space.
            for info in self.pool.get_page_maps().values():
                if info.stage is MapStage.G:
                    self.spaces_by_name[info.name] = Space(paging_mode=info.paging_mode, stage=Stage.G, **env)
                    self.page_reqs_by_map[info.name] = []
            hs = self.pool.hs_map()
            if hs is not None:
                # Under a bare VS stage a U-mode guest must not force u=1 on the HS tree.
                hs_env = env if self._paging_mode_for_map(self.runtime_map) != RV.RiscvPagingModes.DISABLE else dict(env, priv_mode=RV.RiscvPrivileges.SUPER)
                self.spaces_by_name[hs.name] = Space(paging_mode=hs.paging_mode, stage=Stage.SINGLE, **hs_env)
                self.hs_map = hs.name

    # -- Attribute regions ---------------------------------------------------

    @staticmethod
    def _need_owner(parsed: ParsedRandomAddress) -> NeedOwner:
        return NeedOwner(name=parsed.name, source=f";#random_addr({parsed.name})", addr=parsed.name)

    def _member_spec(self, parsed: ParsedRandomAddress) -> RecipeAddrSpec:
        """Spec of an address RieMap places inside the region its needs resolve to, aligned as its ``and_mask`` asks."""
        mask = parsed.and_mask
        align = (mask & -mask) if mask else 1
        qualifiers = {RV.AddressQualifiers.ADDRESS_MMIO} if parsed.io else set()
        return RecipeAddrSpec(and_mask=~(align - 1) & 0xFFFFFFFFFFFFFFFF, bits=parsed.addr_bits, qualifiers=qualifiers, needs=parsed.needs, owner=self._need_owner(parsed))

    def _need_spec(self, name: str) -> Optional[RecipeAddrSpec]:
        """Spec of the ``pma_*`` / ``pmp_*`` address ``name`` without an exact size, else None."""
        if not self.pool.parsed_random_addr_exists(addr_name=name):
            return None
        parsed = self.pool.get_parsed_addr(name)
        if not parsed.needs or self._is_exact(parsed):
            return None
        return self._member_spec(parsed)

    @staticmethod
    def _is_exact(parsed: ParsedRandomAddress) -> bool:
        return any(need.exact_size is not None for need in parsed.needs.values())

    def _needs_spec(self, parsed: ParsedRandomAddress, pagesize: int = 0x1000, lin: Optional[ParsedRandomAddress] = None, shared: int = 0x1000) -> RecipeAddrSpec:
        """PA spec of an exact-size address: a page-aligned draw whose ``span`` lies in the region of every need.

        The address's ``and_mask`` / ``or_mask`` constrain the span's start; the page draw (``pagesize``)
        takes their bits at and above it. The span offset also lands in ``lin``'s VA, so ``lin``'s mask
        bits below ``shared`` (the bytes VA and PA offsets agree on) constrain it too, and ``lin``'s
        ``size`` bytes from the VA stay in the page. A default
        ``and_mask`` aligns the span naturally (at most 4 KiB).
        """
        full = 0xFFFFFFFFFFFFFFFF
        and_mask = parsed.and_mask if parsed.and_mask is not None else full
        or_mask = parsed.or_mask or 0
        page_and, page_or = and_mask | (pagesize - 1), or_mask & ~(pagesize - 1)
        extent = None
        if lin is not None:
            # lin's size from the moved VA stays in the page (a lin wider than it pins the offset to 0)
            extent = min(lin.size, shared)
            lin_and = lin.and_mask if lin.and_mask is not None else full
            lin_or = lin.or_mask or 0
            and_mask &= lin_and | ~(shared - 1) & full
            or_mask |= lin_or & (shared - 1)
        align = min(1 << max(parsed.size - 1, 0).bit_length(), 0x1000) if and_mask == full else 1
        qualifiers = {RV.AddressQualifiers.ADDRESS_MMIO} if parsed.io else set()
        return RecipeAddrSpec(
            and_mask=page_and,
            or_mask=page_or,
            bits=parsed.addr_bits if parsed.addr_bits is not None else self._default_addr_bits(True),
            qualifiers=qualifiers,
            needs=parsed.needs,
            owner=self._need_owner(parsed),
            span=Span(size=parsed.size, align=align, and_mask=None if and_mask == full else and_mask, or_mask=or_mask, extent=extent),
        )

    def _mapped_needs_spec(self, lin_name: str, phys_name: str, ppm: ParsedPageMapping) -> RecipeAddrSpec:
        """:meth:`_needs_spec` of a mapped page: the span offset also moves ``lin_name``'s VA."""
        leaf = RV.RiscvPageSizes.memory(ppm.final_pagesize or RV.RiscvPageSizes.S4KB)
        gleaf = RV.RiscvPageSizes.memory(ppm.gstage_vs_leaf_final_pagesize) if self.twostage and ppm.gstage_vs_leaf_final_pagesize else leaf
        shared = min(leaf, gleaf)
        lin = self.pool.get_parsed_addr(lin_name) if self.pool.parsed_random_addr_exists(addr_name=lin_name) else None
        if lin is not None and (lin.or_mask or 0) & (leaf - 1) & ~(shared - 1):
            raise ValueError(f"random_addr {lin_name}: or_mask=0x{lin.or_mask:x} sets bits between the 0x{shared:x} bytes {phys_name}'s span offset moves and its 0x{leaf:x} page")
        return self._needs_spec(self.pool.get_parsed_addr(phys_name), max(leaf, gleaf), lin, shared)

    def _build_custom_regions(self) -> None:
        """One fixed tagged MemoryRegion per memory-map range a ``custom_region`` resolves to.

        A physical ``;#random_addr(custom_region=spec)`` is drawn from a memory-map range at
        a pinned base; express that as a fixed :class:`MemoryRegion` the address then
        constrains itself ``in_region`` (the generator's ``custom_region`` constraint).

        ``spec`` is a range name or a tag (:meth:`Memory.resolve_custom_region`). A tag matching
        several ranges is resolved per address, so a handful of addresses naming the same tag
        spread across the matching windows instead of piling into one. The resolved *range* keys
        the region, so two addresses landing on the same range share one MemoryRegion -- declaring
        a second region over the same span would make the two reservations fight."""
        memory = self.featmgr.memory
        for name, parsed in self.pool.get_parsed_addrs().items():
            spec = parsed.custom_region
            if spec is None or parsed.fixed_addr is not None or parsed.derive_from is not None:
                continue
            if self._addr_type(parsed) != RV.AddressType.PHYSICAL:
                continue  # custom_region only constrains physical draws (generator handle_random_addr)
            matches = memory.resolve_custom_region(spec)
            if not matches:
                names, tags = memory.custom_region_choices()
                raise ValueError(f"random_addr {name!r}: custom_region {spec!r} is not a memory-map range name or tag. Defined names: {names}. Defined tags: {tags}")
            chosen = matches[0] if len(matches) == 1 or self.rng is None else self.rng.random_entry_in(list(matches))
            self._custom_region_choices[name] = chosen.name
            region_id = self._custom_region_id(chosen.name)
            if region_id in self.regions_by_id:
                continue  # another address already declared this range's region
            region = MemoryRegion(
                size=chosen.size,
                align=0x1000,
                base=chosen.start,
                qualifiers={memory.address_qualifier_of(chosen)},
            )
            self.regions_by_id[region_id] = region
            self.regions.append(region)

    def _custom_region_of(self, addr_name: str) -> str:
        """The region id the named address' ``custom_region`` resolved to in :meth:`_build_custom_regions`."""
        return self._custom_region_id(self._custom_region_choices[addr_name])

    @staticmethod
    def _custom_region_id(region_name: str) -> str:
        return f"custom::{region_name}"

    # -- section pages -------------------------------------------------------

    def _build_section_requests(self) -> None:
        """Turn RiescueD's section layout (``pool.section_specs``) into recipes.

        Each section page is one page recipe (joining the same emission machinery as
        an ordinary page mapping). A mapped page joins every VS/single map (runtime-map
        primary + a SameAs copy per other map; each page's GPA and G leaf are emitted with
        its VS mapping, so sections are not added to the G map). A ``skip_page_map`` page
        (M-mode runtime/CSR pages) needs no translation -- it becomes a bare page
        recipe in the physical domain (a linker section only, no leaf PTE).
        Contiguity is expressed as ``OffsetFrom`` an anchor section; a fixed address
        (``reset_pc``, MMIO) is ``exact``; everything else is a free draw."""
        specs = list(self.pool.section_specs)
        if not specs:
            return
        by_name = {s.name: s for s in specs}
        maps = self._map_names()
        # A page_mapping fixing both the physical page and the GPA of a fixed MMIO section
        # (``--map_imsic_pages`` / ``--map_aclint_pages``) maps the same VA, so the section
        # takes that GPA too.
        fixed_gpas = {
            int(ppm.phys_addr, 0) & ~0xFFF: ppm.guest_phys_addr & ~0xFFF
            for ppm in self.pool.get_parsed_page_mappings().values()
            if ppm.guest_phys_addr is not None and ppm.phys_addr_specified and not ppm.lin_addr_specified and ppm.lin_addr_link is None
        }

        def anchor_id(section_name: str) -> str:
            anchor = by_name.get(section_name)
            if anchor is not None and anchor.skip_page_map:
                return f"secaddr::{section_name}"
            return f"sec::{section_name}::{self.runtime_map}"

        def side_spec(pl: "_Placement", dram: bool) -> RecipeAddrSpec:
            if pl.exact is not None:
                return RecipeAddrSpec(exact=pl.exact)
            if pl.anchor is not None:
                return RecipeAddrSpec(relation=RecipeOffsetFrom(anchor_id(pl.anchor), pl.offset))
            return RecipeAddrSpec(qualifiers={RV.AddressQualifiers.ADDRESS_DRAM} if dram else set())

        for spec in specs:
            attrs = self._section_attrs(spec)
            if spec.skip_page_map:
                req_id = f"secaddr::{spec.name}"
                # An untranslated section chained off a *mapped* anchor is a member of that
                # anchor's section block (the .code block's M-mode code / CSR pages). The block
                # is laid out by its linear cursor, and an untranslated section's linker VMA is
                # its LMA -- so its address has to follow the anchor's VA. Following the
                # anchor's PA instead would split the block across two address regimes and put
                # its members out of reach of each other's PC-relative calls.
                anchor = by_name.get(spec.phys.anchor) if spec.phys.anchor is not None else None
                anchor_va = spec.phys.anchor is not None and (anchor is None or not anchor.skip_page_map)
                self.address_reqs.append(_AddrReq(request_id=req_id, addr_type=RV.AddressType.PHYSICAL, size=spec.size, addr=side_spec(spec.phys, dram=True), anchor_va=anchor_va))
                self.sections_raw.append((spec, req_id, False))
                if spec.gshadow_size:
                    self._add_gshadow(req_id, spec)
                continue
            primary_id = f"sec::{spec.name}::{self.runtime_map}"
            pa = side_spec(spec.phys, dram=True)
            # A section's declared size can exceed one page: a multi-page anchor owns a
            # whole contiguous region (e.g. link_text = 512 pages) that its OffsetFrom
            # followers land inside. Reserve that full span up-front so no unrelated free
            # draw can slip into the region before the followers force-place into it.
            reserve = spec.size if spec.size > RV.RiscvPageSizes.memory(RV.RiscvPageSizes.S4KB) else None
            if spec.identity and self.twostage and spec.phys.exact is not None and self._paging_mode_for_map(self.runtime_map) == RV.RiscvPagingModes.DISABLE:
                # Under a bare VS-stage the fixed address is the section's GPA too.
                self._check_gpa_width(f"section {spec.name}", spec.phys.exact, self.runtime_map)
            if spec.identity:
                # Identity map (VA == PA): give the page only its physical spec and record
                # it as identity. The recipe -> Page conversion pins its destination
                # ``SameAs`` it, so the builder draws the value once physically and ties
                # the VA to it. Do NOT also set va -- two specs for one identity would
                # over-constrain it (and a physical-qualified free spec cannot be satisfied
                # on the linear side).
                primary = _PageReq(page_id=primary_id, pagesize=RV.RiscvPageSizes.S4KB, attrs=attrs, pa=pa, pa_reserve_size=reserve)
                self.identity_page_ids.add(primary_id)
            else:
                va = side_spec(spec.lin, dram=False)
                primary = _PageReq(page_id=primary_id, pagesize=RV.RiscvPageSizes.S4KB, attrs=attrs, va=va, pa=pa, va_reserve_size=reserve, pa_reserve_size=reserve)
            if self.twostage:
                # Contiguous in GPA with a mapped anchor, as in VA/PA; anything else draws freely.
                anchor = spec.phys.anchor
                mapped_anchor = anchor is not None and not spec.identity and not (anchor in by_name and by_name[anchor].skip_page_map)
                if mapped_anchor:
                    primary.gpa = RecipeAddrSpec(relation=RecipeOffsetFrom(anchor_id(anchor), spec.phys.offset))
                elif spec.identity and spec.phys.exact is not None and spec.phys.exact & ~0xFFF in fixed_gpas:
                    primary.gpa = RecipeAddrSpec(exact=fixed_gpas[spec.phys.exact & ~0xFFF])
                else:
                    primary.gpa = RecipeAddrSpec()
                primary.gpa_reserve_size = reserve
            self.page_reqs_by_map.setdefault(self.runtime_map, []).append(primary)
            self.names_by_id[primary_id] = (spec.name, spec.phys_name)
            self.sections_raw.append((spec, primary_id, True))
            for map_name in maps:
                if map_name == self.runtime_map:
                    continue
                copy_id = f"sec::{spec.name}::{map_name}"
                copy = _PageReq(
                    page_id=copy_id,
                    pagesize=RV.RiscvPageSizes.S4KB,
                    attrs=attrs,
                    va=RecipeAddrSpec(relation=RecipeSameAs(primary_id)),
                    pa=RecipeAddrSpec(relation=RecipeSameAs(primary_id)),
                    copy_of=primary_id,
                )
                self.page_reqs_by_map.setdefault(map_name, []).append(copy)
                self.names_by_id[copy_id] = (spec.name, spec.phys_name)

    def _add_gshadow(self, req_id: str, spec: "SectionSpec") -> None:
        """Reserve the default G space over an untranslated section's page-aligned span."""
        page = RV.RiscvPageSizes.memory(RV.RiscvPageSizes.S4KB)
        if spec.phys.exact is not None:
            start = spec.phys.exact & ~(page - 1)
            addr = RecipeAddrSpec(exact=start)
            end = spec.phys.exact + spec.gshadow_size
        else:
            # A free or relative draw of a page-sized section is page-aligned.
            addr = RecipeAddrSpec(relation=RecipeSameAs(req_id))
            start, end = 0, spec.gshadow_size
        size = (end - start + page - 1) & ~(page - 1)
        self.gshadow_specs[f"gshadow::{spec.name}"] = _RawPageSpec(space_name=self.gmap_of[self.runtime_map], pagesize=RV.RiscvPageSizes.S4KB, addr=addr, reserve_size=size)

    def _section_attrs(self, spec: "SectionSpec") -> Dict[str, object]:
        """The PTE attributes a section leaf needs.

        Sections are always-accessed OS/test infrastructure, so their leaves are
        pre-marked accessed+dirty (a=d=1) -- without hardware A/D update an a=0 leaf
        faults on first touch. ``iscode`` marks the leaf executable; the leaf U bit
        follows privilege / ``always_super`` / ``always_user``. r/w come from the
        builder's page defaults."""
        attrs: Dict[str, object] = {"a": 1, "d": 1}
        if spec.iscode:
            attrs["x_level0"] = 1
            if self.twostage:
                for lvl in range(5):
                    attrs[f"x_level{lvl}_glevel0"] = 1
        if not spec.writable:
            attrs["w_level0"] = 0
            if self.twostage:
                for lvl in range(5):
                    attrs[f"w_level{lvl}_glevel0"] = 0
        if self.featmgr.paging_mode != RV.RiscvPagingModes.DISABLE:
            attrs["u_level0"] = 0
        if (not spec.always_super and self.featmgr.priv_mode == RV.RiscvPrivileges.USER) or spec.always_user:
            attrs["u_level0"] = 1
        return attrs

    # -- page requests -------------------------------------------------------

    def _build_page_requests(self) -> None:
        for (lin_name, _key_map), ppm in self.pool.get_parsed_page_mappings().items():
            # The generator maps one page (one VA/PA) into the runtime map plus each map named
            # in page_maps=[...]. The runtime-map copy is the primary that actually chooses
            # the address; every other map holds a copy pinned to it via SameAs, so a
            # shared page has one address across all its page tables.
            maps = self._maps_for_mapping(ppm)
            for index, map_name in enumerate(maps):
                primary = index == 0
                request = self._page_request(lin_name, map_name, ppm) if primary else self._shared_page_request(lin_name, map_name, maps[0], ppm)
                self.page_reqs_by_map.setdefault(map_name, []).append(request)
                # Publish ppm.lin_name so private-map suffixes (name.map) survive into equates;
                # the dict key is the bare name (see Pool.add_parsed_page_mapping).
                pub_lin = ppm.lin_name
                self.names_by_id[request.page_id] = (pub_lin, self._phys_name(pub_lin, ppm))
                self.page_source_by_id[request.page_id] = (map_name, ppm)

    def _shared_page_request(self, lin_name: str, map_name: str, primary_map: str, ppm: ParsedPageMapping) -> _PageReq:
        """A copy of a page in a non-primary map: same VA, PA and GPA as the primary copy."""
        primary_id = self._page_id(lin_name, primary_map)
        req = self._make_page_request(
            page_id=self._page_id(lin_name, map_name),
            map_name=map_name,
            ppm=ppm,
            va=RecipeAddrSpec(relation=RecipeSameAs(primary_id)),
            pa=RecipeAddrSpec(relation=RecipeSameAs(primary_id)),
        )
        req.copy_of = primary_id
        return req

    def _maps_for_mapping(self, ppm: ParsedPageMapping) -> List[str]:
        return self.pool.maps_for_mapping(ppm, self.featmgr.private_maps)

    def _page_request(self, lin_name: str, map_name: str, ppm: ParsedPageMapping) -> _PageReq:
        self._check_handle_types(lin_name, ppm)
        va = self._va_spec(lin_name, ppm)
        pa = self._pa_spec(lin_name, map_name, ppm)
        gpa_ref = self._guest_phys_ref_spec(ppm)
        if gpa_ref is not None and self.virtualized:
            # The GPA is the VA under a bare VS-stage and the HPA under a bare G-stage; that handle takes the reference.
            if self.twostage and self._paging_mode_for_map(map_name) == RV.RiscvPagingModes.DISABLE:
                if self._lin_side_declared(lin_name, ppm):
                    raise ValueError(
                        f"page_mapping {ppm.lin_name}: under a bare VS-stage its GPA is its VA, so guest_phys_name={ppm.guest_phys_name} and lin_name/lin_addr cannot both name an address"
                    )
                self._check_guest_phys_ref_gmap(ppm, self.gmap_of[map_name])
                va = gpa_ref
            elif not self.twostage:
                if self._phys_side_declared(lin_name, ppm):
                    raise ValueError(
                        f"page_mapping {ppm.lin_name}: under a bare G-stage its GPA is its HPA, so guest_phys_name={ppm.guest_phys_name} and phys_name/phys_addr cannot both name an address"
                    )
                pa = gpa_ref
        req = self._make_page_request(
            page_id=self._page_id(lin_name, map_name),
            map_name=map_name,
            ppm=ppm,
            va=va,
            pa=pa,
        )
        if self.twostage:
            req.gpa = self._gpa_spec(lin_name, ppm)
            fixed = req.gpa.exact if self._paging_mode_for_map(map_name) != RV.RiscvPagingModes.DISABLE else va.exact
            if fixed is not None:
                # A bare-VS page's GPA is its VA.
                self._check_gpa_width(f"page_mapping {ppm.lin_name}", fixed, map_name)
        return req

    def _gpa_spec(self, lin_name: str, ppm: ParsedPageMapping) -> RecipeAddrSpec:
        """A page's GPA: ``guest_phys_addr``, else contiguous with its phys window, else a free draw aligned like its phys.

        An alias draws its own GPA (the G-stage maps it onto the shared HPA). Qualifiers stay on the HPA.
        """
        gpa_ref = self._guest_phys_ref_spec(ppm)
        if gpa_ref is not None:
            if ppm.guest_phys_addr is not None:
                raise ValueError(f"page_mapping {ppm.lin_name}: guest_phys_addr and guest_phys_name={ppm.guest_phys_name} both fix its GPA")
            return gpa_ref
        if ppm.guest_phys_addr is not None:
            return RecipeAddrSpec(exact=self._align_down_to_final_pagesize(ppm.guest_phys_addr, ppm))
        phys_name = self._phys_name(lin_name, ppm)
        if ppm.lin_addr_link is not None:
            # A linked child follows its VA family's base page, so an alias block stays contiguous in its own GPAs.
            parent, offset = ppm.lin_addr_link
            entry = self._page_addr_domains().get(parent)
            if entry is not None and entry[0] == "lin":
                return RecipeAddrSpec(relation=RecipeOffsetFrom(entry[1], offset))
        if not ppm.alias:
            if ppm.phys_addr_link is not None:
                parent, offset = ppm.phys_addr_link
                return RecipeAddrSpec(relation=RecipeOffsetFrom(self._gpa_window(parent), offset))
            if not ppm.phys_addr_specified and self.pool.parsed_random_addr_exists(addr_name=phys_name):
                if not self._addr_is_region_constrained(self.pool.get_parsed_addr(phys_name)):
                    return RecipeAddrSpec(relation=RecipeSameAs(self._gpa_window(phys_name)))
        return RecipeAddrSpec(and_mask=self._folded_mask(ppm.phys_address_mask, phys_name))

    def _guest_phys_ref(self, ppm: ParsedPageMapping) -> "Optional[Tuple[str, int, bool]]":
        """The ``type=guest_physical`` ``;#random_addr`` ``guest_phys_name`` names: (name, offset, is_offset).

        Resolved like ``phys_name``: a declared guest_physical address (or ``name+offset`` into one)
        is referenced; ``&random`` and an undeclared name are drawn by the page (an undeclared name
        shared by several mappings is one GPA). A private-map copy references the bare name."""
        if ppm.guest_phys_addr_link is not None:
            name, offset = ppm.guest_phys_addr_link
            is_offset = True
        else:
            name = self.pool.split_name_map(ppm.guest_phys_name)[0] or ppm.guest_phys_name
            offset, is_offset = 0, False
        if not name or name == "&random" or not self.pool.parsed_random_addr_exists(addr_name=name):
            return None
        if self._addr_type(self.pool.get_parsed_addr(name)) != RV.AddressType.GUEST_PHYSICAL:
            raise ValueError(f"page_mapping {ppm.lin_name}: guest_phys_name={ppm.guest_phys_name} names a random_addr that is not type=guest_physical")
        return name, offset, is_offset

    def _guest_phys_ref_spec(self, ppm: ParsedPageMapping) -> Optional[RecipeAddrSpec]:
        ref = self._guest_phys_ref(ppm)
        if ref is None:
            return None
        name, offset, is_offset = ref
        rel = RecipeOffsetFrom(f"addr::{name}", offset) if is_offset else RecipeSameAs(f"addr::{name}")
        return RecipeAddrSpec(relation=rel)

    def _check_guest_phys_ref_gmap(self, ppm: ParsedPageMapping, gmap: str) -> None:
        ref = self._guest_phys_ref(ppm)
        if ref is None:
            return
        home = self._guest_phys_gmap(ref[0], self.pool.get_parsed_addr(ref[0]))
        if home != gmap:
            raise ValueError(f"page_mapping {ppm.lin_name}: guest_phys_name={ppm.guest_phys_name} is a GPA of G map {home}, but the page's GPA is in {gmap}")

    def _check_handle_types(self, lin_name: str, ppm: ParsedPageMapping) -> None:
        """lin_name / phys_name must not name a ``type=guest_physical`` address."""
        lin = ppm.lin_addr_link[0] if ppm.lin_addr_link is not None else lin_name
        phys = ppm.phys_addr_link[0] if ppm.phys_addr_link is not None else self._phys_name(lin_name, ppm)
        for key, name in (("lin_name", lin), ("phys_name", phys)):
            if self.pool.parsed_random_addr_exists(addr_name=name) and self._addr_type(self.pool.get_parsed_addr(name)) == RV.AddressType.GUEST_PHYSICAL:
                raise ValueError(f"page_mapping {ppm.lin_name}: {key}={name} names a type=guest_physical random_addr; use guest_phys_name")

    def _lin_side_declared(self, lin_name: str, ppm: ParsedPageMapping) -> bool:
        return ppm.lin_addr_specified or ppm.lin_addr_link is not None or self.pool.parsed_random_addr_exists(addr_name=lin_name)

    def _phys_side_declared(self, lin_name: str, ppm: ParsedPageMapping) -> bool:
        phys_name = self._phys_name(lin_name, ppm)
        return ppm.phys_addr_specified or ppm.phys_addr_link is not None or ppm.alias or self.pool.parsed_random_addr_exists(addr_name=phys_name)

    def _gpa_window(self, name: str) -> str:
        """Record the GPA window of bare phys ``addr::{name}`` and return its id."""
        window_id = f"addr::{name}"
        parsed = self.pool.get_parsed_addr(name)
        self.gpa_windows[window_id] = (parsed.and_mask, self._bare_window_size(name, parsed))
        return window_id

    def _phys_name(self, lin_name: str, ppm: ParsedPageMapping) -> str:
        """The name the page's physical address is known by.

        A ``phys_name=&random`` mapping resolves to ``__auto_phys_<lin_name>`` (the
        generator's auto-naming); a declared or fixed phys keeps its name (a fixed
        phys already encodes its address in ``__auto_phys_0x...``).

        Under ``--private_maps`` the generator appends ``.<map>`` to ``phys_name`` for
        uniqueness. Named phys (and ``phys+offset``) must still resolve to the bare
        ``;#random_addr`` so SameAs / OffsetFrom stay contiguous across the window.
        ``&random.<map>`` stays as-is so each private map keeps an independent free draw.
        """
        if ppm.phys_name == "&random":
            return "__auto_phys_" + lin_name
        name_map = self.pool.split_name_map(ppm.phys_name)
        if name_map[0] != "":
            if name_map[0] == "&random":
                return ppm.phys_name
            return name_map[0]
        return ppm.phys_name

    def _make_page_request(self, page_id: str, map_name: str, ppm: ParsedPageMapping, va: RecipeAddrSpec, pa: RecipeAddrSpec) -> _PageReq:
        pagesize = ppm.final_pagesize if ppm.final_pagesize else RV.RiscvPageSizes.S4KB
        gleaf = ppm.gstage_vs_leaf_final_pagesize
        gnonleaf = ppm.gstage_vs_nonleaf_final_pagesize

        # Bare ``addr::`` recipes own the ``;#random_addr`` window. A page that
        # ``SameAs`` that recipe must not also reserve the same span (exact overlap
        # of two BACKING claims). An ``OffsetFrom`` leaf reserves only its pagesize
        # footprint inside the window (contained share).
        def _bare_target(spec: RecipeAddrSpec):
            rel = spec.relation
            if isinstance(rel, (RecipeSameAs, RecipeOffsetFrom)) and rel.target.startswith("addr::"):
                return rel
            return None

        leaf_bytes = RV.RiscvPageSizes.memory(pagesize)
        nonleaf_span = self._modify_nonleaf_vs_span(ppm, pagesize) or 0
        va_rel = _bare_target(va)
        if isinstance(va_rel, RecipeSameAs):
            # Bare owns the window; keep only modify_nonleaf isolation on the page.
            va_reserve_size = nonleaf_span or None
        elif isinstance(va_rel, RecipeOffsetFrom):
            va_reserve_size = max(leaf_bytes, nonleaf_span)
        else:
            va_window = self._reserve_size(ppm.lin_name, ppm.address_size)
            va_reserve_size = max(leaf_bytes, va_window or 0, nonleaf_span)

        pa_rel = _bare_target(pa)
        if isinstance(pa_rel, RecipeSameAs):
            pa_reserve = None
        elif isinstance(pa_rel, RecipeOffsetFrom):
            pa_reserve = leaf_bytes
        else:
            pa_reserve = self._phys_reserve_size(ppm, pagesize, gleaf)
        return _PageReq(
            page_id=page_id,
            pagesize=pagesize,
            attrs=self._attrs(ppm),
            gstage_forced_attrs=self._gstage_forced_attrs(ppm),
            va=va,
            pa=pa,
            gstage_vs_leaf_size=gleaf if self.twostage else None,
            gstage_vs_nonleaf_size=gnonleaf if self.twostage else None,
            gstage_vs_nonleaf_size_options=self._gstage_nonleaf_size_options(ppm, gnonleaf, self._g_mode_for_map(map_name)) if self.twostage and gnonleaf is not None else (),
            # Reservation bytes are authoritative constraints riemap honors verbatim (the
            # engine derives bit widths / alignment). The VA reserves its whole pagesize,
            # widened by a declared window or the VS leaf-node isolation required by
            # modify_nonleaf_pt. modify_pt's stronger full-walk ownership is a separate
            # aligned containing-span granule, so it does not change the ordinary footprint.
            # SameAs(addr::) leaves reserve_size unset so the bare recipe alone claims
            # the window.
            va_reserve_size=va_reserve_size,
            va_reserve_granule=self._modify_pt_granule(ppm),
            pa_reserve_size=pa_reserve,
            modify_nonleaf_pt=bool(ppm.modify_nonleaf_pt),
            modify_leaf_pt=bool(ppm.modify_leaf_pt),
            gpa_share=self._gpa_share(ppm) if self.twostage else None,
            pte_needs=self._pte_needs(ppm, map_name, pagesize, gleaf, gnonleaf),
        )

    def _gpa_share(self, ppm: ParsedPageMapping) -> Optional[str]:
        """The ``guest_phys_name`` shared by every page declaring it (see :meth:`Pool.shared_guest_phys_name`)."""
        return self.pool.shared_guest_phys_name(ppm.guest_phys_name, ppm.phys_name) or None

    def _pte_needs(
        self,
        ppm: ParsedPageMapping,
        map_name: str,
        pagesize: RV.RiscvPageSizes,
        gleaf: Optional[RV.RiscvPageSizes],
        gnonleaf: Optional[RV.RiscvPageSizes],
    ) -> Dict[Tuple[Optional[int], Optional[int]], _FrameNeed]:
        """The ``pma_*`` / ``pmp_*`` frames of this page's walk in ``map_name``: frame -> its needs, sized to the frame."""
        if not ppm.pte_needs:
            return {}
        g_mode = self._g_mode_for_map(map_name) if self.twostage else RV.RiscvPagingModes.DISABLE
        frames, _selectors = pte_pma_frames(self._paging_mode_for_map(map_name), g_mode, pagesize, gleaf, gnonleaf)
        # A frame this map's walk lacks is skipped (the generator warned if no map's walk has it).
        out = {}
        for key, needs in ppm.pte_needs.items():
            if key in frames:
                name = pte_key_name(key)
                sized = {domain: dataclasses.replace(need, size=RV.RiscvPageSizes.memory(frames[key])) for domain, need in needs.items()}
                out[key] = _FrameNeed(sized, NeedOwner(name=f"pte_{ppm.lin_name}_{name}", source=f";#page_mapping({ppm.lin_name})", frame=name))
        return out

    def _gstage_nonleaf_size_options(self, ppm: ParsedPageMapping, preferred: RV.RiscvPageSizes, g_mode: RV.RiscvPagingModes) -> Tuple[RV.RiscvPageSizes, ...]:
        """Allowed non-leaf frame geometries in the bound G map's ``g_mode``, with the seeded draw first."""
        if self.featmgr.all_4kb_pages:
            return (preferred,)
        if ppm.gstage_vs_nonleaf_pagesizes:
            allowed = [RV.RiscvPageSizes.str_to_enum(value) for value in ppm.gstage_vs_nonleaf_pagesizes]
        else:
            allowed = list(RV.RiscvPagingModes.supported_pagesizes(g_mode))
            root_level = RV.RiscvPagingModes.max_levels(g_mode) - 1
            allowed = [size for size in allowed if size == preferred or RV.RiscvPageSizes.pt_leaf_level(size) != root_level]
            # Keep a test-named pointer force off the g-stage root (see generator.pick_pagesize).
            if any(key.endswith("_gnonleaf") for key in self._gstage_forced_attrs(ppm)):
                allowed = [size for size in allowed if size == preferred or RV.RiscvPageSizes.pt_leaf_level(size) + 1 != root_level]
        ordered = [preferred]
        ordered.extend(size for size in allowed if size != preferred)
        return tuple(ordered)

    def _phys_reserve_size(self, ppm: ParsedPageMapping, pagesize: RV.RiscvPageSizes, gleaf: "RV.RiscvPageSizes | None") -> int:
        """Physical bytes a mapped page reserves -- RiescueD policy, not engine geometry.

        Under g-stage a ``&random`` page's PA is a GPA fronted by g-stage-leaf frames, so
        only one leaf window is reserved (a big VS page keeps its alignment but backs just
        that window, which is how a 4 GiB mmap fits many 1 GiB virtualized pages): 4 KiB by
        default, widened to the g-stage leaf size under ``--reserve_partial_phys_memory``.
        The flag *widens* there, opposite to everywhere else, where it *clamps* to one
        4 KiB page. A named/pinned phys page under g-stage keeps its full span, widened to
        the g-stage leaf window."""
        flag = self.featmgr.reserve_partial_phys_memory
        if self.twostage:
            gleaf_bytes = RV.RiscvPageSizes.memory(gleaf if gleaf else RV.RiscvPageSizes.S4KB)
            if ppm.phys_name == "&random":
                return max(0x1000, gleaf_bytes) if flag else 0x1000
            if flag:
                return 0x1000
            window = self._reserve_size(self._phys_name(ppm.lin_name, ppm), ppm.phys_address_size)
            return max(RV.RiscvPageSizes.memory(pagesize), window or 0, gleaf_bytes)
        if flag:
            return 0x1000
        window = self._reserve_size(self._phys_name(ppm.lin_name, ppm), ppm.phys_address_size)
        return max(RV.RiscvPageSizes.memory(pagesize), window or 0)

    def _reserve_size(self, name: str, mapping_size: int) -> "int | None":
        """Bytes this page side must reserve beyond its pagesize, or None.

        Two sources: a declared ``;#random_addr(size=…)`` the name refers to (e.g. a
        64 KiB window with 64 KiB of init data that resolves to a 4 KiB PTE), and the
        mapping's own resolved ``address_size``. Runtime PTE exclusivity is represented
        separately by ``reserve_granule``. Reserve the larger ordinary footprint here."""
        declared = self.pool.get_parsed_addr(name).size if self.pool.parsed_random_addr_exists(addr_name=name) else 0
        size = max(declared, mapping_size)
        return size or None

    def _modify_pt_granule(self, ppm: ParsedPageMapping) -> "int | None":
        """Root-entry coverage owned by a ``modify_pt`` family anchor."""
        # ``lin_name=base+offset`` siblings (``lin_addr_link``) sit inside the
        # SameAs / bare window's family; only the anchor owns the root granule.
        if not ppm.modify_pt or ppm.lin_addr_link is not None:
            return None
        return _root_entry_span(self.featmgr.paging_mode)

    def _modify_nonleaf_vs_span(
        self,
        ppm: ParsedPageMapping,
        pagesize: RV.RiscvPageSizes,
    ) -> "int | None":
        """VS bytes a ``modify_nonleaf_pt`` family reserves to isolate its leaf-PTE frame.

        The runtime rewrites the g-stage walk of the frame holding this page's VS leaf PTE.
        First ensure no unrelated VS leaf PTE occupies that frame by owning the complete VS
        leaf-table span. The frame's own GPA separately gets root-entry granule ownership.

        Returned for the family anchor only; ``lin_addr_link`` offset children stay inside
        its reservation."""
        if not ppm.modify_nonleaf_pt or ppm.lin_addr_link is not None:
            return None
        mode = self.featmgr.paging_mode
        max_levels = RV.RiscvPagingModes.max_levels(mode)
        leaf_level = RV.RiscvPageSizes.pt_leaf_level(pagesize)
        # ``index_bits`` RAISES on an out-of-range level, so bound-check first: a leaf already at
        # (or above) the root level has no node below the root, and paging DISABLE has none at all
        # (``max_levels`` 0).
        if leaf_level + 1 >= max_levels:
            return None
        bits = RV.RiscvPagingModes.index_bits(mode=mode, level=leaf_level + 1)
        if bits is None:
            return None
        return 1 << bits[1]

    @staticmethod
    def _align_down_to_final_pagesize(addr: int, ppm: ParsedPageMapping) -> int:
        """``addr`` rounded down to the mapping's leaf pagesize alignment.

        A declared ``lin_addr``/``phys_addr`` is an exact address, but the leaf PTE it
        lands in still spans the whole page: the address the page-table math anchors on
        is the page-aligned base, not whatever offset-into-page the user wrote. RieMap's
        exact-address placement enforces this alignment (rejects an exact address that is
        not a multiple of its own size), so align here rather than surface that as a
        placement error. :meth:`generator.Generator.pick_pagesize` already prefers a
        pagesize the exact address satisfies when one is available, so this is a no-op in
        the common case.
        """
        size = RV.RiscvPageSizes.memory(ppm.final_pagesize if ppm.final_pagesize else RV.RiscvPageSizes.S4KB)
        return addr & ~(size - 1)

    def _va_spec(self, lin_name: str, ppm: ParsedPageMapping) -> RecipeAddrSpec:
        if ppm.lin_addr_link is not None:
            parent, offset = ppm.lin_addr_link
            return RecipeAddrSpec(relation=RecipeOffsetFrom(f"addr::{parent}", offset))
        if ppm.lin_addr_specified:
            return RecipeAddrSpec(exact=self._align_down_to_final_pagesize(int(ppm.lin_addr, 0), ppm))
        # Identity default (phys pinned + lin unspecified => VA == PA).
        # MMIO pages (IMSIC/ACLINT) are declared ``phys_addr=0x...`` with no ``lin_addr``
        # and are reached by the runtime at their raw physical address; without this the
        # VA free-draws elsewhere and the identity access faults. A declared
        # ``;#random_addr(type=linear)`` *is* a lin specification (free-draw / derive /
        # in-region), so the identity default must not fire over it.
        if ppm.phys_addr_specified and not self.pool.parsed_random_addr_exists(addr_name=lin_name):
            return RecipeAddrSpec(exact=self._align_down_to_final_pagesize(int(ppm.phys_addr, 0), ppm))
        # A VA that names a free-draw ``;#random_addr`` SameAs that bare ``addr::``
        # recipe (window / derive / free live on the bare draw). Region-constrained
        # names (``pma_*`` / ``pmp_*``) stay page-owned so the page PA/VA is the region member --
        # a SameAs follower of a bare region member cannot nest its BACKING claim
        # inside the region's reservation.
        if self.pool.parsed_random_addr_exists(addr_name=lin_name):
            parsed = self.pool.get_parsed_addr(lin_name)
            if not self._addr_is_region_constrained(parsed):
                return RecipeAddrSpec(relation=RecipeSameAs(f"addr::{lin_name}"))
            if parsed.derive_from is not None:
                return self._derived_addr_spec(parsed)
        member = self._need_spec(lin_name)
        if member is not None:
            return member
        and_mask = self._folded_mask(ppm.address_mask, lin_name)
        # ``modify_nonleaf_pt`` must keep the complete VS leaf-table family together so
        # no unrelated leaf PTE occupies the frame whose g-stage walk is rewritten.
        # Only a free draw can be aligned; exact/region addresses remain where declared.
        span = self._modify_nonleaf_vs_span(
            ppm,
            ppm.final_pagesize if ppm.final_pagesize else RV.RiscvPageSizes.S4KB,
        )
        if span is not None:
            and_mask &= ~(span - 1) & 0xFFFFFFFFFFFFFFFF
        return RecipeAddrSpec(and_mask=and_mask)

    def _pa_secure_qualifiers(self, ppm: ParsedPageMapping) -> set:
        """ADDRESS_SECURE for a page-owned free PA draw.

        Relational PAs never call this helper: their allocation class belongs to the
        bare physical root and is decided once by :meth:`_addr_spec`.
        """
        if self._draw_secure(ppm.secure, is_physical=True):
            return {RV.AddressQualifiers.ADDRESS_SECURE}
        return set()

    def _phys_needs_secure(self, name: str) -> bool:
        """True when a free-draw phys ``addr::{name}`` must allocate secure.

        Explicit ``ppm.secure`` on any SameAs / OffsetFrom follower is consumer policy
        that must be lowered onto the family's allocation root. The relational follower
        carries no duplicate qualifier: RieMap derives its address class and secure PTE
        tag from this root.
        """
        return name in self._bare_addr_facts.secure_phys

    def _pa_spec(self, lin_name: str, map_name: str, ppm: ParsedPageMapping) -> RecipeAddrSpec:
        # Alias: this mapping shares another mapping's physical page.
        if ppm.alias:
            canonical = self.pool.resolve_canonical_lin_name(lin_name, map_name)
            if canonical != lin_name:
                return RecipeAddrSpec(relation=RecipeSameAs(self._page_id(canonical, map_name)))
        if ppm.phys_addr_link is not None:
            parent, offset = ppm.phys_addr_link
            return RecipeAddrSpec(relation=RecipeOffsetFrom(f"addr::{parent}", offset))
        phys_name = self._phys_name(lin_name, ppm)
        if ppm.phys_addr_specified:
            return RecipeAddrSpec(exact=self._align_down_to_final_pagesize(int(ppm.phys_addr, 0), ppm))
        # Free-draw ``;#random_addr`` phys: SameAs the bare recipe. Region-constrained
        # phys (in_pma / physical custom_region) stay on the page as in_region members.
        if self.pool.parsed_random_addr_exists(addr_name=phys_name):
            parsed = self.pool.get_parsed_addr(phys_name)
            if not self._addr_is_region_constrained(parsed):
                return RecipeAddrSpec(relation=RecipeSameAs(f"addr::{phys_name}"))
            if parsed.needs and self._is_exact(parsed):
                return self._mapped_needs_spec(lin_name, phys_name, ppm)
        # ``pma_*`` / ``pmp_*`` phys: the page owns its PA, placed in the region its needs resolve to.
        member = self._need_spec(phys_name)
        if member is not None:
            return member
        # custom_region phys: the page's PA is placed inside the named user range, exactly
        # as the bare custom_region draw is (same qualifiers/masks); no secure promotion.
        custom = self._custom_region_pa_spec(phys_name)
        if custom is not None:
            return custom
        qualifiers = self._pa_secure_qualifiers(ppm)
        return RecipeAddrSpec(and_mask=self._folded_mask(ppm.phys_address_mask, phys_name), qualifiers=qualifiers)

    def _custom_region_pa_spec(self, phys_name: str) -> "RecipeAddrSpec | None":
        """The in_region PA spec for a page whose phys_name is a physical custom_region
        random_addr, or None. Mirrors the bare :meth:`_addr_spec` custom_region branch:
        the addr keeps its own mask (the generator never overwrites a custom phys mask
        with the page's), placed in_region with no secure/mmio qualifier."""
        if not self.pool.parsed_random_addr_exists(addr_name=phys_name):
            return None
        parsed = self.pool.get_parsed_addr(phys_name)
        if parsed.custom_region is None or parsed.fixed_addr is not None or parsed.derive_from is not None:
            return None
        if self._addr_type(parsed) != RV.AddressType.PHYSICAL:
            return None
        return RecipeAddrSpec(region=self.regions_by_id[self._custom_region_of(phys_name)], and_mask=parsed.and_mask, or_mask=parsed.or_mask, bits=parsed.addr_bits)

    def _folded_mask(self, base_mask: int, name: str) -> int:
        """AND a page side's mask with the referenced random_addr's mask.

        A page mapping's lin_name/phys_name may name a declared ``;#random_addr``;
        the generator AND-combines that directive's stricter mask onto the page's
        alignment. Custom-region addresses are excluded: a *physical* custom_region PA
        never reaches here (it is placed in_region by :meth:`_pa_spec`); a *linear*
        custom_region is a no-op draw that keeps the page's own alignment."""
        if self.pool.parsed_random_addr_exists(addr_name=name):
            parsed = self.pool.get_parsed_addr(name)
            if parsed.custom_region is None:
                return base_mask & parsed.and_mask
        return base_mask

    # -- address requests ----------------------------------------------------

    def _build_address_requests(self) -> None:
        owned = self._page_owned_addr_names()
        for name, parsed in self.pool.get_parsed_addrs().items():
            if name in owned:
                # This address is a page's VA or PA; the page request owns it and the
                # equate reads back from the page. Emitting a bare request too would
                # allocate it twice.
                continue
            request = self._address_request(name, parsed)
            self.address_reqs.append(request)
            self.addr_names_by_id[request.request_id] = name
            self.addr_types_by_id[request.request_id] = request.addr_type

    def _page_addr_domains(self) -> "Dict[str, Tuple[str, str]]":
        """Classify every random_addr name a page mapping allocates, walking the parsed
        page mappings exactly once.

        Returns ``name -> (domain, owner_page_id)`` where ``domain`` is ``"lin"`` (the
        page's VA) or ``"phys"`` (the page's PA), and ``owner_page_id`` is the primary
        page recipe that owns the address. :meth:`_page_owned_addr_names` reads this
        classifier; :meth:`_derive_source_id` uses ``owner_page_id`` to resolve a
        page-owned physical derive source to the owning page's PA/destination slot."""
        if self._page_addr_domain_cache is None:
            domains: "Dict[str, Tuple[str, str]]" = {}

            def classify(lin_name: str, ppm: ParsedPageMapping) -> None:
                owner_map = self._maps_for_mapping(ppm)[0]
                owner = self._page_id(lin_name, owner_map)
                domains[lin_name] = ("lin", owner)
                domains[self._phys_name(lin_name, ppm)] = ("phys", owner)

            for (lin_name, _map), ppm in self.pool.get_parsed_page_mappings().items():
                classify(lin_name, ppm)
            self._page_addr_domain_cache = domains
        return self._page_addr_domain_cache

    def _addr_is_region_constrained(self, parsed: ParsedRandomAddress) -> bool:
        """True when the address must be an in_region page member (not a bare recipe).

        ``in_pma`` and physical ``custom_region`` draws are placed as region members;
        riemap nests those BACKING claims under the region's reservation. A bare
        ``addr::`` + page ``SameAs`` follower cannot re-claim that span through the
        forced-relation path, so those names stay page-owned.
        """
        if parsed.in_pma or parsed.in_pmp:
            return True
        return parsed.custom_region is not None and self._addr_type(parsed) == RV.AddressType.PHYSICAL

    def _page_owned_addr_names(self) -> set:
        """random_addr names a page request already allocates (as its VA or PA).

        Free-draw ``;#random_addr`` names referenced by ``lin_name`` / ``phys_name``
        (or ``name+offset``) are *not* owned: the bare ``addr::`` recipe owns the
        window and the page SameAs / OffsetFrom it.

        Region-constrained names (``in_pma``, physical ``custom_region``) *are* owned:
        the page's PA/VA is the in_region member (see :meth:`_pa_spec`), so no
        separate bare request is emitted. A *linear* custom_region is a no-op
        (custom_region constrains only physical draws), so such a name keeps its
        own bare free draw.
        """
        owned: set = set()
        for name in self._page_addr_domains():
            if self.pool.parsed_random_addr_exists(addr_name=name):
                parsed = self.pool.get_parsed_addr(name)
                if self._addr_is_region_constrained(parsed):
                    owned.add(name)
                # else: free-draw / linear custom_region -- bare recipe owns.
                continue
            # Auto (__auto_phys_*), fixed underscored names, etc.
            owned.add(name)
        return owned

    def _address_request(self, name: str, parsed: ParsedRandomAddress) -> _AddrReq:
        if self._addr_type(parsed) == RV.AddressType.GUEST_PHYSICAL:
            return self._guest_phys_address_request(name, parsed)
        return _AddrReq(
            request_id=f"addr::{name}",
            addr_type=self._addr_type(parsed),
            size=self._bare_window_size(name, parsed),
            addr=self._addr_spec(parsed),
        )

    def _guest_phys_address_request(self, name: str, parsed: ParsedRandomAddress) -> _AddrReq:
        """A ``type=guest_physical`` address: a draw in its G map's GPA space (``gstage=``, else the
        runtime map's). Without a G-stage the GPA is the HPA, so it is drawn physical."""
        for key, bad in (
            ("io", parsed.io),
            ("secure", parsed.secure),
            ("pma_*", parsed.in_pma or parsed.pma_info is not None),
            ("pmp_*", parsed.in_pmp or parsed.pmp_info is not None),
            ("custom_region", parsed.custom_region),
            ("derive_from", parsed.derive_from),
        ):
            if bad:
                raise ValueError(f"random_addr {name}: {key} does not apply to type=guest_physical (it is a property of the backing HPA)")
        gmap = self._guest_phys_gmap(name, parsed)
        if parsed.fixed_addr is not None:
            if gmap is not None:
                self._check_gpa_width(f"random_addr {name}", parsed.fixed_addr, self._first_map_bound_to(gmap))
            addr = RecipeAddrSpec(exact=parsed.fixed_addr)
        else:
            bits = resolve.gpa_draw_bits(self._paging_mode_for_map(gmap)) if gmap is not None else self.featmgr.physical_addr_bits
            if parsed.addr_bits is not None:
                bits = min(bits, parsed.addr_bits)
            addr = RecipeAddrSpec(and_mask=parsed.and_mask, or_mask=parsed.or_mask, bits=bits)
        return _AddrReq(
            request_id=f"addr::{name}",
            addr_type=RV.AddressType.GUEST_PHYSICAL,
            size=self._bare_window_size(name, parsed),
            addr=addr,
            space_name=gmap,
        )

    def _guest_phys_gmap(self, name: str, parsed: ParsedRandomAddress) -> Optional[str]:
        """The G map a guest_physical address lives in, or None without a G-stage."""
        if parsed.gstage is not None:
            info = self.pool.page_maps.get(parsed.gstage)
            if info is None or info.stage is not MapStage.G:
                raise ValueError(f"random_addr {name}: gstage={parsed.gstage} is not a G map (declare it with ;#page_map(name={parsed.gstage}, stage=g))")
        if not self.twostage:
            return None
        gmap = parsed.gstage or self.gmap_of.get(self.runtime_map)
        if gmap is None or gmap not in self.gmap_of.values():
            raise ValueError(f"random_addr {name}: G map {gmap} has no first-stage map bound to it")
        return gmap

    def _first_map_bound_to(self, gmap: str) -> str:
        return next(m for m, g in self.gmap_of.items() if g == gmap)

    @cached_property
    def _bare_addr_facts(self) -> _BareAddrFacts:
        """Collect, in one pass over the page mappings, what each bare recipe needs by name.

        See :meth:`_bare_window_size`, :meth:`_bare_modify_nonleaf_span` and
        :meth:`_phys_needs_secure`.
        """
        facts = _BareAddrFacts()
        widen = facts.widen
        span_by_name = facts.nonleaf_span
        secure = facts.secure_phys
        widen_gleaf = self.twostage and not self.featmgr.reserve_partial_phys_memory

        for ppm in self.pool.get_parsed_page_mappings().values():
            pagesize = ppm.final_pagesize if ppm.final_pagesize else RV.RiscvPageSizes.S4KB
            leaf = RV.RiscvPageSizes.memory(pagesize)
            # A linked page widens its link target; its own name is widened too unless it
            # is that same target.
            lin_link = ppm.lin_addr_link
            if lin_link is not None:
                widen(lin_link[0], lin_link[1] + leaf)
            if lin_link is None or lin_link[0] != ppm.lin_name:
                widen(ppm.lin_name, max(leaf, ppm.address_size or 0))
            gleaf_bytes = 0
            if widen_gleaf:
                gleaf_bytes = RV.RiscvPageSizes.memory(ppm.gstage_vs_leaf_final_pagesize or RV.RiscvPageSizes.S4KB)
            phys_name = self._phys_name(ppm.lin_name, ppm)
            phys_link = ppm.phys_addr_link
            if phys_link is not None:
                widen(phys_link[0], max(phys_link[1] + leaf, gleaf_bytes))
            if phys_link is None or phys_link[0] != phys_name:
                widen(phys_name, max(leaf, ppm.phys_address_size or 0, gleaf_bytes))
            if ppm.secure:
                secure.add(phys_name)
                if phys_link is not None:
                    secure.add(phys_link[0])
            gpa_ref = self._guest_phys_ref(ppm) if self.virtualized else None
            if gpa_ref is not None:
                gleaf = RV.RiscvPageSizes.memory(ppm.gstage_vs_leaf_final_pagesize or RV.RiscvPageSizes.S4KB)
                widen(gpa_ref[0], gpa_ref[1] + max(leaf, gleaf))
            span = self._modify_nonleaf_vs_span(ppm, pagesize)
            if span is not None and span > span_by_name.get(ppm.lin_name, 0):
                span_by_name[ppm.lin_name] = span
        return facts

    def _bare_window_size(self, name: str, parsed: ParsedRandomAddress) -> int:
        """Bytes the bare ``addr::`` recipe must own for its SameAs / OffsetFrom followers.

        A page that ``SameAs`` this recipe defaults its BACKING claim to pagesize when
        ``reserve_size`` is unset; riemap only folds that claim into the bare window when
        the footprint fits. Offset leaves need ``offset + leaf`` covered. Widen the
        declared ``;#random_addr(size=…)`` to that union so containment succeeds.

        Under two-stage without ``--reserve_partial_phys_memory``, named phys followers
        also widen by the g-stage leaf window (same policy as :meth:`_phys_reserve_size`).
        """
        return max(parsed.size if parsed.size else 0x1000, self._bare_addr_facts.window_need.get(name, 0))

    def _bare_modify_nonleaf_span(self, name: str) -> "int | None":
        """Largest ``modify_nonleaf_pt`` VS leaf-table span among anchors named ``name``.

        Free-draw pages ``SameAs(addr::{name})`` do not carry the span in their own
        ``and_mask``; the span folds onto the bare recipe so the window stays leaf-table aligned.
        """
        return self._bare_addr_facts.nonleaf_span.get(name)

    @staticmethod
    def _addr_type(parsed: ParsedRandomAddress) -> RV.AddressType:
        """Map a parsed ``type=`` (an enum default or the parser's raw string) to an
        :class:`AddressType`; linear or guest_physical if declared so, else physical (generator's
        handle_random_addr rule)."""
        if parsed.type in (RV.AddressType.GUEST_PHYSICAL, "guest_physical"):
            return RV.AddressType.GUEST_PHYSICAL
        is_linear = parsed.type == RV.AddressType.LINEAR or str(parsed.type).startswith("linear")
        return RV.AddressType.LINEAR if is_linear else RV.AddressType.PHYSICAL

    def _addr_spec(self, parsed: ParsedRandomAddress) -> RecipeAddrSpec:
        if parsed.fixed_addr is not None:
            return RecipeAddrSpec(exact=parsed.fixed_addr)
        if parsed.derive_from is not None:
            return self._derived_addr_spec(parsed)
        is_physical = self._addr_type(parsed) == RV.AddressType.PHYSICAL
        if parsed.custom_region is not None:
            if parsed.in_pma:
                raise ValueError(f"random_addr {parsed.name}: pma_* keys cannot be combined with custom_region (region placement ignores the bound)")
            if parsed.in_pmp:
                raise ValueError(f"random_addr {parsed.name}: pmp_* keys cannot be combined with custom_region (region placement ignores the bound)")
            # custom_region constrains only the physical draw (generator handle_random_addr);
            # a linear custom_region is a no-op there, so fall through to a free draw.
            if is_physical:
                return RecipeAddrSpec(region=self.regions_by_id[self._custom_region_of(parsed.name)], and_mask=parsed.and_mask, or_mask=parsed.or_mask, bits=parsed.addr_bits)
        if parsed.needs:
            return self._needs_spec(parsed) if self._is_exact(parsed) else self._member_spec(parsed)
        qualifiers = set()
        # io/secure are physical address-map claims, stamped only on a PHYSICAL draw;
        # a LINEAR draw never gets either.
        if parsed.io and is_physical:
            qualifiers.add(RV.AddressQualifiers.ADDRESS_MMIO)
        elif is_physical and (self._draw_secure(parsed.secure, is_physical, non_secure=bool(parsed.non_secure)) or self._phys_needs_secure(parsed.name)):
            qualifiers.add(RV.AddressQualifiers.ADDRESS_SECURE)
        and_mask = parsed.and_mask
        # Free-draw SameAs pages leave the modify_nonleaf span out of their own VA
        # mask; the bare window carries it so the window stays leaf-table aligned for
        # those followers.
        if not is_physical:
            span = self._bare_modify_nonleaf_span(parsed.name)
            if span is not None:
                and_mask &= ~(span - 1) & 0xFFFFFFFFFFFFFFFF
        return RecipeAddrSpec(
            and_mask=and_mask,
            or_mask=parsed.or_mask,
            bits=parsed.addr_bits if parsed.addr_bits is not None else self._default_addr_bits(is_physical),
            qualifiers=qualifiers,
        )

    def _default_addr_bits(self, is_physical: bool) -> int:
        """The draw width a bare address inherits when it declares none: the physical
        address width, or the test's linear-address width (generator handle_random_addr
        defaults addr_bits to physical_addr_bits / linear_addr_bits)."""
        if is_physical:
            return self.featmgr.physical_addr_bits
        return RV.RiscvPagingModes.linear_addr_bits(self.featmgr.paging_mode)

    def _draw_secure(self, explicit_secure: bool, is_physical: bool, non_secure: bool = False) -> bool:
        """Whether a physical PA/address draw takes the secure address class.

        Explicit ``secure`` always qualifies; otherwise, in secure mode, a randomly
        placed physical address is promoted with ``secure_access_probability`` (the
        generator rolled this at every random PA/addr site). The run's seeded RNG drives
        the roll -- never the global ``random`` -- so it stays reproducible.

        ``non_secure`` (random_addr ``non_secure=1``) pins the draw outside the secure
        class. The roll is still taken so the rest of the draws keep their seed order."""
        if explicit_secure:
            return True
        if is_physical and self.featmgr.secure_mode and self.rng is not None:
            promoted = self.rng.with_probability_of(self.featmgr.secure_access_probability)
            return promoted and not non_secure
        return False

    def _derived_addr_spec(self, parsed: ParsedRandomAddress) -> RecipeAddrSpec:
        """Address derived from another random_addr's resolved value.

        A buddy (a single-bit ``not_mask`` equal to the size, over a fully-selecting
        all-ones and-mask, on a source that clears that bit) sits exactly one size
        above its source, so it becomes an ``OffsetFrom(+size)``. Any other fully
        deterministic derivation -- all-ones select mask, so every result bit is a
        function of the source -- becomes ``DerivedFrom((src ^ not_mask) | or_mask)``.
        A partial select mask pins the selected bits to the source and randomizes the
        unselected ones; that becomes a ``DerivedFrom`` carrying ``random_mask`` (the
        unselected bits), which the allocator resolves as a masked free draw. The draw's
        alignment mask comes from ``and_mask`` (the referenced random_addr's own mask,
        the generator's ``address_mask``).
        """
        if parsed.derive_from is None:
            raise ValueError("_derived_addr_spec requires parsed.derive_from to be set")
        src_id = self._derive_source_id(parsed.derive_from)
        if self._is_buddy(parsed):
            return RecipeAddrSpec(relation=RecipeOffsetFrom(src_id, delta=parsed.size))
        if parsed.derive_and_mask == 0xFFFFFFFFFFFFFFFF:
            return RecipeAddrSpec(relation=RecipeDerivedFrom(src_id, and_mask=parsed.derive_and_mask, or_mask=parsed.derive_or_mask, not_mask=parsed.derive_not_mask))
        bits = parsed.addr_bits if parsed.addr_bits is not None else self._default_addr_bits(self._addr_type(parsed) == RV.AddressType.PHYSICAL)
        random_mask = (~parsed.derive_and_mask) & ((1 << bits) - 1)
        return RecipeAddrSpec(
            relation=RecipeDerivedFrom(src_id, and_mask=parsed.derive_and_mask, or_mask=parsed.derive_or_mask, not_mask=parsed.derive_not_mask, random_mask=random_mask),
            and_mask=parsed.and_mask,
            bits=bits,
        )

    def _derive_source_id(self, name: str) -> str:
        """The recipe id a ``derive_from`` source name resolves to.

        A free-draw ``;#random_addr`` is a bare ``addr::<name>`` recipe (the page
        SameAs / OffsetFrom it), so derivation targets that bare id.

        A region-constrained or page-owned name with no bare request (``in_pma`` /
        physical ``custom_region``, ``__auto_phys_*``, or a plain phys_name) has no
        bare request, so the relation must target the page slot:

        - a page mapping's VA (``"lin"``) -> the page's primary owning-map VA slot;
        - a page mapping's PA (``"phys"``) -> the owning page's PA/destination slot,
          resolved the same, mode-dependent way Phase-2 emission mints it (see
          :meth:`_resolve_phys_slot`), so the relation target and the emitted page id
          are guaranteed identical.
        """
        if self.pool.parsed_random_addr_exists(addr_name=name):
            parsed = self.pool.get_parsed_addr(name)
            if not self._addr_is_region_constrained(parsed):
                return f"addr::{name}"
        entry = self._page_addr_domains().get(name)
        if entry is not None:
            domain, owner = entry
            if domain == "lin":
                return owner
            return self._resolve_phys_slot(owner)
        return f"addr::{name}"

    def _reqs_by_id(self) -> "Dict[str, _PageReq]":
        """page_id -> _PageReq over every map's page requests (mirrors build_page_tables)."""
        if self._reqs_by_id_cache is None:
            self._reqs_by_id_cache = {req.page_id: req for reqs in self.page_reqs_by_map.values() for req in reqs}
        return self._reqs_by_id_cache

    def _mode_of_page(self) -> "Dict[str, RV.RiscvPagingModes]":
        """page_id -> owning-map paging mode (mirrors build_page_tables' mode_of_req)."""
        if self._mode_of_page_cache is None:
            self._mode_of_page_cache = {req.page_id: self._paging_mode_for_map(map_name) for map_name, reqs in self.page_reqs_by_map.items() for req in reqs}
        return self._mode_of_page_cache

    def _resolve_phys_slot(self, owner_page_id: str) -> str:
        """The page id holding a page's physical (PA/HPA) address, resolved the same way
        Phase-2 emission mints it: follow PA-side ``SameAs`` aliases to the canonical
        owner, then pick its PA slot id from that owner's map paging mode + two-stage."""
        owner = _pa_owner(owner_page_id, self._reqs_by_id())
        mode = self._mode_of_page().get(owner)
        return _pa_slot_id(owner, mode, self.twostage)

    def _is_buddy(self, parsed: ParsedRandomAddress) -> bool:
        """Mirror of Generator._is_pinned_buddy_shape on the parsed objects."""
        if parsed.derive_from is None:
            return False
        not_mask = parsed.derive_not_mask
        if parsed.derive_and_mask != 0xFFFFFFFFFFFFFFFF or parsed.derive_or_mask != 0:
            return False
        if not_mask == 0 or (not_mask & (not_mask - 1)) != 0 or not_mask != parsed.size:
            return False
        if not self.pool.parsed_random_addr_exists(addr_name=parsed.derive_from):
            return False
        source = self.pool.get_parsed_addr(parsed.derive_from)
        return source.size == parsed.size and (source.and_mask & not_mask) == 0

    # -- reserved spans ------------------------------------------------------

    def _build_reserved_spans(self) -> None:
        for res in self.pool.get_parsed_res_mems().values():
            start = res.start_addr
            if isinstance(start, str):
                start = int(start, 16)
            if start is None:
                continue
            addr_type = RV.AddressType.PHYSICAL if res.addr_type == "physical" else RV.AddressType.LINEAR
            self.reserved_spans.append((addr_type, start, res.size))

    # -- helpers -------------------------------------------------------------

    def _page_id(self, lin_name: str, map_name: str) -> str:
        """Globally unique id for a page recipe (riescue-internal only)."""
        return f"page::{map_name}::{lin_name}"

    def _pbmt_frame_value(self) -> Choice[int]:
        """The NC(1)/IO(2) domain for a leaf only the page-table walker reads.

        Both values are legal so pages sharing structural state can agree; the seeded
        preferred draw supplies per-page variety where no sharing pressure exists.
        """
        if self.pbmt_rng is None:
            raise RuntimeError("PBMT policy RNG is unavailable")
        preferred = 1 if self.pbmt_rng.with_probability_of(50) else 2
        return Choice(preferred=preferred, alternatives=(2 if preferred == 1 else 1,))

    def _attrs(self, ppm: ParsedPageMapping) -> Dict[str, object]:
        declared = vars(ppm)
        attrs: Dict[str, object] = {}
        for key in _BASE_ATTRS:
            val = declared.get(key)
            if val is not None:
                attrs[key] = val
        # G-stage leaf/non-leaf forcing (v_leaf_gnonleaf=0, g_nonleaf_gnonleaf=1, ...).
        # The builder's resolve layer needs these to materialize the forced PTE. Defaults
        # are forwarded too; _resolve_gstage_forcing re-applies the test-named forces on top,
        # since under bare VS a default can land on the same key as a force.
        # None-valued forms stay absent so the resolver skips them.
        for key in _GSTAGE_FORCING_ATTRS:
            val = declared.get(key)
            if val is not None:
                attrs[key] = val
        # Single-/VS-stage per-level PTE forcing (``{base}_level{n}``, e.g. v_level1=0 for
        # an invalid VS non-leaf PTE). The generator's resolve.pt_attrs pass expands the scenario's
        # {base}/{base}_nonleaf shorthand into these concrete keys on the ppm; forward them
        # so the builder can materialize the forced PTE. Without this forwarding the
        # VS-stage non-leaf forcing never reaches a PTE and the walk wrongly succeeds
        # (hypervisor_paging_faults_vs SID_HPBVMS_018_nonleaf). None-valued forms stay
        # absent so the resolver skips them.
        for key in _LEVEL_ATTRS:
            val = declared.get(key)
            if val is not None:
                attrs[key] = val
        # Both keys must be written: ``pt_node_levels_with_leaf`` lets the level key beat a bare
        # base, so a page that named only ``pbmt`` needs that value mirrored onto its leaf level.
        # A ``pbmt_level{n}`` the test did not name stays absent (None) and the builder's own
        # default applies -- forwarding a 0 here would read as a declared PMA type.
        leaf_key = f"pbmt_level{RV.RiscvPageSizes.pt_leaf_level(ppm.final_pagesize or RV.RiscvPageSizes.S4KB)}"
        if ppm.pbmt is not None and declared.get(leaf_key) is None:
            attrs[leaf_key] = ppm.pbmt
        # Svadu A/D randomization, likewise RiescueD policy. With Svadu the hardware may set
        # A/D itself, so a leaf starting at 0 is legal and worth exercising; without it a 0
        # would fault on first access, so the bits stay absent and the builder's a_level0
        # default of 1 wins. A ppm that forced either bit keeps it -- ``_BASE_ATTRS`` above
        # already copied it, and this must not overwrite an explicit force.
        #
        # ROLL ONCE PER PAGE, which is what this placement gives: a NAPOT 64 KiB page builds
        # 16 PTAttrs objects and ``_pack_leaf`` compares their packed values, so a per-PTE roll
        # would emit a malformed NAPOT block and spurious "leaf PTE slot conflict" errors.
        if self.featmgr.svadu and self.rng is not None:
            for base in ("a", "d"):
                if attrs.get(base) is None:
                    attrs[base] = 1 if self.rng.with_probability_of(50) else 0
        return attrs

    # ``ParsedPageMapping``'s declared default for each g-stage forcing knob. A knob still
    # holding its default was never named by the test, so it is a seeded default rather than a
    # force -- see :meth:`_gstage_forced_attrs`.
    _GSTAGE_KNOB_DEFAULTS = {f.name: f.default for f in dataclasses.fields(ParsedPageMapping) if f.name in _GSTAGE_FORCING_ATTRS}

    def _gstage_forced_attrs(self, ppm: ParsedPageMapping) -> Dict[str, object]:
        """The g-stage forcing knobs this page's test actually named.

        The g-stage slice of :meth:`_attrs` minus every knob still sitting at its
        ``ParsedPageMapping`` default. Feeds the ``PTGPage`` declarations only; ``attrs`` keeps
        the full set, so the default matrix the walker seeds every synthesized g-stage frame
        translation from (``Pagetables._emit_gstage_identity``) is untouched and no emitted PTE moves.

        A test that names a knob and gives it the bit's default value is indistinguishable from
        one that stays silent, and reads as silent here. That costs nothing: the value it asks
        for is the value it gets either way -- what a PTGPage buys over the default is a frame
        of this page's own, and asking for the default needs no frame of its own.
        """
        out: Dict[str, object] = {}
        for key in _GSTAGE_FORCING_ATTRS:
            val = getattr(ppm, key, None)
            if val is not None and val != self._GSTAGE_KNOB_DEFAULTS.get(key):
                out[key] = val
        return out

    # -- g-stage attribute forcing -------------------------------------------

    def _resolve_gstage_forcing(self) -> None:
        """Expand each two-stage page's g-stage leaf/non-leaf forcing shorthand and record
        the g-stage PT-node reservations the engine consumes.

        This is RiescueD attribute translation (the same ``resolve`` layer json_frontend
        uses), not geometry: it materializes the concrete ``{base}_level{vs}_glevel{g}`` PTE
        keys in ``attrs`` and nothing else. The g-stage leaf/non-leaf pagesizes go in as
        inputs (they select which level each shorthand force lands on) and travel to the
        engine on the objects that own them -- the GPA/HPA ``Page`` for the leaf, each
        non-leaf node's ``PTGPage`` (or pinned frame ``Page``) for the non-leaf.
        The builder's attribute-aware coloring provides VS-stage sibling
        isolation. Pure address geometry -- bit widths, pagesize alignment, cross-space
        ``SameAs`` caps, secure promotion -- stays the engine's authority."""
        if not self.twostage:
            return
        config = PagingParams(
            physical_addr_bits=self.featmgr.physical_addr_bits,
            priv_mode=self.featmgr.priv_mode,
        )
        for map_name, reqs in self.page_reqs_by_map.items():
            paging_mode = self._paging_mode_for_map(map_name)
            g_mode = self._g_mode_for_map(map_name)
            for req in reqs:
                # Both dicts get the SAME expansion, so a force lands on the same concrete key
                # in each: ``attrs`` is the full matrix the walker seeds identities from, and
                # ``gstage_forced_attrs`` the test-named subset the PTGPages declare.
                gleaf = req.gstage_vs_leaf_size or RV.RiscvPageSizes.S4KB
                gnonleaf = req.gstage_vs_nonleaf_size or RV.RiscvPageSizes.S4KB
                for attrs in (req.attrs, req.gstage_forced_attrs):
                    resolve.apply_gstage_leaf_nonleaf_attrs(attrs, config, paging_mode, g_mode, req.pagesize, gleaf, gnonleaf)
                # Under bare VS the g-selector is dropped, so a default knob (v_leaf_gleaf=1) and a
                # test force (v_leaf_gnonleaf=0) land on the same {base}_level{n} key and the
                # later one in GSTAGE_FORCING_ATTRS order wins. The test force must win.
                req.attrs.update(req.gstage_forced_attrs)
                # After the expansion: ParsedPageMapping declares every ``pbmt_*_g*`` knob with
                # a DEFAULT of 0, and the expansion materializes those defaults into concrete
                # keys -- rolling first would just be overwritten by them. ``gstage_forced_attrs``
                # now holds exactly the TEST-NAMED concrete forces (``_gstage_forced_attrs``
                # drops any knob still at its default), so it doubles as the skip list.
                self._roll_gstage_pbmt(req, paging_mode, g_mode)

    def _roll_gstage_pbmt(self, req: "_PageReq", paging_mode: RV.RiscvPagingModes, g_mode: RV.RiscvPagingModes) -> None:
        """Declare the NC/IO memory type on this page's GPA -> HPA g-stage leaf.

        Under ``--pbmt_ncio``, RiescueD declares PBMT policy for every eligible
        leaf, including the leaves fronting VS page-table pages. The channel is the
        ``{base}_level{vs}_glevel{g}`` key ``resolve.gstage_leaf_attrs_for`` copies onto the
        declared GPA -> HPA leaf, at the g-stage leaf level ``gstage_vs_leaf_size`` selects (the
        same rule ``resolve.uwrx_bit_writes`` uses to seed U/R/W/X/A/D). PBMT is leaf-only, so no other
        g-level gets a value.

        The identities fronting this page's VS-stage PT-node frames use the same
        declaration channel as explicit g-stage forcing: a ``PTGPage`` on each VS node.
        Policy values are ``Choice`` domains, so compatible NC/IO requests may share;
        a scalar test-named force remains exact and coloring-visible.

        Sections reach this method (``_build_section_requests`` emits ``_PageReq`` s into the
        same map lists) but never :meth:`_attrs`:
        a section's own VS-stage leaf stays ordinary memory -- an instruction fetch out of an
        IO-typed page does not survive the ISS -- while the g-stage leaf fronting it gets the
        selected memory type.

        Skipped for a bare-VS page (VS paging disabled): it owns no VS table, and the page is
        its own g-stage leaf, whose PBMT comes from the bare roll in :meth:`_attrs`.
        """
        if not self.featmgr.pbmt_ncio or self.rng is None:
            return
        if paging_mode == RV.RiscvPagingModes.DISABLE or g_mode == RV.RiscvPagingModes.DISABLE:
            return
        vs_leaf = RV.RiscvPageSizes.pt_leaf_level(req.pagesize)
        g_leaf = RV.RiscvPageSizes.pt_leaf_level(req.gstage_vs_leaf_size or RV.RiscvPageSizes.S4KB)
        # Policy never types a DATA leaf: RiescueD does not know which accesses a page carries,
        # and on some cores an NC/IO leaf revokes atomics. Whoever generates the accesses
        # declares the type instead (a generator per page; a directed test via ``pbmt``/
        # ``pbmt_leaf_gleaf``). PT-node frames below are safe -- no access targets them.
        #
        # Each non-leaf VS node owns a frame whose GPA is itself translated by the
        # g-stage non-leaf pagesize. Put the choice on the PTGPage channel as well as the full attrs
        # matrix; unlike a scalar force, compatible Choice domains do not require
        # separate frames.
        frame_g_leaf = RV.RiscvPageSizes.pt_leaf_level(req.gstage_vs_nonleaf_size or RV.RiscvPageSizes.S4KB)
        # With Svadu the walker also WRITES the frame holding the VS leaf PTE (the level-(vs_leaf+1) node): any
        # test may set menvcfg/henvcfg.ADUE at run time (not only the boot-time featmgr.svadu roll), and the
        # hardware A/D update needs cacheable, reservable memory -- an NC or IO frame access-faults (whisper
        # Hart isWritableCallback). Higher frames are only read, so they keep their NC/IO variety.
        leaf_frame_takes_ad_updates = self.featmgr.is_feature_supported("svadu")
        # The frame key's g-level follows this page's own gstage_vs_nonleaf_size draw. Free pages that
        # disagree are split into separate tables, but exact-VA pages (identity-mapped IMSIC/ACLINT/...)
        # cannot move: two in one slot with different frame keys are an unsolvable coloring conflict.
        pa_pinned = req.pa.exact is not None or req.pa.pinned
        va_pinned = req.va.exact is not None or req.va.pinned or (req.page_id in self.identity_page_ids and pa_pinned)
        for vs_level in range(vs_leaf + 1, RV.RiscvPagingModes.max_levels(paging_mode)):
            frame_key = f"pbmt_level{vs_level}_glevel{frame_g_leaf}"
            if frame_key in req.gstage_forced_attrs:
                continue
            choice = self._pbmt_frame_value()
            if va_pinned or (leaf_frame_takes_ad_updates and vs_level == vs_leaf + 1):
                continue  # drawn all the same, so the seeded stream does not shift
            req.attrs[frame_key] = choice
            req.gstage_forced_attrs[frame_key] = choice


# -- recipe -> Page/Mapping emission ------------------------------------------
#
# The translator's recipes carry unpinned address specs: they declare only what a page
# *is* (pagesize, relations, qualifiers, reservation bytes) and let the builder's
# geometry pre-pass derive every paging-mode value -- VA/PA bit widths, pagesize
# alignment, and cross-space ``SameAs`` width caps -- so that resolution lives in
# exactly one place.


def _vs_gstage_pt_nodes(
    req: "_PageReq",
    pinned_frames: Optional[Dict[Any, str]] = None,
    max_levels: int = 0,
    source_levels: int = 0,
) -> Dict[Any, PTNode]:
    """Build VS ``pt_nodes`` and their synthesized g-stage frame declarations.

    ``source_levels`` removes attributes for levels absent from the source mode. A pinned
    frame replaces the corresponding :class:`PTGPage`; its explicit GPA-to-HPA mapping owns
    that frame's g-stage attributes and geometry. Every call gets its own PTNode / PTGPage
    objects, which RieMap keys by identity; only the shared template is memoized.
    RieMap draws each synthesized frame's GPA apart from its HPA.
    """
    leaf_level = RV.RiscvPageSizes.pt_leaf_level(req.pagesize)
    pinned = pinned_frames or {}
    args = (
        attrs_key(req.attrs),
        attrs_key(req.gstage_forced_attrs),
        leaf_level,
        max_levels,
        source_levels,
        req.gstage_vs_nonleaf_size,
        req.gstage_vs_nonleaf_size_options,
    )
    try:
        template = _vs_gstage_pt_node_template(*args)
    except TypeError:  # an unhashable attr value
        template = _vs_gstage_pt_node_template.__wrapped__(*args)
    pt_nodes: Dict[Any, PTNode] = {}
    for key, node in template.items():
        page = node.page
        if isinstance(page, PTGPage):
            if _frame_key(leaf_level if key is LEAF else key, leaf_level) in pinned:
                pt_nodes[key] = PTNode(attrs=node.attrs)
                continue
            page = PTGPage(
                pt_nodes={g: PTNode(page=n.page, attrs=n.attrs, choice=n.choice) for g, n in page.pt_nodes.items()},
                pagesize=page.pagesize,
            )
        pt_nodes[key] = PTNode(page=page, attrs=node.attrs, choice=node.choice)
    return pt_nodes


@lru_cache(maxsize=256)
def _vs_gstage_pt_node_template(
    attrs: tuple,
    gstage_forced_attrs: tuple,
    leaf_level: int,
    max_levels: int,
    source_levels: int,
    gstage_vs_nonleaf_size: Optional[RV.RiscvPageSizes],
    gstage_vs_nonleaf_size_options: Tuple[RV.RiscvPageSizes, ...],
) -> Dict[Any, PTNode]:
    """:func:`_vs_gstage_pt_nodes` before frame pinning, from :func:`attrs_key` contents; never handed out."""
    levels = resolve.pt_node_levels_with_leaf({name: value for name, _, value in attrs}, leaf_level)
    if source_levels:
        # Parsed attributes cover every architectural level; emit only levels this source
        # mode can walk.
        levels = {level: bits for level, bits in levels.items() if level < source_levels}
    pt_nodes = resolve.pt_nodes_from_levels(levels, leaf_level)
    # ``gstage_forced_attrs``, not ``attrs``: only a TEST-NAMED force belongs on a PTGPage. A
    # PTGPage is coloring-visible -- ``builder._color_sig`` signs it, splitting the page into a
    # node of its own so no sibling's default translation can win their shared frame. Built from
    # ``attrs`` it would sign the seeded defaults too, and those carry the page's random
    # g-stage non-leaf pagesize (``randomize_gstage_pt_attrs`` keys the g-level off
    # ``pt_leaf_level(pagesize)``), so two pages with identical g-stage intent would demand
    # separate nodes -- unsatisfiable, and reported as a collision, when both VAs are fixed
    # inside one node the way a virtualized test's ACLINT/IMSIC pages are.
    frame_size: Any = gstage_vs_nonleaf_size
    if len(gstage_vs_nonleaf_size_options) > 1:
        frame_size = Choice(
            preferred=gstage_vs_nonleaf_size_options[0],
            alternatives=gstage_vs_nonleaf_size_options[1:],
        )
    resolve.attach_gstage_ptgpages(pt_nodes, {name: value for name, _, value in gstage_forced_attrs}, leaf_level, frame_size, max_levels)
    return pt_nodes


def _frame_key(level: int, leaf_level: int) -> Any:
    """The ``pt_nodes`` key a PT-node frame at ``level`` occupies (leaf-folded)."""
    return LEAF if level == leaf_level else level


def _root_entry_span(mode: "RV.RiscvPagingModes") -> "int | None":
    """Bytes translated by one root PTE in ``mode``.

    ``modify_pt`` owns this complete VS root slot so runtime rewrites cannot share any
    ancestor with another walk: 1 GiB for Sv39, 512 GiB for Sv48, and 256 TiB for Sv57.
    RieMap intentionally uses its narrowed g-stage geometry here; x4 widening is out of scope.
    """
    levels = RV.RiscvPagingModes.max_levels(mode)
    if mode == RV.RiscvPagingModes.DISABLE or levels == 0:
        return None
    bits = RV.RiscvPagingModes.index_bits(mode, levels - 1)
    if bits is None:
        return None
    return 1 << bits[1]


def _next_level_span(mode: "RV.RiscvPagingModes", pagesize: "RV.RiscvPageSizes") -> "int | None":
    """Bytes of one G-stage level above ``pagesize`` -- the ``modify_leaf_pt`` /
    ``modify_nonleaf_pt`` exclusivity span.

    A 4 KiB leaf owns a 2 MiB GPA span, a 2 MiB leaf owns 1 GiB, and so on. Page-size
    picking already excludes geometries whose bump would be the root-level pagesize
    (``exclude_after_bump``), so this never demands a full Sv57 256 TiB root entry just
    because a test rewrites a G-stage PTE.
    """
    if mode == RV.RiscvPagingModes.DISABLE:
        return None
    bumped = RV.RiscvPagingModes.next_pt_level_pagesize(mode, pagesize)
    return RV.RiscvPageSizes.memory(bumped)


def _dst_page_id(page_id: str) -> str:
    return page_id + "__dst"


def _pa_slot_id(owner: str, mode: "RV.RiscvPagingModes | None", twostage: bool) -> str:
    """The page id that holds the physical/GPA address a mapping to ``owner`` targets.

    A pure function of the owner id, the owner map's paging mode, and whether the test is
    two-stage, so the recipe-build relation target (:meth:`_derive_source_id`) and the
    Phase-2 emission page id resolve identically. A disabled single-stage owner *is* its
    physical page (it lives in the leaf domain with id == its request id, no ``__dst``);
    every other owner has a separate ``__dst`` destination page."""
    if not twostage and mode == RV.RiscvPagingModes.DISABLE:
        return owner
    return _dst_page_id(owner)


def _rewrite_pa_relation(spec: RecipeAddrSpec, page_ids: set, mode_of_req: Dict[str, RV.RiscvPagingModes], twostage: bool) -> RecipeAddrSpec:
    """A PA-side ``OffsetFrom`` names a *logical page*; retarget it at that page's
    destination page (its PA/GPA lives there). A relation on a bare address id
    (``addr::`` / ``secaddr::``) is already the physical page and is left untouched.

    A request carrying ``_AddrReq.anchor_va`` opts out: it wants the anchor's *source*
    (VA) page, so its caller skips this rewrite entirely.
    """
    rel = spec.relation
    if isinstance(rel, RecipeOffsetFrom) and rel.target in page_ids and rel.target in mode_of_req:
        return dataclasses.replace(spec, relation=RecipeOffsetFrom(_phys_page_id(rel.target, mode_of_req, twostage), rel.delta))
    return spec


def _pa_owner(page_id: str, reqs_by_id: Dict[str, _PageReq]) -> str:
    """Follow PA-side ``SameAs`` aliases to the page that actually owns the physical
    draw. An alias (and a chain of aliases) resolves to the canonical page whose
    ``__dst`` page holds the real PA/GPA; the alias reuses that destination."""
    seen: set = set()
    cur = page_id
    while cur in reqs_by_id and cur not in seen:
        rel = reqs_by_id[cur].pa.relation
        if isinstance(rel, RecipeSameAs) and rel.target in reqs_by_id:
            seen.add(cur)
            cur = rel.target
        else:
            break
    return cur


def _va_family_root(page_id: str, reqs_by_id: Dict[str, _PageReq]) -> str:
    """Follow VA-side relations to the anchor of this page's offset family.

    A ``;#page_mapping(lin_name=anchor+0xN000, ...)`` child has its VA forced to
    ``OffsetFrom(addr::anchor, delta)`` (or, in synthetic tests, ``OffsetFrom`` a
    sibling page). It shares the anchor's page-table nodes at every level whose index
    the delta does not move. The family -- SameAs base plus every such child -- is
    therefore ONE owner of those nodes, and :func:`_modify_pt_nodes` keys its pinned
    frames by this root so the members share them instead of each demanding its own
    (which no pointer PTE can satisfy). The PA-side analogue is :func:`_pa_owner`."""
    seen: set = set()
    cur = page_id
    while cur in reqs_by_id and cur not in seen:
        rel = reqs_by_id[cur].va.relation
        if isinstance(rel, (RecipeSameAs, RecipeOffsetFrom)) and rel.target.startswith("addr::"):
            window = rel.target
            for pid, req in reqs_by_id.items():
                r = req.va.relation
                if isinstance(r, RecipeSameAs) and r.target == window:
                    return pid
            return window
        if isinstance(rel, RecipeOffsetFrom) and rel.target in reqs_by_id:
            seen.add(cur)
            cur = rel.target
            continue
        break
    return cur


def _phys_page_id(owner: str, mode_of_req: Dict[str, RV.RiscvPagingModes], twostage: bool) -> str:
    """The page id holding the physical/GPA address a mapping to ``owner`` targets
    (Phase-2 emission wrapper over :func:`_pa_slot_id`, keyed by the ``mode_of_req`` map)."""
    return _pa_slot_id(owner, mode_of_req.get(owner), twostage)


def _emit_vs_two_stage(req, map_name, gmap, mode, g_mode, page_ids, reqs_by_id, mode_of_req, gmap_of_req, twostage, va_geom, pa_geom, pages, mappings, identity, window_sink, gpa_sink, gpa_ctx):
    """The VS-enabled two-stage shape: VA -> GPA (VS-stage leaf) + GPA -> HPA (g-stage leaf in ``gmap``).

    The canonical owner (following PA-side ``SameAs`` aliases/copies) owns one shared HPA
    page; the GPA is drawn independently of it (see :func:`_emit_gpa`), and a copy in
    a map bound to another G map gets its own GPA page there (``{base}__gpa@{gmap}``) and G
    leaf onto the shared HPA. An ``identity`` page keeps VA == HPA; its GPA is drawn freely too."""
    # VA source page stays in its VS map.
    hpa_anchor = identity and pa_geom.exact is None and pa_geom.relation is None
    if hpa_anchor:
        # A free identity draw is physical: the HPA draws it and the VA follows, below the VA sign bit.
        src = _RawPageSpec(
            space_name=map_name,
            pagesize=req.pagesize,
            addr=RecipeAddrSpec(relation=RecipeSameAs(_phys_page_id(req.page_id, mode_of_req, twostage))),
            reserve_granule=req.va_reserve_granule,
        )
    elif identity:
        src = _RawPageSpec(
            space_name=map_name,
            pagesize=req.pagesize,
            addr=pa_geom,
            reserve_size=req.pa_reserve_size,
            reserve_granule=req.va_reserve_granule,
        )
    else:
        src = _RawPageSpec(
            space_name=map_name,
            pagesize=req.pagesize,
            addr=va_geom,
            reserve_size=req.va_reserve_size,
            reserve_granule=req.va_reserve_granule,
        )
    pages[req.page_id] = src

    owner = _pa_owner(req.page_id, reqs_by_id)
    # The HPA page uses the ``__dst`` id so a linked child's PA-side OffsetFrom (rewritten by
    # _rewrite_pa_relation to _phys_page_id) still lands on its parent's physical page.
    hpa_id = _phys_page_id(owner, mode_of_req, twostage)
    gpa_owner = req.copy_of or req.page_id
    if mode_of_req.get(gpa_owner) == RV.RiscvPagingModes.DISABLE:
        # A copy of a bare-VS page: its source page is the GPA.
        gpa_id = gpa_owner
    else:
        gpa_id = _gpa_id(_gpa_base(req.page_id, reqs_by_id), gmap)
    gpa_sink[req.page_id] = (gpa_id, hpa_id)
    dst_role = _DerivedRole(_RoleKind.DST, owner)
    gpa_role = _DerivedRole(_RoleKind.GPA, owner)
    # The g-stage leaf level derives from this page's pagesize (see pagetables.py
    # generate_pt_constraints), so the GPA/HPA pages take the g-stage leaf pagesize.
    gstage_leaf_ps = req.gstage_vs_leaf_size or RV.RiscvPageSizes.S4KB

    # The g-stage frame leaf's forced per-level PTE bits as pt_nodes so coloring separates
    # conflicting g-stage siblings: the
    # leaf's U/R/W/X/A/D default to 1 (a g-stage leaf is always user-reachable), with this
    # page's VS glevel forcing overlaid, remapped onto the g-stage leaf's own levels. Secure
    # rides the HPA frame's ADDRESS_SECURE qualifier (set on ``pa_geom`` by ``_pa_spec``).
    secure_qual = {RV.AddressQualifiers.ADDRESS_SECURE} if bool(req.attrs.get("secure")) else set()
    gstage_pt_nodes = resolve.pt_nodes_from_levels(
        resolve.gstage_leaf_pt_node_levels(
            req.attrs,
            vs_paging_mode=mode,
            gstage_mode=g_mode,
            vs_pagesize=req.pagesize,
            gstage_vs_leaf_size=req.gstage_vs_leaf_size,
            gstage_vs_nonleaf_size=req.gstage_vs_nonleaf_size,
            secure=bool(req.attrs.get("secure")),
        ),
        RV.RiscvPageSizes.pt_leaf_level(gstage_leaf_ps),
    )

    # ``modify_leaf_pt`` may rewrite PTEs in the final GPA -> HPA walk. Own one G-stage
    # level above the leaf. HPA stays ordinary backing.
    anchor_pa = not isinstance(req.pa.relation, RecipeOffsetFrom)
    leaf_granule = _next_level_span(g_mode, gstage_leaf_ps) if req.modify_leaf_pt and anchor_pa else None

    if hpa_anchor:
        va_bits = min(gpa_ctx.physical_addr_bits, RV.RiscvPagingModes.linear_addr_bits(mode) - 1)
        pages[hpa_id] = _RawPageSpec(
            space_name=_PHYS,
            pagesize=gstage_leaf_ps,
            addr=dataclasses.replace(pa_geom, bits=va_bits, qualifiers=set(pa_geom.qualifiers) | secure_qual),
            reserve_size=req.pa_reserve_size,
            role=dst_role,
        )
    elif identity:
        pages[hpa_id] = _RawPageSpec(
            space_name=_PHYS,
            pagesize=gstage_leaf_ps,
            addr=RecipeAddrSpec(relation=RecipeSameAs(req.page_id), qualifiers=secure_qual),
            reserve_size=req.pa_reserve_size,
            role=dst_role,
        )
    elif owner == req.page_id and hpa_id not in pages:
        pages[hpa_id] = _RawPageSpec(
            space_name=_PHYS,
            pagesize=gstage_leaf_ps,
            addr=_rewrite_pa_relation(pa_geom, page_ids, mode_of_req, twostage),
            reserve_size=req.pa_reserve_size,
            role=dst_role,
        )
    if gpa_id != gpa_owner:
        _emit_gpa(req, gmap, gpa_id, hpa_id, gstage_leaf_ps, gstage_pt_nodes, leaf_granule, reqs_by_id, gmap_of_req, pages, mappings, gpa_ctx, gpa_role, dst_role)

    # VA -> GPA (VS-stage leaf). The g-stage geometry of the VS table's synthesized frames
    # rides those nodes themselves (a PTGPage per non-leaf level, from
    # ``_vs_gstage_pt_nodes``); the leaf's rides ``gpa_id``/``hpa_id``'s own pagesize above.
    # Source-stage forced per-level PTE bits ride as pt_nodes so coloring isolates conflicting
    # VS siblings, along with modify_pt and the g-stage glevel forces the walker synthesizes.
    frames = _modify_pt_nodes(req, map_name, gmap, mode, (pa_geom if identity else va_geom).exact is not None, pages, mappings, window_sink, reqs_by_id, g_mode)
    vs_mapping = _RawMapping(
        src_id=req.page_id,
        dst_id=gpa_id,
        pt_nodes=_vs_gstage_pt_nodes(req, frames, RV.RiscvPagingModes.max_levels(mode), source_levels=RV.RiscvPagingModes.max_levels(mode)),
        pt_node_frames=frames,
    )
    mappings.append(vs_mapping)
    # ``pma_*_leaf_g*`` / ``pma_*_glevel<G>``: the g-stage tables walking this page's GPA ride its GPA -> HPA leaf.
    _apply_pte_needs(req, map_name, gmap, mode, g_mode, vs_mapping, frames, mappings.find(gpa_id), pages, mappings)


#: Most G leaves one VS leaf larger than its G leaf is split into (a 1 GiB VS leaf over 2 MiB G leaves).
MAX_GLEAF_PIECES = 512


@dataclass
class _GpaContext:
    """Emission state for GPAs, which are drawn independently of HPAs."""

    #: ``addr::`` window id -> (and_mask, size) of its GPA window (``PageTableRequestBuilder.gpa_windows``).
    windows: Dict[str, Tuple[int, int]]
    physical_addr_bits: int
    #: ``addr::`` id of each ``type=guest_physical`` random_addr -> the G map it is drawn in.
    guest_phys_addrs: Dict[str, str] = field(default_factory=dict)
    #: GPA base id -> the G map its GPA is drawn in; the GPA in every other G map is ``SameAs`` it.
    home: Dict[str, str] = field(default_factory=dict)


def _gpa_base(page_id: str, reqs_by_id: Dict[str, _PageReq]) -> str:
    """What a page's GPA is keyed by: its ``guest_phys_name``, else its primary copy."""
    owner = reqs_by_id[page_id].copy_of or page_id
    share = reqs_by_id[owner].gpa_share
    return f"gpaname::{share}" if share else owner


def _gpa_id(base: str, gmap: str) -> str:
    return f"{base}__gpa@{gmap}"


def _gpa_target(target: str, gmap: str, reqs_by_id: Dict[str, _PageReq], ctx: _GpaContext, pages: Dict[str, _RawPageSpec]) -> Optional[str]:
    """The GPA page a GPA relation names in ``gmap``: a phys window's GPA window, or a page's GPA."""
    if target in ctx.windows:
        window_id = _gpa_id(target, gmap)
        if window_id not in pages:
            and_mask, size = ctx.windows[target]
            pages[window_id] = _RawPageSpec(space_name=gmap, pagesize=RV.RiscvPageSizes.S4KB, addr=RecipeAddrSpec(and_mask=and_mask), reserve_size=size)
        return window_id
    if target in reqs_by_id:
        return _gpa_id(_gpa_base(target, reqs_by_id), gmap)
    if target in ctx.guest_phys_addrs:
        if ctx.guest_phys_addrs[target] != gmap:
            raise ValueError(f"{target[len('addr::'):]} is a GPA of G map {ctx.guest_phys_addrs[target]}; a page whose GPA is drawn in {gmap} cannot name it")
        return target
    return None


def _emit_gpa(req, gmap, gpa_id, hpa_id, gstage_leaf_ps, gstage_pt_nodes, leaf_granule, reqs_by_id, gmap_of_req, pages, mappings, ctx, gpa_role, dst_role) -> None:
    """Declare ``gpa_id`` (an independently drawn GPA) and its G leaves onto ``hpa_id``, once.

    The GPA is drawn in the G map of its owner (or first ``guest_phys_name`` declarer) and pinned
    ``SameAs`` that in any other G map. Relations in the owner's GPA spec land on the GPA of
    the page or phys window they name. A VS leaf larger than the G leaf gets one G leaf per
    piece (at most :data:`MAX_GLEAF_PIECES`), contiguous in GPA and HPA."""
    if gpa_id in pages:
        if leaf_granule is not None:
            pages[gpa_id] = dataclasses.replace(pages[gpa_id], reserve_granule=leaf_granule)
        return
    base = _gpa_base(req.page_id, reqs_by_id)
    owner = req.copy_of or req.page_id
    home = ctx.home.setdefault(base, gmap_of_req.get(owner, gmap))
    if home != gmap:
        addr = RecipeAddrSpec(relation=RecipeSameAs(_gpa_id(base, home)))
    else:
        addr = reqs_by_id[owner].gpa or RecipeAddrSpec()
        rel = addr.relation
        if rel is not None:
            target = _gpa_target(rel.target, gmap, reqs_by_id, ctx, pages)
            addr = dataclasses.replace(addr, relation=None if target is None else dataclasses.replace(rel, target=target))
    reserve = reqs_by_id[owner].gpa_reserve_size if home == gmap else None
    pages[gpa_id] = _RawPageSpec(space_name=gmap, pagesize=gstage_leaf_ps, addr=addr, reserve_size=reserve, reserve_granule=leaf_granule, role=gpa_role)
    mappings.append(_RawMapping(src_id=gpa_id, dst_id=hpa_id, pt_nodes=gstage_pt_nodes))
    g_bytes = RV.RiscvPageSizes.memory(gstage_leaf_ps)
    pieces = RV.RiscvPageSizes.memory(req.pagesize) // g_bytes
    if pieces > MAX_GLEAF_PIECES:
        raise ValueError(f"{req.page_id}: its VS leaf needs {pieces} G leaves of {gstage_leaf_ps.name[1:].lower()}, more than {MAX_GLEAF_PIECES}")
    for k in range(1, pieces):
        piece = f"{gpa_id}#{k}"
        pages[piece] = _RawPageSpec(space_name=gmap, pagesize=gstage_leaf_ps, addr=RecipeAddrSpec(relation=RecipeOffsetFrom(gpa_id, k * g_bytes)), role=gpa_role)
        hpa_piece = f"{hpa_id}#{k}"
        if hpa_piece not in pages:
            pages[hpa_piece] = _RawPageSpec(space_name=_PHYS, pagesize=gstage_leaf_ps, addr=RecipeAddrSpec(relation=RecipeOffsetFrom(hpa_id, k * g_bytes)), role=dst_role)
        mappings.append(_RawMapping(src_id=piece, dst_id=hpa_piece, pt_nodes=gstage_pt_nodes))


def _emit_page_mapping(req, map_name, gmap, mode, g_mode, twostage, page_ids, reqs_by_id, mode_of_req, gmap_of_req, pages, mappings, identity, window_sink, gpa_sink, gpa_ctx):
    """Turn one logical page request into recipe ``_RawPageSpec`` s + ``_RawMapping`` s.

    Four shapes: single-stage (VA -> PA leaf), single-stage disabled (one physical page,
    VA == PA, no table), VS-enabled two-stage (VA -> GPA + GPA -> HPA, see
    :func:`_emit_vs_two_stage`), and bare VS-stage (the guest walks hgatp directly: a
    GPA -> HPA leaf in ``gmap``). ``identity`` marks a VA == PA page (an identity section):
    the source is given its physical spec and its destination the same address.

    ``gpa_sink`` records each two-stage source's (GPA page id, HPA page id). ``gpa_ctx`` holds
    the GPA draws of VS-enabled pages. A bare-VS page's GPA is its VA. Under
    ``featmanager.bare_vs_over_gstage`` the generator only marks identity the sections the guest
    reaches by literal address (saplic, imsic_sfile) or that ``--identity_map_code`` / wysiwyg
    ask for; its M-only sections are untranslated."""
    va_geom = req.va
    pa_geom = req.pa

    if not twostage and mode == RV.RiscvPagingModes.DISABLE:
        # Single-stage disabled: one physical page, VA == PA, no page table. It has no
        # own page table but may still be the destination of an enabled map's copy.
        pages[req.page_id] = _RawPageSpec(space_name=_PHYS, pagesize=req.pagesize, addr=pa_geom, reserve_size=req.pa_reserve_size)
        return

    if twostage and mode != RV.RiscvPagingModes.DISABLE:
        # VS-enabled two-stage: two mappings (VA -> GPA -> HPA).
        _emit_vs_two_stage(req, map_name, gmap, mode, g_mode, page_ids, reqs_by_id, mode_of_req, gmap_of_req, twostage, va_geom, pa_geom, pages, mappings, identity, window_sink, gpa_sink, gpa_ctx)
        return

    # Bare VS-stage (twostage, DISABLE mode: the guest walks hgatp directly) or single-stage:
    # one source -> leaf mapping.
    src_space = gmap if twostage else map_name
    src_granule = req.va_reserve_granule
    if twostage and req.modify_leaf_pt and not isinstance(req.pa.relation, RecipeOffsetFrom):
        # Bare VS: the source page *is* the GPA; exclusivity is one level above its leaf.
        gleaf = req.gstage_vs_leaf_size or req.pagesize
        src_granule = _next_level_span(g_mode, gleaf)

    # Source (VA / guest) page.
    if identity:
        src = _RawPageSpec(
            space_name=src_space,
            pagesize=req.pagesize,
            addr=pa_geom,
            reserve_size=req.pa_reserve_size,
            reserve_granule=src_granule,
        )
    else:
        src = _RawPageSpec(
            space_name=src_space,
            pagesize=req.pagesize,
            addr=va_geom,
            reserve_size=req.va_reserve_size,
            reserve_granule=src_granule,
        )
    pages[req.page_id] = src

    # Destination (PA / HPA) leaf page + the id the mapping targets. An identity page ties
    # its own destination to itself (VA == PA); an alias / copy reuses the canonical owner's
    # destination; otherwise this page owns a fresh destination.
    owner = _pa_owner(req.page_id, reqs_by_id)
    dst_id = _phys_page_id(owner, mode_of_req, twostage)
    if twostage:
        # Bare VS: the source page is the GPA (GPA == VA).
        gpa_sink[req.page_id] = (req.page_id, dst_id)
    dst_role = None if dst_id == owner else _DerivedRole(_RoleKind.DST, owner)
    if identity:
        # Under a bare VS-stage a fixed single-page identity section (saplic, imsic_sfile) pins
        # the GPA and HPA to that value. A code block (``--identity_map_code`` / wysiwyg) has
        # OffsetFrom members inside its reservation, so its HPA follows its GPA.
        exact = twostage and pa_geom.exact is not None and pa_geom.relation is None and req.pa_reserve_size is None
        dst_addr = RecipeAddrSpec(exact=pa_geom.exact) if exact else RecipeAddrSpec(relation=RecipeSameAs(req.page_id))
        pages[dst_id] = _RawPageSpec(space_name=_PHYS, pagesize=req.pagesize, addr=dst_addr, reserve_size=req.pa_reserve_size, role=dst_role)
    elif owner == req.page_id and dst_id not in pages:
        pages[dst_id] = _RawPageSpec(space_name=_PHYS, pagesize=req.pagesize, addr=_rewrite_pa_relation(pa_geom, page_ids, mode_of_req, twostage), reserve_size=req.pa_reserve_size, role=dst_role)

    # Single-stage / bare-VS leaf. Source-stage forced per-level bits ride as pt_nodes so
    # coloring isolates conflicting siblings; a single-stage modify_pt page pins its PT-node
    # frames (a bare-VS g-stage source builds no VS table, so it declares none).
    frames = _modify_pt_nodes(req, map_name, gmap if twostage else None, mode, (pa_geom if identity else va_geom).exact is not None, pages, mappings, window_sink, reqs_by_id, g_mode)
    leaf_mapping = _RawMapping(
        src_id=req.page_id,
        dst_id=dst_id,
        # A bare-VS source's level keys are the NOMINAL indices of its absent VS stage,
        # re-interpreted downstream rather than addressed in its own g-stage tree, so only
        # the single-stage form has a level range to trim to.
        pt_nodes=_vs_gstage_pt_nodes(req, frames, source_levels=(0 if twostage else RV.RiscvPagingModes.max_levels(mode))),
        pt_node_frames=frames,
    )
    mappings.append(leaf_mapping)
    # Bare VS: ``pma_*`` names the g-stage walk of this (GPA) source page itself.
    _apply_pte_needs(req, map_name, gmap if twostage else None, mode, g_mode, leaf_mapping, frames, leaf_mapping if twostage else None, pages, mappings)


def _modify_pt_nodes(
    req: _PageReq,
    map_name: str,
    gmap: Optional[str],
    mode: "RV.RiscvPagingModes",
    src_exact: bool,
    pages: Dict[str, _RawPageSpec],
    mappings: _MappingList,
    window_sink: List[Tuple[str, int, str, str]],
    reqs_by_id: Dict[str, _PageReq],
    g_mode: "RV.RiscvPagingModes" = RV.RiscvPagingModes.DISABLE,
) -> Dict[Any, str]:
    """Declare the PT-node frames + read-back windows for a ``modify_pt`` /
    ``modify_nonleaf_pt`` map, returning the ``{level_or_LEAF: frame_id}`` frames to pin.

    A ``modify_pt`` test writes its own live page-table entries at runtime through the
    symbols ``{lin}__pt_level{N}`` (VA) / ``__phys`` (HPA) / ``__gpa`` (VS map). RieMap has no knowledge
    of that read-back: RiescueD declares it entirely with ordinary primitives.

    For a ``modify_pt`` map, at every walk level ``L`` (leaf..root) this pins the node's
    frame to a declared :class:`Page` ``frame_L`` (``pt_nodes[L] = PTNode(page=frame_L)``,
    the LEAF sentinel at the leaf level so it merges with the leaf PTE bits) and declares
    an ordinary leaf window mapping ``window_va_L -> frame_L`` in the same space, so a
    runtime ld/sd through ``window_va_L`` reads/writes that level's table frame. The root
    frame is ONE shared page per address space (the root table is shared by construction --
    a single satp/vsatp); the frames below the root belong to one OFFSET FAMILY (a page plus
    every page whose VA is ``OffsetFrom`` it -- see :func:`_va_family_root`), whose members
    share them because their forced VAs share the nodes. ``modify_nonleaf_pt`` pins the same
    frames (it never addresses a slot, so it declares no windows): its ``{base}_nonleaf_g*``
    forcing invalidates the g-stage translation of the frame holding the LEAF VS-stage PTE,
    which faults every page whose leaf PTE shares that frame -- so that frame must be owned
    too, not just leaf+1..root.

    A frame lives in the physical leaf domain for a single-stage map and in the GPA domain
    (``gmap``) for a VS-stage map, where it declares its own GPA -> HPA mapping onto an
    independently drawn HPA (:func:`_declare_frame_gstage_leaf`), so a VS-stage window is a
    guest VA -> GPA (frame) -> HPA walk. A bare-VS g-stage source builds no VS table
    (``mode`` DISABLE), so it declares no windows.

    An *exact* source VA already fixes every level index (coloring never moves it), so a
    pure ``modify_nonleaf_pt`` (isolation-only) needs no frame pin there.
    A ``modify_pt`` map always needs its frames regardless of
    exactness (they are the window targets + read-back handles); the root is shared, and a
    fixed-VA sibling that shares a deeper prefix would surface a clear RieMap frame
    conflict."""
    if mode == RV.RiscvPagingModes.DISABLE:
        return {}
    modify_pt = bool(req.attrs.get("modify_pt"))
    modify_nonleaf = bool(req.modify_nonleaf_pt)
    if not (modify_pt or modify_nonleaf):
        return {}
    if src_exact and not modify_pt:
        return {}
    max_levels = RV.RiscvPagingModes.max_levels(mode)
    root_level = max_levels - 1
    leaf_level = RV.RiscvPageSizes.pt_leaf_level(req.pagesize)
    if leaf_level > root_level:
        return {}
    # A frame lives in the GPA domain for a VS-stage map, the physical leaf domain otherwise.
    twostage = gmap is not None
    frame_space = gmap if twostage else _PHYS
    # Both flavours own every level's frame (leaf..root); only modify_pt windows them.
    frame_levels = list(range(leaf_level, root_level + 1))
    window_levels = list(frame_levels) if modify_pt else []
    # A linked child (VA ``OffsetFrom`` its anchor, e.g. page 2 of a page-crossing num_pages
    # region) declares NO read-back windows: its runtime read-back symbol would be
    # ``{lin}__pt_level{N}`` with ``lin`` = ``anchor+0xNNN`` -- a ``+`` is illegal in an
    # assembler label. Such a child is never the target of a ``read_pte``/``write_pte`` anyway
    # (scenarios reference the Memory object, i.e. the anchor page; the runtime reaches a
    # child's PTE from the anchor's VA plus the ``napot_offset`` byte offset), so the windows
    # are dead and skipping them avoids a malformed equate.
    if isinstance(req.va.relation, RecipeOffsetFrom):
        window_levels = []

    # The frames belong to the whole OFFSET FAMILY, not to one page. A child's VA is forced to
    # ``anchor + delta``, so it shares the anchor's node at every level the delta does not move
    # -- one pointer PTE cannot name two frames, so per-page frames are unsatisfiable (16 pages
    # 0x1000 apart demanded 16 level-1 tables behind one root slot). Keying by the family root
    # makes the members pin the SAME frames, which is idempotent in the walker. Every value
    # taken off the request is the ANCHOR's: emission order must not decide the shared frame's
    # geometry or its g-stage attributes.
    owner = _va_family_root(req.page_id, reqs_by_id)
    owner_req = reqs_by_id.get(owner, req)

    frames: Dict[Any, str] = {}
    for level in frame_levels:
        if level == root_level:
            # Shared root frame (one satp/vsatp per space, so it can carry no per-page g-stage
            # geometry) -- and no g-stage force ever names it, see _declare_frame_gstage_leaf.
            frame_id = f"__ptroot::{map_name}"
            frame_role = _DerivedRole(_RoleKind.ROOT, map_name)
            frame_ps: RV.RiscvPageSizes = RV.RiscvPageSizes.S4KB
        else:
            frame_id = f"{owner}__ptframe{level}"
            frame_role = _DerivedRole(_RoleKind.FRAME, owner, level, vs=twostage)
            # Under g-stage a VS PT-node frame's *g-stage* geometry is the page's g-stage
            # non-leaf pagesize -- exactly what the engine's auto (unpinned) frame draw uses
            # (``Pagetables._gstage_nonleaf_geometry``, reading the PTGPage this pin replaces).
            # A superpage there is load-bearing: a misaligned-superpage g-stage test misaligns
            # that very PTE's PPN.
            frame_ps = (owner_req.gstage_vs_nonleaf_size or RV.RiscvPageSizes.S4KB) if twostage else RV.RiscvPageSizes.S4KB
        if frame_id not in pages:
            # ``modify_nonleaf_pt`` may rewrite PTEs in the g-stage walk translating the
            # frame holding the VS leaf PTE. Own one G-stage level above that frame's
            # geometry on the frame GPA only; its HPA remains ordinary backing.
            granule = None
            if twostage and modify_nonleaf and _frame_key(level, leaf_level) is LEAF:
                granule = _next_level_span(g_mode, frame_ps)
            pages[frame_id] = _RawPageSpec(
                space_name=frame_space,
                pagesize=frame_ps,
                addr=RecipeAddrSpec(),
                reserve_granule=granule,
                role=frame_role,
            )
            if twostage:
                _declare_frame_gstage_leaf(
                    owner_req,
                    level,
                    frame_id,
                    pages,
                    mappings,
                    unforced=level == root_level,
                )
        frames[_frame_key(level, leaf_level)] = frame_id

    for level in window_levels:
        frame_id = frames[_frame_key(level, leaf_level)]
        window_id = f"{req.page_id}__ptwin{level}"
        if window_id in pages:
            continue
        pages[window_id] = _RawPageSpec(space_name=map_name, pagesize=RV.RiscvPageSizes.S4KB, addr=RecipeAddrSpec(and_mask=0xFFFFFFFFFFFFF000), role=_DerivedRole(_RoleKind.WINDOW, req.page_id, level))
        mappings.append(
            _RawMapping(
                src_id=window_id,
                dst_id=frame_id,
                pt_nodes={LEAF: PTNode(attrs={"v": 1, "r": 1, "w": 1, "a": 1, "d": 1})},
            )
        )
        window_sink.append((req.page_id, level, window_id, frame_id))
    return frames


def pte_pma_frames(
    mode: "RV.RiscvPagingModes",
    g_mode: "RV.RiscvPagingModes",
    pagesize: "RV.RiscvPageSizes",
    gleaf: "Optional[RV.RiscvPageSizes]",
    gnonleaf: "Optional[RV.RiscvPageSizes]",
) -> Tuple[Dict[Tuple[Optional[int], Optional[int]], "RV.RiscvPageSizes"], Dict[str, List[Tuple[Optional[int], Optional[int]]]]]:
    """Every concrete ``(level, glevel)`` frame a page's walk has, with the frame's size,
    plus the frames each symbolic selector (``PTE_SELECTORS``) names.

    ``mode`` is the page's map mode and ``g_mode`` the g-stage mode (DISABLE when single
    stage). A bare-VS page has no VS tables, only the g-stage walk of its GPA.
    Under two-stage a VS frame below the root takes the page's g-stage non-leaf geometry,
    as RieMap gives an unpinned one; the hgatp root is RieMap's 2 MiB root frame.
    """
    s4k = RV.RiscvPageSizes.S4KB

    def walk(walk_mode: "RV.RiscvPagingModes", leaf: "RV.RiscvPageSizes") -> range:
        return range(RV.RiscvPageSizes.pt_leaf_level(leaf), RV.RiscvPagingModes.max_levels(walk_mode))

    frames: Dict[Tuple[Optional[int], Optional[int]], RV.RiscvPageSizes] = {}
    selectors: Dict[str, List[Tuple[Optional[int], Optional[int]]]] = {name: [] for name in PTE_SELECTORS}

    def gstage(level: Optional[int], leaf: "RV.RiscvPageSizes", stage: str) -> None:
        g_root = RV.RiscvPagingModes.max_levels(g_mode) - 1
        levels = walk(g_mode, leaf)
        for g in levels:
            frames[(level, g)] = RV.RiscvPageSizes.S2MB if g == g_root else s4k
            selectors[f"{stage}_gleaf" if g == levels[0] else f"{stage}_gnonleaf"].append((level, g))

    twostage = g_mode != RV.RiscvPagingModes.DISABLE
    if mode == RV.RiscvPagingModes.DISABLE:
        if twostage:
            gstage(None, pagesize, "leaf")
        return frames, selectors
    root = RV.RiscvPagingModes.max_levels(mode) - 1
    leaf_level = RV.RiscvPageSizes.pt_leaf_level(pagesize)
    for level in walk(mode, pagesize):
        frame = (gnonleaf or s4k) if twostage and level != root else s4k
        frames[(level, None)] = frame
        selectors["leaf" if level == leaf_level else "nonleaf"].append((level, None))
        if twostage:
            gstage(level, frame, "nonleaf")
    if twostage:
        gstage(None, gleaf or s4k, "leaf")
    return frames, selectors


@dataclass
class _PteNeeds:
    """A page's ``pte_needs`` by where each key is declared."""

    #: Non-root own-walk level -> needs (``PTNode.needs``).
    own: Dict[int, _FrameNeed] = field(default_factory=dict)
    #: (non-root VS level, g-level below the g-root) -> needs (``PTGPage.pt_nodes[g].needs``).
    frame_g: Dict[Tuple[int, int], _FrameNeed] = field(default_factory=dict)
    #: G-level below the g-root of the walk translating the page's GPA -> needs.
    data_g: Dict[int, _FrameNeed] = field(default_factory=dict)
    #: (space name, None) for a root frame, (VS map name, g-level) for its g-stage walk -> needs.
    roots: Dict[Tuple[str, Optional[int]], _FrameNeed] = field(default_factory=dict)


def _page_label(page_id: str) -> str:
    """``page::<map>::<lin>`` as the directive names it."""
    parts = page_id.split("::")
    return f"page_mapping {parts[2]} (map {parts[1]})" if len(parts) == 3 and parts[0] == "page" else page_id


def pte_root_target(key: Tuple[Optional[int], Optional[int]], map_name: str, gmap: Optional[str], mode: "RV.RiscvPagingModes", g_mode: "RV.RiscvPagingModes") -> Optional[Tuple[str, Optional[int]]]:
    """The space-wide root frame ``key`` names in ``map_name``'s walk, else None: ``(space, None)``
    for a root table, ``(VS map, g-level)`` for the g-stage walk of its root (``gmap`` None: single stage)."""
    level, glevel = key
    if gmap is not None and glevel == RV.RiscvPagingModes.max_levels(g_mode) - 1:
        return (gmap, None)
    if level is not None and mode != RV.RiscvPagingModes.DISABLE and level == RV.RiscvPagingModes.max_levels(mode) - 1:
        return (map_name, glevel)
    return None


def _same_needs(a: _FrameNeed, b: _FrameNeed) -> bool:
    return dict(a.needs) == dict(b.needs)


def _split_pte_needs(req: _PageReq, map_name: str, gmap: Optional[str], mode: "RV.RiscvPagingModes", g_mode: "RV.RiscvPagingModes") -> _PteNeeds:
    """Route ``req.pte_needs`` to the declaration each key becomes (``gmap`` None: single stage)."""
    out = _PteNeeds()
    for (level, glevel), need in req.pte_needs.items():
        target = pte_root_target((level, glevel), map_name, gmap, mode, g_mode)
        if target is not None:
            if not _same_needs(out.roots.get(target, need), need):
                raise ValueError(f"pma_*/pmp_*: {_page_label(req.page_id)} places the root table of G map '{gmap}' in two different attribute regions")
            out.roots[target] = need
        elif level is None:
            assert glevel is not None
            out.data_g[glevel] = need
        elif glevel is None:
            out.own[level] = need
        else:
            out.frame_g[(level, glevel)] = need
    return out


def _put_needs(pt_nodes: Dict[Any, PTNode], level: int, leaf_level: int, need: _FrameNeed, who: str) -> Any:
    """Declare ``need`` on the node at ``level``, keeping what it already declares; returns the node's key."""
    key = LEAF if level == leaf_level and level not in pt_nodes and LEAF in pt_nodes else level
    node = pt_nodes.get(key)
    if node is None:
        pt_nodes[key] = PTNode(needs=need.needs)
        return key
    if node.needs and dict(node.needs) != need.needs:
        raise ValueError(f"pma_*/pmp_*: {who} place one page-table frame at level {level} in two different attribute regions")
    pt_nodes[key] = PTNode(page=node.page, attrs=node.attrs, choice=node.choice, needs=need.needs)
    return key


def _put_mapping_needs(mapping: _RawMapping, level: int, leaf_level: int, need: _FrameNeed, who: str) -> None:
    """:func:`_put_needs` on ``mapping``'s own node, recording the directive asking."""
    key = _put_needs(mapping.pt_nodes, level, leaf_level, need, who)
    mapping.need_owners.setdefault((key, None), need.owner)


def _put_g_needs(mapping: _RawMapping, level: int, leaf_level: int, glevel: int, need: _FrameNeed, frame_size: "RV.RiscvPageSizes", who: str) -> None:
    """Declare ``need`` on the g-level ``glevel`` frame translating the VS frame at ``level``."""
    pt_nodes = mapping.pt_nodes
    key = LEAF if level == leaf_level and level not in pt_nodes and LEAF in pt_nodes else level
    node = pt_nodes.get(key)
    ptg = node.page if node is not None and isinstance(node.page, PTGPage) else PTGPage(pagesize=frame_size)
    pagesize = ptg.pagesize.preferred if isinstance(ptg.pagesize, Choice) else ptg.pagesize
    g_nodes = dict(ptg.pt_nodes)
    g_key = _put_needs(g_nodes, glevel, RV.RiscvPageSizes.pt_leaf_level(pagesize), need, who)
    page = PTGPage(pt_nodes=g_nodes, pagesize=ptg.pagesize, identity=ptg.identity)
    pt_nodes[key] = PTNode(page=page) if node is None else PTNode(page=page, attrs=node.attrs, choice=node.choice, needs=node.needs)
    mapping.need_owners.setdefault((key, g_key), need.owner)


def _frame_page_needs(pages: Dict[str, _RawPageSpec], frame_id: str, need: _FrameNeed, who: str) -> None:
    """Declare ``need`` on a pinned frame: on its HPA when it is a VS frame."""
    hpa_id = frame_id + "__hpa"
    placed = hpa_id if hpa_id in pages else frame_id
    spec = pages[placed]
    if spec.addr.needs and spec.addr.needs != need.needs:
        raise ValueError(f"pma_*/pmp_*: {who} place page-table frame {frame_id} in two different attribute regions")
    pages[placed] = dataclasses.replace(spec, addr=dataclasses.replace(spec.addr, needs=need.needs, owner=need.owner))


def _apply_pte_needs(
    req: _PageReq,
    map_name: str,
    gmap: Optional[str],
    mode: "RV.RiscvPagingModes",
    g_mode: "RV.RiscvPagingModes",
    mapping: _RawMapping,
    frames: Dict[Any, str],
    data_mapping: Optional[_RawMapping],
    pages: Dict[str, _RawPageSpec],
    mappings: _MappingList,
) -> None:
    """Declare ``req``'s non-root ``pma_*`` / ``pmp_*`` frames: needs on its own walk's nodes, or
    on the frames it pins, and on the g-stage walk of its GPA through ``data_mapping``."""
    if not req.pte_needs:
        return
    split = _split_pte_needs(req, map_name, gmap, mode, g_mode)
    leaf_level = RV.RiscvPageSizes.pt_leaf_level(req.pagesize)
    who = f"{_page_label(req.page_id)} and its sharers"
    for level, need in split.own.items():
        frame_id = frames.get(_frame_key(level, leaf_level))
        if frame_id is not None:
            _frame_page_needs(pages, frame_id, need, who)
        else:
            _put_mapping_needs(mapping, level, leaf_level, need, who)
    for (level, glevel), need in split.frame_g.items():
        frame_id = frames.get(_frame_key(level, leaf_level))
        if frame_id is not None:
            _put_mapping_needs(mappings.by_src(frame_id), glevel, RV.RiscvPageSizes.pt_leaf_level(pages[frame_id].pagesize), need, who)
        else:
            _put_g_needs(mapping, level, leaf_level, glevel, need, req.gstage_vs_nonleaf_size or RV.RiscvPageSizes.S4KB, who)
    if data_mapping is not None and split.data_g:
        # Every sharer of the GPA (map copies, guest_phys_name) walks this one leaf.
        data_leaf = RV.RiscvPageSizes.pt_leaf_level(pages[data_mapping.src_id].pagesize)
        who = f"{_page_label(req.page_id)} and the mappings sharing its guest-physical page"
        for glevel, need in split.data_g.items():
            _put_mapping_needs(data_mapping, glevel, data_leaf, need, who)


_RootNeeds = Dict[str, Tuple[Optional[_FrameNeed], Dict[int, _FrameNeed]]]


def _declare_root_needs(trb: "PageTableRequestBuilder", pages: Dict[str, _RawPageSpec], mappings: _MappingList) -> _RootNeeds:
    """Declare what the root frames ``pma_*`` / ``pmp_*`` name need: on the space (``Space.root_needs``), on the
    frame a ``modify_pt`` family pins, or, for a VS root RiescueD declares itself, returned as
    ``{map: (root need, {g-level: need})}`` for :func:`_declare_vs_root_frames`. A root
    is shared by its whole space, so two mappings asking differently of it is an error."""
    requested: Dict[Tuple[str, Optional[int]], Tuple[_FrameNeed, str]] = {}
    for map_name, reqs in trb.page_reqs_by_map.items():
        if trb.spaces_by_name[map_name].stage is Stage.G:
            continue
        mode = trb.spaces_by_name[map_name].paging_mode
        gmap = trb.gmap_of.get(map_name)
        g_mode = trb._g_mode_for_map(map_name)
        for req in reqs:
            for target, need in _split_pte_needs(req, map_name, gmap, mode, g_mode).roots.items():
                first = requested.setdefault(target, (need, req.page_id))
                if not _same_needs(first[0], need):
                    what = "root table" if target[1] is None else f"g-level {target[1]} table translating the root"
                    raise ValueError(f"pma_*/pmp_*: {_page_label(first[1])} and {_page_label(req.page_id)} place the {what} of address space '{target[0]}' in different attribute regions")
    for target, needs in trb.pool.pte_root_needs.items():
        if target[0] in trb.spaces_by_name:
            owner = NeedOwner(name=f"pte_root_{target[0]}", source="--pte_in_pma_pct")
            requested.setdefault(target, (_FrameNeed(needs, owner), "--pte_in_pma_pct"))
    vs_roots: _RootNeeds = {}
    for (space_name, glevel), (need, page_id) in requested.items():
        pinned = f"__ptroot::{space_name}"
        who = f"{_page_label(page_id)} and the modify_pt pin of the root"
        if pinned in pages:
            if glevel is None:
                _frame_page_needs(pages, pinned, need, who)
            else:
                _put_mapping_needs(mappings.by_src(pinned), glevel, RV.RiscvPageSizes.pt_leaf_level(pages[pinned].pagesize), need, who)
        elif trb.spaces_by_name[space_name].stage is Stage.VS:
            root, g_levels = vs_roots.setdefault(space_name, (None, {}))
            if glevel is None:
                vs_roots[space_name] = (need, g_levels)
            else:
                g_levels[glevel] = need
        else:
            trb.spaces_by_name[space_name] = dataclasses.replace(trb.spaces_by_name[space_name], root_needs=need.needs)
            trb.root_need_owners[(space_name, None)] = need.owner
    return vs_roots


def _declare_frame_gstage_leaf(
    req: _PageReq,
    level: int,
    frame_id: str,
    pages: Dict[str, _RawPageSpec],
    mappings: List["_RawMapping"],
    *,
    unforced: bool = False,
) -> None:
    """Declare a pinned PT-node frame's own GPA -> HPA g-stage mapping, carrying the g-stage
    PTE bits this page forces on that frame.

    The frame at ``level`` holds the level-``level`` VS-stage PTEs, and the resolved
    ``{base}_level{vs}_glevel{g}`` grammar names it by the level of the pointer PTE that
    *targets* it (``vs == level + 1``) -- so ``v_nonleaf_gleaf=0`` on a 4 KiB page (vs == 1)
    invalidates the g-stage leaf of the frame holding the LEAF VS-stage PTE, which is what an
    implicit-PTW guest-page-fault test needs. The caller never routes the shared root frame
    here: it is one table per space, so no single page may force its g-stage translation.

    An *unpinned* frame takes those bits from a :class:`~riescue.riemap.request.PTGPage` on the
    VS node, because RieMap allocates and translates that frame itself. A pinned frame is a
    real declared :class:`~riescue.riemap.request.Page`, so its G-stage translation is this
    mapping, onto an HPA drawn apart from the frame's GPA. ``unforced`` (the shared root frame)
    declares the plain valid leaf.

    The g-stage leaf defaults to valid with R/W/X/A/D set (U comes from the engine's always-user
    g-stage default) with the forced bits overlaid; a force on a g-stage NON-leaf level lands
    on that level's pointer PTE."""
    matrix = {} if unforced else resolve.gstage_frame_pt_node_levels(req.attrs, level + 1)
    hpa_id = frame_id + "__hpa"
    if hpa_id in pages:
        return
    frame = pages[frame_id]
    frame_ps = frame.pagesize
    role = None if frame.role is None else dataclasses.replace(frame.role, backing=True)
    pages[hpa_id] = _RawPageSpec(space_name=_PHYS, pagesize=frame_ps, addr=RecipeAddrSpec(), reserve_size=frame.reserve_size, role=role)
    g_leaf_level = RV.RiscvPageSizes.pt_leaf_level(frame_ps)
    pt_nodes: Dict[Any, PTNode] = {}
    for g_level, bits in matrix.items():
        pt_nodes[_frame_key(g_level, g_leaf_level)] = PTNode(attrs=dict(bits))
    leaf_attrs: Dict[str, int] = {"v": 1, "r": 1, "w": 1, "x": 1, "a": 1, "d": 1}
    forced_leaf = pt_nodes.get(LEAF)
    if forced_leaf is not None:
        leaf_attrs.update(forced_leaf.attrs)
    pt_nodes[LEAF] = PTNode(attrs=leaf_attrs)
    mappings.append(_RawMapping(src_id=frame_id, dst_id=hpa_id, pt_nodes=pt_nodes))


def _materialize(page_specs: Dict[str, _RawPageSpec], mapping_specs: List[_RawMapping], spaces_by_name: Dict[str, Space], phys: Space) -> Tuple[Dict[str, Page], List[Mapping]]:
    """Resolve every recipe into a real, frozen :class:`Page` / :class:`Mapping`.

    A topological pass: a recipe whose relation target (if any) is already built gets
    materialized, which readies the recipes waiting on it in turn. Recipe declaration
    order is not significant -- a recipe may reference one declared later in the test
    file; this resolves purely by readiness, mirroring the allocator's own topological
    resolution at solve time. Unresolvable input is diagnosed by kind: a relation
    target no recipe declares is a *missing target*, and recipes still waiting once
    nothing remains to ready them form a *dependency cycle*. The VS table frames RieMap
    synthesizes get GPAs apart from their HPAs.
    """

    def _resolve_relation(rel: RecipeRelation) -> Relation:
        """Convert a recipe-stage relation (string recipe id) into a riemap relation
        (object :class:`Page` reference). The string id never crosses into RieMap."""
        target = built[rel.target]
        if isinstance(rel, RecipeSameAs):
            return SameAs(target)
        if isinstance(rel, RecipeOffsetFrom):
            return OffsetFrom(target, delta=rel.delta)
        return DerivedFrom(target, and_mask=rel.and_mask, or_mask=rel.or_mask, not_mask=rel.not_mask, random_mask=rel.random_mask)

    # A relation target no recipe declares can never resolve -- name it up front
    # rather than stalling on it below.
    missing = []
    for id_, spec in page_specs.items():
        rel = spec.addr.relation
        if rel is not None and rel.target not in page_specs:
            missing.append(f"'{id_}' -> '{rel.target}'")
    if missing:
        raise ValueError(f"pt_request_builder: page/address relation targets are not declared: {', '.join(missing)}")

    # Reverse edges: a recipe waits on its (single) relation target, so building the
    # target readies every recipe recorded under it.
    dependents: Dict[str, List[str]] = {}
    for id_, spec in page_specs.items():
        rel = spec.addr.relation
        if rel is not None:
            dependents.setdefault(rel.target, []).append(id_)

    built: Dict[str, Page] = {}
    ready = deque(id_ for id_, spec in page_specs.items() if spec.addr.relation is None)
    while ready:
        id_ = ready.popleft()
        spec = page_specs[id_]
        rel = spec.addr.relation
        addr = spec.addr.to_addrspec(None if rel is None else _resolve_relation(rel))
        space = phys if spec.space_name == _PHYS else spaces_by_name[spec.space_name]
        physical = spec.space_name == _PHYS
        built[id_] = Page(
            space=space,
            pagesize=spec.pagesize,
            addr=addr,
            reserve_size=spec.reserve_size,
            reserve_granule=spec.reserve_granule,
            span=spec.addr.span if physical else None,
            # An exact-size need constrains the span, so it rides with it.
            needs=(spec.addr.needs or {}) if physical or spec.addr.span is None else {},
        )
        ready.extend(dependents.get(id_, ()))

    if len(built) < len(page_specs):
        # Every unbuilt recipe waits on another unbuilt one (a built target would have
        # readied it), so walking relation targets from any of them must revisit a
        # node -- that loop is a cycle.
        path: List[str] = []
        seen_at: Dict[str, int] = {}
        cursor = next(id_ for id_ in page_specs if id_ not in built)
        while cursor not in seen_at:
            seen_at[cursor] = len(path)
            path.append(cursor)
            rel = page_specs[cursor].addr.relation
            assert rel is not None  # a relation-free recipe is never left unbuilt
            cursor = rel.target
        cycle = " -> ".join(path[seen_at[cursor] :] + [cursor])
        raise ValueError(f"pt_request_builder: dependency cycle among page/address relations: {cycle}")

    mappings: List[Mapping] = []
    for m in mapping_specs:
        # Fold the resolved modify_pt / modify_nonleaf_pt frames into pt_nodes: a level with
        # a pinned frame Page gets that frame (merged onto any forced-attr PTNode there).
        pt_nodes = dict(m.pt_nodes)
        if built[m.src_id].space.stage is Stage.VS:
            leaf_level = RV.RiscvPageSizes.pt_leaf_level(built[m.src_id].pagesize)
            for level, node in list(pt_nodes.items()):
                if node.page is not None:
                    continue
                # LEAF and its numeric level name the same node. Keep the generated frame
                # declaration on the numeric key, where its resolved geometry already lives.
                if level is LEAF and leaf_level in pt_nodes:
                    continue
                pt_nodes[level] = dataclasses.replace(
                    node,
                    page=PTGPage(),
                )
            max_level = RV.RiscvPagingModes.max_levels(built[m.src_id].space.paging_mode) - 1
            for level in range(leaf_level + 1, max_level):
                pt_nodes.setdefault(
                    level,
                    PTNode(page=PTGPage()),
                )
        for level, frame_id in m.pt_node_frames.items():
            existing = pt_nodes.get(level)
            attrs = existing.attrs if existing is not None else {}
            pt_nodes[level] = PTNode(page=built[frame_id], attrs=attrs)
        mappings.append(Mapping(src=built[m.src_id], dst=built[m.dst_id], pt_nodes=pt_nodes))
    return built, mappings


def _declare_vs_root_frames(
    trb: "PageTableRequestBuilder", phys: Space, page_specs: Dict[str, _RawPageSpec], mapping_specs: List[_RawMapping], root_needs: _RootNeeds
) -> List[Tuple[Page, Page, Mapping]]:
    """Declare every unpinned VS map's root frame on its :class:`Space` (``root_frame``).

    A ``modify_pt`` / ``modify_nonleaf_pt`` map already pins its space's root frame --
    ``__ptroot::<map>`` rides in the mapping's ``pt_node_frames`` at the root level -- so
    such a space declares nothing here (the builder's root-pin detection sees the pin once
    the recipes are materialized). ``Space`` is frozen, so each root-bearing space is
    replaced in ``trb.spaces_by_name`` before materialization can reference it.

    The root pages (GPA drawn apart from its HPA) and their GPA -> HPA mappings are constructed but NOT added to
    the builder; they are returned ((root_hpa, root_gpa, mapping), in space order) so the
    caller hands them over alongside the materialized declarations as ordinary mappings.

    ``root_needs`` is what a root's HPA and the g-stage tables translating its GPA need.
    """
    declarations: List[Tuple[Page, Page, Mapping]] = []
    for map_name, space in list(trb.spaces_by_name.items()):
        if space.stage is not Stage.VS:
            continue
        root_level = RV.RiscvPagingModes.max_levels(space.paging_mode) - 1
        if any(page_specs[m.src_id].space_name == map_name and root_level in m.pt_node_frames for m in mapping_specs):
            continue
        if not any(page_specs[m.src_id].space_name == map_name for m in mapping_specs):
            continue
        gspace = trb.spaces_by_name[trb.gmap_of[map_name]]
        need, g_levels = root_needs.get(map_name, (None, {}))
        root_hpa = Page(
            space=phys,
            pagesize=RV.RiscvPageSizes.S4KB,
            addr=AddrSpec(
                qualifiers={
                    RV.AddressQualifiers.ADDRESS_DRAM,
                },
            ),
            needs=need.needs if need is not None else {},
        )
        if need is not None:
            trb.need_owners[root_hpa] = need.owner
        root_gpa = Page(
            space=gspace,
            pagesize=RV.RiscvPageSizes.S4KB,
            addr=AddrSpec(),
        )
        pt_nodes: Dict[Any, PTNode] = {LEAF: PTNode(attrs={"v": 1, "r": 1, "w": 1, "x": 1, "u": 1, "a": 1, "d": 1})}
        for glevel, g_need in g_levels.items():
            key = _put_needs(pt_nodes, glevel, 0, g_need, f"the pma_* requests on the root of '{map_name}'")
            trb.need_owners[pt_nodes[key]] = g_need.owner
        declarations.append((root_hpa, root_gpa, Mapping(src=root_gpa, dst=root_hpa, pt_nodes=pt_nodes)))
        trb.spaces_by_name[map_name] = dataclasses.replace(space, root_frame=root_gpa)
    return declarations


_HS_COPIED_BITS = ("x", "u", "pbmt")


def _emit_hs_mirror(trb: PageTableRequestBuilder, page_specs: Dict[str, _RawPageSpec], mapping_specs: List[_RawMapping]) -> None:
    """Mirror every runtime-map translation into the HS satp tree as VA -> final HPA.

    One mirror page per G leaf behind the source: ``SameAs`` the VA (piece 0) or ``OffsetFrom``
    it by ``k`` G leaves, sized min(VS leaf, G leaf); a single G leaf keeps the VS leaf size.
    Under a bare VS stage the source page is the GPA (VA == GPA). Leaves are v/r/w/a/d with
    x/u/PBMT copied from the VS leaf (bare VS: x=1 and a section's declared u, e.g. ``always_user``;
    a page_mapping's u follows the guest privilege)."""
    hs_map = trb.hs_map
    if hs_map is None:
        return
    runtime = trb.runtime_map
    gmap = trb.gmap_of[runtime]
    g_leaf = {m.src_id: m.dst_id for m in reversed(mapping_specs) if page_specs[m.src_id].space_name == gmap}
    base_attrs = {"v": 1, "r": 1, "w": 1, "a": 1, "d": 1}

    def mirror(src_id: str, k: int, delta: int, pagesize: RV.RiscvPageSizes, hpa_id: str, attrs: Dict[str, Any]) -> None:
        mirror_id = f"hs::{src_id}" + (f"#{k}" if k else "")
        rel = RecipeOffsetFrom(src_id, delta) if k else RecipeSameAs(src_id)
        page_specs[mirror_id] = _RawPageSpec(space_name=hs_map, pagesize=pagesize, addr=RecipeAddrSpec(relation=rel))
        mapping_specs.append(_RawMapping(src_id=mirror_id, dst_id=hpa_id, pt_nodes={LEAF: PTNode(attrs=attrs)}))

    def leaf_attrs(m: _RawMapping, bits: Tuple[str, ...]) -> Dict[str, Any]:
        leaf = m.pt_nodes.get(LEAF)
        attrs = dict(base_attrs)
        if leaf is not None:
            attrs.update({bit: leaf.attrs[bit] for bit in bits if bit in leaf.attrs})
        return attrs

    if trb._paging_mode_for_map(runtime) == RV.RiscvPagingModes.DISABLE:
        runtime_ids = {req.page_id for req in trb.page_reqs_by_map[runtime]}
        # A bare-VS page_mapping's leaf u is its G-stage u (seeded 1), not a guest U bit; it must
        # agree with a section at the same fixed MMIO GPA (--map_imsic_pages).
        guest_u = {"u": 1} if trb.featmgr.priv_mode == RV.RiscvPrivileges.USER else {}
        for m in [m for m in mapping_specs if m.src_id in runtime_ids]:
            attrs = dict(base_attrs, **guest_u) if m.src_id in trb.page_source_by_id else leaf_attrs(m, ("u",))
            mirror(m.src_id, 0, 0, page_specs[m.src_id].pagesize, m.dst_id, dict(attrs, x=1))
        return

    for m in [m for m in mapping_specs if page_specs[m.src_id].space_name == runtime]:
        src = page_specs[m.src_id]
        attrs = leaf_attrs(m, _HS_COPIED_BITS)
        pieces = [m.dst_id]
        while f"{m.dst_id}#{len(pieces)}" in g_leaf:
            pieces.append(f"{m.dst_id}#{len(pieces)}")
        if len(pieces) == 1:
            mirror(m.src_id, 0, 0, src.pagesize, g_leaf[m.dst_id], attrs)
            continue
        g_ps = page_specs[m.dst_id].pagesize
        g_bytes = RV.RiscvPageSizes.memory(g_ps)
        for k, gpa_id in enumerate(pieces[: RV.RiscvPageSizes.memory(src.pagesize) // g_bytes]):
            mirror(m.src_id, k, k * g_bytes, g_ps, g_leaf[gpa_id], attrs)


def _emit_address_request(req: _AddrReq, pages: Dict[str, _RawPageSpec], page_ids: set, mode_of_req: Dict[str, RV.RiscvPagingModes], twostage: bool, runtime_map: str) -> None:
    """A bare address (no page table) becomes a bare ``Page``: physical addresses live
    in the engine's physical leaf domain; linear ones live in the runtime map. A genuinely
    map-less "global" linear pool -- distinct from every VA space -- has no equivalent in
    the reference-based engine; the runtime map is the practical stand-in (the common case
    has exactly one VA space anyway). Under ``--private_maps`` the guarantee narrows: a
    bare linear scratch address is guaranteed unmapped in the runtime map but not
    independently reserved against every *other* private map's own VA pool."""
    if req.space_name is not None:
        space_name = req.space_name
    else:
        space_name = runtime_map if req.addr_type == RV.AddressType.LINEAR else _PHYS
    rewrite_pa = req.addr_type == RV.AddressType.PHYSICAL and not req.anchor_va
    addr = _rewrite_pa_relation(req.addr, page_ids, mode_of_req, twostage) if rewrite_pa else req.addr
    pages[req.request_id] = _RawPageSpec(space_name=space_name, pagesize=RV.RiscvPageSizes.S4KB, addr=addr, reserve_size=req.size)


def _finalize_translation(trb: PageTableRequestBuilder, built: Dict[str, Page]) -> Translation:
    """Package the object-keyed :class:`Translation` from the translator's recipes
    plus the id -> Page map materialization produced."""
    translation = Translation()
    for map_name, space in trb.spaces_by_name.items():
        translation.space_names[space] = map_name
    for page_id, names in trb.names_by_id.items():
        if page_id in built:
            translation.page_names[built[page_id]] = names
    for page_id, source in trb.page_source_by_id.items():
        if page_id in built:
            translation.page_source[built[page_id]] = source
    for page_id, name in trb.addr_names_by_id.items():
        if page_id in built:
            page = built[page_id]
            translation.addr_names[page] = name
            translation.addr_types[page] = trb.addr_types_by_id[page_id]
    for spec, page_id, is_page in trb.sections_raw:
        translation.sections.append((spec, built[page_id], is_page))
    for page in built.values():
        if page.addr.region is not None:
            translation.page_regions[page] = page.addr.region
    return translation


def _owner_name(trb: PageTableRequestBuilder, page_id: str) -> str:
    names = trb.names_by_id.get(page_id)
    if names is not None:
        return names[0]
    return trb.addr_names_by_id.get(page_id, page_id)


def _derived_label(trb: PageTableRequestBuilder, role: _DerivedRole) -> str:
    """What a RiescueD-synthesized page is for, in the directive's own names."""

    if role.kind is _RoleKind.ROOT:
        what = f"page-table root frame of address space '{role.owner}'"
    else:
        owner = _owner_name(trb, role.owner)
        if role.kind is _RoleKind.FRAME:
            what = f"page-table frame for {owner} at {'VS level' if role.vs else 'level'} {role.level}"
        elif role.kind is _RoleKind.WINDOW:
            what = f"page-table read-back window for {owner} at level {role.level}"
        elif role.kind is _RoleKind.DST:
            names = trb.names_by_id.get(role.owner)
            what = f"physical page {names[1]} of {owner}" if names is not None and names[1] else f"physical page of {owner}"
        elif role.kind is _RoleKind.GPA:
            what = f"guest-physical page of {owner}"
        else:
            raise AssertionError(role.kind)
    return f"host-physical backing of {what}" if role.backing else what


def _failure_labels(
    trb: PageTableRequestBuilder,
    built: Dict[str, Page],
    page_specs: Dict[str, _RawPageSpec],
) -> Dict[object, str]:
    """Consumer names for declarations that may appear in a RieMap failure."""

    labels: Dict[object, str] = {space: f"address space '{name}'" for name, space in trb.spaces_by_name.items()}
    labels.update({region: f"region {region_id}" for region_id, region in trb.regions_by_id.items()})
    for page_id, page in built.items():
        names = trb.names_by_id.get(page_id)
        spec = page_specs.get(page_id)
        if names is not None:
            labels[page] = f"{page_id} ({names[0]} -> {names[1]})"
        elif page_id in trb.addr_names_by_id:
            labels[page] = f"{page_id} ({trb.addr_names_by_id[page_id]})"
        elif spec is not None and spec.role is not None:
            labels[page] = f"{page_id} ({_derived_label(trb, spec.role)})"
        else:
            labels[page] = page_id
    return labels


def build_page_tables(
    pool,
    featmgr,
    rng: RandNum,
    extra_reserved_spans: Optional[List[Tuple[RV.AddressType, int, int]]] = None,
    on_plan: Optional[Callable[[DomainPlan], None]] = None,
) -> Tuple[AllocationResult, Translation]:
    """Translate ``pool``'s parsed directives and drive the riemap mapping engine.

    RiescueD translates its parsed directives into recipes (neutral riemap
    constraints described with RiescueD-internal string ids), materializes them into
    the mapping engine's frozen :class:`~riescue.riemap.request.Page` s +
    :class:`~riescue.riemap.request.Mapping` s, and drives a
    :class:`~riescue.riemap.builder.PageTableBuilder` -- which owns its own
    bookkeeping and allocates in any order -- getting back an
    :class:`~riescue.riemap.result.AllocationResult`.

    Every VS map's page maps VA -> GPA into its bound G map, and the G map maps that GPA to
    an independently drawn HPA. A single-stage map's PA lives in the engine's physical leaf
    domain (``builder.phys``); a bare VS-stage walks its G map (hgatp) directly.

    ``extra_reserved_spans`` are ``(type, start, size)`` intervals RiescueD has already
    committed to in its own space (section LMAs/VMAs, ``;#reserve_memory``, the
    code/runtime region) and declares to the builder as constraints to avoid.

    ``on_plan`` is called with RieMap's resolution of the ``pma_*`` / ``pmp_*`` needs (which
    region serves each, how many are created) before anything is placed.

    Returns the :class:`AllocationResult` plus the object-keyed :class:`Translation` it
    was built from, so the caller can re-attach RiescueD symbol names to the allocated
    addresses.
    """
    trb = PageTableRequestBuilder(pool, featmgr, rng).build()

    twostage = trb.twostage
    mode_by_map = {name: space.paging_mode for name, space in trb.spaces_by_name.items()}

    # Phase 1: build the mapping engine (spaces, regions). The page requests already
    # carry g-stage attribute forcing + reservation policy (resolved in the
    # translator); all paging geometry is derived by the builder's own pre-pass.
    builder = PageTableBuilder(
        rng=rng,
        memory=featmgr.memory,
        physical_addr_bits=featmgr.physical_addr_bits,
        reserved_spans=trb.reserved_spans + list(extra_reserved_spans or []),
        # The randomized decoy windows (as generic ExcludedRegion values). They carry
        # deliberately hostile attributes (no read permission, no AMO support), and a
        # masked one matches scattered windows all over the address space, so a page --
        # or a page-table frame, whose PTEs the walker reads implicitly -- landing in one
        # takes an access fault the test never asked for. The builder owns its own AddrGen,
        # so the exclusion has to be declared to it here. The list is held by reference so
        # loader truncation of non-emitted decoys remains visible.
        excluded_regions=pool.pma_random_exclusions,
        # Attr-aware coloring (always on) separates conflicting siblings (forced per-level
        # PTE bits + pinned modify_pt/modify_nonleaf frames ride in Mapping.pt_nodes).
    )
    for alias in pool.alias_exclusions:
        builder.exclude_region(alias)

    # Phase 2: convert each logical page request recipe into page/mapping recipes.
    reqs_by_id = {req.page_id: req for reqs in trb.page_reqs_by_map.values() for req in reqs}
    page_ids = set(reqs_by_id)
    mode_of_req = {req.page_id: mode_by_map[map_name] for map_name, reqs in trb.page_reqs_by_map.items() for req in reqs}
    gmap_of_req = {req.page_id: trb.gmap_of[map_name] for map_name, reqs in trb.page_reqs_by_map.items() if map_name in trb.gmap_of for req in reqs}
    page_specs: Dict[str, _RawPageSpec] = {}
    mapping_specs = _MappingList()
    # (src_page_id, level, window_id, frame_id) for every modify_pt read-back window.
    window_sink: List[Tuple[str, int, str, str]] = []
    # two-stage src_page_id -> (gpa_page_id, hpa_page_id)
    gpa_sink: Dict[str, Tuple[str, str]] = {}
    gpa_ctx = _GpaContext(
        windows=trb.gpa_windows,
        physical_addr_bits=featmgr.physical_addr_bits,
        guest_phys_addrs={r.request_id: r.space_name for r in trb.address_reqs if r.space_name is not None},
    )
    for map_name, requests in trb.page_reqs_by_map.items():
        mode = mode_by_map[map_name]
        gmap = trb.gmap_of.get(map_name)
        g_mode = trb._g_mode_for_map(map_name)
        for req in requests:
            _emit_page_mapping(
                req,
                map_name,
                gmap,
                mode,
                g_mode,
                twostage,
                page_ids,
                reqs_by_id,
                mode_of_req,
                gmap_of_req,
                page_specs,
                mapping_specs,
                req.page_id in trb.identity_page_ids,
                window_sink,
                gpa_sink,
                gpa_ctx,
            )
    for addr_req in trb.address_reqs:
        _emit_address_request(addr_req, page_specs, page_ids, mode_of_req, twostage, trb.runtime_map)
    page_specs.update(trb.gshadow_specs)

    # Phase 2.5: declare each unpinned VS map's root frame on its Space. The recipes
    # must exist first (a modify_pt family's root pin is read off them), and the
    # root-bearing spaces must be in place before any Page/Mapping references them.
    root_needs = _declare_root_needs(trb, page_specs, mapping_specs)
    root_declarations = _declare_vs_root_frames(trb, builder.phys, page_specs, mapping_specs, root_needs)
    # Phase 2.6: the HS satp tree mirroring the runtime map's composed VA -> HPA translation.
    _emit_hs_mirror(trb, page_specs, mapping_specs)

    # Phase 3: register spaces + regions, materialize every recipe into real
    # Page/Mapping objects (order-independent -- resolved by readiness, not by recipe
    # declaration order), and hand them to the builder.
    for space in trb.spaces_by_name.values():
        builder.add_space(space)
    for region in trb.regions:
        builder.add_region(region)
    built, mappings = _materialize(page_specs, mapping_specs, trb.spaces_by_name, builder.phys)
    for page in built.values():
        builder.add_page(page)
    for mapping in mappings:
        builder.add_mapping(mapping)
    for root_hpa, root_gpa, structural in root_declarations:
        builder.add_page(root_hpa)
        builder.add_page(root_gpa)
        builder.add_mapping(structural)

    translation = _finalize_translation(trb, built)
    translation.need_owners.update(trb.need_owners)
    for page_id, page in built.items():
        owner = page_specs[page_id].addr.owner
        if page.needs and owner is not None:
            translation.need_owners[page] = owner
    for raw, mapping in zip(mapping_specs, mappings):
        for (key, g_key), owner in raw.need_owners.items():
            node = mapping.pt_nodes[key]
            if g_key is not None:
                assert isinstance(node.page, PTGPage)
                node = node.page.pt_nodes[g_key]
            translation.need_owners[node] = owner
    for (space_name, glevel), owner in trb.root_need_owners.items():
        translation.need_owners[(trb.spaces_by_name[space_name], glevel)] = owner
    for src_id, level, window_id, frame_id in window_sink:
        if src_id in built and window_id in built and frame_id in built:
            translation.pt_windows.setdefault(built[src_id], []).append((level, built[window_id], built[frame_id]))
    for src_id, (gpa_id, hpa_id) in gpa_sink.items():
        if src_id in built:
            translation.page_gpa[built[src_id]] = built[gpa_id]
            translation.page_hpa[built[src_id]] = built[hpa_id]
    try:
        plan = builder.resolve_domains()
        if on_plan is not None:
            on_plan(plan)
        result = builder.build()
    except DomainConflict as error:
        owner = translation.need_owners.get(error.member)
        if owner is not None:
            error.context["directive"] = owner.source
            if owner.frame is not None:
                error.context["frame"] = owner.frame
        error.add_labels(_failure_labels(trb, built, page_specs))
        raise
    except RieMapError as error:
        error.add_labels(_failure_labels(trb, built, page_specs))
        raise
    return result, translation
