RieMap User Guide
=================

This guide covers the :class:`~riescue.riemap.builder.PageTableBuilder` Python API:
single- and two-stage translations, aliasing, page attributes, address constraints,
and failure reports. For the underlying concepts see :doc:`/reference/riemap/model`;
for a first example see the :doc:`tutorial </tutorials/riemap/index>`.

Typical build sequence:

1. Create a :class:`~riescue.riemap.memory.Memory`.
2. Create a :class:`~riescue.riemap.builder.PageTableBuilder`.
3. Add spaces, pages, and mappings (in any order), keeping the returned objects.
   Later lookups use those same instances.
4. Call :meth:`~riescue.riemap.builder.PageTableBuilder.build` and read the returned
   :class:`~riescue.riemap.result.AllocationResult` back using those same objects.

The examples below share this preamble:

.. code-block:: python

   import riescue.lib.enums as RV
   from riescue.lib.rand import RandNum
   from riescue.riemap.memory import Memory
   from riescue.riemap.builder import PageTableBuilder
   from riescue.riemap.request import LEAF, AddrSpec, Mapping, Page, PTGPage, PTNode, SameAs, Space, Stage

   memory = Memory.from_dict(
       {"dram": {"dram0": {"address": "0x80000000", "size": "0x80000000000000", "cacheable": True, "configurable": True}}}
   )

Single-stage mapping
--------------------

One VA space translating to physical memory. ``builder.phys``, the physical leaf
domain, is created by the builder, so the destination page just names it.

.. code-block:: python

   builder = PageTableBuilder(rng=RandNum(seed=1), memory=memory)
   va_space = builder.add_space(Space(paging_mode=RV.RiscvPagingModes.SV39))
   code = builder.add_page(Page(space=va_space, addr=AddrSpec(exact=0x1000)))
   code_pa = builder.add_page(Page(space=builder.phys, addr=AddrSpec(exact=0x80010000)))
   builder.add_mapping(Mapping(src=code, dst=code_pa, pt_nodes={
       LEAF: PTNode(attrs={"v": 1, "r": 1, "w": 0, "x": 1, "a": 1, "d": 1})}))
   result = builder.build()

   steps, pa = result.space(va_space).walk(0x1000)   # -> 0x80010000
   va, pa = result.address_of(code)                  # (0x1000, 0x80010000)

- ``Space`` declares an address domain. Because a mapping originates from it, it
  has a page table and a root register. ``Stage`` defaults to ``Stage.SINGLE``.
- The ``code`` page is drawn in ``va_space``'s pool; ``code_pa`` in the physical
  pool. ``AddrSpec(exact=...)`` pins each address.
- The ``Mapping`` is the leaf PTE tying VA ``0x1000`` to PA ``0x80010000``. PTE
  bits are declared per page-table node in ``pt_nodes``. ``LEAF`` resolves to the
  leaf level for the source pagesize, so callers need not name that level.
  See :ref:`page-table nodes <riemap-pt-nodes>` for node keys, frames, and sharing.
- Pass the same ``Space``/``Page`` instances to ``result.space(...)`` and
  ``result.address_of(...)``.

Free draws
~~~~~~~~~~

Omit ``addr`` (or give only masks) to let the builder pick an address from the
space's pool. A page's ``pagesize`` sets its alignment automatically; add
``AddrSpec(and_mask=..., or_mask=...)`` to constrain the draw further.

.. code-block:: python

   big = builder.add_page(Page(space=va_space, pagesize=RV.RiscvPageSizes.S2MB))
   big_pa = builder.add_page(Page(space=builder.phys, pagesize=RV.RiscvPageSizes.S2MB))

Two-stage mapping (VA to GPA to PA)
-----------------------------------

A two-stage translation uses two table-bearing spaces: a ``Stage.VS`` space and a
``Stage.G`` space. Because the ``G`` space is itself a mapping source (it originates
GPA-to-PA leaves) as well as a mapping target, it is rooted with an ``hgatp``.

General (non-identity) G-stage
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Declare both spaces, a page in each, a physical page, and two explicit mappings. The
GPA and HPA are independent addresses, so the G-stage remaps the GPA to a different
PA.

.. code-block:: python

   builder = PageTableBuilder(rng=RandNum(seed=1), memory=memory)
   vs_space = builder.add_space(Space(paging_mode=RV.RiscvPagingModes.SV39, stage=Stage.VS))
   g_space = builder.add_space(Space(paging_mode=RV.RiscvPagingModes.SV39, stage=Stage.G))

   va = builder.add_page(Page(space=vs_space, addr=AddrSpec(exact=0x3000)))
   gpa = builder.add_page(Page(space=g_space, addr=AddrSpec(exact=0x5000)))
   hpa = builder.add_page(Page(space=builder.phys, addr=AddrSpec(exact=0x80040000)))

   leaf = {"v": 1, "r": 1, "w": 1, "a": 1, "d": 1}
   # Every VS table frame below the root needs an explicit G-stage identity
   # (PTGPage or a pinned Stage.G Page with its own GPA-to-HPA mapping).
   builder.add_mapping(Mapping(src=va, dst=gpa, pt_nodes={
       LEAF: PTNode(attrs=leaf),
       0: PTNode(page=PTGPage(identity=True)),
       1: PTNode(page=PTGPage(identity=True)),
   }))
   builder.add_mapping(Mapping(src=gpa, dst=hpa, pt_nodes={LEAF: PTNode(attrs=leaf)}))
   result = builder.build()

   _steps, gpa_addr = result.space(vs_space).walk(0x3000)   # VA 0x3000 -> GPA 0x5000
   _steps, hpa_addr = result.space(g_space).walk(gpa_addr)  # GPA 0x5000 -> HPA 0x80040000
   assert result.space(g_space).is_gstage

