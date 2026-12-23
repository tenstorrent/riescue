RiescueD Directives
=============================

This reference documents all RiescueD directives with their complete syntax and parameters. RiescueD directives are special comments that start with ``;#`` and control test generation behavior.

Test Generation Directives
---------------------------

Random Data Generation
~~~~~~~~~~~~~~~~~~~~~~

**;#random_data** - Generate Random Values
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Creates random data values with optional constraints.

**Syntax:**

.. code-block:: asm

    ;#random_data(name=<symbol>, type=<datatype> [, and_mask=<mask>] [, or_mask=<mask>])

**Parameters:**

- ``name`` (required) - Symbol name to reference in assembly code
- ``type`` (required) - Data width: ``bits8``, ``bits16``, ``bits32``, ``bits64``, or ``bitsN`` for arbitrary width
- ``and_mask`` (optional) - Mask to constrain random values (bitwise AND)
- ``or_mask`` (optional) - Mask to set specific bits (bitwise OR)

**Examples:**

.. code-block:: asm

    ;#random_data(name=data1, type=bits32, and_mask=0xfffffff0)
    ;#random_data(name=data2, type=bits64)
    ;#random_data(name=small_val, type=bits8, and_mask=0xff)

Memory Address Generation
~~~~~~~~~~~~~~~~~~~~~~~~~

**;#random_addr** - Generate Random Addresses
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Creates random memory addresses with alignment and size constraints.

**Syntax:**

.. code-block:: asm

    ;#random_addr(name=<symbol>, type=<addrtype>, size=<size> [, and_mask=<mask>] [, io=<0|1>] [, pma_options...])

**Parameters:**

- ``name`` (required) - Symbol name for the address
- ``type`` (required) - Address type: ``physical``, ``linear`` or ``guest_physical`` (a GPA; see `Two-Stage Addresses`_), optionally suffixed with a draw width (``physical48``)
- ``gstage`` (optional, ``guest_physical`` only) - G map whose GPA space the address is drawn in (default: the runtime map's G map)
- ``size`` (required) - Size of memory region in bytes (hexadecimal)
- ``and_mask`` (optional) - Alignment mask (e.g., ``0xfffff000`` for 4KB alignment)
- ``io`` (optional) - Set to ``1`` for I/O memory regions, ``0`` for normal memory (default: ``0``)

**Physical Memory Attributes (PMA) Parameters:**

Any ``pma_*`` key on a *physical* address asks for memory whose PMA has the given attributes, and
turns PMA setup on. A request is a constraint: an attribute it does not name may come out either
way, except that a request without ``pma_kind`` is for main memory and one naming neither
``pma_read`` nor ``pma_write`` is for memory that can be read and written. If an existing region (a
memory-map range, a region an earlier request created or, with ``--enable_pma_randomization``, an
unmasked decoy) satisfies the request and has room, the address is placed there and no PMA entry is
spent; otherwise a new region takes a free entry, or a free fixed slice on a core that has them. A
request that neither an existing region nor an entry can satisfy is an error. See :doc:`/user_guides/pma` for the full workflow.

Request forms, where ``<attr>`` is an attribute below:

- ``pma_<attr>=v`` - Exactly ``v``; ``a|b`` accepts either value
- ``pma_min_<attr>=v`` - ``v`` or anything stronger (ordered attributes only)
- ``pma_max_<attr>=v`` - ``v`` or anything weaker (ordered attributes only)
- ``pma_x_<name>=v`` - An attribute the core declares itself; ``pma_min_x_<name>`` and
  ``pma_max_x_<name>`` when the core declared it ordered

Attributes (booleans are ``1`` / ``0`` or ``true`` / ``false``):

- ``kind`` - ``main`` or ``io``
- ``read``, ``write``, ``execute`` - Access permissions (ordered)
- ``width1``, ``width2``, ``width4``, ``width8``, ``width16`` - Whether accesses of that many bytes
  are supported (ordered)
- ``amo`` - Strongest AMO class supported: ``none``, ``swap``, ``logical``, ``arithmetic``,
  ``casw``, ``casd``, ``casq`` (ordered, weakest first)
- ``rsrv`` - LR/SC reservability: ``none``, ``non_eventual``, ``eventual`` (ordered)
- ``cacheable``, ``coherent`` - Cacheability and coherence
- ``idempotent_read``, ``idempotent_write`` - Whether a read or a write has no side effect
- ``pt_read``, ``pt_write`` - Whether a page-table walk may read or update a PTE there (ordered)
- ``channel`` - I/O channel: ``none``, ``0``, ``1``
- ``misaligned_load``, ``misaligned_store``, ``misaligned_amo``, ``misaligned_lrsc`` - What a
  misaligned access does: ``access_fault``, ``misaligned_fault``, ``ok`` (ordered, both faults
  below ``ok``)

Options that are not attribute requests:

- ``pma_size`` - Exact PMA entry size in bytes (see :ref:`exact region sizes <exact-region-sizes>`). Rounded up to a power
  of two; at least 4 KiB. Omitted, the region is shared and sized to cover its addresses' pages
- ``pma_masked`` - Force the region to be programmed with a random address mask; requires
  ``--enable_pma_randomization`` (``1`` or ``0``, default: ``0``); ``pma_masked=0`` alone does not
  place the address in a PMA region

**Examples:**

.. code-block:: asm

    ;#random_addr(name=addr1, type=physical, size=0x1000, and_mask=0xfffff000)
    ;#random_addr(name=vaddr, type=linear, size=0x2000)
    ;#random_addr(name=io_addr, type=physical, io=1, size=0x100)

    # Physical address in uncached, readable and writable main memory
    ;#random_addr(name=phys_nc, type=physical, size=0x1000, and_mask=0xfffffffffffff000, pma_cacheable=0, pma_read=1, pma_write=1)

    # Physical address in memory that supports at least AMOSWAP; ordinary RAM usually satisfies it
    ;#random_addr(name=phys_amo, type=physical, size=0x1000, and_mask=0xfffffffffffff000, pma_min_amo=swap)

    # Physical address inside an MMIO window, in readable and writable I/O without atomics
    ;#random_addr(name=phys_io, type=physical, size=0x1000, and_mask=0xfffffffffffff000, io=1, pma_kind=io, pma_read=1, pma_write=1, pma_amo=none)

**Physical Memory Protection (PMP) Parameters:**

Any ``pmp_*`` key on a *physical* address places it inside a PMP region and programs a PMP
entry with the requested permissions. The region is NAPOT: a power of two, naturally aligned. Requests with the same permissions (and the
same ``io``) share one region. Requested entries are programmed ahead of the memory-map entries
(which are RWX) and the catchall, so they take priority. Requires PMP setup (the default);
``num_pmp_entries=0`` or PMP disabled is an error.

- ``pmp_size`` - Exact PMP entry size in bytes (see :ref:`exact region sizes <exact-region-sizes>`). Rounded up to a power
  of two; at least ``test_generation.pmp_granule``, and 4 bytes is an NA4 entry. Omitted, the region
  is shared and sized to cover its addresses' pages
- ``pmp_read``, ``pmp_write``, ``pmp_execute`` - Access permissions (``1`` or ``0``, default:
  ``1``); ``pmp_write=1`` requires ``pmp_read=1`` (R=0/W=1 is reserved)

Physical addresses only, and not with ``custom_region``. PMP checks S- and U-mode accesses,
including implicit page-table walks; M-mode accesses are unaffected (the entry is not locked).
The placed region is named ``pmp_<name>`` and its base and size are available as the equates
``pmp_<name>_base`` and ``pmp_<name>_size``. ``pmp_read=1`` alone asks for an RWX entry.

With ``pma_*`` keys on the same address and neither size given, one region carries both the PMA and
the PMP entry. Such a region never reuses a configured, existing or decoy PMA region, and is shared
only with requests that have the same PMA attributes and the same PMP permissions.

.. code-block:: asm

    # Physical address in a read-only PMP region
    ;#random_addr(name=phys_ro, type=physical, size=0x1000, and_mask=0xfffffffffffff000, pmp_read=1, pmp_write=0, pmp_execute=0)

    # One region carrying an uncached PMA and a read/execute PMP entry
    ;#random_addr(name=phys_rx, type=physical, size=0x1000, and_mask=0xfffffffffffff000, pma_cacheable=0, pmp_write=0)

.. _exact-region-sizes:

**Exact Region Sizes:**

An explicit ``pma_size`` or ``pmp_size`` promises that ``[addr, addr + size)`` lies inside a PMA
entry and a PMP entry of exactly those sizes. The two sizes and the page size of the mapping that
maps the address can be in any order:

- a region smaller than the page lies inside it, at a random offset; the rest of the page has
  whatever other entries or defaults apply there;
- a region larger than the page contains it;
- a PMA and a PMP region of different sizes nest, the smaller inside the larger.

Each explicit size gets a dedicated entry that is never shared, not even with page tables
(``--pte_in_pma_pct``). A configured or decoy PMA region is reused only when it is exactly that size.
``size`` larger than an explicit region is an error.

The address equates (``<phys_name>``, the mapped ``<lin_name>``, ``<lin_name>__phys`` and
``<lin_name>__gpa``) point at the span, so VA, GPA and HPA share its offset inside the page. The span
start honours the physical address's ``and_mask`` / ``or_mask`` (default alignment: its size rounded up
to a power of two, at most 4 KiB). Because ``<lin_name>`` moves by the same offset, the linear
address's own ``and_mask`` / ``or_mask`` bits below the page constrain the offset too, and its ``size``
bytes stay inside the page: a page-aligned, page-sized ``<lin_name>`` pins the span to the page start.
Declare it with the span's size and alignment for a random offset. Under two-stage translation the span
stays inside the smallest leaf of the VS-stage and G-stage mappings, and inside ``reserve_size`` when
only part of the page is reserved.

