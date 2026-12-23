Macros
======

Generates assembly macros for the Test Environment to use.
Provides macros for multiprocessor synchronization (barriers, mutexes, semaphores, critical sections), exception handling setup, and interrupt control.

Configuration
-------------

- ``priv_mode``: Privilege mode for macro operations
- ``num_cpus``: Number of harts (enables multiprocessor macros and hart ID offset calculations)


Privilege Switching
-------------------

.. list-table::
   :header-rows: 1

   * - Macro
     - Continues at
   * - ``OS_SWITCH_TO_MACHINE``
     - start of ``.code_machine_0`` (``--switch_to_machine_page``)
   * - ``OS_SWITCH_TO_SUPER``
     - start of ``.code_super_0`` (``--switch_to_super_page``)
   * - ``OS_SWITCH_TO_USER``
     - start of ``.code_user_0`` (``--switch_to_user_page``)
   * - ``OS_RETURN_TO_TEST_MODE``
     - the instruction after the most recent switch, in the test's privilege mode

The switch macros do not return to the call site, and switches do not nest. Each macro clobbers ``t0``, ``t1``, ``t2`` and ``x31``.

.. code-block:: asm

    .section .code_super_0, "ax"
        csrr t3, sstatus
        OS_RETURN_TO_TEST_MODE

    .section .code, "ax"
    test01:
        OS_SWITCH_TO_SUPER
        # resumes here, back in the test's privilege mode