Every VS-stage table frame below the root needs an explicit G-stage identity
(a ``PTGPage`` on that level, or a pinned ``Stage.G`` ``Page`` with its own
GPA-to-HPA mapping). :meth:`~riescue.riemap.builder.PageTableBuilder.add_two_stage_mapping`
attaches those ``PTGPage`` s; a hand-written ``add_mapping`` must declare
them or ``build()`` raises.

Identity G-stage
~~~~~~~~~~~~~~~~

When GPA should equal HPA, pin the GPA page ``SameAs`` the HPA page.
:meth:`~riescue.riemap.builder.PageTableBuilder.add_two_stage_mapping` adds the
physical HPA page, creates the GPA page pinned
``SameAs`` it, adds both the VA-to-GPA and GPA-to-HPA mappings, and derives the
G-stage leaf's PTE attributes.

.. code-block:: python

   builder = PageTableBuilder(rng=RandNum(seed=1), memory=memory)
   va_space = builder.add_space(Space(paging_mode=RV.RiscvPagingModes.SV39, stage=Stage.VS))
   gpa_space = builder.add_space(Space(paging_mode=RV.RiscvPagingModes.SV39, stage=Stage.G))

   p = builder.add_page(Page(space=va_space, addr=AddrSpec(exact=0x2000)))
   p_hpa = Page(space=builder.phys, addr=AddrSpec(exact=0x80030000))

   gpa_page = builder.add_two_stage_mapping(
       va_page=p,
       hpa_page=p_hpa,
       gpa_space=gpa_space,
       attrs={"v": 1, "r": 1, "w": 1, "x": 1, "a": 1, "d": 1},
       vs_pagesize=RV.RiscvPageSizes.S4KB,
       gstage_mode=RV.RiscvPagingModes.SV39,
   )
   result = builder.build()

   _steps, gpa = result.space(va_space).walk(0x2000)     # VA -> GPA
   _steps, hpa = result.space(gpa_space).walk(gpa)       # GPA -> HPA (== GPA)

``add_two_stage_mapping`` registers ``p_hpa``; do not also call ``add_page`` on
it. It returns the new GPA page (``gpa_page`` above). Writing the same shape by
hand means the HPA page, a GPA page with ``AddrSpec(relation=SameAs(p_hpa))``,
the two leaf mappings, **and** ``PTGPage`` identities on every VS table frame
below the root. Use the helper unless you need fields it does not set.

Aliasing
--------

Aliasing maps two virtual addresses to the same physical page. Use
:class:`~riescue.riemap.request.SameAs` on a page's ``AddrSpec`` to pin one address
equal to another's; the shared address is reserved only once. Here two VAs share one
physical page with different permissions:

.. code-block:: python

   builder = PageTableBuilder(rng=RandNum(seed=1), memory=memory)
   va_space = builder.add_space(Space(paging_mode=RV.RiscvPagingModes.SV39))

   va_ro = builder.add_page(Page(space=va_space, addr=AddrSpec(exact=0x1000)))
   va_rw = builder.add_page(Page(space=va_space, addr=AddrSpec(exact=0x2000)))
   shared = builder.add_page(Page(space=builder.phys, addr=AddrSpec(exact=0x80050000)))
   shared_alias = builder.add_page(Page(space=builder.phys, addr=AddrSpec(relation=SameAs(shared))))

   builder.add_mapping(Mapping(src=va_ro, dst=shared,       pt_nodes={LEAF: PTNode(attrs={"v": 1, "r": 1, "w": 0, "a": 1, "d": 1})}))
   builder.add_mapping(Mapping(src=va_rw, dst=shared_alias, pt_nodes={LEAF: PTNode(attrs={"v": 1, "r": 1, "w": 1, "a": 1, "d": 1})}))
   result = builder.build()

   _steps, pa_ro = result.space(va_space).walk(0x1000)
   _steps, pa_rw = result.space(va_space).walk(0x2000)
   assert pa_ro == pa_rw == 0x80050000    # same physical page, different permissions

Two related relations live on ``AddrSpec.relation``:

- :class:`~riescue.riemap.request.OffsetFrom` -- this address equals another's plus a
  fixed ``delta`` (a linked child, or a buddy page). The derived span is reserved.
- :class:`~riescue.riemap.request.DerivedFrom` -- this address is
  ``((source & and_mask) ^ not_mask) | or_mask`` of another's address, with an
  optional ``random_mask`` filling the unselected bits with a fresh draw.

Both take the target ``Page`` object directly, the same way ``SameAs`` does above --
for example ``AddrSpec(relation=OffsetFrom(parent, delta=0x1000))``.

Page attributes
---------------

