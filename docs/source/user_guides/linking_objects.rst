Linking Prebuilt Objects and Libraries
===================================================

RiescueD can link prebuilt ELF objects (``.o``), static archives (``.a``) and libraries into a directed test. This lets a test call C or C++ code (a helper routine, a checker, a runtime) that was compiled separately with a RISC-V cross compiler.

.. code-block:: bash

    riescued --testname my_test.s \
        --compiler_mabi lp64 \
        --link_obj helper.o --link_obj libextra.a \
        --link_lib gcc --link_lib m \
        --run_iss

``--link_obj`` and ``--link_lib`` can each be given more than one time, and in any combination.


Command Line Flags
-------------------

``--link_obj <path>``
    A prebuilt ELF object (``.o``) or static archive (``.a``). The path must exist. Repeat the flag to link several files.

``--link_lib <name>``
    A library name passed to the linker as ``-l<name>`` (for example ``gcc``, ``m``, ``c``, ``stdc++``). Repeat the flag to link several libraries. Giving ``--link_lib`` without ``--link_obj`` also enables linking.

Objects, archives and libraries are placed in a single linker group, so they can reference each other's symbols in any order. A linked file may not be the test's own generated object.

The objects must be built for the same ABI as the test. Pass ``--compiler_mabi`` (for example ``lp64``) so RiescueD compiles and links the test with the ABI that the objects were built with.


Where Linked Code Lives
------------------------

``.link_text``, ``.link_rodata`` and ``.link_data`` are RiescueD's own output sections; they are not standard ELF section names. When linking is enabled the linker script merges the objects' ordinary sections into them:

``.link_text`` (read, execute)
    ``.text`` and related code sections from every linked object.

``.link_rodata`` (read only)
    ``.rodata``, ``.srodata`` and related sections from every linked object.

``.link_data`` (read, write)
    ``.data``, ``.sdata``, ``.bss``, the ``.init_array`` and ``.eh_frame`` tables, and related sections from every linked object.

The sections are page-mapped like the rest of the test's memory, so they get page table entries when paging is on and their permissions follow the usual rules: ``.link_text`` is never writable, ``.link_rodata`` is neither writable nor executable, and ``.link_data`` is never executable. The test's own ``.data`` section stays separate from ``.link_data``.

Each section has a fixed size of 512 pages (2 MiB) by default. Change it with ``allocated_code_pages.link_text``, ``allocated_data_pages.link_rodata`` and ``allocated_data_pages.link_data`` in the CPU config JSON. If linked code does not fit, the link fails with a linker assertion that names the section.

The size is fixed whether the objects need it or not, so each linked run reserves the full 2 MiB for each of the three sections.

When linking is enabled, the trap handler saves and restores general purpose registers, as with ``--save_restore_gprs``, so linked code can run under the test's trap handlers.


Calling Linked Code From a Test
--------------------------------

RiescueD does not set up an execution environment for linked code. The test is responsible for it, and must do the following before calling into linked code:

Stack
    RiescueD provides no stack. The test must allocate one (for example with ``;#random_addr`` and ``;#page_mapping``), point ``sp`` at its top, and restore ``sp`` afterwards.

Per-hart stacks and state
    Linked code is shared by all harts, and so is its ``.link_data``: static and global variables are one copy, and RiescueD does not make them per hart. When more than one hart calls into linked code, the test must give each hart its own stack and own any shared state, including serializing access to it where needed.

See ``tests/cli_tests/riescued/link_objects_e2e_test.py`` for a complete example that allocates a stack, calls into a linked object and checks the result.


Limitations
------------

- **Thread-local storage is not supported.** ``.tdata`` and ``.tbss`` are merged into ``.link_data`` as ordinary data, RiescueD sets no thread pointer (``tp``) and creates no TLS segment. Code that uses thread-local variables (for example newlib's ``errno``, or C++ ``thread_local``) reads wrong data or fails to link.
- **Constructors and exceptions are not set up.** RiescueD does not run ``.init_array`` or register ``.eh_frame``. The linker script exports ``__init_array_start``, ``__init_array_end`` and ``__eh_frame_start`` so the test or the linked code can do this itself.
- **Whisper runs with** ``--raw`` (outside Linux mode) so it never turns on newlib or Linux system call emulation, even if the linked objects define libc symbols. Linked code that needs system calls must provide them itself.