PMA entries are at least 4 KiB. PMP entries go down to the
implementation grain, ``test_generation.pmp_granule`` in the cpu config (default 4 bytes).

.. code-block:: asm

    # 64 B read-only PMP span inside a 4 KiB uncached PMA, mapped by a 2 MiB page
    ;#random_addr(name=lin_x, type=linear, size=0x40, and_mask=0xffffffffffffffc0)
    ;#random_addr(name=phys_x, type=physical, size=0x40, and_mask=0xffffffffffffffc0, pma_size=0x1000, pma_cacheable=0, pmp_size=0x40, pmp_write=0)
    ;#page_mapping(lin_name=lin_x, phys_name=phys_x, v=1, r=1, w=1, a=1, d=1, pagesize=['2mb'])

A complete test ships at ``riescue/dtest_framework/tests/test_pma_pmp_cross.s``.

CSR Read/Write/Set/Clear API
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

**;#csr_rw** - Generate CSR R/W Code
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Generates either a CSR read/write/set/clear code, or a CSR API call code. This API can be called from any exception level.
As an API call, all inputs and outputs will be passed through the t2 register. System jumps will clobber t1 and x31, so be careful when using this directive in a system jump.

NOTE: This directive is only valid if deleg_excp_to is set to machine

**Syntax:**

.. code-block:: asm

    ;#csr_rw(<csr_name>, <action>, <direct_access>, <force_machine_rw>)

**Parameters:**

- ``csr_name`` (required) - CSR name to access
- ``action`` (required) - Action to perform: ``read``, ``write``, ``set``, ``clear``
- ``direct_access`` (required) - Direct access to CSR: ``true``, ``false``
- ``force_machine_rw`` (required) - Force machine mode access to CSR: ``true``, ``false``

**Examples:**

.. code-block:: asm

    ;#csr_rw(mcycle, set, true)
    ;#csr_rw(senvcfg, write, false)
    ;#csr_rw(time, read, true)
    ;#csr_rw(hpmcounter3, clear, false)

**;#enable_ext** / **;#disable_ext** - Gate an ISA extension from M-mode
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Run the enable or disable assembly snippet declared for ``<extension>`` in a
Python ``--conf`` file's ``get_extension_enablement()``. Machine-mode tests
inline the snippet. Supervisor and user tests ecall into syscall ``0xf0001009``,
which runs the snippet in M-mode and returns to the invoking test. An unknown
or unconfigured extension name expands to nothing, so the same test can run on
cores that do not need a gate.

Names are normalized like Conf (lowercased, optional ``ext_`` prefix stripped).
Do not confuse with :ref:`;#enable_ext_intr_id <enable_ext_intr_id_directive>`, which programs external interrupts.

Snippets may use ``t2`` as scratch. Syscall plumbing uses ``t0``, ``t1``, ``t3``,
and ``x31``.

**Syntax:**

.. code-block:: asm

    ;#enable_ext(<extension>)
    ;#disable_ext(<extension>)

**Parameters:**

- ``extension`` (required) - ISA extension name, e.g. ``zacas``

**Examples:**

.. code-block:: asm

    ;#enable_ext(zacas)
    amocas.q a0, a2, (a4)
    ;#disable_ext(zacas)

**;#pma_write** / **;#pma_clear** - Reprogram a PMA entry while the test runs
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

``;#pma_write`` programs one of the core's PMA entries with the given attributes, and
``;#pma_clear`` invalidates one. Each expands in place to the code the core's description
supplies (``write_code`` / ``clear_code``), so both are valid only in a machine-mode test and
only on a core whose entries can be written while a test runs.

RiescueD does not track these writes: address placement and the entries programmed at boot do
not take them into account.

**Syntax:**

.. code-block:: asm

    ;#pma_write(entry=<n>, addr=<random_addr name> | pa=<address>, [size=<bytes>], [pma_<attr>=<value>, ...], [regs=[<reg>,<reg>]])
    ;#pma_clear(entry=<n>, [regs=[<reg>,<reg>]])

**Parameters:**