A mapping declares its PTE bits per page-table node:
``pt_nodes[LEAF].attrs`` are the leaf PTE's attributes and each non-leaf node carries
its own. Pass base attribute names; the builder expands them to per-level PTE fields,
including levels not listed in ``pt_nodes``.

Standard PTE bits (0 or 1 unless noted):

.. list-table::
   :header-rows: 1
   :widths: 18 82

   * - Attribute
     - Meaning
   * - ``v``
     - Valid.
   * - ``r`` / ``w`` / ``x``
     - Read / Write / Execute.
   * - ``u``
     - User-mode accessible.
   * - ``g``
     - Global.
   * - ``a`` / ``d``
     - Accessed / Dirty (default to 1 if unset).
   * - ``pbmt``
     - Page-based memory type (Svpbmt).
   * - ``n``
     - NAPOT (Svnapot); auto-set for 64 KiB pages.
   * - ``rsw`` / ``reserved``
     - Reserved-for-software / reserved PTE bits.

Page size is set on the ``Page``, not with a PTE attribute:

.. code-block:: python

   huge = builder.add_page(Page(space=va_space, pagesize=RV.RiscvPageSizes.S2MB))

Valid sizes are ``S4KB``, ``S64KB``, ``S4MB``, ``S2MB``, ``S1GB``, ``S512GB``,
``S256TB`` (``RV.RiscvPageSizes``), subject to the paging mode -- see the
:ref:`page-size table <riemap-page-sizes>`.

To target one page-table level you name that level: a ``pt_nodes`` key is an
architectural level int in the source's own stage, so level 1's PTE bits are
``pt_nodes={1: PTNode(attrs={...})}``.

Two surfaces take an attribute dict with the level spelled into the attribute
name -- :meth:`~riescue.riemap.builder.PageTableBuilder.add_two_stage_mapping`'s
``attrs`` and the :doc:`JSON frontend </reference/riemap/json_reference>` -- and expand it
into ``pt_nodes``:

- ``{attr}_level{n}`` overrides ``attr`` at VS/single-stage level ``n``. Which level is
  the leaf follows from the pagesize, and is not always 0: it is 0 for 4 KiB and 64 KiB,
  1 for 2 MiB (and Sv32's 4 MiB), 2 for 1 GiB, 3 for 512 GiB, 4 for 256 TiB.
  ``LEAF`` selects the leaf level for the pagesize so callers need not compute it.
- ``{attr}_level{vs}_glevel{g}`` overrides it at a specific VS level under a specific
  G-stage level (two-stage). The symbolic
  :ref:`g-stage forcing attributes <riemap-gstage-forcing-attrs>` (for example
  ``a_leaf_gnonleaf``) are accepted in the same dicts.

G-stage geometry
~~~~~~~~~~~~~~~~

A ``Mapping`` is one stage, so it carries no second-stage geometry of its own. In a
two-stage build that geometry lives on the objects it describes:

- the g-stage translation of a VS leaf's target is that target's own geometry,
  ``dst.pagesize`` -- ``dst`` is a ``Stage.G`` page whose own ``Mapping`` *is* the
  GPA-to-HPA leaf. For a bare-g-stage source (a space walked with the VS stage disabled,
  whose guest walks ``hgatp`` directly) the source page is that leaf, so it is
  ``src.pagesize``.
- the g-stage translation of a non-leaf node's frame is that node's own ``pagesize``:
  the :class:`~riescue.riemap.request.PTGPage`'s for an identity RieMap synthesizes, or
  the pinned frame ``Page``'s.

:meth:`~riescue.riemap.builder.PageTableBuilder.add_two_stage_mapping` sets both:
the leaf geometry from ``hpa_page.pagesize``, which the GPA page it creates
inherits, and the synthesized non-leaf identities' from its
``gstage_nonleaf_pagesize`` argument.

Finite policy choices (``Choice``)
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Use :class:`~riescue.riemap.request.Choice` when several values are legal but one is
preferred. A scalar is always a hard requirement.

.. code-block:: python

   from riescue.riemap.request import Choice, PTGPage

   gstage_frame = PTGPage(
       pagesize=Choice(
           preferred=RV.RiscvPageSizes.S1GB,
           alternatives=(
               RV.RiscvPageSizes.S2MB,
               RV.RiscvPageSizes.S4KB,
           ),
       ),
       identity=True,
   )

RieMap tries the preferred value first. When the frame cannot be placed at that size,
or the placement leads to a conflict elsewhere, the search backtracks to the other
legal pagesizes, largest first (here 2 MiB, then 4 KiB), and as a last
resort retries with every such frame at its smallest legal pagesize. The preference is
read from the mappings sharing the frame when the search places it; a mapping that
joins the frame afterwards must allow the chosen size but cannot change it. Each
candidate's translated coverage is a hard correctness constraint while that candidate
is tried. An empty ``alternatives`` tuple is legal but equivalent to a hard scalar.

Choices can also be used for choice-valued ``PTNode.attrs``. Use
``PTNode.choice=Choice(...)`` when attributes are correlated and must switch as one
whole-node variant rather than field by field. Attribute choices are not searched: they
resolve once, to the value the most sharers of the node prefer. See
:ref:`Hard constraints and choices <riemap-choice-model>` for the model contract.

.. _riemap-pt-nodes:

Page-table nodes
----------------

By default the builder synthesizes every intermediate page-table node and may
share frames when attributes allow; you declare only the leaf. To control a node --
pin its frame, force its PTE bits, or alias and recurse tables -- name it in the same
``pt_nodes`` dict.

``pt_nodes`` maps a walk level to a :class:`~riescue.riemap.request.PTNode`. The key
is an architectural level int in the source's own stage, or the ``LEAF`` sentinel,
which resolves to the source pagesize's leaf level. A ``PTNode`` carries a ``page``
(the frame backing that node; ``None`` lets the builder allocate and share it) and
``attrs`` (that level's PTE bits, as plain base names). A missing level is auto.
``pt_nodes`` is the only place a mapping's PTE bits come from; where the ``LEAF`` node
leaves a base name unset, the builder falls back to that page's default base bit, then
``{base}_level0`` if present, so a partial leaf declaration still yields a complete PTE. See
:doc:`the model </reference/riemap/model>` for the frame-vs-node distinction and
attribute-based sharing.

Compatible node declarations may share one table. When a table's finite PTE-slot
capacity would be exceeded, the builder may instead distribute compatible mappings
across multiple feasible tables; callers must not rely on one table per mapping or
per attribute signature. A ``PTGPage``'s ``pagesize`` defines its synthesized
frame's geometry, while its ``pt_nodes`` declare PTE bits only. Use an explicit
``Page.reserve_size`` when a caller needs exclusive address coverage over a bounded
window. Use ``Page.reserve_granule`` to reserve
``align_down(address, granule) .. align_up(address + reserve_size, granule)`` in the
page's address domain without allocating that much DRAM -- for example when a walk
slot must stay exclusive because runtime code rewrites its tables. A matching
``reserve_size`` would allocate the full DRAM span.

Single-stage
~~~~~~~~~~~~

.. code-block:: python

   builder = PageTableBuilder(rng=RandNum(seed=1), memory=memory)
   os_space = builder.add_space(Space(paging_mode=RV.RiscvPagingModes.SV39))
   leaf = {"v": 1, "r": 1, "w": 1, "a": 1, "d": 1}

   # (1) common case -- auto leaf (LEAF resolves to this mapping's leaf level)
   va = builder.add_page(Page(space=os_space, addr=AddrSpec(exact=0x1000)))
   pa = builder.add_page(Page(space=builder.phys, addr=AddrSpec(exact=0x80010000)))
   builder.add_mapping(Mapping(src=va, dst=pa, pt_nodes={LEAF: PTNode(attrs=leaf)}))

   # (2) pin the level-1 frame and force its pointer PTE (D=0); no subtree reservation
   node1 = builder.add_page(Page(space=builder.phys))          # frame: holds 512 PTEs
   va2 = builder.add_page(Page(space=os_space, addr=AddrSpec(exact=0x2000)))
   pa2 = builder.add_page(Page(space=builder.phys, addr=AddrSpec(exact=0x80020000)))
   builder.add_mapping(Mapping(src=va2, dst=pa2, pt_nodes={
       LEAF: PTNode(attrs=leaf),
       1:    PTNode(page=node1, attrs={"d": 0})}))

   # (3) aliased tables -- two VAs whose level-1 node is one physical frame
   shared = builder.add_page(Page(space=builder.phys))
   va_a = builder.add_page(Page(space=os_space))
   va_b = builder.add_page(Page(space=os_space))
   pa_a = builder.add_page(Page(space=builder.phys))
   pa_b = builder.add_page(Page(space=builder.phys))
   builder.add_mapping(Mapping(src=va_a, dst=pa_a, pt_nodes={LEAF: PTNode(attrs=leaf), 1: PTNode(page=shared)}))
   builder.add_mapping(Mapping(src=va_b, dst=pa_b, pt_nodes={LEAF: PTNode(attrs=leaf), 1: PTNode(page=shared)}))

   # (4) recursive self-map -- the Sv39 root frame (level 2) is also the leaf target
   root = builder.add_page(Page(space=builder.phys))
   va_self = builder.add_page(Page(space=os_space))
   builder.add_mapping(Mapping(src=va_self, dst=root, pt_nodes={LEAF: PTNode(attrs=leaf), 2: PTNode(page=root)}))

Two-stage
~~~~~~~~~

In a two-stage build a pinned VS-stage node's frame is a ``Stage.G``-space page: its
GPA, HPA, and g-stage attributes all come from that frame page's *own* mapping (its
g-stage leaf). Declare the frame's g-stage leaf, then pin the frame into the VS
mapping's ``pt_nodes``.

.. code-block:: python

   builder = PageTableBuilder(rng=RandNum(seed=1), memory=memory)
   vs = builder.add_space(Space(paging_mode=RV.RiscvPagingModes.SV39, stage=Stage.VS))
   g = builder.add_space(Space(paging_mode=RV.RiscvPagingModes.SV39, stage=Stage.G))
   leaf = {"v": 1, "r": 1, "w": 1, "a": 1, "d": 1}

   def gpa_with_gstage_leaf(attrs):
       """A GPA page plus its identity g-stage leaf (GPA == HPA), so it is reachable."""
       gpa = builder.add_page(Page(space=g))
       hpa = builder.add_page(Page(space=builder.phys, addr=AddrSpec(relation=SameAs(gpa))))
       builder.add_mapping(Mapping(src=gpa, dst=hpa, pt_nodes={LEAF: PTNode(attrs=attrs)}))
       return gpa

   # (1) auto two-stage identity via the convenience wrapper
   va = builder.add_page(Page(space=vs, addr=AddrSpec(exact=0x3000)))
   hpa = Page(space=builder.phys, addr=AddrSpec(exact=0x80030000))
   builder.add_two_stage_mapping(
       va_page=va, hpa_page=hpa, gpa_space=g, attrs=dict(leaf, x=1),
       vs_pagesize=RV.RiscvPageSizes.S4KB, gstage_mode=RV.RiscvPagingModes.SV39)

   # (2) pin the VS level-1 node into a specific G-stage frame; its GPA/HPA/g-stage
   #     attrs come from that frame's own g-stage leaf, declared here (X=1)
   gnode = builder.add_page(Page(space=g))
   gnode_hpa = builder.add_page(Page(space=builder.phys, addr=AddrSpec(relation=SameAs(gnode))))
   builder.add_mapping(Mapping(src=gnode, dst=gnode_hpa, pt_nodes={LEAF: PTNode(attrs=dict(leaf, x=1))}))
   va2 = builder.add_page(Page(space=vs))
   # Level 0 still needs a G-stage identity; level 1 is the pinned frame.
   builder.add_mapping(Mapping(src=va2, dst=gpa_with_gstage_leaf(leaf),
       pt_nodes={LEAF: PTNode(attrs=leaf), 0: PTNode(page=PTGPage(identity=True)), 1: PTNode(page=gnode)}))

   # (3) force W=0 on the g-stage PTE of a VS level-1 node (address still auto):
   #     declare the frame with its own g-stage leaf forcing W=0, then pin it
   gnode2 = builder.add_page(Page(space=g))
   gnode2_hpa = builder.add_page(Page(space=builder.phys, addr=AddrSpec(relation=SameAs(gnode2))))
   builder.add_mapping(Mapping(src=gnode2, dst=gnode2_hpa,
       pt_nodes={LEAF: PTNode(attrs={"v": 1, "r": 1, "w": 0, "x": 1, "a": 1, "d": 1})}))
   va3 = builder.add_page(Page(space=vs))
   builder.add_mapping(Mapping(src=va3, dst=gpa_with_gstage_leaf(leaf),
       pt_nodes={LEAF: PTNode(attrs=leaf), 0: PTNode(page=PTGPage(identity=True)), 1: PTNode(page=gnode2)}))

   # (4) aliased VS node shared by two guests' walks (recursive-guest-table tests)
   shared_g = builder.add_page(Page(space=g))
   shared_g_hpa = builder.add_page(Page(space=builder.phys, addr=AddrSpec(relation=SameAs(shared_g))))
   builder.add_mapping(Mapping(src=shared_g, dst=shared_g_hpa, pt_nodes={LEAF: PTNode(attrs=dict(leaf, x=1))}))
   va_x = builder.add_page(Page(space=vs))
   va_y = builder.add_page(Page(space=vs))
   shared_node = {LEAF: PTNode(attrs=leaf), 0: PTNode(page=PTGPage(identity=True)), 1: PTNode(page=shared_g)}
   builder.add_mapping(Mapping(src=va_x, dst=gpa_with_gstage_leaf(leaf), pt_nodes=dict(shared_node)))
   builder.add_mapping(Mapping(src=va_y, dst=gpa_with_gstage_leaf(leaf), pt_nodes=dict(shared_node)))

A VS space under a G space does not need an explicit ``Space.root_frame`` -- the
builder synthesizes a reachable root when none is declared. Pin the root only when
you need a specific frame (recursive tables, read-back windows).

Address constraints and regions
-------------------------------

An :class:`~riescue.riemap.request.AddrSpec` determines one address. Exactly one
determination applies, checked in order:

1. ``exact`` -- pin the value.
2. ``relation`` -- ``SameAs`` / ``OffsetFrom`` / ``DerivedFrom`` (above).
3. ``region`` -- draw inside a :class:`~riescue.riemap.request.MemoryRegion`.
4. otherwise a free draw subject to ``and_mask`` (alignment / clear bits),
   ``or_mask`` (set bits), ``bits`` (address width), and ``qualifiers`` (a set of
   ``RV.AddressQualifiers``).

A :class:`~riescue.riemap.request.MemoryRegion` is geometry the solver places
(fixed ``base``, or floating when ``base`` is ``None``); it has no associated
payload type. A caller that associates payload with a region (PMA attributes, a
named custom range, ...) keeps a ``MemoryRegion -> payload`` map keyed by object
identity. Register regions with
:meth:`~riescue.riemap.builder.PageTableBuilder.add_region` and read placements back
with :meth:`~riescue.riemap.result.AllocationResult.region_base`.

.. code-block:: python

   from riescue.riemap.request import MemoryRegion

   region = builder.add_region(MemoryRegion(size=0x100000))
   probe = builder.add_page(Page(space=builder.phys, addr=AddrSpec(region=region)))
   result = builder.build()

   base = result.region_base(region)
   addr = result.address(probe)
   assert base <= addr < base + region.size

Spans and needs-regions
~~~~~~~~~~~~~~~~~~~~~~~

``Page.span`` (:class:`~riescue.riemap.request.Span`) names the bytes inside a page a
consumer addresses: ``size`` bytes at an ``offset`` that is a multiple of ``align``,
drawn by RieMap once the page is placed unless pinned. ``and_mask`` / ``or_mask``
constrain the span's start address like an ``AddrSpec``'s. The span stays inside the bytes
the page backs (``reserve_size``, else its pagesize). The same offset carries to every
source page of the page's mapping chain, so it stays inside the smallest leaf on the way;
:meth:`~riescue.riemap.result.AllocationResult.span_of` reports ``(start, size)`` for each.

``Page.needs`` maps an :class:`~riescue.riemap.request.AttrDomain` (compared by identity; one
per kind of region, e.g. one for PMA and one for PMP) to a
:class:`~riescue.riemap.request.MemoryRegion` the span must lie in. Needs
apply to physical pages (the HPA of a two-stage chain) and are not added to the builder.
A floating needs-region is NAPOT (``align == size``, a power of two) and either contains
the page (``size >= max(pagesize, reserve_size)``) or lies inside it, so a 64 B region can
sit inside a 2 MiB page and a 4 KiB page inside a 64 KiB region. A fixed needs-region
may straddle the page. Regions of one domain stay disjoint; regions of different domains
nest. No other page or page-table frame lands in a floating needs-region. Contradictions
(a span larger than a region, fixed regions leaving no room, a region that contains one
member and lies inside another, or one that would nest inside a larger needs-region of its
pages while it also has ``region`` / ``within`` members) fail instead of resizing anything.
The search only keeps a page base that leaves its span and interior regions a placement.
Floating needs-regions that contain their pages are placed before the search, so when a solve
with any floating needs-region fails, the builder reruns the whole allocation on fresh draws
(up to 8 attempts in total) before raising. Failures name the needs-region, its domain and the
region it clashes with; name a domain in them with ``error.add_labels({domain: "..."})``.

.. code-block:: python

   PMA, PMP = AttrDomain(), AttrDomain()
   pma = MemoryRegion(size=0x1000, align=0x1000)
   pmp = MemoryRegion(size=0x40, align=0x40)
   pa = builder.add_page(Page(space=builder.phys, pagesize=RV.RiscvPageSizes.S2MB,
                              span=Span(size=0x40, align=0x40), needs={PMA: pma, PMP: pmp}))
   result = builder.build()
   start, size = result.span_of(pa)
   assert result.region_base(pmp) <= start and start + size <= result.region_base(pmp) + 0x40

.. _riemap-attribute-domains:

Attribute domains
~~~~~~~~~~~~~~~~~

An :class:`~riescue.riemap.request.AttrDomain` with a
:class:`~riescue.riemap.labels.LabelSpace` lets a page or page-table frame say what it needs
and leaves the region to RieMap. A :class:`~riescue.riemap.request.Need` carries a cube (the
labels it accepts); the domain says which labels a new region may take (``legal``, most
preferred first), how many regions may be created (``budget``), the smallest size of one
(``min_region``) and the regions that already exist (``hosts``). Labels are opaque to RieMap.

.. code-block:: python

   from riescue.riemap.labels import AttrField, LabelSpace
   from riescue.riemap.request import AttrDomain, Host, Need

   space = LabelSpace((AttrField("kind", ("ram", "device")), AttrField("write", (False, True), ordered=True)))
   ram_ro = space.label({"kind": "ram", "write": False})
   rom = Host(region=MemoryRegion(size=0x10000, base=0x8000_0000), label=ram_ro)
   attrs = AttrDomain(space=space, legal=(space.label({"kind": "ram", "write": True}), ram_ro), budget=4, hosts=(rom,))

   read_only = Need(space.cube({"write": [False]}), share="ro")
   page = builder.add_page(Page(space=builder.phys, needs={attrs: read_only}))
   leaf = PTNode(attrs=leaf_attrs, needs={attrs: Need(space.cube({"kind": ["ram"]}), size=0x1000, share="tables")})

   plan = builder.resolve_domains()          # which region serves each need; nothing is placed
   result = builder.build()
   placed = result.domain_region(page, attrs)  # base, size, labels, created, host, members

:meth:`~riescue.riemap.builder.PageTableBuilder.resolve_domains` binds members in declaration
order (pages, page-table frames, root frames, then ``join`` needs), each to the first of:

1. **A host**: the first one, in the order offered, whose label satisfies the cube, whose
   ``option`` equals the need's, that is large enough and has room left, that ends inside
   the member's address width and, for a page-table frame, lies in DRAM. A host with
   ``label=None`` is settable: the first need it serves fixes its label to the first legal one
   the cube admits.
   Hosts may overlap. A page served by a host stays out of every other labelled host that
   overlaps it without covering it (``PlannedRegion.shadows``), and out of the builder's
   ``excluded_regions``, except one that covers the host itself.
2. **A region created earlier** for an equal ``(cube, option, share)`` by a member with the same
   address qualifiers and of the same kind (page or page-table frame). A ``share`` of ``None``
   never shares.
3. **A new region**, labelled with the first legal label that satisfies the cube and counted
   against the budget.

Otherwise :class:`~riescue.riemap.domains.DomainConflict` names the member, the domain and
the reason (:class:`~riescue.riemap.domains.NeedFailure`): the cube leaves a field no value, no
legal label has the requested field, or no region is left to create.

A member that needs several domains at once gets one region labelled in each and counted
against each budget; it does not use hosts. A need with an ``exact_size`` gets a region of
exactly that size (rounded up to a power of two and to ``min_region``) that nothing shares; a
page with one gets a region per domain and its ``span`` lies in each, as with needs-regions
above. A ``join`` need creates nothing: it rides in a region another need created, picked at
random among those whose labels satisfy its cubes, and is dropped when there is none.

A created region is a power of two, aligned to its size, at least ``min_region`` and large
enough for every member (each counted as the larger of its bytes and its alignment), plus one
spare frame per frame size when it holds page-table frames. Its address qualifiers are those
of its member pages. The plan and the result list every region that serves a need, with the
members bound to it: pages, the :class:`~riescue.riemap.request.PTNode` of a frame, and
``(space, g-level or None)`` for a root declared with ``Space.root_needs`` /
``root_g_needs``.

Excluding windows from automatic allocation
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Pass ``excluded_regions`` to :class:`~riescue.riemap.builder.PageTableBuilder` to
keep every *automatically drawn* address (free pages, auto-allocated page-table
node frames, ...) out of a set of physical windows -- for example, a caller that
tracks decoy PMA regions the page tables must never overlap. Each entry is an
:class:`~riescue.riemap.addrgen.types.ExcludedRegion`, built with
``ExcludedRegion.from_interval(start, end)`` for a contiguous half-open span or
``ExcludedRegion.from_mask(mask, value)`` for a masked set. The list is held by
reference, so truncating or extending it later changes what subsequent draws
avoid.

Exclusions do not relocate exact addresses, relations, fixed ``MemoryRegion.base``,
or ``AddrSpec(region=...)`` placements. Region members are allocated inside the
region under their masks and pagesize alignment (no platform qualifiers). Free
draws skip excluded windows. ``AddrSpec.exclude`` overrides the builder exclusion
set for AddrGen draws (``()`` disables it); use
``AddrSpec(region=region, exclude=())`` when a region member must use an address
that is also in ``excluded_regions``.

.. code-block:: python

   from riescue.riemap.addrgen.types import ExcludedRegion

   decoy_window = ExcludedRegion.from_interval(0x9000_0000, 0x9010_0000)
   builder = PageTableBuilder(rng=RandNum(seed=1), memory=memory, excluded_regions=[decoy_window])

Reading back a build
--------------------

:meth:`~riescue.riemap.builder.PageTableBuilder.build` returns an
:class:`~riescue.riemap.result.AllocationResult`. Accessors take the same
``Space`` / ``Page`` / ``MemoryRegion`` instances used at declaration time:

- :meth:`~riescue.riemap.result.AllocationResult.space` returns a
  :class:`~riescue.riemap.result.SpaceResult` exposing
  :attr:`~riescue.riemap.result.SpaceResult.root_addr`,
  :attr:`~riescue.riemap.result.SpaceResult.paging_mode`,
  :attr:`~riescue.riemap.result.SpaceResult.is_gstage`,
  :meth:`~riescue.riemap.result.SpaceResult.walk`,
  :meth:`~riescue.riemap.result.SpaceResult.tables`, and
  :meth:`~riescue.riemap.result.SpaceResult.pte_entries`.
- :meth:`~riescue.riemap.result.AllocationResult.address_of` returns a mapped
  page's ``(src_addr, dst_addr)`` (VA and GPA for a VS leaf; GPA and HPA for a
  G leaf -- not a full two-stage walk to HPA);
  :meth:`~riescue.riemap.result.AllocationResult.address` returns a
  single resolved address for a bare (unmapped) page.
