Physical Memory Attributes (PMA)
================================

Every range of physical addresses has *attributes*: whether it is ordinary RAM or a device,
whether it can be read, written or executed, which access widths and atomic instructions it
supports, whether it is cached, whether a page-table walk may use it. An access the attributes
do not allow raises an access fault. The RISC-V privileged specification names these
attributes but leaves it to each platform how they are fixed or programmed.

This guide covers the three things you do with PMAs in RiescueD:

- :ref:`ask for attributes in a test <pma-requests>`, without naming registers or entry numbers;
- :ref:`describe your core <pma-describe>`: its fixed memory map in the cpuconfig, and its
  programmable entries, if it has any, in a ``--conf`` Python file;
- :ref:`stress the core's PMA matching <pma-randomization>` with randomized decoy entries.

RiescueD ships descriptions of Tenstorrent's cores; see :ref:`pma-tenstorrent`.

.. _pma-attributes:

Attributes
----------

One vocabulary is used everywhere: in test directives (with a ``pma_`` prefix), in the
cpuconfig, and in Python as :class:`~riescue.dtest_framework.lib.pma.attrs.PmaAttrs`.

.. list-table::
   :header-rows: 1
   :widths: 24 30 46

   * - Attribute
     - Values
     - Meaning
   * - ``kind``
     - ``main``, ``io``
     - Main memory or I/O
   * - ``read``, ``write``, ``execute``
     - true / false
     - Access permissions
   * - ``width1``, ``width2``, ``width4``, ``width8``, ``width16``
     - true / false
     - Whether accesses of that many bytes are supported. The cpuconfig also accepts
       ``widths``, the list of supported sizes
   * - ``amo``
     - ``none``, ``swap``, ``logical``, ``arithmetic``, ``casw``, ``casd``, ``casq``
     - The strongest class of AMO supported. Each class includes the ones before it
   * - ``rsrv``
     - ``none``, ``non_eventual``, ``eventual``
     - LR/SC reservability
   * - ``cacheable``, ``coherent``
     - true / false
     - Cacheability and coherence
   * - ``idempotent_read``, ``idempotent_write``
     - true / false
     - Whether a read or a write has no side effect
   * - ``pt_read``, ``pt_write``
     - true / false
     - Whether a page-table walk may read, or update, a PTE here
   * - ``channel``
     - ``none``, ``0``, ``1``
     - An I/O channel, for cores that route I/O over more than one
   * - ``misaligned_load``, ``misaligned_store``, ``misaligned_amo``, ``misaligned_lrsc``
     - ``ok``, ``misaligned_fault``, ``access_fault``
     - What a misaligned access of that class does
   * - a core's own
     - declared by the core
     - See ``attr_fields`` under :ref:`pma-entries`

Booleans are written ``true`` / ``false`` or ``1`` / ``0``. Enumerated values are
case-insensitive.

Each kind has a default attribute set, and anything you do not write takes it:

- **main memory** is readable, writable and executable at every width, cacheable and coherent,
  supports every AMO (``casq``) and eventual reservations, is idempotent, may hold page tables,
  and allows misaligned loads and stores;
- **I/O** is readable, writable and executable at every width, but uncached, non-idempotent,
  without atomics or reservations, and may not hold page tables; a misaligned load or store
  takes an access fault.

Some attributes are *ordered*, weakest first: the permissions and widths (false below true),
``amo``, ``rsrv``, ``pt_read``, ``pt_write`` and the ``misaligned_*`` attributes (both faults
below ``ok``). Only ordered attributes take the ``min_`` and ``max_`` request forms below.

.. _pma-requests:

Asking for attributes in a test
-------------------------------

A test asks for attributes with ``pma_*`` keys on a physical ``;#random_addr``:

.. code-block:: asm

    ;#random_addr(name=nc_buf,  type=physical, size=0x1000, and_mask=0xfffffffffffff000, pma_cacheable=0)
    ;#random_addr(name=amo_buf, type=physical, size=0x1000, and_mask=0xfffffffffffff000, pma_min_amo=swap)
    ;#random_addr(name=dev,     type=physical, size=0x1000, and_mask=0xfffffffffffff000, pma_kind=io, pma_write=1)

The address RiescueD picks lies in memory whose PMA has what was asked. Using any ``pma_*`` key
turns PMA setup on, as ``--needs_pma`` does. PMA setup is not supported on RV32.

Key forms
^^^^^^^^^

.. list-table::
   :header-rows: 1
   :widths: 36 64

   * - Key
     - Meaning
   * - ``pma_<attr>=v``
     - Exactly this value. ``a|b`` accepts either: ``pma_amo=none|casq``
   * - ``pma_min_<attr>=v``
     - This value or anything stronger. ``pma_min_amo=swap`` accepts memory that supports
       every AMO, so ordinary RAM can host the page. Ordered attributes only
   * - ``pma_max_<attr>=v``
     - This value or anything weaker. Ordered attributes only
   * - ``pma_x_<name>=v``
     - An attribute the core declares itself. ``pma_min_x_<name>`` and ``pma_max_x_<name>``
       apply when the core declared it ordered
   * - ``pma_size=n``
     - A dedicated entry of exactly this size; see below
   * - ``pma_masked=1``
     - A region programmed with a random address mask; see :ref:`pma-randomization`