- ``entry`` (required) - Index of the entry
- ``addr`` / ``pa`` (``;#pma_write``, exactly one) - The base of the region: the name of a
  ``;#random_addr``, resolved when the test is linked, or a number
- ``size`` (optional) - Size of the region in bytes (default: ``0x1000``)
- ``pma_<attr>`` (optional) - The attributes, with the keys and forms of a ``;#random_addr``
  request. The entry gets the legal attribute set closest to the default for its kind that has
  them; it is an error if the core has none
- ``regs`` (optional) - Two scratch registers the code may clobber (default: ``[t0,t1]``)

**Examples:**

.. code-block:: asm

    ;#pma_write(entry=1, addr=phys_x, size=0x1000, pma_kind=io, pma_write=0, pma_execute=0)
    ;#pma_write(entry=0, pa=0x9000_0000, size=0x10000, pma_cacheable=0, regs=[s2,s3])
    ;#pma_clear(entry=1)

**;#read_leaf_pte** - Read Leaf PTE of page
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Reads the leaf PTE of a given page and returns the PTE value in t2 register.

NOTE: This directive is only valid if deleg_excp_to is set to machine

**Syntax:**

.. code-block:: asm

    ;#read_leaf_pte(<lin_name>, <paging_mode>)

**Parameters:**

- ``lin_name`` (required) - Linear address of page to read
- ``paging_mode`` (required) - Paging mode: ``sv39``, ``sv48``, ``sv57``

**Examples:**

.. code-block:: asm

    ;#read_leaf_pte(lin1, sv39)
    ;#read_leaf_pte(lin2, sv48)
    ;#read_leaf_pte(lin3, sv57)

Virtual Memory Management
~~~~~~~~~~~~~~~~~~~~~~~~~

**;#page_mapping** - Create Virtual-to-Physical Mappings
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Establishes page table entries mapping virtual addresses to physical addresses.

**Syntax:**

.. code-block:: asm

    ;#page_mapping(lin_name=<vaddr_symbol>, phys_name=<paddr_symbol>, v=<0|1>, r=<0|1>, w=<0|1> [, x=<0|1>] [, a=<0|1>] [, d=<0|1>] [, pagesize=<sizes>] [, page_maps=<maps>] [, modify_pt=<0|1>])

**Alternative Syntax:**

.. code-block:: asm

    ;#page_mapping(lin_addr=<address>, phys_addr=<address>, ...)

**Parameters:**

- ``lin_name`` / ``lin_addr`` - Virtual address symbol or literal address
- ``phys_name`` / ``phys_addr`` - Physical address symbol, literal address, or ``&random``
- ``v`` (required) - Valid bit (``1`` = valid, ``0`` = invalid)
- ``r`` (required) - Read permission (``1`` = readable, ``0`` = not readable)
- ``w`` (required) - Write permission (``1`` = writable, ``0`` = read-only)
- ``x`` (optional) - Execute permission (``1`` = executable, ``0`` = non-executable, default: ``0``)
- ``a`` (optional) - Accessed bit (``1`` = set accessed, ``0`` = clear, default: ``0``)
- ``d`` (optional) - Dirty bit (``1`` = set dirty, ``0`` = clear, default: ``0``)
- ``pagesize`` (optional) - Page size list: ``['4kb']``, ``['2mb']``, ``['1gb']``, ``['512gb']``, ``['256tb']``, ``['any']``
- ``page_maps`` (optional) - First-stage page map list: ``['map_os']``, ``['custom_map']``
- ``guest_phys_name`` (optional, virtualized) - The page's guest-physical address (GPA), resolved like ``phys_name``: a ``;#random_addr(type=guest_physical)``, ``name+offset`` into one, ``&random``, or a new name. Mappings with the same ``guest_phys_name`` share one GPA and must share their HPA. See `Two-Stage Addresses`_.
- ``guest_phys_addr`` (optional, virtualized) - Exact GPA of the page
- ``modify_pt`` (optional) - Allow page table modification (``1`` or ``0``, default: ``0``)
- ``modify_leaf_pt`` (optional) - Allow modification of PTEs in the final G-stage walk (``1`` or ``0``, default: ``0``)
- ``modify_nonleaf_pt`` (optional) - Allow modification of PTEs in the leaf VS-stage PTEs' G-stage walk (``1`` or ``0``, default: ``0``)

**Non-leaf Permission Variants:**

Control permission bits specifically on non-leaf page table entries:

- ``v_nonleaf`` - Valid bit for non-leaf entries (default: ``1``)
- ``a_nonleaf`` - Accessed bit for non-leaf entries (default: ``1``)
- ``d_nonleaf`` - Dirty bit for non-leaf entries (default: ``1``)
- ``r_nonleaf`` - Read permission for non-leaf entries (default: ``1``)
- ``w_nonleaf`` - Write permission for non-leaf entries
- ``x_nonleaf`` - Execute permission for non-leaf entries
- ``u_nonleaf`` - User bit for non-leaf entries
- ``g_nonleaf`` - Global bit for non-leaf entries (default: ``0``)
- ``pbmt_nonleaf`` - PBMT value for non-leaf entries (default: ``0``)

**Level-Specific Bits:**

Set page table bits at specific levels (0 through 4):

- ``v_level0`` .. ``v_level4`` - Valid bit per level (default: ``1``)
- ``g_level0`` .. ``g_level4`` - Global bit per level (default: ``0``)
- ``rsw_level0`` .. ``rsw_level4`` - RSW (reserved for software) field per level (default: ``0``)
- ``reserved_level0`` .. ``reserved_level4`` - Reserved bits per level (default: ``0``)
- ``pbmt_level0`` .. ``pbmt_level4`` - PBMT value per level (default: ``0``)

**G-stage (Two-Stage Paging) Variants:**

For hypervisor two-stage address translation, permission bits can be set independently for each combination of VS-stage and G-stage leaf/non-leaf entries:

- ``{v,a,d,r,w,x,u,g}_nonleaf_gnonleaf`` - VS non-leaf, G-stage non-leaf
- ``{v,a,d,r,w,x,u,g}_nonleaf_gleaf`` - VS non-leaf, G-stage leaf
- ``{v,a,d,r,w,x,u,g}_leaf_gnonleaf`` - VS leaf, G-stage non-leaf
- ``{v,a,d,r,w,x,u,g}_leaf_gleaf`` - VS leaf, G-stage leaf

G-stage page size control:

- ``gstage_vs_leaf_pagesize`` - Page size list for G-stage translations of VS leaf entries
- ``gstage_vs_nonleaf_pagesize`` - Page size list for G-stage translations of VS non-leaf entries

**Page-Table PMA (pma_*):**

Place the page-table frames that hold this mapping's PTEs inside a PMA region with given
attributes. ``<attr>`` is any ``;#random_addr`` attribute request without its ``pma_``
prefix, in any of its forms (``cacheable``, ``min_amo``, ``kind``, ``x_<name>``, ...).
Without any ``pma_*`` option the page tables are placed in default memory, unless ``--pte_in_pma_pct`` places them in an existing
test PMA region. The suffix selects frames the way the PTE bit options do:

- ``pma_<attr>`` - The VS / single-stage table holding the leaf PTE (``level0`` for a 4 KiB page)
- ``pma_<attr>_nonleaf`` - The VS / single-stage tables holding non-leaf PTEs: every level above
  the leaf, root included
- ``pma_<attr>_nonleaf_gleaf`` - Two-stage only: in the G-stage walk translating each VS table's
  GPA, the table holding its G-stage leaf PTE
- ``pma_<attr>_nonleaf_gnonleaf`` - Two-stage only: the other tables of those G-stage walks,
  hgatp root included
- ``pma_<attr>_leaf_gleaf`` - Two-stage only: in the G-stage walk translating the page's own GPA,
  the table holding its G-stage leaf PTE
- ``pma_<attr>_leaf_gnonleaf`` - Two-stage only: the other tables of that walk, hgatp root
  included
- ``pma_<attr>_level<N>`` - The table holding the level-``N`` PTEs
- ``pma_<attr>_glevel<G>`` - Two-stage only: the G-stage table at level ``G`` in the walk
  translating the page's GPA (the top G-stage level is the hgatp root)
- ``pma_<attr>_level<N>_glevel<G>`` - Two-stage only: the G-stage table at level ``G`` in the
  walk translating the VS table holding the level-``N`` PTEs

The symbolic forms never overlap. A ``_level`` / ``_glevel`` key names one table and overlays
its attributes on the symbolic form that also covers it. When the VS stage is bare there are no
VS tables: the plain and ``_nonleaf*`` forms name nothing, and ``_leaf_gleaf``,
``_leaf_gnonleaf`` and ``_glevel<G>`` name the G-stage walk of the page. Which tables a walk has
depends on the drawn page size and paging mode, so a key naming no table of the walk
(``_level0`` on a 2 MiB page, a G-stage form without two-stage paging) is skipped with a
warning. A level no paging mode has (5 and up) is an error.

Under two-stage paging a placed VS table is its host-physical page; its GPA is drawn apart, as
for every VS table. It keeps the mapping's G-stage non-leaf page size
(``gstage_vs_nonleaf_pagesize``), so a 2 MiB one sits 2 MiB-aligned in its PMA region.

A table below the root is shared by every mapping whose walk reaches it and that places it in the
same PMA, and never by a mapping that does not: a mapping without ``pma_*`` for that table
always walks its own table there. The root table is shared by every mapping in the page map, so
placing it places the root for all of them, and two mappings naming different root regions is an
error.

Tables with identical resolved requests share one PMA region, and a request is served by an
existing region that satisfies it, exactly like a ``pma_*`` address. A new region is sized for every table it places plus one spare table, and
takes a PMA entry; running out of entries is an error.

.. code-block:: asm

    ;#page_mapping(lin_name=lin1, phys_name=&random, v=1, r=1, w=1, pagesize=['4kb'], pma_cacheable=0, pma_cacheable_nonleaf=0, pma_cacheable_level2=1)

Every table of ``lin1``'s walk sits in uncached memory, except that under Sv39 the root
(level 2) is asked to be cacheable instead: the ``_level2`` key overlays ``_nonleaf`` there.

A page-table walk is an implicit access, so a PMA that does not support it (for example
memory without ``pt_read``) faults the walk.

**Page-Table PMP (pmp_*):**

Place the page-table frames that hold this mapping's PTEs inside a PMP region with given
permissions, using ``pmp_<perm><sel>=<0|1>`` where ``<perm>`` is ``read``, ``write`` or
``execute``. The selector ``<sel>`` (plain, ``_nonleaf``, ``_nonleaf_gleaf``,
``_nonleaf_gnonleaf``, ``_leaf_gleaf``, ``_leaf_gnonleaf``, ``_level<N>``, ``_glevel<G>``,
``_level<N>_glevel<G>``) and table resolution are the same as for ``pma_*`` above. Within a
table any ``pmp_*`` names, an unset ``read`` or ``execute`` defaults to ``1`` and an unset
``write`` follows the resolved ``read`` (R=0/W=1 is reserved). ``pma_*`` and ``pmp_*`` that
resolve to the same table place it in one region carrying both entries.

.. code-block:: asm

    ;#page_mapping(lin_name=lin1, phys_name=&random, v=1, r=1, w=1, pagesize=['4kb'], pmp_read=0)

PMP checks the implicit walk of an S- or U-mode access. A walk read denied by PMP raises an
access fault of the original access type (load, store/AMO or instruction access fault), not a
page fault: above, a load through ``lin1`` takes a load access fault on reading its leaf (level-0) table.

**Other Parameters:**

- ``g`` (optional) - Global bit (default: ``0``)
- ``u`` (optional) - User-mode accessible bit
- ``n`` (optional) - Napot (Naturally Aligned Power-of-Two) bit
- ``secure`` (optional) - Secure mapping (default: ``0``). The page's physical names (``phys_name``, ``<lin_name>__phys``, and the GPA names under a bare G-stage) then carry STEE bit 55, the PA its leaf PTE emits, so an access that bypasses the PTE (M-mode, bare translation, ``hlv``/``hsv``) reaches the secure page. Only the linker LMA drops the bit.
- ``in_private_map`` (optional) - Place mapping in a private page map (default: ``0``)

**Page Size Options:**

- ``'4kb'`` - 4 KiB pages
- ``'2mb'`` - 2 MiB pages
- ``'1gb'`` - 1 GiB pages
- ``'512gb'`` - 512 GiB pages
- ``'256tb'`` - 256 TiB pages
- ``'any'`` - Random page size selection

**Special Values:**

- ``&random`` - Use a random physical address for ``phys_name``

**Examples:**

.. code-block:: asm

    ;#page_mapping(lin_name=vaddr, phys_name=paddr, v=1, r=1, w=1, x=0, pagesize=['4kb'])
    ;#page_mapping(lin_addr=0x10000000, phys_name=&random, v=1, r=1, w=1, pagesize=['4kb'])

**;#page_map** - Page Table Configuration
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Configures page table structures for different paging modes.

**Syntax:**

.. code-block:: asm

    ;#page_map(name=<identifier>, mode=<paging_mode>, stage=<first|vs|g>, gstage=<g_map>)

**Parameters:**

- ``name`` (required) - Page map identifier
- ``mode`` (optional) - Paging mode: ``sv39``, ``sv48``, ``sv57``, ``disable``, or ``testmode`` (default, the test's paging mode). A G map also accepts ``sv39x4``, ``sv48x4``, ``sv57x4``; its ``testmode`` is the test's G-stage mode.
- ``stage`` (optional) - ``first`` (default; satp, or vsatp in a virtualized test; ``vs`` is a synonym) or ``g`` (a G-stage map, walked through hgatp). G maps need a virtualized test (an error otherwise) and cannot be named in ``page_maps=``.
- ``gstage`` (optional) - The G map a first-stage map walks through. Defaults to the default G map. An error outside a virtualized test.

``map_os`` (the runtime map) and, in a virtualized test, ``map_hyp`` (the default G map) are pre-declared. Each map gets root-CSR equates for switching to it (see below).

With the G-stage on, ``map_hs`` is also pre-declared: the HS satp tree, mapping every runtime-map VA straight to its final host-physical address (under a bare VS stage, VA == GPA, and its mode is the G map's without ``x4``). It is reserved: it cannot be declared or named in ``page_maps=``, and it publishes only ``map_hs_satp`` and ``map_hs_sptbr``.

**Examples:**

.. code-block:: asm

    ;#page_map(name=map1, mode=sv39)
    ;#page_map(name=map2, mode=sv48)
    ;#page_map(name=g1, stage=g, mode=sv48x4)
    ;#page_map(name=vs1, gstage=g1)

Two-Stage Addresses
^^^^^^^^^^^^^^^^^^^

In a virtualized test with the G-stage on, a page has a VA, a guest-physical address (GPA) and a host-physical address (HPA). RiescueD draws each GPA independently of its HPA, and the G map translates one to the other.

- ``phys_name`` / ``phys_addr``, ``<section>_pa``, the linker LMA and every ``__phys`` equate are HPAs.
- ``<lin_name>__gpa`` is a page's GPA (``<lin_name>__phys``, published in every test, its HPA), ``<section>_gpa`` a section's, and ``<lin_name>__pt_level{N}__gpa`` the GPA of a ``modify_pt`` page's level-``N`` PTE (``__pt_level{N}__phys`` is its HPA). ``htval``, ``hfence.gvma`` operands and VS PTE PPNs use GPAs.
- In a virtualized test a first-stage map gets ``<map>_vsatp`` (0 under a bare VS stage) and ``<map>_hgatp`` (its G map's hgatp, 0 under a bare G-stage) instead of ``<map>_satp``; ``<g>_hgatp`` is a G map's hgatp value, and ``map_hs_satp`` the HS satp value (see ``map_hs`` above).
- ``guest_phys_addr=`` fixes a page's GPA. ``guest_phys_name=`` names it the way ``phys_name=`` names the HPA: a ``;#random_addr(type=guest_physical)`` constrains it (``and_mask``, ``size``, ``gstage``) and ``name+offset`` places it inside that window. Otherwise aliases of one ``phys_name`` get separate GPAs, all mapped to the shared HPA. A free GPA keeps the HPA's ``and_mask`` alignment, and an ``+offset`` block stays contiguous in GPA.
- A ``guest_physical`` address takes no HPA properties (``io``, ``secure``, ``pma_*``, ``pmp_*``, ``custom_region``). Without a G-stage it is drawn as a physical address. Under a bare VS-stage the GPA is the VA and under a bare G-stage it is the HPA, so ``guest_phys_name`` cannot name an address there when ``lin_name`` (bare VS) or ``phys_name`` (bare G) also does.

.. code-block:: asm

    ;#random_addr(name=buf_gpa, type=guest_physical, size=0x4000, and_mask=0xffffffffffffc000)
    ;#page_mapping(lin_name=buf0, phys_name=&random, guest_phys_name=buf_gpa, v=1, r=1, w=1, a=1, d=1)
    ;#page_mapping(lin_name=buf1, phys_name=&random, guest_phys_name=buf_gpa+0x1000, v=1, r=1, w=1, a=1, d=1)

A GPA equals its HPA only in these cases:

- ``hgatp`` bare: the GPA is the HPA. ``vsatp`` bare: the GPA is the VA.
- Under a bare VS-stage, the MMIO sections the guest reaches by literal address (``saplic``, ``imsic_sfile``), the code that ``--identity_map_code`` / ``--wysiwyg`` places, and a ``;#page_mapping`` whose VA is its fixed ``phys_addr``. A fixed GPA must fit the G-stage input width.
- The ``--map_imsic_pages`` / ``--map_aclint_pages`` pages, which set ``guest_phys_addr`` to their physical address for the rvmodel macros.

Memory Initialization
~~~~~~~~~~~~~~~~~~~~~

**;#init_memory** - Initialize Memory Regions
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Places data or code at specific memory addresses.

**Syntax:**

.. code-block:: asm

    ;#init_memory @<address_symbol>

**Parameters:**

- ``address_symbol`` (required) - Symbol name from ``random_addr`` directive

**Usage:**

Must be followed by assembly data or instructions that will be placed at the specified address.

**Examples:**

.. code-block:: asm

    ;#random_addr(name=data_region, type=physical, size=0x1000)
    ;#init_memory @data_region
        .word 0x12345678
        .ascii "test string"

**;#reserve_memory** - Reserve Memory Regions
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Reserves specific memory regions for test use.

**Syntax:**

.. code-block:: asm

    ;#reserve_memory(start_addr=<address>, addr_type=<type>, size=<size>)

**Parameters:**

- ``start_addr`` (required) - Starting address (hexadecimal)
- ``addr_type`` (required) - Address space: ``linear`` or ``physical``
- ``size`` (required) - Size of reserved region in bytes

**Examples:**

.. code-block:: asm

    ;#reserve_memory(start_addr=0x600000, addr_type=linear, size=0x1000)
    ;#reserve_memory(start_addr=0x500000, addr_type=physical, size=0x1000)

Test Structure Directives
~~~~~~~~~~~~~~~~~~~~~~~~~~

**;#discrete_test** - Define Test Cases
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Registers individual test cases within a test file.

**Syntax:**

.. code-block:: asm

    ;#discrete_test(test=<label> [, repeat_times=<count>])

**Parameters:**

- ``test`` (required) - Label name of the test case
- ``repeat_times`` (optional) - Number of times to execute this test

**Examples:**

.. code-block:: asm

    ;#discrete_test(test=test01)
    ;#discrete_test(test=test02, repeat_times=5)

**;#test_passed** - Define Test Passed
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Directive used to end test with a pass.
Gets replaced with correct code to end test and proceed to next test or successful end of test.
Can be placed anywhere in test code (inside ``.section .code``, ``.section .data``, etc.)

**Syntax:**

.. code-block:: asm

    ;#test_passed


**;#test_failed** - Define Test Failed
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Directive used to end test with a fail.
Gets replaced with correct code to end test immediately.
Can be placed anywhere in test code (inside ``.section .code``, ``.section .data``, etc.)

**Syntax:**

.. code-block:: asm

    ;#test_failed


Interrupt and Exception Handling
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. _vectored_interrupt_directive:

**;#vectored_interrupt** - Configure Interrupt Handlers
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Sets up vectored interrupt handling for specific interrupt sources.

**Syntax:**

.. code-block:: asm

    ;#vectored_interrupt(<interrupt_id>, <handler_label>)

**Parameters:**

- ``interrupt_id`` (required) - Interrupt index (integer) or standard name
- ``handler_label`` (required) - Handler label name

**Standard Interrupt Names:**

- ``SSI`` - Supervisor Software Interrupt (index 1)
- ``MSI`` - Machine Software Interrupt (index 3)
- ``STI`` - Supervisor Timer Interrupt (index 5)
- ``MTI`` - Machine Timer Interrupt (index 7)
- ``SEI`` - Supervisor External Interrupt (index 9)
- ``MEI`` - Machine External Interrupt (index 11)
- ``COI`` - Custom/Platform Interrupt (index 13)

**Examples:**

.. code-block:: asm

    ;#vectored_interrupt(SSI, software_interrupt_handler)
    ;#vectored_interrupt(MTI, timer_interrupt_handler)
    ;#vectored_interrupt(13, custom_interrupt_handler)


.. _enable_ext_intr_id_directive:

**;#enable_ext_intr_id** - APLIC/IMSIC External Interrupts
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Programs the APLIC and the IMSIC interrupt files at boot, and optionally installs an ISR for one APLIC
source. Any ``;#enable_ext_intr_id`` in a test turns on the APLIC/IMSIC runtime; use one directive per
source you configure.

**Syntax:**

.. code-block:: asm

    ;#enable_ext_intr_id(intr=<source> [, isr=<label>] [, eiid=<id>] [, source_mode=<mode>] [, hart=<index>] [, state=<enabled|disabled>] [, mode=<m|s|v>])

**Parameters:**

- ``intr`` (required) - APLIC interrupt source number
- ``isr`` (optional) - Label to run when this source's interrupt identity is delivered (see *ISRs* below)
- ``eiid`` (optional) - External interrupt identity the MSI carries (default: ``intr``)
- ``source_mode`` (optional) - ``inactive``, ``detached``, ``edge1``, ``edge0``, ``level1``, ``level0`` (default: ``edge1``)
- ``hart`` (optional) - APLIC hart index the source targets (default: ``0``)
- ``state`` (optional) - ``enabled`` / ``disabled``: sets the identity's ``eie`` bit in every hart's IMSIC file
- ``mode`` (optional) - Which domain owns the source and which interrupt file the MSI lands in:

  - ``m`` (default) - M-level APLIC domain, M interrupt file (MEI)
  - ``s`` - Source delegated to the S-level domain, S interrupt file (SEI)
  - ``v`` - Source delegated to the S-level domain and routed with guest index 1, guest interrupt file 1
    (VSEI). Also initializes guest interrupt files 1 and 2. Requires ``;#test.env virtualized``.

**;#set_aplic_attr** - APLIC Size
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

.. code-block:: asm

    ;#set_aplic_attr(max_aplic_irq=<N>)

- ``max_aplic_irq`` - Highest APLIC source number the boot code configures (default: ``1023``)

**cpuconfig requirements:**

``mmap.io`` must define ``maplic`` and ``saplic`` (address) and ``imsic_mfile`` and ``imsic_sfile``
(address and stride); generation fails otherwise. If the hart implements Smstateen, declare
``smstateen`` in the cpuconfig so the loader opens ``mstateen0``: otherwise S-mode can't access
``stopei`` and S-level interrupts fault in the trap handler.

**What boot programs:**

- Every hart: its M and S interrupt files (``eidelivery`` = 1, ``eithreshold`` = 0, identities
  1..``max_aplic_irq`` enabled), any ``state=`` overrides, and ``mstatus.MIE``, ``mie.MEIE``,
  ``mie.SEIE``.
- Hart index 0 only, since the APLIC is shared: ``mmsiaddrcfg``/``smsiaddrcfg`` from the IMSIC
  layout, both domains in MSI delivery mode, every M-level source edge-triggered, enabled and routed to
  hart 0 with EIID = source number, then each directive's source. With more than one hart, the other
  harts wait for hart 0 before running tests.

Boot does not set ``hstatus.VGEIN``, ``hgeie`` or ``hie.VSEIE``; a ``mode=v`` test selects the guest file
and enables VSEI itself (see the example).

**ISRs:**

The trap handler that receives the interrupt claims it through ``xtopei`` and jumps to the ISR
registered for its identity; return with ``ret`` and the handler returns from the trap. The dispatch
path clobbers ``t0``, ``t1`` and ``ra``, and GPRs the ISR changes are not restored unless the test runs with
``--save_restore_gprs``; code that can be interrupted should not keep live values in registers the
ISR uses. Identities without an ``isr=`` go to a default handler
that honors ``OS_SETUP_CHECK_INTR``. ISRs are dispatched only in direct mode (``xtvec.MODE`` = 0).

The receiving handler follows the delegation: ``m`` goes to the M handler. ``s`` goes to the S handler,
or the HS handler in a virtualized test, when SEI is delegated, and to the M handler otherwise. ``v``
goes to the VS handler. Because a ``mode=s`` ISR is S-mode code, giving one an ``isr=`` also delegates
SEI to supervisor. An ``isr=`` that no handler can receive, e.g. ``mode=v`` outside a virtualized test,
is a generation error.

**Equates:**

``MAPLIC_MMR_BASE_ADDR``, ``SAPLIC_MMR_BASE_ADDR``, ``IMSIC_MFILE_BASE_ADDR``, ``IMSIC_MFILE_STRIDE``,
``IMSIC_SFILE_BASE_ADDR`` and ``IMSIC_SFILE_STRIDE`` are available to test code (use ``li``).

**Example:**

.. code-block:: text

    ;#set_aplic_attr(max_aplic_irq=63)
    ;#enable_ext_intr_id(intr=3, isr=source_s_isr, eiid=50, mode=s)

    test01:
        csrsi sstatus, 0x2                     # take SEI while running in S
        li t0, SAPLIC_MMR_BASE_ADDR + 0x1cdc   # setipnum
        li t1, 3
        sw t1, 0(t0)
        ...

    source_s_isr:
        li t0, isr_count
        lw t1, 0(t0)
        addi t1, t1, 1
        sw t1, 0(t0)
        ret

For ``mode=v``, select guest file 1 and enable VSEI before raising the source:

.. code-block:: text

        li t2, (0x3f << 12)
    ;#csr_rw(hstatus, clear, false, true)
        li t2, (1 << 12)                       # hstatus.VGEIN = 1
    ;#csr_rw(hstatus, set, false, true)
        li t2, (1 << 10)                       # hie.VSEIE
    ;#csr_rw(hie, set, false, true)

The ``test_aplic_*.s`` tests in ``riescue/dtest_framework/tests`` cover each mode end to end.

Runtime-installed exception handlers (``OS_INSTALL_EXCP_HANDLER`` /
``OS_UNINSTALL_EXCP_HANDLER``) are macros, not ``;#`` directives — see
:ref:`install_excp_handler_macro` in the Macro Reference below.

Debug Mode Blocks
-----------------

.. _debug_block_directive:

**;#debug_block** - Code run in debug mode from the debug ROM
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

RiescueD builds a debug ROM (RISC-V Debug Spec ch. 4) around the body of a ``;#debug_block()``.
Every entry into debug mode (halt request, trigger with ``action=debug_mode``, ``ebreak`` with
``dcsr.ebreak*`` set, single step) starts at the ROM entry vector. The entry can land anywhere in
the test, so the ROM is register transparent: the prologue saves every GPR into the hart's slot of
``debug_gpr_save``, records the entry in the ``debug_*`` status words and jumps through the
``whereto`` word to the block. ``;#dret`` returns through the ROM epilogue, which restores the GPRs
and executes ``dret`` so the hart resumes at ``dpc``. CSRs and memory the block changes are the
block's own business.

.. code-block:: text

    ;#debug_block([name=<label>] [, expect_cause=<cause>] [, expect_prv=<mode>]
                  [, expect_dpc=<label>] [, expect_trigger=<slot>])
        ... debug-mode code ...
    ;#dret

- ``name`` labels the block (``debug_block_<name>`` in the ROM; default ``debug_block_<n>``).
- ``expect_cause`` makes the block check ``dcsr.cause`` on entry (``ebreak``/1, ``trigger``/2,
  ``haltreq``/3, ``step``/4, ``resethaltreq``/5; other numbers are rejected); a mismatch bumps
  ``debug_cause_mismatch`` and fails the test.
- ``expect_prv`` checks the mode debug mode was entered from (``dcsr.prv`` and ``dcsr.v``): ``m``,
  ``s``, ``u``, ``vs`` or ``vu``; a mismatch bumps ``debug_prv_mismatch`` and fails the test.
- ``expect_dpc`` checks ``dpc`` against a label or address expression; a mismatch bumps
  ``debug_dpc_mismatch`` and fails the test. The expected value depends on the cause: the trigger
  PC for an execute trigger, the ``ebreak`` itself for an ``ebreak`` entry, the next instruction
  to execute for icount, single step and a halt request.
- ``expect_trigger`` names the trigger slot that caused the entry: its hit bit (``mcontrol6.hit0``,
  ``icount.hit``) must be set, otherwise ``debug_hit_mismatch`` is bumped and the test fails. The
  check clears the hit bit so a later fire of the same slot is visible again.
- The body ends at the next ``.section`` line, the next ``;#debug_block()`` or the end of the file;
  ``;#dret``, ``;#test_failed()`` and the ``;#debug_*`` directives below are part of the body and
  expand inside the ROM, any other directive inside a block is an error. ``;#test_passed()`` is not
  allowed inside a block: end it with ``;#dret`` and check the status words from test code.
- ``;#test_failed()`` inside a block (and an exception taken in debug mode) leaves debug mode into
  M-mode at the runtime's ``test_failed`` routine, the same path the ``;#test_failed()`` syscall
  takes, so the end-of-test mechanism and any hook on it run as usual. The fail path sets
  ``dcsr.prv`` = M and ``dcsr.v`` = 0, clears ``dcsr.step`` and ``dcsr.ebreak*``, disarms every
  trigger slot a ``;#debug_arm`` of the test programs (so ``test_failed`` cannot come back into
  debug mode) and leaves through the ROM's one ``dret`` at ``DEBUG_ROM_EXIT``. It does not restore
  the GPRs, and the exception vector touches no memory before failing.
- One hart only: the status words are shared and updated without atomics, so a test with
  ``;#debug_block()`` and more than one cpu is rejected.

**Entry.** M-mode code cannot enter debug mode by itself (``dcsr`` is only writable in debug mode
and ``dmode=1`` triggers can only be armed there), so the first entry is always external: a halt
request from the debug module at a point the test does not control. A test that needs to
synchronize with the block can poll ``debug_entry_count``.

**Several blocks.** A test may hold any number of blocks. The ROM dispatcher keeps a block table
and, on every debug-mode entry, jumps to ``table[debug_dispatch_index % N]`` and advances the index.
``--debug_blocks_policy`` fills the table: ``in_order`` (default, file order), ``random_order`` (a
seed-drawn permutation of all blocks) or ``pick_one`` (one seed-drawn block). The equate
``DEBUG_ROM_BLOCKS`` holds the table size and ``debug_block_<name>_count`` counts the entries of
each block.

**Re-entering debug mode from a block.** The first entry is external, every later one can be
armed by the previous block (only debug mode may set ``dmode=1`` triggers or ``dcsr`` bits):

.. code-block:: text

    ;#debug_arm(type=icount, count=N [, index=N] [, priv=[m,s,u]])        icount trigger (slot 8)
    ;#debug_arm(type=execute|load|store|load_store, addr=<label or equate>
                [, index=N] [, size=N] [, match=equal|...] [, priv=[...]])  mcontrol6 trigger
    ;#debug_arm(type=ebreak)                                              dcsr.ebreak{m,s,u,vs,vu}
    ;#debug_arm(type=step)                                                dcsr.step
    ;#debug_disarm(type=<same types> [, index=N])
    ;#debug_skip_dpc([size=4])                                            dpc += size, to step over the ebreak

Triggers are armed with ``dmode=1`` and ``action=debug_mode`` (``tdata2`` before ``tdata1``); the
``addr`` target is kept in a word of the block's own ROM text, since test labels are out of
``auipc`` range of the ROM. ``size`` defaults to 0 (any access size). The trigger forms select
their slot through ``tselect`` and restore the previous value, using ``dscratch0`` as a temporary
(``dscratch0``/``dscratch1`` are free once the prologue has run). ``t0``/``t1`` are free inside a
block (every GPR is restored by the epilogue). After an ``ebreak`` entry ``dpc`` still points at the ``ebreak``, so the block must
``;#debug_skip_dpc`` (size 2 for ``c.ebreak``) before ``;#dret``.

**ROM placement.** Debug-mode fetches and accesses are untranslated, so the ROM is linked at the
physical address ``mmap.io.debug_rom.address`` of the cpu config (``features.debug`` enabled) with
no page mapping, in a window of ``mmap.io.debug_rom.size`` bytes (default 0x1000). It is an
ordinary section of the test ELF (``.debug_rom``): the fixed part (vectors, prologue, epilogue,
fail path) is a runtime module, ``<test>_debug_rom.inc``, and each block body is appended to the
section where it appears in the test file. The vector offsets come from
``mmap.io.debug_rom.vectors``; the defaults are:

.. list-table::
   :header-rows: 1
   :widths: 26 12 62

   * - vector
     - default
     - purpose
   * - ``DEBUG_ROM_WHERETO``
     - +0x2F8
     - ``jal`` to the block dispatcher; a DM-style redirect may patch it
   * - ``DEBUG_ROM_ENTRY``
     - +0x800
     - every debug-mode entry starts here (rv_tester's default ``debug_entry_pc_offset``)
   * - ``DEBUG_ROM_RESUME``
     - +0x808
     - epilogue: restore the GPRs, then jump to the exit vector
   * - ``DEBUG_ROM_EXCEPTION``
     - +0x810
     - exception taken in debug mode: fails the test (through the fail path, without a memory access)
   * - ``DEBUG_ROM_EXIT``
     - +0x8CC
     - the only ``dret`` of the ROM, used by ``;#dret`` and by the fail path (rv_tester's default
       ``debug_exit_pc_offset``: a cosim testbench ends Whisper's debug mode when the DUT retires
       the instruction at this PC)
   * - ``code``
     - +0x8D0
     - start of the ROM code (prologue, dispatcher, epilogue, fail path, block table, block bodies)

The equates above plus ``DEBUG_ROM_BASE`` / ``DEBUG_ROM_SIZE`` are available to test code.

**ROM data placement.** By default the GPR save area and the status words below are shared
``.os_data`` variables, i.e. ordinary test memory at a random address. A core may give a
debug-mode access to that memory different attributes than the same access from M-mode (for
example treat it as IO), which a cosim testbench reports as a memory-attribute mismatch on the
ROM's first register save. ``mmap.io.debug_rom.data`` (``address``, ``size``; page aligned, default
size 0x1000) puts the ROM's data in its own ``.debug_rom_data`` section at that physical address
instead, typically the page after the ROM inside the debug module window:

.. code-block:: json

    "debug_rom": {"address": "0x42190000", "size": "0x1000", "data": {"address": "0x42191000", "size": "0x1000"}}

The ROM reaches the words through their ``debug_*_pa`` equates; the section is mapped for the test
like ``.os_data``, so test code keeps reading them through the ``debug_*`` equates under paging.
Stores a block body makes itself (to test memory) are not moved by this option.

**Status words** (readable through ``debug_*`` / ``debug_*_pa`` equates):

- ``debug_entry_count`` - number of debug-mode entries;
- ``debug_last_cause`` - ``dcsr.cause`` of the last entry (1 ebreak, 2 trigger, 3 halt request, 4 step);
- ``debug_last_dpc`` - ``dpc`` of the last entry;
- ``debug_dispatch_index`` - entries dispatched so far; ``debug_block_<name>_count`` - entries of
  each block;
- ``debug_cause_mismatch`` / ``debug_prv_mismatch`` / ``debug_dpc_mismatch`` /
  ``debug_hit_mismatch`` - failed ``expect_cause`` / ``expect_prv`` / ``expect_dpc`` /
  ``expect_trigger`` checks;
- ``debug_gpr_save`` - 32 words per hart (indexed by ``mhartid``) holding the GPRs of the current entry.

**Running.** On a testbench the debug module halts the hart with a halt request; generate such
tests without ``--run_iss`` and run them with ``+nostandalone``, since standalone Whisper has no
halt-request option. RiescueD's own cli test (``tests/cli_tests/riescued/debug_block_test.py``)
drives Whisper interactively instead: ``until`` a test label, ``enter_debug``, single-step the ROM,
then run to the end of the test; Whisper's free run stops at every further debug-mode entry (armed
trigger, ``ebreak``, step), so the step/run pair is repeated once per expected entry.
``riescue/dtest_framework/tests/debug/debug_blocks_chain.s`` chains five blocks (halt request,
icount, execute trigger, ebreak, step) and ``debug_blocks_policy.s`` exercises the three policies
(``tests/cli_tests/riescued/debug_blocks_test.py``).

