Configuration Schema Reference
===============================

This reference documents the CPU configuration file schema used by RiescueD. Configuration files are JSON format and define the target system's memory map, features, and test generation parameters.

Required Configuration Elements
-------------------------------

**reset_pc**
^^^^^^^^^^^^

The program counter value when the processor starts.

**Type:** String (hexadecimal) or Integer

**Examples:**

.. code-block:: json

    "reset_pc": "0x8000_0000"
    "reset_pc": "0x80000000"
    "reset_pc": 2147483648

**mmap** - Memory Map
^^^^^^^^^^^^^^^^^^^^^

The Memory Map is configured with the ``mmap`` key, using the Memory class:

.. autoclass:: riescue.riemap.memory.Memory
   :noindex:



Memory Map Components
---------------------

**dram** - DRAM Configuration
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

.. autoclass:: riescue.riemap.memory.DramRange
   :members: from_dict
   :noindex:

**DramRange Fields:**

- PMP: a range gets an RWX PMP entry; restrictive PMP is requested per address with ``pmp_read`` / ``pmp_write`` / ``pmp_execute`` (and ``pmp_size``) on the physical ``;#random_addr`` (see the RiescueD directive reference).
- ``cacheable`` (optional) - Whether the region is cacheable (boolean, default: ``false``). **Note:** the correct spelling is ``cacheable``, not ``cachable``.
- ``secure`` (optional) - Marks the region as a Trusted Execution Environment (TEE) zone, matching Whisper's TEE implementation; TEE is not standard RISC-V, so this can be ignored unless targeting TEE (boolean, default: ``false``).
- ``configurable`` (optional) - Whether the region can be split/reconfigured during test generation (boolean, default: ``false``).

- ``tags`` (optional) - Free-form string labels for the region (list of strings, default: ``[]``). Also accepted on ``io`` and ``custom`` regions.
- ``pma`` (optional) - The region's physical memory attributes, as a mapping of attribute name to value (see `PMA Attributes`_). Unwritten attributes take the default for the region's kind: a ``dram`` region is main memory (uncached and without atomics unless ``cacheable`` is ``true``), an ``io`` region is I/O. A ``custom`` region has attributes only when it carries this key. Also accepted on ``io`` and ``custom`` regions. When no ``--conf`` file supplies PMA entries, a ``pma`` key on any region marks the memory map as hardwired: the core then has no programmable entries.
- ``alias_of`` (optional) - Name of another memory-map region whose storage this region shows at a second address (string). The named region must exist. No test address is generated in an alias. Also accepted on ``io`` and ``custom`` regions.
- ``pma_randomization`` (optional) - Whether PMA randomization may touch the region (boolean, default: ``true``). ``dram`` only.

These two keys are independent. ``tags`` makes a region *selectable*: a ``;#random_addr`` can name any
of its tags in ``custom_region=``, exactly as it can name the region itself. RiescueD attaches no other
meaning to a tag.

``pma_randomization: false`` makes a region a *fixed window*: it is split out of ``dram_ranges``, given
the cacheable main-memory PMA attributes (changed by its own ``pma`` key) at high priority, excluded from decoy placement and mask stress,
kept out of the general DRAM pool, and published to the test as ``pma_<region name>_base`` / ``_size`` /
``_end`` equates.

A tag never implies ``pma_randomization: false``; only the key itself makes a region a fixed window.
Note that the ``secure`` *tag* does not make a region secure — the ``secure`` key (or a ``secure*``
name) does that. See :ref:`pma-fixed-windows`.

**io** - I/O Configuration
^^^^^^^^^^^^^^^^^^^^^^^^^^

Memory-mapped I/O regions and devices.

.. autoclass:: riescue.riemap.memory.IoRange
   :members: from_dict
   :noindex:

**IoRange Fields:**