Access widths are requested one at a time, as ``pma_width4=1``. Each key has one spelling, and
an unknown one is an error that lists the attributes the platform has.

What a request means
^^^^^^^^^^^^^^^^^^^^

**A request is a constraint, not a complete attribute set.** An attribute the request does not
name may come out either way, with two exceptions. A request that does not name ``kind`` is for
main memory. A request that names neither ``read`` nor ``write`` is for memory that can be read
and written; name either one to ask for something else.

**Serve if satisfied.** If a region that already exists satisfies the request and has room,
the page is placed there and no entry is spent. Existing regions are the memory-map ranges, the
regions earlier requests created and, under randomization, unmasked decoys. ``amo_buf`` above
lands in ordinary RAM on any core whose RAM supports AMOs. Ten addresses with the same request
cost at most one entry.

**Otherwise a new region is created** in a free programmable entry, or by setting a free
:ref:`fixed slice <pma-slices>`. Among the attribute sets the core's entries can hold and that
satisfy the request, RiescueD takes the one closest to the default for its kind. An entry is
needed only at this point: a core with no programmable entries still serves every request its
memory map satisfies.

**If nothing can satisfy the request**, generation stops with a ``PmaUnsupportedError`` that
names it, for example::

    ;#random_addr(nc_buf): no existing region has kind=main, cacheable=false with room, and no PMA entry is left to create one

**The request is about the PMA under the page**, not about what page-table bits such as
Svpbmt later do to it.

.. note::

   Name everything else the test relies on. On a core whose main-memory entries are
   all-or-nothing on read, write and execute, ``pma_execute=0`` alone is rejected: no legal
   set is readable and writable without execute. ``pma_execute=0, pma_read=0`` asks for the
   region with no access at all.

Exact sizes and dedicated regions
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

A test that needs an entry of its own, rather than a share of whatever satisfies the request,
gives ``pma_size``. The address then lies in a dedicated entry of exactly that size, whatever
the page size of its mapping: a 4 KiB PMA inside a 2 MiB page, for example. See
:ref:`exact region sizes <exact-region-sizes>` for how the PMA size, a ``pmp_size`` and the
page size nest.

Regions are aligned powers of two of at least 4 KiB; an exact-size region is also no smaller
than the ``min_size`` or ``granule`` of the core's entries. A fixed slice cannot provide an
exact size, so ``pma_size`` needs an entry whose address is programmable.

Page tables
^^^^^^^^^^^

The same keys on ``;#page_mapping`` place the *page tables* of a mapping, not its data. A
suffix selects which tables, the way the PTE-bit options do (plain: the table holding the leaf
PTE; ``_nonleaf``, ``_leaf_gleaf``, ``_level<N>``, ``_glevel<G>``, ...):

.. code-block:: asm

    ;#page_mapping(lin_name=lin1, phys_name=&random, v=1, r=1, w=1, pagesize=['4kb'], pma_cacheable=0)

The table holding ``lin1``'s leaf PTE lives in uncached memory, so every walk to ``lin1`` reads
that PTE from it. Mappings that place a table in the same PMA may share it; a mapping that does
not ask for that PMA never walks through it. A walk is an implicit access: memory whose
attributes do not allow it faults the walk.

A page-table key that names no access attribute (``read``, ``write``, ``pt_read``,
``pt_write``) and leaves the table in main memory also asks for memory a walk can read and
update. Name one of those attributes, or another ``kind``, to place a table where the walk
faults.

Changing an entry while the test runs
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Requests are settled before the test starts. A machine-mode test that wants an address to
change attributes part-way through programs an entry itself, with two directives:

.. code-block:: asm

    ;#pma_write(entry=1, addr=phys_x, size=0x1000, pma_kind=io, pma_write=0, pma_execute=0)
    ld t5, 0(t2)                  # the page under phys_x is now read-only I/O
    ;#pma_clear(entry=1)

``;#pma_write`` takes the ``pma_*`` keys a request does and programs the entry with the legal
attribute set closest to the kind's default that has them. The address is ``addr=`` (a
``;#random_addr`` name, resolved when the test is linked) or ``pa=`` (a number). ``;#pma_clear``
invalidates the entry. Both expand in place to the core's ``write_code`` / ``clear_code`` and
clobber two scratch registers: ``t0`` and ``t1``, or the ones ``regs=[a,b]`` names.