Random Memory Breakpoint
------------------------

.. _rand_mem_breakpoint_pool_directive:

``;#rand_mem_breakpoint_pool(addresses=[label1, label2, ...])``

Supplies a pool of memory addresses to the *random memory breakpoint*
feature. When enabled via ``--rand_mem_breakpoint_pct``, RiescueD samples
``K = min(2 * --rand_mem_n_triggers, len(pool))`` distinct addresses from
the pool, arms ``--rand_mem_n_triggers`` mcontrol6 load/store watchpoints
on the first N at trigger indices 4..4+N-1, and registers a default
``BREAKPOINT`` (cause=3) handler that finds the firing trigger by its
``tdata1.hit0`` bit and swaps its ``tdata2`` with the next spare address of
the sample — preserving program order via re-execute — bounded by
``--rand_mem_max_fires``. The swap keeps every address on at most one
trigger; when the sample has no spare address (N equals the number of pool
addresses) a fired trigger is disabled instead. The handler saves and
restores ``tselect``, records each fire in ``rand_mem_bp_fired_mask`` (bit
*i* = trigger index *i*), and fails the test on a ``BREAKPOINT`` that none
of its triggers reports (for example an ``ebreak``). The triggers are
written with ``size`` 0 (any access size). In a machine-mode test generated
with ``--interrupts_disabled`` the loader sets ``mstatus.MIE``, because an
action=0 trigger does not match in M-mode while ``MIE`` is 0.