- ``test_access`` (optional) - Whether the I/O region is available for test access (boolean, default: ``false``).
- ``allow_explicit_placement`` (optional) - Only with ``test_access: false``. The region stays out of random address draws but
  ``;#random_addr(..., custom_region=<name or tag>)`` may place a page in it; it also gets a PMP entry
  (boolean, default: ``false``).

**Special I/O Devices:**

- ``htif`` - Host-Target Interface, specifies the default end-of-test address (``tohost``)
- ``debug_rom`` - Debug ROM region for RISC-V Debug support, under ``mmap.io.debug_rom``: ``address`` (physical, debug-mode fetches are untranslated), ``size`` (default ``0x1000``) and optional ``vectors`` with the byte offsets ``whereto``, ``entry``, ``resume``, ``exception``, ``exit`` and ``code`` (defaults ``0x2f8`` / ``0x800`` / ``0x808`` / ``0x810`` / ``0x8cc`` / ``0x8d0``; the entry vector at ``+0x800`` and the ``dret`` at ``+0x8cc`` are rv_tester's default ``debug_entry_pc_offset`` / ``debug_exit_pc_offset``) and optional ``data`` (``address``, ``size``): a page-aligned physical window for the ROM's GPR save area and status words, which otherwise live in ``.os_data``. Required when the ``debug`` feature is enabled; see :ref:`debug_block_directive`.

PMA Configuration
-----------------

Physical Memory Attributes (PMA) say what each range of physical addresses supports: whether it is main memory or I/O, which accesses, widths and atomics it accepts, whether it is cached, whether it may hold page tables. The cpuconfig describes the fixed part: a ``pma`` key on each memory-map region (above) and the ``mmap.pma`` section below. Programmable entries are described in a ``--conf`` file. See :doc:`/user_guides/pma` for the whole picture.

PMA Attributes
^^^^^^^^^^^^^^

A region's ``pma`` key and ``mmap.pma.regions[].attributes`` are mappings in one vocabulary. Booleans are JSON ``true`` / ``false``.

- ``kind`` - ``"main"`` or ``"io"``. Writing a kind different from the region's own starts from that kind's defaults
- ``read``, ``write``, ``execute`` - Access permissions (boolean)
- ``widths`` - Supported access sizes in bytes, a list drawn from ``1``, ``2``, ``4``, ``8``, ``16``. One size is also settable alone as ``width1`` ... ``width16`` (boolean)
- ``amo`` - Strongest AMO class supported: ``"none"``, ``"swap"``, ``"logical"``, ``"arithmetic"``, ``"casw"``, ``"casd"``, ``"casq"``
- ``rsrv`` - LR/SC reservability: ``"none"``, ``"non_eventual"``, ``"eventual"``
- ``cacheable``, ``coherent`` - Cacheability and coherence (boolean)
- ``idempotent_read``, ``idempotent_write`` - Whether a read or a write has no side effect (boolean)
- ``pt_read``, ``pt_write`` - Whether a page-table walk may read or update a PTE in the region (boolean)
- ``channel`` - I/O channel: ``null``, ``0`` or ``1``
- ``misaligned_load``, ``misaligned_store``, ``misaligned_amo``, ``misaligned_lrsc`` - What a misaligned access does: ``"ok"``, ``"misaligned_fault"`` or ``"access_fault"``
- An attribute the core's ``--conf`` file declares, under its own name (for example ``"combining": true`` with the built-in Tenstorrent entries)

Defaults: main memory is readable, writable and executable at every width, cacheable, coherent, idempotent, supports ``casq`` AMOs and ``eventual`` reservations, may hold page tables, and allows misaligned loads and stores. I/O is readable, writable and executable at every width, uncached, non-idempotent, without atomics or reservations, may not hold page tables, and takes an access fault on a misaligned load or store.

**Memory-map example:**

.. code-block:: json

    "mmap": {
        "dram": {
            "dram": {"address": "0x8000_0000", "size": "0x4000_0000", "cacheable": true}
        },
        "io": {
            "rom":         {"address": "0x1_0000",    "size": "0x1_0000",
                            "pma": {"kind": "main", "read": false, "write": false, "amo": "none", "rsrv": "none"}},
            "uart0":       {"address": "0x1000_0000", "size": "0x1000",
                            "pma": {"widths": [4], "execute": false}},
            "sram":        {"address": "0x2000_0000", "size": "0x10_0000",
                            "pma": {"kind": "main", "pt_read": false, "pt_write": false}},
            "sram_mirror": {"address": "0x3000_0000", "size": "0x10_0000", "alias_of": "sram",
                            "pma": {"kind": "main", "pt_read": false, "pt_write": false}}
        }
    }

``mmap.pma`` Fields
^^^^^^^^^^^^^^^^^^^

A key not listed here is an error, except one starting with ``_`` (a comment).

- ``max_regions`` (optional) - Maximum number of PMA regions test generation may use (integer, 1-64, default: 64)
- ``regions`` (optional) - Predefined PMA regions (see below)

The remaining fields are read by the built-in Tenstorrent entries (see :ref:`pma-tenstorrent`):

- ``num_pmas`` (optional) - Number of ``pmacfg`` entries implemented by the target (integer, 2-64, default: 64). **Must match the ISS (whisper) configuration.** Can also be set with the ``--num_pmas`` CLI flag.
- ``user_programmable_pmacfg`` (optional) - Reserve the first N ``pmacfg`` entries (indices ``0`` to ``N-1``) for the test's own runtime programming; the framework puts no region there (integer, default: 0). Because entry 0 has the highest match priority, a test can claim a reserved entry at runtime and override the attributes of any page. With ``--enable_pma_randomization`` the reserved entries are zeroed once at boot. Maximum value is ``max_regions - 2`` (the top two entries are always kept as catch-all regions).
- ``shift_pma_on_load`` (optional) - Copy the first N bootrom-programmed ``pmacfg`` / ``pmamask`` entries to the N entries just below the catch-alls before any other PMA write (integer, default: 0, at most ``(num_pmas - 2) / 2``). Can also be set with ``--shift_pma_on_load``.

**regions** - Predefined PMA Regions
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Explicit PMA regions with known attributes, each programmed into an entry of the core. Accepts either a dictionary keyed by region name or a list of objects with a ``name`` field. Each region has:

- ``base`` (optional) - Base address (hex string or integer). Auto-generated if not specified.
- ``size`` (optional) - Region size in bytes (hex string or integer). Defaults to 16MB if not specified.
- ``attributes`` - Mapping of attribute to value in the vocabulary above. Without a ``kind`` the region is main memory.
- ``adjacent_to`` (optional) - Name of another region this should be adjacent to

**PMA Example:**

.. code-block:: json

    "pma": {
        "max_regions": 15,
        "num_pmas": 16,
        "user_programmable_pmacfg": 0,
        "regions": {
            "predefined_region1": {
                "base": "0x90000000",
                "size": "0x1000000",
                "attributes": {
                    "kind": "main",
                    "cacheable": false,
                    "amo": "none",
                    "rsrv": "none"
                }
            }
        }
    }

PMA CLI Flags
^^^^^^^^^^^^^^

PMA behavior can also be controlled from the command line:

- ``--needs_pma`` - Enable PMA setup: the loader runs the core's PMA programming code at boot. Implied by any ``pma_*`` directive key
- ``--enable_pma_randomization`` - Program randomized *decoy* PMA regions with random legal attributes and masks (implies ``--needs_pma``)
- ``--pma_random_regions <N>`` - Number of randomized decoy regions when randomization is enabled (default: 8)
- ``--pma_random_mask_pct <P>`` - Percent (0-100) of decoy regions that get a nonzero address mask (default: 25)
- ``--pma_carveout_mask_pct <P>`` - Percent (0-100) of requested PMA regions that get a random address mask; requires ``--enable_pma_randomization`` (default: 0)
- ``--pte_in_pma_pct <P>`` - Percent (0-100) chance, per mapping and table level (each root once per address space), that a page table without a ``;#page_mapping`` ``pma_*`` key is placed in an existing walk-legal test PMA region (default: 0)
- ``--num_pmas <N>``, ``--user_programmable_pmacfg <N>``, ``--shift_pma_on_load <N>``, ``--pma_indirect_access_pct <P>`` - Settings of the built-in Tenstorrent entries; see :ref:`pma-tenstorrent`

See :doc:`/user_guides/pma` for what each of these means in practice.

Feature Configuration
---------------------

**features** - Extension Configuration
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Configures RISC-V extensions and their availability.

**Type:** Object with extension names as keys

**Extension Properties:**

- ``supported`` (required) - Whether extension is supported by target (boolean)
- ``enabled`` (required) - Whether extension is enabled by default (boolean)
- ``randomize`` (required) - Percentage chance of randomization (0-100)

**Standard Extensions:**

- ``rv64`` / ``rv32`` - Architecture width
- ``i`` - Base integer instruction set
- ``m`` - Integer multiplication and division
- ``a`` - Atomic instructions
- ``f`` - Single-precision floating-point
- ``d`` - Double-precision floating-point
- ``c`` - Compressed instructions
- ``h`` - Hypervisor extension
- ``v`` - Vector extension
- ``u`` - User mode
- ``s`` - Supervisor mode

**Examples:**

.. code-block:: json

    "features": {
        "rv64": {"supported": true, "enabled": true, "randomize": 100},
        "i": {"supported": true, "enabled": true, "randomize": 100},
        "m": {"supported": true, "enabled": true, "randomize": 100},
        "a": {"supported": true, "enabled": true, "randomize": 100},
        "f": {"supported": true, "enabled": true, "randomize": 100},
        "d": {"supported": true, "enabled": true, "randomize": 100},
        "c": {"supported": true, "enabled": true, "randomize": 100},
        "h": {"supported": true, "enabled": true, "randomize": 100},
        "v": {"supported": true, "enabled": false, "randomize": 100},
        "u": {"supported": true, "enabled": true, "randomize": 100},
        "s": {"supported": true, "enabled": true, "randomize": 100}
    }

Test Generation Parameters
--------------------------

**test_generation** - Generation Settings
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Controls various aspects of test generation behavior.

**Type:** Object

**Properties:**

- ``secure_access_probability`` - Percentage chance that memory accesses target secure (TEE) regions; no effect unless a ``secure`` region exists in the memory map (0-100, default: 30)
- ``secure_pt_probability`` - Percentage chance that page tables are placed in secure (TEE) regions; no effect unless a ``secure`` region exists in the memory map (0-100, default: 0)
- ``a_d_bit_randomization`` - Percentage chance of randomizing accessed/dirty bits (0-100, default: 0)
- ``pbmt_ncio_randomization`` - Percentage chance of PBMT NCIO randomization (0-100, default: 0)
- ``fs_randomization`` - Percentage chance of randomizing the FS (floating-point status) field in mstatus/sstatus (0-100, default: 0)
- ``fs_randomization_values`` - List of allowed FS field values when randomized. Values: ``0`` (Off), ``1`` (Initial), ``2`` (Clean), ``3`` (Dirty). Default: ``[2]``
- ``vs_randomization`` - Percentage chance of randomizing the VS (vector status) field in mstatus/sstatus (0-100, default: 0)
- ``vs_randomization_values`` - List of allowed VS field values when randomized. Values: ``0`` (Off), ``1`` (Initial), ``2`` (Clean), ``3`` (Dirty). Default: ``[2]``

**Examples:**

.. code-block:: json

    "test_generation": {
        "secure_access_probability": 30,
        "secure_pt_probability": 0,
        "a_d_bit_randomization": 0,
        "pbmt_ncio_randomization": 0,
        "fs_randomization": 100,
        "fs_randomization_values": [1, 2, 3],
        "vs_randomization": 100,
        "vs_randomization_values": [1, 2, 3]
    }

CSR Randomization CLI Flags
^^^^^^^^^^^^^^^^^^^^^^^^^^^^

The ``test_generation`` parameters above can also be set via CLI flags (e.g. ``--fs_randomization``, ``--vs_randomization``). Additionally, CSR read randomization during OS scheduler code is controlled by these CLI-only flags:

- ``--no_random_csr_reads`` - Disable random CSR read randomization entirely
- ``--max_random_csr_reads <N>`` - Maximum number of CSR reads to inject (default: 16, minimum: 3)
- ``--random_machine_csr_list <csrs>`` - Comma-separated list of CSR names to include when in machine mode (e.g., ``mstatus,mcause``)
- ``--random_supervisor_csr_list <csrs>`` - Comma-separated list of CSR names to include when in supervisor/machine mode (e.g., ``sstatus,scause``)
- ``--random_user_csr_list <csrs>`` - Comma-separated list of CSR names to include when in user/supervisor/machine mode (e.g., ``fcsr,time``)

See :doc:`cli` for the complete list of all command-line flags.

MMR Offsets
-----------

**mmrs** - Memory-Mapped Register Offsets
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Optional map of MMR name to offset (hex string or integer). Offsets are relative to the device's base address - listed in cpuconfigs as ``mmr_base``, not absolute.

RiescueD emits each entry as an ``MMR_<name>`` equate whose value is the absolute address: the ``mmr_base`` (or, if absent, ``trace_cfg``) range address plus the offset. No MMR equates are emitted when neither range exists.

.. code-block:: json

    "mmrs": {
        "example_1": "0x80000",
        "example_2": "0x1000"
    }


Complete Configuration Example
------------------------------

Here's a complete configuration file example:

.. code-block:: json

    {
        "reset_pc": "0x8000_0000",
        "mmap": {
            "dram": {
                "region0": {
                    "address": "0x8000_0000",
                    "size": "0x10_0000_0000_0000"
                }
            },
            "io": {
                "address": "0",
                "size": "0x8000_0000",
                "items": {
                    "io0": {
                        "address": "0x0",
                        "size": "0x1_0000"
                    },
                    "io1": {
                        "address": "0x200_c000",
                        "size": "0x5ff_4000",
                        "test_access": "available"
                    },
                    "htif": {
                        "address": "0x7000_0000",
                        "size": "0x10"
                    }
                }
            }
        },
        "features": {
            "rv64": {"supported": true, "enabled": true, "randomize": 100},
            "i": {"supported": true, "enabled": true, "randomize": 100},
            "m": {"supported": true, "enabled": true, "randomize": 100},
            "a": {"supported": true, "enabled": true, "randomize": 100},
            "f": {"supported": true, "enabled": true, "randomize": 100},
            "d": {"supported": true, "enabled": true, "randomize": 100},
            "c": {"supported": true, "enabled": true, "randomize": 100},
            "h": {"supported": true, "enabled": true, "randomize": 100},
            "v": {"supported": true, "enabled": false, "randomize": 100},
            "u": {"supported": true, "enabled": true, "randomize": 100},
            "s": {"supported": true, "enabled": true, "randomize": 100}
        },
        "test_generation": {
            "secure_access_probability": 30,
            "secure_pt_probability": 0,
            "a_d_bit_randomization": 0,
            "pbmt_ncio_randomization": 0
        }
    }

Validation Rules
----------------

**Address Format:**
- Addresses can use underscore separators for readability: ``"0x8000_0000"``
- Both string and integer formats are supported
- Hexadecimal strings must start with ``"0x"``

**Size Format:**
- Sizes follow the same format rules as addresses
- Must be positive values

**Memory Layout:**
- DRAM regions must not overlap
- I/O items must fit within the parent I/O region
- All addresses must be valid for the target architecture

**Feature Dependencies:**
- Some extensions have dependencies (e.g., ``d`` requires ``f``)
- Architecture width (``rv32``/``rv64``) affects address space limits