RiescueD does not track these writes. Placement and the entries programmed at boot are as if
the directives were not there, so the test chooses an entry that outranks what it means to
override and that RiescueD does not use; on a Tenstorrent core, one that
``;#test.user_programmable_pmacfg`` keeps free. A complete test ships at
``riescue/dtest_framework/tests/pma_carveout.s``.

Full syntax for these directives is in the
:doc:`/reference/riescue_test_file/directives_reference`.

.. _pma-describe:

Describing your core
--------------------

A description has up to two parts.

.. list-table::
   :header-rows: 1
   :widths: 40 36 24

   * - Your core has
     - You write
     - Where
   * - A fixed memory map
     - A ``pma`` key on each memory-map range
     - cpuconfig JSON
   * - The same storage at two addresses
     - An ``alias_of`` key on the second range
     - cpuconfig JSON
   * - Programmable PMA entries
     - One ``PmaEntries`` object
     - ``--conf`` Python
   * - Fixed regions with settable bits
     - The same object, with ``Fixed`` slots
     - ``--conf`` Python
   * - PTE bits that change attributes
     - ``PteRule`` objects on the same object
     - ``--conf`` Python

.. _pma-fixed-map:

The fixed memory map
^^^^^^^^^^^^^^^^^^^^

The cpuconfig already lists the core's memory under ``mmap``. Every range there has
attributes: a default that follows from the group it is listed in, changed by the range's own
``pma`` key.

- A ``dram`` range is main memory. With ``"cacheable": true`` it has the main-memory defaults;
  without, it is uncached and has no atomics or reservations. Secure ranges and
  :ref:`fixed windows <pma-fixed-windows>` are always cacheable.
- An ``io`` range has the I/O defaults.
- A ``custom`` range has attributes only if it carries a ``pma`` key, which then starts from
  the main-memory defaults. With the key, requests can be served from the range.

The ``pma`` key maps attribute names to values, in the vocabulary of :ref:`pma-attributes`.
Writing a ``kind`` different from the group's starts from that kind's defaults.

.. literalinclude:: pma_examples/fixed_map_cpuconfig.json
   :language: json
   :lines: 4-33

Here ``rom`` is execute-only main memory, ``uart0`` accepts only 32-bit accesses and cannot be
executed, and ``sram`` is ordinary memory that may hold data but never page tables.
``sram_mirror`` shows the storage of ``sram`` at a second address: ``alias_of`` names the
range it mirrors, which must exist. Address generation places nothing through an alias, so the
storage is never handed out twice; a test reaches the alias deliberately, by its address.
``test_access`` is the existing I/O-range key that lets test addresses land in a range.

The complete file is ``docs/source/user_guides/pma_examples/fixed_map_cpuconfig.json``.

Which entries a core has
^^^^^^^^^^^^^^^^^^^^^^^^

A core whose attributes are all fixed is done at this point and needs no Conf. The rule is:

1. If a ``--conf`` file supplies entries (``Conf.get_pma_entries``), the core has those.
2. Otherwise, if any memory-map range carries a ``pma`` key, the memory map is taken as
   hardwired and the core has no programmable entries.
3. Otherwise the core has the built-in :ref:`Tenstorrent pmacfg entries <pma-tenstorrent>`.

With the cpuconfig above and no ``--conf``, a request such as ``pma_kind=io, pma_width4=1,
pma_width1=0`` lands in ``uart0`` and ``pma_pt_read=0`` lands in ``sram``; a request no range
satisfies is an error.

.. _pma-entries:

Programmable entries
^^^^^^^^^^^^^^^^^^^^

If some attributes are set at run time, return one
:class:`~riescue.dtest_framework.lib.pma.entries.PmaEntries` from ``Conf.get_pma_entries``.
It says which entries exist and what address shapes they match, decides which attribute sets
are legal, and supplies the code that programs the entries RiescueD chooses. At most one Conf
may supply entries. The hook is called once the ``FeatMgr`` is built, so it can read the
cpuconfig and command-line settings from it.

The example is an invented core with 16 entries, one CSR each at ``0xBC0``-``0xBCF``. Each
entry covers an aligned power-of-two block of at least 4 KiB, and the lowest-numbered matching
entry wins.

.. literalinclude:: pma_examples/pow2_entries_conf.py
   :language: python
   :lines: 4-

The file needs a module-level ``setup(rng)`` returning the Conf, like every ``--conf`` file.

``slots``
    Maps index ranges to :class:`~riescue.dtest_framework.lib.pma.entries.Slot`. A slot has a
    state, a match shape and optionally pinned attributes:

    .. list-table::
       :header-rows: 1
       :widths: 22 78

       * - State
         - Meaning
       * - ``SlotState.RW``
         - RiescueD may set the entry. Needs a match shape. ``attrs`` may pin the attributes
           of a slot whose address is programmable but whose type is not
       * - ``SlotState.CONST``
         - Hardwired to ``attrs`` over one ``Fixed`` match
       * - ``SlotState.OPAQUE``
         - RiescueD neither sets it nor reasons about it

    Ranges must not overlap and may differ in every respect.