- :meth:`~riescue.riemap.result.AllocationResult.physical_intervals` /
  :meth:`~riescue.riemap.result.AllocationResult.linear_intervals` return the spans
  RieMap occupied.

.. code-block:: python

   space = result.space(va_space)
   # Where the bytes live: build a memory image (or a linker section) from this.
   for table in space.tables():
       for entry in table.entries:
           load(table.backing_addr + table.entry_size * entry.index, entry.value)
   # The walk domain: these keys are the ones walk() reports as WalkStep.pte_addr, so a
   # VS table under a non-identity g-stage appears at its GPA, not at its host frame.
   for pte_addr, pte_value in space.pte_entries():
       ...

``AllocationResult`` does not define symbol names for pages or spaces. If you need to
print or log something human-readable, keep a ``dict`` mapping each ``Page``/``Space``
to a label as you build it, and look names up by the same object you pass to
``AllocationResult``.

.. _riemap-when-placement-fails:

When placement fails
--------------------

An expected failure raises a :class:`~riescue.riemap.errors.RieMapError` subclass:
:class:`~riescue.riemap.errors.ConstraintConflict` for declarations that cannot all
hold (``TopologyConflict`` for page-table topology), :class:`~riescue.riemap.errors.AllocationConflict` and
:class:`~riescue.riemap.errors.AddressSpaceExhausted` for placement failures, and
:class:`~riescue.riemap.errors.PlanningExhausted` when the page-table frames cannot be
placed or the search runs out of backtracks. The error carries structured fields, so
callers need not parse its text:

- ``kind`` (a :class:`~riescue.riemap.errors.FailureKind`) and ``phase`` (a
  :class:`~riescue.riemap.errors.FailurePhase`) classify the failure.
- ``summary`` and ``reason`` state what failed and why.
- ``participants`` are the declarations involved, each a
  :class:`~riescue.riemap.errors.FailureParticipant` with a role and a description.
- ``site`` locates the conflict (space, level, slot, frame, address, or span);
  ``context`` and ``hints`` add facts and possible fixes.
- ``explanation`` is the search's
  :class:`~riescue.riemap.conflict.ConflictExplanation` when the failure came from a
  search conflict.

:meth:`~riescue.riemap.errors.RieMapError.format_diagnostic` renders all of this as a
report; ``str(error)`` is the short error message followed by that report, and the
``riemap`` CLI prints the report to stderr.

Naming declarations
~~~~~~~~~~~~~~~~~~~

Declarations carry no names, so a report names them by shape ("unnamed 4KB page in
single-stage SV39 space") until the caller attaches its own names with
:meth:`~riescue.riemap.errors.RieMapError.add_labels`, keyed by the same objects
passed to the builder. Here two exact pins overlap:

.. code-block:: python

   from riescue.riemap.errors import RieMapError

   builder = PageTableBuilder(rng=RandNum(seed=1), memory=memory)
   va_space = builder.add_space(Space(paging_mode=RV.RiscvPagingModes.SV39))
   leaf = {"v": 1, "r": 1, "w": 1, "a": 1, "d": 1}

   big = builder.add_page(Page(space=va_space, pagesize=RV.RiscvPageSizes.S2MB, addr=AddrSpec(exact=0x40000000)))
   small = builder.add_page(Page(space=va_space, addr=AddrSpec(exact=0x40001000)))  # inside big
   for page in (big, small):
       backing = builder.add_page(Page(space=builder.phys, pagesize=page.pagesize))
       builder.add_mapping(Mapping(src=page, dst=backing, pt_nodes={LEAF: PTNode(attrs=leaf)}))

   try:
       builder.build()
   except RieMapError as error:
       error.add_labels({big: "big_page", small: "small_page"})
       print(error.format_diagnostic())

.. code-block:: text

   RieMap failure [allocation.claim_overlap]
     Phase: allocation
     Summary: A page pinned to an exact address conflicts with another reservation or violates its geometry.
     Why: small_page and big_page are pinned to exact addresses and both claim [0x40001000, 0x40002000); a pinned span cannot move, so they cannot all hold.
     Site: span=[0x40001000, 0x40002000)
     Participants:
       - cannot be placed: small_page — needs 4 KiB of linear address space, 4 KiB-aligned, pinned exact 0x40001000, within 39-bit addresses
       - pins: big_page — pinned exact 0x40000000; holds [0x40000000, 0x40200000) (linear coverage claim); refuses to share: its share key big_page differs; fixed: pinned
     Context:
       address: 0x40001000
       required_size: 0x1000
       pagesize: S4KB
       claims: address span 0x1000, coverage span 0x1000
       collision: The requested coverage span [0x40001000, 0x40002000) overlaps an existing coverage span [0x40000000, 0x40200000).
     Possible fixes:
       - Remove or move the pin on big_page.
       - Remove or move the pin on small_page.
       - Move one exact address or shrink the overlapping reservation.
       - Check that the address satisfies the page-size alignment and declared address width.

The frames the builder allocates are named after the mappings whose walk reaches them,
for example "page-table frame for va_0 at VS level 1", using the caller's labels;
:func:`~riescue.riemap.errors.frame_label` builds these names. RiescueD and the JSON
frontend attach their own labels before re-raising, so their reports use directive
and config names.

Reading a report
~~~~~~~~~~~~~~~~

For a search conflict, the participants are the declaration that cannot be placed,
the declarations its address follows from ("implied by"), and each declaration whose
reservation blocks it, with the claim it holds and the chain of reasons that fixed it
there. A blocker's role says how movable it is: ``pins`` (an exact or pinned address),
``fixed region``, ``reserved span``, ``occupies the only candidates``, or ``blocks
candidates``. When the failing placement had several variants, such as a page-table
frame with a pagesize ``Choice``, ``options tried`` lists each one and why it failed,
and ``capacity`` counts what was needed against what was free. An excerpt from a build
whose VS frames all demand 1 GiB g-stage pages in a DRAM layout with only two 1 GiB
windows:

.. code-block:: text

     Why: page-table frame for va_1 at VS level 2 cannot be placed because the address space runs out of room: 4 frames need 1 GiB-aligned windows, 2 available in [0x0, 0x8000000000).
     ...
     Context:
       options tried:
         - option 1 (1 GiB pages): no free base satisfies its constraints; blocked by page-table frame for va_0 at VS level 2 [0x80000000, 0x80001000), page-table frame for va_0 at VS level 1 [0xc0000000, 0xc0001000)
       capacity: 4 frames need 1 GiB-aligned windows, 2 available in [0x0, 0x8000000000)
