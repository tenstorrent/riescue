Loader
======

Generates loader assembly code for initializing the test runtime environment.
Boots at ``_start`` in machine mode, initializes registers (integer, floating-point, vector if supported) and CSRs, sets up paging and interrupts, and hands control to the scheduler.

Interface
-----------

The loader interface defines the following routines:


``_start``
__________

Entry point required by the linker. Sets up integer GPRs and initial panic.
Any traps that occur before the loader sets up the trap handler will jump to ``eot__failed`` to end the test.


``loader__initialize_runtime``
______________________________

Initializes runtime environment by setting up CSRs, paging, trap delegation, and privilege mode.
Any traps that occurs after ``mtvec`` has been set will jump to ``eot__test_end`` to end the test.
Includes any ``PRE_LOADER`` hooks that have been registered.



``loader__done``
______________________________

Starts scheduler by jumping to ``scheduler__init``.
Includes any ``POST_LOADER`` hooks that have been registered.




``loader_panic``
______________________________

Panic routine to jump directly to ``eot__failed`` and end the test as a fail.
This assumes that the current privilege is M mode and bypasses ``eot__end_test`` sequence.

.. note::
    Traps that occur after ``mtvec`` has been set will jump through ``trap_handler`` instead, and finish with ``eot__end_test``.



.. mermaid::

    graph LR
        start[_start]
        panic[loader__panic]
        init[loader__initialize_runtime]
        done[loader__done]
        scheduler[scheduler__init]
        eot[eot__fail]


        start --> init
        start -->|trap| panic
        init --> done
        init -->|trap| panic
        done --> scheduler

        panic --> eot



        classDef mMode fill:#5164e0,stroke:#5164e0,stroke-width:3px,color:#fff
        classDef handlerMode fill:#fa512e,stroke:#fa512e,stroke-width:3px,color:#000
        classDef handlerBlock fill:#FEC3A4,stroke:#FEC3A4,stroke-width:3px,color:#0
        classDef testMode fill:#7584e6,stroke:#7584e6,stroke-width:3px,color:#0
        classDef testBlock fill:#C0C0E0,stroke:#C0C0E0,stroke-width:3px,color:#0

        class start,init,eot,panic mMode
        class done,scheduler handlerMode
        class syscall_f0000002,syscall_f0000003,failed,end_test handlerBlock




Linux Mode
-----------

The linux loader targets application code is enabled with the ``linux_mode`` feature.
It is used to run tests in linux mode and skips all setup code to jump to ``scheduler__init``.


``wysiwyg`` mode
-----------------

Returns the loader used for `What You See Is What You Get` (wysiwyg) mode.

Since wysiwyg mode doesn't have a scheduler, the loader just initializes the GPRs
and any init_csr_code and continues to test.


Configuration
-------------

- ``priv_mode``: Target privilege mode
- ``paging_mode``: Paging mode to enable (SV39, SV48, SV57)
- ``bringup_pagetables``: Skip scheduler and jump directly to first test
- ``linux_mode``: Enable Linux loader mode
- ``wysiwyg``: Minimal loader without runtime setup
- ``big_endian``: Enable big-endian mode
- ``csr_init``: List of CSRs to initialize (format: ``csr=value``)
- ``csr_init_mask``: List of CSRs to initialize with mask (format: ``csr=mask=value``)
- ``counter_event_path``: Path to event file for enabling performance counters
- ``needs_pma``: Setup PMA regions (see `PMA Setup`_ below)
- ``enable_pma_randomization``: Also program randomized decoy PMA regions (implies ``needs_pma``)
- ``pma_entries``: The core's programmable PMA entries: from ``Conf.get_pma_entries``; else none when a memory-map range carries a ``pma`` key; else the built-in Tenstorrent ones
- ``num_pmas``: Number of implemented ``pmacfg`` entries (2-64, default 64), read by the built-in Tenstorrent entries; must match the ISS config
- ``user_programmable_pmacfg``: Leave the first N ``pmacfg`` entries for the test to program at runtime, read by the built-in Tenstorrent entries
- ``setup_pmp``: Setup PMP regions (default on; cpu config ``test_generation.num_pmp_entries: 0`` for a target without PMP)
- ``num_pmp_entries``: Number of writable PMP entries on the target core (0-64, default 64), from cpu config ``test_generation``. A core that implements more entries than it can write (the rest read-only zero) gives the writable count. The loader programs only entries below this count, with its catchalls at the top two; the simulator config must implement the same entries
- ``pmp_granule``: The target core's PMP grain in bytes, 2^(G+2) (power of two >= 4, default 4), from cpu config ``test_generation``; the smallest requested PMP region.
  The loader encodes every entry as NAPOT, except a 4-byte region at a 4-byte grain, which is NA4; it never uses TOR. A core with a grain above 4 bytes therefore gets NAPOT entries only (NA4 does not exist at G >= 1).
  The simulator config's grain must match; riescued warns when a requested region is finer than it
- ``pmp_catchall``: a second RWX catchall PMP entry at ``num_pmp_entries - 2`` (default on). The last entry, ``num_pmp_entries - 1``, is always an RWX catchall over all memory.
  Requested (``pmp_*``) entries are always programmed, from entry 0. Memory-map PMP entries are programmed only with secure ranges or custom ranges:
  in secure mode they follow the requested entries (the layout secure test plans address by index); otherwise they pack directly under the catchalls,
  so the entries in between are left to tests and outrank them.
- ``secure_mode``: Enable secure mode
- ``env``: Test environment (TEST_ENV_VIRTUALIZED or standard)
- ``senvcfg``: Value to write to senvcfg
- ``trap_handler_label``: Label for trap handler entry point
- ``interrupts_enabled``: Enable interrupts
- ``deleg_excp_to``: Sets ``medeleg``/``mideleg`` for exception delegation (does not change runtime privilege)
- ``pbmt_ncio``: Enable SVPBMT NCIO
- ``svadu``: Enable SVADU extension
- ``menvcfg``: Value to OR with default menvcfg
- ``medeleg``: Custom medeleg value


PMA Setup
----------

When ``needs_pma`` is set, ``loader__initialize_runtime`` includes the PMA programming code, which
runs in machine mode before any test code.

The loader chooses which region goes in which entry and leaves the programming to the core:
it calls the ``boot_code`` of the core's ``PmaEntries`` once with the chosen entries and emits the
assembly that returns. Regions take the entries RiescueD may set, best priority first (ascending
index order, or descending on a core where the highest index wins):

1. Requested regions (``pma_*`` requests and fixed windows), smallest first
2. Randomized decoy regions, when ``enable_pma_randomization`` is set; they are truncated to the
   entries that remain
3. Memory-map regions, when the core's memory map is programmed and not hardwired; on a
   hardwired map, only the cpuconfig's ``mmap.pma.regions``

A fixed slice a request claimed is passed with its own slot index.

Requested and memory-map regions that do not fit in the entries are an error.

See :doc:`/user_guides/pma` for a full guide to PMA configuration and randomization.