Match shapes
    There is no list of vendor schemes. A slot's ``match`` is one of three shapes, or a tuple
    of them when each entry chooses its own (``Slot.shapes`` is always the tuple):

    .. list-table::
       :header-rows: 1
       :widths: 34 66

       * - Shape
         - Covers
       * - ``Masked(min_size, free_mask)``
         - An aligned power-of-two block of at least ``min_size``. With ``free_mask=True`` an
           entry may also ignore address bits above its size, matching the block at every
           setting of those bits. NAPOT encodings, size fields and base-and-mask registers
           are this shape
       * - ``Range(granule)``
         - Any ``[lo, hi)`` aligned to ``granule``. Top-of-range encodings and base-and-limit
           registers are this shape
       * - ``Fixed(first, size)``
         - A constant region: slot ``i`` of its range covers ``size`` bytes at
           ``first + i * size``

``legal``
    A function from ``PmaAttrs`` to bool: may an ``RW`` entry take this attribute set?
    RiescueD calls it up front, once per candidate, to learn the legal sets. The candidates
    are every combination of the attributes named in ``varies``, for each kind, with every
    other attribute at the default for the kind.

``varies``
    The attributes an entry can set. It defaults to ``read``, ``write``, ``execute``,
    ``amo``, ``rsrv`` and ``cacheable``; ``kind`` and the core's own attributes always vary.
    Keep it to what the registers really encode: the candidate set is the product of the
    values. Unless ``varies`` lists ``pt_read`` / ``pt_write``, they are the kind's
    default limited by ``read`` / ``write``: memory that cannot be read cannot be walked.

``boot_code``
    A function ``(entries, featmgr) -> str`` returning the M-mode assembly that programs
    every chosen entry. It owns the registers, bit encoding, write order, enable bits and
    flushes, so nothing in RiescueD assumes CSRs. Each
    :class:`~riescue.dtest_framework.lib.pma.entries.PmaEntry` carries its ``index``, ``base``
    and ``size``, its ``attrs``, a ``mask`` (the extra don't-care address bits of a masked
    match, else 0) and a ``kind`` saying why it exists: ``REQUESTED`` by a test,
    ``MEMORY_MAP`` or ``DECOY``.

    A core programmed through memory-mapped registers or a vendor instruction returns that
    code. A core whose attributes are set from outside the test (straps, a testbench,
    firmware) returns ``""`` and does what it needs with ``entries``, such as writing a file
    the testbench reads.

``write_code``, ``clear_code``
    Optional. ``write_code(entry, scratch)`` returns assembly that programs one entry while a
    test runs, and ``clear_code(index, scratch)`` assembly that invalidates one; ``scratch``
    names two registers the code may clobber. When the entry's address is known only at link
    time, ``entry.symbol`` names the assembly symbol holding it and ``entry.base`` is 0.
    ``;#pma_write`` and ``;#pma_clear`` expand to them, and are errors on a core without them.

``rank``
    Which entry wins where entries overlap: ``Rank.LOWEST_INDEX`` (the default) or
    ``Rank.HIGHEST_INDEX``.

``fixed_wins``
    Whether the fixed memory map outranks the entries. By default an entry outranks the
    memory-map range under it. On a hardwired-map core with ``fixed_wins`` no entry is ever
    created for a request, since it could not take effect.

``overlap``
    ``Overlap.RANK`` (overlapping entries are resolved by rank) or ``Overlap.ILLEGAL``
    (entries may never overlap, so a requested region inside a programmed memory-map entry is
    an error).

``program_memory_map``
    False, the default, means the memory map is hardwired: its ranges have their attributes
    without any entry, and entries are spent only on what tests ask for. True means nothing
    is hardwired: each memory-map range is programmed into an entry too, so ``legal`` must
    accept the attributes of every range.

``attr_fields``
    The core's own attributes, each an ``AttrField(name, values, ordered=False)`` from
    ``riescue.riemap.labels``. An ordered field lists its values weakest first. Tests request
    them as ``pma_x_<name>``, the cpuconfig writes them as ``<name>``, and code reads them
    with ``attrs.custom_value(name)``. A name may not collide with a standard attribute.

``pte_rules``
    The core's page-table rules; see :ref:`pma-pte-rules`.

.. _pma-slices:

Fixed regions with settable bits
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Some cores cut the address space into fixed slices and let software set a few bits per slice.
Those are ``RW`` slots with a ``Fixed`` match. This example has sixteen 256 MiB slices with two
bits each in one CSR, so its ``boot_code`` builds a single value:

.. literalinclude:: pma_examples/slices_conf.py
   :language: python
   :lines: 4-

``varies=("cacheable",)`` tells RiescueD that a slice chooses only its kind and cacheability.