The directive may appear **multiple times** in a test; addresses from
every instance accumulate into one pool (duplicates are filtered).

**Parameters:**

- ``addresses`` (required) — comma-separated list of address labels (e.g.
  names declared via the ``;#random_addr`` directive above, or any symbol
  resolvable at link time).

**CLI flags:**

- ``--rand_mem_breakpoint_pct N`` (0–100, default 0) — probability the
  feature is enabled this run. ``0`` = off.
- ``--rand_mem_n_triggers N`` (default 1, capped at 4) — number of
  watchpoints armed at startup. Capped at 4 because the standard
  ``whisper_config_privatecsr.json`` has 4 load/store-capable trigger
  slots (indices 4–7).
- ``--rand_mem_max_fires M`` (default 0) — number of BP fires that
  re-arm the firing trigger's ``tdata2`` to a spare pool entry. With
  ``--rand_mem_breakpoint_pct`` the ``(M+1)``-th fire takes the
  disable-all path (``0`` = the first fire disables every trigger); with
  ``--set_trigger`` a fire past the budget disables only the trigger that
  fired.
- ``--rand_mem_inject_icount_pct N`` (0–100, default 0) — **inner
  gate**, rolled only after ``--rand_mem_breakpoint_pct`` rolls true.
  When this in turn rolls true, an additional icount trigger is armed
  on slot 8 (the only icount-capable slot in the standard whisper
  config) with a count drawn randomly from the density-selected range.
  The icount trigger shares the ``--rand_mem_max_fires`` re-arm budget
  with the mcontrol6 watchpoints, and on each re-arm the count is
  freshly randomized (the handler picks the next pre-baked value from a
  small inline table).
- ``--rand_mem_icount_density {often,moderate,sparse}`` (default
  ``moderate``) — random count range used when icount injection rolls
  true: ``often`` = ``[1, 100]``, ``moderate`` = ``[1, 1000]``,
  ``sparse`` = ``[1, 10000]``. Only meaningful with
  ``--rand_mem_inject_icount_pct > 0``.

**medeleg requirement.** The handler writes ``tselect``/``tdata1``/
``tdata2`` which are M-mode-only CSRs, so BREAKPOINT (cause=3) must be
handled in M-mode (``medeleg`` bit 3 clear). When the user has not
forced delegation, RiescueD auto-clears bit 3 and logs INFO. When the
user explicitly supplies ``--medeleg`` or ``--deleg_excp_to`` and the
result still keeps bit 3 set, the feature **disables itself with a
warning** rather than silently overriding the user's choice.

**Single-hart only.** The feature is skipped (with a warning) for MP
runs (``num_cpus > 1``).

**Conflict auto-disable.** If the test already contains any
``;#trigger_config`` directive — from coretp's ``--test_plan sdtrig``
stimulus, another trigger generator, or hand-written
triggers — the feature **auto-disables with a warning** to avoid
arming watchpoints on the same trigger CSR slots.

**Example:**

.. code-block:: asm

    ;#random_addr(name=buf_a_lin, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
    ;#random_addr(name=buf_a_phys, type=physical, size=0x1000, and_mask=0xfffffffffffff000)
    ;#page_mapping(lin_name=buf_a_lin, phys_name=buf_a_phys, v=1, r=1, w=1, x=0, a=1, d=1, pagesize=['4kb'])

    ;#random_addr(name=buf_b_lin, type=linear, size=0x1000, and_mask=0xfffffffffffff000)
    ;#random_addr(name=buf_b_phys, type=physical, size=0x1000, and_mask=0xfffffffffffff000)
    ;#page_mapping(lin_name=buf_b_lin, phys_name=buf_b_phys, v=1, r=1, w=1, x=0, a=1, d=1, pagesize=['4kb'])

    ;#rand_mem_breakpoint_pool(addresses=[buf_a_lin, buf_b_lin])

Run with::

    riescued.py -t my_test.s \
        --rand_mem_breakpoint_pct 100 \
        --rand_mem_n_triggers 4 \
        --rand_mem_max_fires 20

To additionally inject an icount trigger on slot 8 with a freshly
randomized count from the ``often`` range on every re-arm::

    riescued.py -t my_test.s \
        --rand_mem_breakpoint_pct 100 \
        --rand_mem_n_triggers 4 \
        --rand_mem_max_fires 20 \
        --rand_mem_inject_icount_pct 100 \
        --rand_mem_icount_density often

A reference test ships at
``riescue/dtest_framework/tests/sdtrig/rand_mem_breakpoint.s``.

.. note::

   Without ``--save_restore_gprs``, tests must not rely on registers ``t0``
   and ``t1`` surviving across load/store boundaries when this feature is
   active — the framework's trap dispatch clobbers them before any default
   exception handler override runs. Use ``s0``–``s11`` or ``t2``–``t6``
   for memory base addresses if the test code may take a BP. With
   ``--save_restore_gprs`` (implied by ``--set_trigger``) the handler
   restores ``t0``/``t1`` before returning.

.. _set_trigger:

``--set_trigger N``, ``;#rand_code_breakpoint_pool(addresses=[label1, label2, ...])`` and ``;#set_trigger_expect_all_fired``

``--set_trigger N`` arms N triggers at startup, with no probability roll,
through the same loader hook and ``BREAKPOINT`` handler as above. The N
triggers are drawn over the types in ``--set_trigger_types`` (a
comma-separated list, default ``load,store,load_store,icount``):

- ``load`` / ``store`` / ``load_store`` — up to 4 watchpoints (indices 4–7)
  on the ``;#rand_mem_breakpoint_pool`` addresses.
- ``execute`` — up to 4 execute breakpoints (indices 0–3) on the code labels
  listed by ``;#rand_code_breakpoint_pool`` directives. The directive may
  appear multiple times; the labels accumulate. Not in the default types.
- ``icount`` — the icount trigger (index 8), with a count from
  ``--rand_mem_icount_density``. Its ``m`` bit is clear, so it counts and
  fires in S/U/VS/VU only (the runtime's own M-mode code would otherwise
  consume the count). A machine-mode test runs no code in those modes, so
  the trigger is not armed there (a warning is logged).

**How many are armed.** At most 9 with all types in a supervisor- or
user-mode test and 8 in a machine-mode test (no icount). When the slots or
the pools allow fewer than N, fewer are armed and a warning says how many.
A run in which **no** trigger can be armed fails at generation with an
error instead of passing without triggers: empty pools for the requested
types, only ``icount`` requested in a machine-mode test, an MP or wysiwyg
test, ``sdtrig`` not enabled in the cpuconfig, a test with its own
``;#trigger_config`` directives, or ``BREAKPOINT`` delegated with
``--medeleg`` / ``--deleg_excp_to``.

**Fires.** Each armed trigger fires when its address is reached, the
handler disables it and the instruction re-executes, so a trigger fires at
most once. ``--rand_mem_max_fires M`` lets the first M fires move the
trigger to a spare address of its pool instead (at most 2N addresses are
sampled per pool, so there are spares only when the pool is larger than the
number of triggers armed on it). ``--set_trigger`` turns on
``--save_restore_gprs``, which makes a fire invisible to the interrupted
code. ``--rand_mem_breakpoint_pct``, ``--rand_mem_n_triggers`` and
``--rand_mem_inject_icount_pct`` are ignored with ``--set_trigger`` (a
warning is logged), and ``--set_trigger_types`` without ``--set_trigger``
warns as well.

**Checking the fires.** The handler keeps two dwords, bit *i* for trigger
index *i*: ``rand_mem_bp_armed_mask`` (constant) and
``rand_mem_bp_fired_mask``. Under ``--set_trigger`` the end of test fails
unless every armed execute breakpoint fired: they sit on code the test runs.
The load/store watchpoints match the first byte of a pool address, which
random stimulus may never access, and a short S/U test may run fewer
instructions than the icount count, so those must fire only
when the test adds ``;#set_trigger_expect_all_fired`` or the run passes
``--set_trigger_expect_all_fired``; the end of test then fails unless the two
masks are equal. Both have no effect without ``--set_trigger``. In a
simulator log each fire also shows as the handler label
``rand_mem_bp_fired_slot_<i>``.

**Tests that program triggers themselves.** A test with its own
``;#trigger_config`` directives uses the same slots, so ``--set_trigger``
fails at generation. Voyager2 does not pick generators that require
``sdtrig`` when ``--set_trigger`` is given.

.. code-block:: asm

    ;#rand_code_breakpoint_pool(addresses=[step_1, step_2])
    ;#set_trigger_expect_all_fired

    step_1:
        ld      a0, 0(s0)
    step_2:
        sd      a0, 8(s0)

Run with::

    riescued.py -t my_test.s --set_trigger 8 \
        --set_trigger_types execute,load,store,load_store

A reference test ships at
``riescue/dtest_framework/tests/sdtrig/set_trigger.s``;
``set_trigger_unreached.s`` next to it is the negative test for
``;#set_trigger_expect_all_fired``.

.. _tb_trigger_points:

Testbench-provided trigger points: ``--tb_trigger_pcs`` / ``--tb_trigger_loads`` / ``--tb_trigger_stores``

A testbench that runs the ISS standalone before the simulation can pick
addresses from that run and hand them to the test at run time. rv_tester
does this with ``+iss_select_num_randpc``, ``+iss_select_num_randload`` and
``+iss_select_num_randstore``, and writes one block per hart into the
trickbox (layout version 1):

- Block address: ``base + mhartid * stride``. ``base`` is
  ``--tb_trigger_points_addr``, default ``mmap.io.trickbox.address`` plus
  ``mmap.io.trickbox.trigger_points_offset`` from the cpuconfig (offset
  default ``0x70000``, so ``0x9070000``; rv_tester ``+trigger_points_addr``).
  ``stride`` is ``--tb_trigger_points_stride`` (a power of two, default
  ``0x200``; rv_tester ``+trigger_points_stride``).
- Doubleword 0, the header: bits 63:32 the magic ``0x54524750`` ("TRGP"),
  bits 31:24 the version (1), bits 23:16 the number of PCs written, 15:8
  loads, 7:0 stores.
- Then 12 fixed positions of three doublewords (VA, tag, PA), from ``+0x8``:
  positions 0–3 PCs, 4–7 loads, 8–11 stores. The VA is the PC, or the
  effective address of the load or store. The tag holds the privilege the
  hart executed in (bits 1:0: 0 U, 1 S, 3 M), V (bit 2) and PTE (bit 3, a
  page-table access of that instruction). The PA is for logs only.

``--tb_trigger_pcs N``, ``--tb_trigger_loads N`` and ``--tb_trigger_stores N``
make the test consume this hart's block (single-hart tests only). The M-mode
loader arms an mcontrol6 ``action=breakpoint`` trigger on the VA of each of
the first N PCs (execute slots 0–3, at most 4), then of the first N loads and
N stores (load/store slots 4–7, at most 4 together; the limits are checked on
the command line). Each trigger is enabled only in the privilege mode of its
tag, so paged and virtualized tests work.

Without the magic word the loader arms nothing, so the same ELF runs
unchanged in the standalone ISS pass. A header it cannot use (another
version, a count above 4, a counted position that is zero, a reserved
privilege in a tag) fails the test.

The tag is the hart's execution privilege, which is what mcontrol6's mode
bits compare. An access made with ``mstatus.MPRV`` or a hypervisor
load/store (HLV/HSV) translates with another mode; such a point is armed
with the execution mode and the VA it used.

Each trigger is single-shot: the default ``BREAKPOINT`` handler finds the
trigger whose ``hit0`` bit is set, disables it and returns to the same
instruction, with ``tselect`` and ``t0``/``t1`` restored (the flags turn on
``--save_restore_gprs``). A breakpoint that none of these triggers raised
fails the test.

**Every armed point must fire.** The loader records the triggers it armed
in ``tb_trigger_points_armed_mask`` and the handler the ones that fired in
``tb_trigger_points_fired_mask`` (bit *i* = trigger index *i*); the end of
test fails unless the two are equal, so a point the run never reaches fails
the test. In a simulator log each fire shows as the handler label
``tb_trigger_points_fired_slot_<i>``.

**A block must arm something.** The loader keeps the header it read in
``tb_trigger_points_header``. When a block was read but nothing was armed
(every point skipped, or the header counts none), the end of test fails,
so a run whose points all land in the runtime or the boot ROM does not
pass without testing anything. Only a run with no block (no magic, e.g.
the standalone ISS pass) passes with nothing armed.

**Some points are skipped, not armed.** The loader skips a page-table point
(tag PTE), an M-mode point in a test that is not machine mode (only the
runtime runs there), an M-mode point outside the cpuconfig's DRAM (boot
ROM code and data, MMRs, the trickbox: these run before the loader arms
anything, or are not the test's own accesses), a point inside the
runtime's own code (the M-mode
runtime pages from ``reset_pc``: loader, trap handler, scheduler, end of
test) or data (``.os_data``, ``hart_context``) or inside the block itself,
and every point past the N requested for its type (the testbench may write
more points than the test has triggers). Bit *p* of
``tb_trigger_points_skipped_mask`` is set for each skipped position *p*.
Pass ``+iss_select_ignore=trap,pte`` (and ``+iss_select_priv_mode`` for an
S/U test) to rv_tester so it picks test code in the first place; the skips
are the fallback. In a machine-mode test the runtime also runs in M-mode,
so rv_tester's default window can land entirely in it (which now fails the
test); move the window onto the test body with ``+iss_select_test_stage_pct``.

The ELF carries the base address as the absolute symbol
``tb_trigger_points_block``.

Generation fails with an error, instead of producing a test that passes
without the triggers, when:

- **The test has more than one hart.** The blocks are per hart, but the
  handler state is not.
- ``sdtrig`` is not enabled or the cpuconfig has no ``mmap.io.trickbox``
  (and no ``--tb_trigger_points_addr`` is given);
  the test is wysiwyg; the test has ``;#trigger_config`` directives;
  ``--set_trigger`` / ``--rand_mem_breakpoint_pct`` is also given; or
  ``BREAKPOINT`` is delegated with ``--medeleg`` / ``--deleg_excp_to``
  (otherwise medeleg bit 3 is cleared, as for the random memory breakpoint
  feature).

In a machine-mode test generated with ``--interrupts_disabled`` the loader
sets ``mstatus.MIE``, because an action=0 trigger does not match in M-mode
while ``MIE`` is 0.

Run with::

    riescued.py -t my_test.s --tb_trigger_pcs 2 --tb_trigger_loads 1 --tb_trigger_stores 1