When a request is satisfied by no existing region, RiescueD claims a free slice that lies over
memory of the right kind (a ``dram`` range for main memory, an ``io`` range for I/O), gives it
the legal attributes closest to the default, and places the page inside it. The slice becomes
the region ``pma_slice_<index>``, with ``_base`` / ``_size`` / ``_end`` equates, and reaches
``boot_code`` as an entry whose ``index`` is the slot's index. Later requests it satisfies
share it. With this Conf on the default cpuconfig, ``pma_cacheable=0`` on one address yields,
for one seed:

.. code-block:: text

    .equ nc_buf                             , 0x00000000e7c48000
    # PMA region 2: pma_slice_14
    .equ pma_slice_14_base                  , 0x00000000e0000000
    .equ pma_slice_14_size                  , 0x0000000010000000
    #   kind=main, cacheable=false

.. _pma-pte-rules:

Page-table bits
^^^^^^^^^^^^^^^

A :class:`~riescue.dtest_framework.lib.pma.entries.PteRule` says what a leaf PTE encoding does
to the attributes of the memory it maps.

.. list-table::
   :header-rows: 1
   :widths: 16 84

   * - Field
     - Meaning
   * - ``stage``
     - The translation stages the rule applies to: ``Stage.S``, ``Stage.VS``, ``Stage.G``
   * - ``when``
     - PTE field values that select the rule
   * - ``gate``
     - CSR field values that must also hold
   * - ``set``
     - Attributes the rule overrides
   * - ``meet``
     - Ordered attributes the rule lowers to at most the given value. It never raises one
   * - ``base``
     - ``PteBase.PMA`` (the default): the rule adjusts the attributes of the PMA.
       ``PteBase.NONE``: the rule replaces them, starting from the defaults for the memory's
       kind

``when``, ``gate``, ``set`` and ``meet`` are plain dicts. Every rule the PTE and CSR fields
select is applied, in the order listed. Svpbmt is built in and applied after the core's own
rules: an NC leaf (``pbmt=1``) makes the memory non-cacheable, and an IO leaf (``pbmt=2``)
non-cacheable and non-idempotent.

A rule that only removes capabilities uses ``meet``, as the Tenstorrent description does to
strip atomics under those same leaves:

.. code-block:: python

    PteRule(stage=(Stage.S, Stage.VS, Stage.G), when={"pbmt": 1}, meet={"amo": AmoClass.NONE, "rsrv": RsrvClass.NONE})

On a core where vendor PTE bits decide an attribute whatever the PMA says, the rule passes
``base=PteBase.NONE``. This core has no programmable entries, a custom ``bufferable``
attribute, and one rule per encoding of its two PTE bits:

.. literalinclude:: pma_examples/pte_rule_conf.py
   :language: python
   :lines: 4-

``apply_pte_rules(entries, attrs, pte, csrs, stage)`` in
``riescue.dtest_framework.lib.pma.pte_rules`` returns attributes seen through a leaf PTE under
these rules. The rules are
for code that predicts whether an access is legal. RiescueD does not consult them when it
places memory: a request constrains the PMA under the page.

Variants of one core
^^^^^^^^^^^^^^^^^^^^

Each variant of a core is its own Conf file, chosen with ``--conf``. There are no variant
switches in the cpuconfig. Variants that share most of their behaviour share a builder
function and pass it different arguments, as the three Tenstorrent Confs do: each is a dozen
lines calling the same ``featmgr_entries`` builder.

How entries are chosen and programmed
-------------------------------------

With PMA setup on, the loader collects the regions that need an entry and calls the core's
``boot_code`` once, in machine mode, before any test code runs. The regions take the ``RW``
entries best priority first: ascending index order, or descending on a
``Rank.HIGHEST_INDEX`` core. They come in three groups:

1. **Requested regions**: the regions ``pma_*`` requests created and the
   :ref:`fixed windows <pma-fixed-windows>`, smallest first;
2. **Decoys**, under :ref:`randomization <pma-randomization>`;
3. **Memory-map ranges**, when the core sets ``program_memory_map``. On a hardwired-map core
   this group holds only the ``mmap.pma.regions`` of the cpuconfig.

A requested region therefore outranks the memory-map range that contains it, and the smaller
of two nested requests outranks the larger. A requested region must sit entirely inside or
entirely outside a programmed memory-map range; a partial overlap is an error.

A claimed :ref:`fixed slice <pma-slices>` is not part of this order: it is passed with its own
slot index.

Requested regions and programmed memory-map ranges must fit in the ``RW`` entries, or
generation fails with ``PMA entries exceed capacity``. Decoys are the flexible part: they are
truncated, with a warning, to the entries that remain.

Everything else about programming is the core's: ``boot_code`` receives the chosen entries and
returns the code.

.. _pma-randomization:

PMA randomization
-----------------

Requests are directed: the test says what it needs. ``--enable_pma_randomization`` adds a
random layer that stresses the design's PMA matching logic, not the test's logic:

.. code-block:: bash

    riescued -t my_test.s --enable_pma_randomization --pma_random_regions 8 --pma_random_mask_pct 25

**Decoys.** RiescueD programs up to ``--pma_random_regions`` (default 8) extra regions at
random aligned power-of-two locations in the physical address space, sized between 4 KiB and
1 GiB. Each takes a random attribute set that the core's ``legal`` function accepts, faulting
ones included; 88% of draws are main memory when the core has legal sets of both kinds. Decoys
are placed in holes: they do not overlap requested regions, fixed windows, secure, reserved or
custom ranges, or the 16 MiB at the reset vector, and generated addresses avoid them. A request
that an unmasked decoy satisfies may be placed inside it. The result is a bank of live entries
the hardware must correctly match, or correctly not match, on every access, while the test
still passes.

**Masks on decoys.** On a core with a ``Masked(free_mask=True)`` slot, each decoy has a
``--pma_random_mask_pct`` (default 25) percent chance of a nonzero mask, which turns it from
one block into a scattered pattern of blocks. Mask shapes are drawn from several weighted
strategies (contiguous runs, single bits, dense and sparse patterns) over physical address
bits 51:12 above the region's size, and are rejected if the scattered windows would cover
memory the test uses.

**Masks on requested regions.** ``--pma_carveout_mask_pct`` (default 0) gives requested
regions a random mask at that rate. A masked region still matches its own block, so pages in
it keep their attributes, while the extra windows exercise masked comparison. ``pma_masked=1``
on a ``;#random_addr`` forces a mask onto that address's region; it needs
``--enable_pma_randomization`` and fails if no safe mask is found.

All randomness comes from the test's seed: the same ``--seed`` reproduces the same decoys,
attributes and masks.

``--pte_in_pma_pct <P>`` places page tables that no ``pma_*`` key names into the test's own
PMA regions. Each table level of each mapping independently goes, with probability ``P``
percent, into a random region that a walk can use: a region created for one of the test's
requests that is main memory, readable and writable, allows page-table reads and writes, and is
not anchored in an MMIO window or of an exact ``pma_size``. Regions that existed before the
requests (memory-map ranges, configured regions, decoys) are never used. Each address
space's root, and under two-stage translation the G-stage tables translating it plus the
``hgatp`` root, draw once. A mapping at a fixed VA and an explicitly keyed table keep their
placement. No new entries are created.

.. _pma-fixed-windows:

Region tags and fixed windows
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Two independent keys on a cpuconfig memory-map range control how randomization treats it and
how a test reaches it:

.. code-block:: json

   "dram": {
       "dram":          {"address": "0x8000_0000",   "size": "0xf_ffff_8000_0000"},
       "poison_window": {"address": "0x1_0000_0000", "size": "0x1_0000",
                         "tags": ["derr"], "pma_randomization": false},
       "scrub_window":  {"address": "0x1_1000_0000", "size": "0x1_0000",
                         "tags": ["nderr"], "pma_randomization": false},
       "spare_window":  {"address": "0x1_3000_0000", "size": "0x1_0000",
                         "tags": ["derr", "spare"], "pma_randomization": false},
       "low_bank":      {"address": "0x2_0000_0000", "size": "0x1000_0000", "tags": ["bank0"]}
   }

``tags`` is a list of free-form labels. RiescueD attaches no meaning to a tag beyond making the
range selectable by it. Tags are also accepted on ``io`` and ``custom`` ranges.

``pma_randomization: false``, on a ``dram`` range, makes it a **fixed window**: something
nothing random touches. A fixed window is

- a named PMA region, ``pma_<range name>``, with the cacheable main-memory defaults (changed by
  the range's own ``pma`` key), programmed with the requested regions so no decoy shadows it;
- skipped by decoy placement and by the scattered windows of random masks;
- exempt from ``--pma_carveout_mask_pct``;
- kept out of the general DRAM pool, so address generation never lands test content there by
  chance.

``pma_randomization`` defaults to ``true``, and no tag implies it: ``{"tags": ["derr"]}`` on
its own leaves the range in the general pool. RiescueD models no behaviour for a label such as
``derr``; what it means is a contract between the DUT and the testbench. The ``secure`` *tag*
does not make a range secure; the ``secure`` key, or a ``secure*`` name, does.

Each fixed window is published as ``pma_<range name>_base`` / ``_size`` / ``_end`` equates.
Because nothing else can be placed there, the addresses are stable across seeds:

.. code-block:: asm

   li t0, pma_poison_window_base       # 0x1_0000_0000
   li t1, pma_poison_window_end

To allocate an address *inside* a range on purpose, name the range or one of its tags in
``custom_region=``:

.. code-block:: asm

   ;#random_addr(name=phys_in_poison, type=physical, custom_region=poison_window, size=0x1000)
   ;#random_addr(name=phys_in_spare,  type=physical, custom_region=spare,         size=0x1000)
   ;#random_addr(name=phys_in_bank0,  type=physical, custom_region=bank0,         size=0x1000)

An exact range name wins over a tag. When a tag matches several ranges, one is picked per
address, so a handful of addresses naming ``derr`` spread across every ``derr``-tagged window.
An unknown name is an error listing every accepted name and tag. Without an explicit request
nothing lands in a fixed window.

A worked example is ``riescue/dtest_framework/tests/pma_carveout.s``, with its memory map in
``riescue/dtest_framework/tests/cpu_config_pma_carveout.json``.

Flags
^^^^^

.. list-table::
   :header-rows: 1
   :widths: 34 12 54

   * - Flag
     - Default
     - Effect
   * - ``--needs_pma``
     - off
     - Run the core's ``boot_code`` at boot. Implied by any ``pma_*`` key
   * - ``--enable_pma_randomization``
     - off
     - Program decoys and random masks (implies ``--needs_pma``)
   * - ``--pma_random_regions <N>``
     - 8
     - Number of decoys
   * - ``--pma_random_mask_pct <P>``
     - 25
     - Percent of decoys that get a nonzero mask
   * - ``--pma_carveout_mask_pct <P>``
     - 0
     - Percent of requested regions that get a random mask
   * - ``--pte_in_pma_pct <P>``
     - 0
     - Percent chance that a page table without a ``pma_*`` key is placed in an existing
       test PMA region

.. _pma-tenstorrent:

The built-in Tenstorrent Confs
------------------------------

Three Conf files ship in ``riescue/dtest_framework/lib/pma/confs/``:

.. list-table::
   :header-rows: 1
   :widths: 34 66

   * - File
     - Core
   * - ``tt.py``
     - The current scheme. Also what a core has when no ``--conf`` file supplies entries and
       no memory-map range carries a ``pma`` key
   * - ``tt_legacy.py``
     - The legacy scheme: atomics only on cacheable memory, and ``pmacfg`` bit 8 carries
       coherent or non-coherent routing
   * - ``tt_ncio_atomics.py``
     - The current scheme on a core whose uncached memory and I/O may support atomics

All three describe the same scheme, built by ``tt_entries`` in
``riescue/dtest_framework/lib/pma/tt_pmacfg.py``. The rest of this section is specific to it.

**Entries.** The core implements up to 64 entries, each a ``pmacfg`` / ``pmamask`` CSR pair.
The lowest-numbered matching entry wins. The first 16 are direct CSRs (``pmacfg`` at
``0x7E0 + i``, ``pmamask`` at ``0x7F0 + i``); every entry is also reachable indirectly, by
writing ``0x8000000000000000 | entry`` to ``miselect`` and then accessing ``mireg``
(``pmacfg``) and ``mireg2`` (``pmamask``). Writing ``pmacfg`` resets the entry's mask, so the
``pmamask`` write always follows it. Nothing is hardwired: the description sets
``program_memory_map``, so every memory-map range takes an entry.

.. list-table:: ``pmacfg``
   :header-rows: 1
   :widths: 14 86

   * - Bits
     - Field
   * - 2:0
     - Read, write, execute
   * - 4:3
     - 0 memory, 1 I/O, 2 I/O channel 0, 3 I/O channel 1
   * - 5
     - AMOs supported
   * - 6
     - Reservations supported
   * - 7
     - Memory: cacheable. I/O: write combining
   * - 8
     - Legacy scheme: 1 coherent, 0 non-coherent routing. Otherwise reads zero
   * - 51:12
     - Address
   * - 63:58
     - log2(size); 0 is an invalid entry

Cacheable memory always carries ``0b11`` in bits 6:5. ``pmamask`` holds don't-care bits for
physical address bits 51:12; zero matches only the entry's own block.

**Catch-alls.** The last two entries, ``num_pmas - 2`` and ``num_pmas - 1``, are hardwired
slots: I/O over the low 2 GiB and cacheable RWX memory over ``2^56``. The boot code writes them
first, while the reset-time catch-alls at entries 14 and 15 still cover memory, so no access
ever lacks a matching entry. It then programs the chosen entries and invalidates every
programmable entry it did not use.

**Legal attribute sets.**

- Memory is all-or-nothing on read, write and execute, has no channel and no write combining.
- Cacheable memory always has ``amo=casq`` and ``rsrv=eventual``.
- I/O is never cacheable and never writable without being readable.
- Uncached memory and I/O have no atomics. With ``tt_ncio_atomics.py`` they may have
  ``amo=casq`` and ``rsrv=non_eventual``, independently.
- In the legacy scheme, I/O is routed non-coherent and cacheable memory coherent; uncached
  memory may be either.

**Custom attributes.** ``combining`` (true / false: I/O write combining) on every core, and
``routing`` (``coherent`` / ``noncoherent``) in the legacy scheme. Tests write ``pma_x_combining=1`` and
``pma_x_routing=noncoherent``; the cpuconfig writes ``"combining": true``.

**Svpbmt.** A leaf with ``pbmt=1`` (NC) or ``pbmt=2`` (IO) removes AMOs and reservations from
the memory it maps, at every stage, as ``meet`` rules.

**Settings.** The builder reads these from the cpuconfig and the command line:

.. list-table::
   :header-rows: 1
   :widths: 40 60

   * - Setting
     - Effect
   * - ``mmap.pma.num_pmas``, ``--num_pmas <N>``
     - Implemented entries, 2-64, default 64. It must match the ISS configuration: the boot
       code writes entry ``num_pmas - 1``
   * - ``mmap.pma.user_programmable_pmacfg``, ``--user_programmable_pmacfg <N>``,
       ``;#test.user_programmable_pmacfg N``
     - Entries ``[0, N)`` are left for the test to program. The flag overrides the cpuconfig;
       the test header is a floor, so the larger of it and the configured value wins
   * - ``mmap.pma.shift_pma_on_load``, ``--shift_pma_on_load <N>``
     - The first ``N`` entries, as the bootrom left them, are copied to the ``N`` entries just
       under the catch-alls before any other PMA write (implies ``--needs_pma``)
   * - ``--pma_indirect_access_pct <P>``
     - Percent of entries 0-15 written through ``miselect`` instead of their direct CSRs.
       Default 50 under randomization, else 0. Entries 16 and up are always indirect

**Runtime programming by the test.** With ``user_programmable_pmacfg: N``, entries ``0`` to
``N - 1`` belong to the test and RiescueD programs no region into them. Under
``--enable_pma_randomization`` it zeroes them once at boot, so a reset-time catch-all left in
entry 14 or 15 cannot outrank every real entry, and never touches them again; without
randomization it does not write them at all. Since entry 0 outranks everything, a machine-mode
test can write its own ``pmacfg`` value there to override the attributes of any page (flip a
cacheable RWX page to read-only I/O, check that stores fault) and write 0 to restore it. A
test states its need in its header:

.. code-block:: asm

   ;#test.user_programmable_pmacfg 2

**Bootrom entries.** With ``shift_pma_on_load: N``, entry ``i`` of the bootrom's lands at
``num_pmas - 2 - N + i``. Moved entries keep priority over the catch-alls, lose to every
region RiescueD programs, and are not otherwise touched.

**Capacity.** ``user_programmable_pmacfg`` + requested regions + memory-map ranges +
``shift_pma_on_load`` + the 2 catch-alls must be at most ``num_pmas``. Without randomization,
adjacent memory-map ranges with equal attributes are merged into one entry, and I/O ranges are
merged across the gaps between them.

Checking the output
-------------------

- The generation log prints ``Pre-allocated PMA regions: ...`` with the number of requests
  served by existing regions and the number of new regions, one ``Randomized PMA region: ...
  mask=0x...`` line per decoy, ``Generated N randomized decoy PMA regions``, and ``Masked
  carve-out region <name>: mask=0x...`` for each masked requested region.
- The generated ``*_equates.inc`` lists every PMA region with ``<name>_base`` / ``_size`` /
  ``_end`` equates and a comment giving the attributes that differ from the default for its
  kind. A request's own region is named ``pma_<address name>``; a page-table region
  ``pma_pte_<lin name>_<table>``; a claimed slice ``pma_slice_<index>``; a decoy
  ``pma_rand_<n>``.
- ``PMA_ENABLED`` is 1 when PMA setup is on. ``PMA_ALLOW_AMOS_IN_NCIO`` is 1 when the core's
  entries can give AMOs to anything other than cacheable main memory.
- The generated ``*_loader.inc`` contains whatever the core's ``boot_code`` returned. That is
  the ground truth for what was programmed where.

Gotchas
-------

- Name every attribute the test relies on; see the note under :ref:`pma-requests`.
- A request that an existing region satisfies spends no entry and gets no region of its own.
  For a dedicated region use ``pma_size``, or ask for something no existing region has.
- Atomics the core's entries cannot provide are an error at generation, not a silently weaker
  region.
- ``pma_masked=1`` needs ``--enable_pma_randomization`` and a core whose entries have a free
  mask.
- An I/O range hosts test addresses only with ``test_access: true``.
- Writing a ``pma`` key on any memory-map range makes a core without a Conf hardwired. A
  Tenstorrent core whose cpuconfig uses the key passes its Conf explicitly.

What a description cannot express
---------------------------------

- Attributes that depend on who makes the access, such as a bus-master or world ID.
- Entries whose contents differ from hart to hart. Every hart is programmed identically.
- An entry whose match is not one of the three shapes.

A ``Range`` slot is used like a ``Masked`` one: regions RiescueD creates are aligned powers of
two.