and on the testbench::

    +iss_select_num_randpc=2 +iss_select_num_randload=1 +iss_select_num_randstore=1 +iss_select_ignore=trap,pte

Exception Types Reference
-------------------------

Common exception causes for use with ``OS_SETUP_CHECK_EXCP`` macro:

**Instruction Exceptions:**
- ``INSTRUCTION_ADDRESS_MISALIGNED`` - Misaligned instruction fetch
- ``INSTRUCTION_ACCESS_FAULT`` - Instruction access violation
- ``ILLEGAL_INSTRUCTION`` - Invalid instruction
- ``INSTRUCTION_PAGE_FAULT`` - Instruction page fault

**Load Exceptions:**
- ``LOAD_ADDRESS_MISALIGNED`` - Misaligned load operation
- ``LOAD_ACCESS_FAULT`` - Load access violation
- ``LOAD_PAGE_FAULT`` - Load page fault
- ``LOAD_GUEST_PAGE_FAULT`` - Guest load page fault (virtualization)

**Store Exceptions:**
- ``STORE_ADDRESS_MISALIGNED`` - Misaligned store operation
- ``STORE_ACCESS_FAULT`` - Store access violation
- ``STORE_PAGE_FAULT`` - Store page fault
- ``STORE_GUEST_PAGE_FAULT`` - Guest store page fault (virtualization)

**System Exceptions:**
- ``ECALL`` - Environment call (generic)
- ``ECALL_FROM_USER`` - Environment call from user mode
- ``ECALL_FROM_SUPER`` - Environment call from supervisor mode
- ``ECALL_FROM_MACHINE`` - Environment call from machine mode
- ``VIRTUAL_INSTRUCTION`` - Virtual instruction exception

Macro Reference
---------------

**OS_SETUP_CHECK_EXCP** - Exception Testing Macro
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Sets up expected exceptions and verifies that they occur with correct parameters.

**Syntax:**

.. code-block:: text

    OS_SETUP_CHECK_EXCP <expected_cause>, <expected_pc>, <return_pc> \
        [, <expected_tval> [, <expected_htval> [, <skip_pc_check> \
        [, <far_expected_pc> [, <far_return_pc> [, <gva_check> \
        [, <expected_mode> [, <re_execute> ]]]]]]]]

**Parameters:**

- ``expected_cause`` (required) - Expected exception cause code
- ``expected_pc`` (required) - Label where exception should occur
- ``return_pc`` (required) - Label where execution continues after exception.
  Ignored by the handler when ``re_execute=1``.
- ``expected_tval`` (optional) - Expected trap value (default: 0)
- ``expected_htval`` (optional) - Expected hypervisor trap value (default: 0)
- ``skip_pc_check`` (optional) - When 1, do not validate the faulting PC
  (useful for icount triggers; default: 0)
- ``far_expected_pc`` (optional) - When 1, use ``li`` instead of ``la`` for
  ``expected_pc`` (use with equate addresses; default: 0)
- ``far_return_pc`` (optional) - When 1, use ``li`` instead of ``la`` for
  ``return_pc`` (default: 0)
- ``gva_check`` (optional) - When 1, also validate and clear the ``GVA`` bit
  in ``mstatus`` / ``hstatus`` (default: 0)
- ``expected_mode`` (optional) - Require the trap to be taken in a specific
  privilege mode. Use ``CHECK_EXCP_MODE_MACHINE``, ``CHECK_EXCP_MODE_HS`` or
  ``CHECK_EXCP_MODE_VS``. 0 means any mode (default: 0).
- ``re_execute`` (optional) - When 1, the OS trap handler returns with
  ``mret`` / ``sret`` **without overwriting** ``mepc`` / ``sepc``, so the
  core re-executes the same PC that took the exception. Intended for sdtrig
  ``icount`` / ``mcontrol6`` before-stimulus use cases where the test needs
  the trigger to fire repeatedly on the same instruction, or where the
  handler disables/reconfigures the trigger before returning (default: 0).

.. warning::

    When ``re_execute=1``, the caller is responsible for forward progress —
    either disable/reconfigure the trigger from a ``;#custom_handler`` or
    rely on the trigger semantics to stop firing on the next execution.
    Otherwise the hart will trap on the same PC forever.

**Examples:**

.. code-block:: asm

    # Test ecall exception
    OS_SETUP_CHECK_EXCP ECALL, ecall_instr, after_ecall

    # Test store page fault with specific trap value
    OS_SETUP_CHECK_EXCP STORE_PAGE_FAULT, fault_store, after_fault, readonly_page

    # sdtrig mcontrol6 that must re-execute the same PC. The custom handler
    # is responsible for disabling the trigger so the second fetch succeeds.
    # Requires running with --excp_hooks so excp_handler_pre is invoked.
    OS_SETUP_CHECK_EXCP BREAKPOINT, bp_here, bp_after, 0, 0, 0, 0, 0, 0, 0, 1
    ;#trigger_config(index=0, type=execute, addr=bp_here, action=breakpoint)
    bp_here:
        nop
    bp_after:

    # sdtrig icount + re_execute=1. Icount naturally latches count=0 after
    # firing (it is single-shot), so no in-handler cleanup is needed — the
    # re-fetch is clean even without --excp_hooks. skip_pc_check=1 is set
    # because icount fires at a non-deterministic retirement boundary.
    OS_SETUP_CHECK_EXCP BREAKPOINT, ic_after, ic_after, 0, 0, 1, 0, 0, 0, 0, 1
    ;#trigger_config(index=0, type=icount, count=3, action=breakpoint)
    addi x10, x0, 0
    addi x10, x10, 1
    addi x10, x10, 1
    ic_after:
    ;#trigger_disable(index=0)

.. _install_excp_handler_macro:

**OS_INSTALL_EXCP_HANDLER** - Arm a Runtime Exception Handler
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Stores a handler address, expected mode, and cause in the hart-local
``excp_handler_addr`` / ``excp_handler_mode`` / ``excp_handler_cause``
variables (the cause store commits the arming). On a matching exception the
trap dispatch — running before ``save_context()`` — jumps directly to the
handler label; any other cause falls back to the **original exception path**
(``FeatMgr`` overrides, ``OS_SETUP_CHECK_EXCP`` handling, then the default
fail-on-unexpected behavior). Use it for on-demand, region-scoped exception
handling without changing the test-wide default exception path.

The arming state is **hart-local**, so in MP tests each hart arms its handler
independently. It is also scoped to the current discrete test: the scheduler
disarms the slot at every dispatch. There is a single slot per hart — arming
again overwrites the previous handler.

**Syntax:**

.. code-block:: text

    OS_INSTALL_EXCP_HANDLER <cause>, <handler_label> [, <mode> [, <far_addr> \
        [, <force_machine> [, <force_supervisor> [, <force_user>]]]]

**Parameters:**

- ``cause`` (required) - Synchronous exception cause the handler responds to
  (name or number), e.g. ``BREAKPOINT``.
- ``handler_label`` (required) - Label of the handler body in the test. The
  handler runs *before* the framework's context save, so it must end with
  ``mret``/``sret`` and may only clobber ``t0``/``t1`` unless it saves and
  restores any other registers itself. The label must live in ``.code``: when
  the trap lands in the M-mode trap handler, the dispatch relocates the stored
  VA to a PA via the ``.code`` base equates before jumping (M-mode instruction
  fetches are never translated).
- ``mode`` (optional) - Expected trap-handler privilege mode:
  ``CHECK_EXCP_MODE_MACHINE``, ``CHECK_EXCP_MODE_HS``, or
  ``CHECK_EXCP_MODE_VS``. 0 means any mode (default: 0). When set, a cause
  match arriving at a different-mode trap handler (e.g. a ``medeleg``
  mismatch) falls through to the original path instead of jumping into a body
  written for another mode.
- ``far_addr`` (optional) - When 1, use ``li`` instead of ``la`` for
  ``handler_label`` (use with equate addresses; default: 0)
- ``force_machine`` / ``force_supervisor`` / ``force_user`` (optional) -
  Hart-context access override, same as ``OS_SETUP_CHECK_EXCP`` (default: 0).

**Clobbers:** ``a0``, ``tp``, ``t3``. In S/U mode also ``t0`` and ``t1``
(the hart-context syscall ABI).

**Examples:**

.. code-block:: asm

    OS_INSTALL_EXCP_HANDLER BREAKPOINT, my_bp_handler, CHECK_EXCP_MODE_MACHINE
    ebreak                       # dispatches to my_bp_handler
    OS_UNINSTALL_EXCP_HANDLER    # disarm; back to the original path

Reference tests ship at
``riescue/dtest_framework/tests/non_instr_tests/install_excp_handler.s``
(single core), ``install_excp_handler_mp.s`` (MP, per-hart arming), and
``install_excp_handler_s.s`` (paged S-mode, exercising the M-mode VA->PA
relocation).

**OS_UNINSTALL_EXCP_HANDLER** - Disarm the Runtime Exception Handler
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Clears the armed handler (``excp_handler_cause`` = -1), returning exception
processing to the original path. Only needed for scoping finer than a
discrete test — the scheduler disarms automatically at every test boundary.

**Syntax:**

.. code-block:: text

    OS_UNINSTALL_EXCP_HANDLER [<force_machine> [, <force_supervisor> [, <force_user>]]]

**Parameters:**

- ``force_machine`` / ``force_supervisor`` / ``force_user`` (optional) -
  Hart-context access override, same as ``OS_SETUP_CHECK_EXCP`` (default: 0).

**Clobbers:** ``a0``, ``tp``, ``t3``. In S/U mode also ``t0`` and ``t1``
(the hart-context syscall ABI).
