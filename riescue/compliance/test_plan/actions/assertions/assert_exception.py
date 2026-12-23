# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

from typing import TYPE_CHECKING, Any, Optional, Sequence, Union

from coretp import TestEnv, InstructionCatalog, StepIR
from coretp.step import AssertException, AssertFetchException, PteRef
from coretp.step_ir import PteRefInput
from coretp.rv_enums import Extension, Category, OperandType, Xlen, ExceptionCause, ExceptionHandlerMode
from coretp.isa import Instruction, Label, Operand, get_register

from coretp.rv_enums import PrivilegeMode

from riescue.compliance.test_plan.actions import Action, LabelAction
from riescue.compliance.test_plan.actions.label_step import LabelTestStepAction
from riescue.compliance.test_plan.context import LoweringContext
from riescue.dtest_framework.runtime.macros import CHECK_EXCP_FIELD_IGNORE
from .assertion_base import AssertionBase, AssertionJumpToFail


def expected_bit(expected: Optional[int], name: str = "expected bit") -> int:
    """
    Encode an optional trap-entry field expectation for ``OS_SETUP_CHECK_EXCP``.

    The macro takes the CSR bit value itself, so 0 and 1 pass straight through and
    ``None`` becomes the ignore sentinel. Hand-written RiescueD tests calling the
    macro directly use the same encoding.

    :param expected: expected bit value (0 or 1), or None to skip the check
    :param name: field name, for the error message
    :return: 0, 1, or CHECK_EXCP_FIELD_IGNORE
    :raises ValueError: if ``expected`` is neither None, 0, nor 1
    """
    if expected is None:
        return CHECK_EXCP_FIELD_IGNORE
    if expected not in (0, 1):
        raise ValueError(f"{name} must be 0, 1, or None (unchecked), got {expected!r}")
    return int(expected)


def pte_ref_input(step: StepIR, raw: Any) -> Optional[tuple[str, int]]:
    """``(memory_id, level)`` when the step's ``htval`` is a :class:`PteRef`, else None."""
    if not isinstance(step.step, (AssertException, AssertFetchException)) or not isinstance(step.step.htval, PteRef):
        return None
    if not isinstance(raw, PteRefInput):
        raise ValueError(f"htval PteRef lowered to unexpected StepIR input {raw!r}")
    return (raw.memory, raw.level)


def plain_input(raw: Any) -> Union[int, str, tuple]:
    """``raw`` as a plain StepIR input; only an ``htval`` lowers from a :class:`PteRef`."""
    if isinstance(raw, PteRefInput):
        raise ValueError(f"unexpected PteRef StepIR input {raw!r}")
    return raw


def pte_ref_htval(pte: tuple[str, int]) -> str:
    """Expected htval for a fault on the implicit access to a VS-stage PTE: its GPA >> 2."""
    memory, level = pte
    return f"({memory}__pt_level{level}__gpa >> 2)"


def htval_operand(htval: Union[int, str, tuple], htval_pte: Optional[tuple[str, int]]) -> Operand:
    """htval is a GPA >> 2: a Memory (or ``(memory, offset)``) lowers to its ``__gpa``."""
    if htval_pte is not None:
        return Operand(type=OperandType.SYMBOL, name="htval", val=pte_ref_htval(htval_pte))
    if isinstance(htval, int):
        return Operand(type=OperandType.IMM, name="htval", val=htval)
    label, offset = htval if isinstance(htval, tuple) else (htval, 0)
    return Operand(type=OperandType.SYMBOL, name="htval", val=f"(({label}__gpa + {offset}) >> 2)" if isinstance(htval, tuple) else f"({label}__gpa >> 2)")


class AssertExceptionMarkerInstruction(Instruction):
    """
    Marker instruction for AssertException block boundaries.

    This instruction doesn't emit any actual assembly code - it's used
    internally to track where AssertException block code starts and ends during
    transformation. This allows the CSR save/restore logic to skip CSRs that
    are only accessed within AssertException blocks (since those accesses are
    expected to cause exceptions).
    """

    def __init__(self, marker_type: str, instruction_id: str):
        super().__init__(
            name=f"assert_exception_{marker_type}",
            extension=Extension.I,
            xlen=Xlen.XLEN64,
            category=Category.SYSTEM,
            destination=None,
            source=[],
            clobbers=[],
        )
        self.marker_type = marker_type  # "start" or "end"
        self.instruction_id = instruction_id

    def format(self) -> str:
        """Marker instructions don't emit assembly."""
        return f"# assert_exception block {self.marker_type}"


class AssertExceptionMarkerAction(Action):
    """Marker action for AssertException block boundaries (start or end)."""

    register_fields: list[str] = []

    def __init__(self, step_id: str, marker_type: str):
        super().__init__(step_id=step_id)
        self.marker_type = marker_type  # "start" or "end"

    def repr_info(self) -> str:
        return f"marker_type={self.marker_type}"

    def pick_instruction(self, ctx: "LoweringContext") -> Instruction:
        return AssertExceptionMarkerInstruction(
            marker_type=self.marker_type,
            instruction_id=self.step_id,
        )


class CheckExceptionOccurredAction(Action):
    """Branch past the failure path only after a re-executed exception occurred."""

    register_fields: list[str] = []

    def __init__(
        self,
        step_id: str,
        success_label: str,
    ):
        super().__init__(step_id=step_id)
        self.success_label = success_label

    def repr_info(self) -> str:
        return f"success_label={self.success_label}"

    def pick_instruction(self, ctx: LoweringContext) -> Instruction:
        return Instruction(
            name="OS_CHECK_EXCP_OCCURRED",
            extension=Extension.I,
            xlen=Xlen.XLEN32,
            category=Category.PSEUDO,
            destination=None,
            source=[
                Operand(type=OperandType.SYMBOL, name="success_label", val=self.success_label),
            ],
            formatter="OS_CHECK_EXCP_OCCURRED {success_label}",
            clobbers=[get_register("t3").name],
        )


class AssertExceptionAction(AssertionBase):
    """
    Assertion Action that checks for an exception.

    Assumes that failing action is the **last** action in the code list
    """

    register_fields = ["tval", "htval", "htval_pte"]

    def __init__(
        self,
        cause: ExceptionCause,
        code: list[Action],
        cause_value: int = 0,
        tval: Union[int, str, tuple] = 0,
        htval: Union[int, str, tuple] = 0,
        htval_pte: Optional[tuple[str, int]] = None,
        gva_check: bool = False,
        expected_mode: ExceptionHandlerMode = ExceptionHandlerMode.ANY,
        re_execute: Optional[bool] = None,
        skip_pc_check: bool = False,
        disable_triggers_after: bool = False,
        expected_spp: Optional[int] = None,
        expected_spv: Optional[int] = None,
        expected_spvp: Optional[int] = None,
        **kwargs,
    ):
        super().__init__(**kwargs)
        self.cause = cause
        self.expanded = False
        self.code = code

        self.fault_label = None
        self.excp_return_label = None
        self.cause_value: int = cause_value
        self.tval: Union[int, str, tuple] = tval
        self.htval: Union[int, str, tuple] = htval
        self.htval_pte: Optional[tuple[str, int]] = htval_pte
        self.gva_check: bool = gva_check
        self.expected_mode: ExceptionHandlerMode = expected_mode
        self.skip_pc_check: bool = bool(skip_pc_check)
        # Resolve re_execute: scenario-supplied value wins; otherwise use the
        # cause-driven default (BREAKPOINT → re-execute the faulting PC so the
        # trigger-clearing logic in the trap handler can resume cleanly; every
        # other cause advances xepc as usual).
        if re_execute is None:
            re_execute = cause == ExceptionCause.BREAKPOINT
        self.re_execute: bool = bool(re_execute)
        self.disable_triggers_after: bool = bool(disable_triggers_after)
        self.expected_spp: Optional[int] = expected_spp
        self.expected_spv: Optional[int] = expected_spv
        self.expected_spvp: Optional[int] = expected_spvp
        self.force_machine: bool = False
        self.force_supervisor: bool = False
        self.force_user: bool = False

    def repr_info(self) -> str:
        return f"{self.cause}, code=[{', '.join(repr(act) for act in self.code)}]"

    @classmethod
    def from_step(cls, step_id: str, step: StepIR, **kwargs) -> "AssertExceptionAction":
        if TYPE_CHECKING:
            assert isinstance(step.step, AssertException)
        if step.step.cause is None:
            raise ValueError("AssertException has no cause. Cause must be specified.")
        cause = step.step.cause
        if isinstance(cause.value, tuple):
            cause_value = int(cause.value[0])
        else:
            cause_value = int(cause.value)
        # inputs[0] = cause, inputs[1] = tval (if not None), next = htval (if not None)
        input_idx = 1
        tval: Union[int, str, tuple] = 0
        htval: Union[int, str, tuple] = 0
        htval_pte: Optional[tuple[str, int]] = None
        if step.step.tval is not None:
            tval = plain_input(step.inputs[input_idx])
            input_idx += 1
        if step.step.htval is not None:
            raw_htval = step.inputs[input_idx]
            htval_pte = pte_ref_input(step, raw_htval)
            if htval_pte is None:
                htval = plain_input(raw_htval)
        return cls(
            step_id=step_id,
            cause=step.step.cause,
            cause_value=cause_value,
            tval=tval,
            htval=htval,
            htval_pte=htval_pte,
            gva_check=step.step.gva_check,
            expected_mode=step.step.expected_handler_mode,
            re_execute=step.step.re_execute,
            skip_pc_check=step.step.skip_pc_check,
            disable_triggers_after=step.step.disable_triggers_after,
            expected_spp=step.step.expected_spp,
            expected_spv=step.step.expected_spv,
            expected_spvp=step.step.expected_spvp,
            **kwargs,
        )

    def expand(self, ctx: LoweringContext) -> Optional[list[Action]]:
        """
        Expands to:
        assert_setup -> dependent -> assert_fail -> done

        which should be

        .. code-block:: asm

            MACRO
            exception_label:
                fault
                j local_test_failed
            exception_return_label:

        Removes code from action aftering expanding, since this method returns all ``*self.code``

        If ``self.code`` contains a ``LabelTestStepAction`` (i.e. the scenario
        author put a ``Label`` TestStep in the code list), that label's name is
        used as ``self.fault_label`` so ``OS_SETUP_CHECK_EXCP`` points at the
        user-provided symbol. In that case, no synthetic fault label is
        injected — the user's Label serves the same role.
        """
        if self.expanded:
            return None
        self.expanded = True

        # Validate code list shape. Supported forms:
        #   [code_step]                     — framework synthesizes a fault label before code_step
        #   [Label, code_step]              — user Label serves as the fault label
        #   [setup..., code_step]           — setup actions emit BEFORE the fault label;
        #                                     synthesized fault label sits before code_step.
        #                                     Used by sdtrig icount scenarios so that
        #                                     ;#trigger_config emits AFTER OS_SETUP_CHECK_EXCP
        #                                     completes writing expected_cause/skip_pc_check,
        #                                     before the count=1 trigger is armed.
        #   [Label, setup..., code_step]    — user label + setup actions before code_step.
        # The last item is always the faulting code step; non-last items are emitted
        # before the fault label.
        if not self.code:
            raise ValueError("AssertException requires at least one code step")
        if isinstance(self.code[-1], LabelTestStepAction):
            raise ValueError("AssertException.code's last item must be the faulting code step, not a Label.")
        # Identify a leading user-supplied Label (optional). Any other non-Label
        # actions before the last are treated as "setup" emitted before the
        # fault label.
        user_label_action: Optional[LabelTestStepAction] = None
        setup_start_idx = 0
        if len(self.code) >= 2 and isinstance(self.code[0], LabelTestStepAction):
            user_label_action = self.code[0]
            setup_start_idx = 1
        # Any further LabelTestStepAction inside the code list is a mistake.
        for c in self.code[setup_start_idx:-1]:
            if isinstance(c, LabelTestStepAction):
                raise ValueError("AssertException.code may contain at most one leading Label.")

        # Detect if we are inside a privilege code block and set the
        # force_machine / force_supervisor / force_user flags so the OS_SETUP_CHECK_EXCP
        # macro loads the hart context pointer correctly.
        # M-mode: paging off → use csrr tp, mscratch (physical).
        # S-mode: paging on, U=0 mapping → use li tp, hart_context.
        # U-mode: paging on, U=1 mapping → use li tp, hart_context_user.
        if ctx.current_privilege_mode == PrivilegeMode.M:
            self.force_machine = True
        elif ctx.current_privilege_mode == PrivilegeMode.S:
            self.force_supervisor = True
        elif ctx.current_privilege_mode == PrivilegeMode.U:
            self.force_user = True

        if user_label_action is not None:
            self.fault_label = user_label_action.name
            synthetic_exception_label = None
        else:
            self.fault_label = ctx.unique_label("fault_label")
            synthetic_exception_label = LabelAction(
                step_id=ctx.new_label(),
                name=self.fault_label,
                instruction_pointer=True,
            )

        # For BREAKPOINT, we want the trap handler to resume at the faulting PC
        # so the instruction that triggered the breakpoint actually executes
        # (the scenario is responsible for disabling the trigger before re-entry
        # to avoid re-fire loops). That is signaled to the macro/handler via
        # ``__re_execute=1`` in pick_instruction(); the return label below is
        # still a fresh symbol because the macro consumes it unconditionally.
        self.excp_return_label = ctx.unique_label("excp_return_label")
        exception_return_label = LabelAction(step_id=ctx.new_label(), name=self.excp_return_label)
        jum_to_fail = AssertionJumpToFail(step_id=ctx.new_value_id())

        # Expanding in place because label needs to be directly before the failing instruction.
        # All actions except the last are expanded normally; the last (faulting) action's
        # expansion is spliced so the label lands right before the faulting action, as
        # indicated by its ``fault_expansion_index`` (the default ``-1`` keeps the old
        # "label before last" behavior for actions whose expansion prepends preparation).
        expanded_code: list[Action] = []
        for code in self.code[:-1]:
            new_code = code.expand(ctx)
            if new_code is not None:
                expanded_code.extend(new_code)
            else:
                expanded_code.append(code)

        last_action = self.code[-1]
        last_expansion = last_action.expand(ctx)
        if last_expansion is None:
            last_expansion = [last_action]

        fault_pos = last_action.fault_expansion_index
        if fault_pos < 0:
            fault_pos = len(last_expansion) + fault_pos
        expanded_code.extend(last_expansion[:fault_pos])
        # Only inject the synthetic fault label when the user didn't supply a
        # Label themselves — otherwise emitting both would either duplicate the
        # symbol or position it wrong relative to the trigger's target PC. In
        # the user-supplied case, the LabelTestStepAction was expanded as part
        # of the self.code[:-1] loop above and already sits at the position
        # the scenario author chose.
        if synthetic_exception_label is not None:
            expanded_code.append(synthetic_exception_label)
        expanded_code.extend(last_expansion[fault_pos:])

        # When __re_execute=1 the trap handler returns to the faulting PC. With
        # the plan-wide ``excp_handler_post`` body installed, the trigger is
        # cleared and the re-fetched instruction completes. Only skip the
        # failure trampoline if the trap handler consumed check_excp_re_execute;
        # if no exception occurred, the flag remains armed and this action falls
        # through to AssertionJumpToFail.
        if self.re_execute:
            expanded_code.append(
                CheckExceptionOccurredAction(
                    step_id=ctx.new_value_id(),
                    success_label=self.excp_return_label,
                )
            )

        # Add markers around AssertException code so CSR save/restore logic
        # can skip CSRs that are only accessed within AssertException blocks
        start_marker = AssertExceptionMarkerAction(step_id=ctx.new_value_id(), marker_type="start")
        end_marker = AssertExceptionMarkerAction(step_id=ctx.new_value_id(), marker_type="end")
        actions = [self, start_marker, *expanded_code, jum_to_fail, end_marker, exception_return_label]
        self.code = []
        return actions

    def pick_instruction(self, ctx: LoweringContext) -> Instruction:  # Createing custom macro here.
        if self.fault_label is None or self.excp_return_label is None:
            raise RuntimeError("Labels not set. Ensure expand() is called.")

        macro = Instruction(
            name="OS_SETUP_CHECK_EXCP",
            extension=Extension.I,
            xlen=Xlen.XLEN32,
            category=Category.PSEUDO,
            destination=None,
            source=[
                Operand(
                    type=OperandType.IMM,
                    name="cause",
                    val=self.cause_value,
                ),
                Operand(
                    type=OperandType.SYMBOL,
                    name="excp_label",
                    val=self.fault_label,
                ),
                Operand(
                    type=OperandType.SYMBOL,
                    name="excp_ret_label",
                    val=self.excp_return_label,
                ),
                Operand(
                    type=OperandType.SYMBOL if isinstance(self.tval, (str, tuple)) else OperandType.IMM,
                    name="tval",
                    val=f"({self.tval[0]} + {self.tval[1]})" if isinstance(self.tval, tuple) else self.tval,
                ),
                htval_operand(self.htval, self.htval_pte),
                Operand(
                    type=OperandType.IMM,
                    name="gva_check",
                    val=int(self.gva_check),
                ),
                Operand(
                    type=OperandType.IMM,
                    name="expected_mode",
                    val=self.expected_mode.value,
                ),
                Operand(
                    type=OperandType.IMM,
                    name="re_execute",
                    # Pass as str so coretp's Instruction.format() doesn't run
                    # int values through format_offset (which hex-formats positives
                    # as "0x1"). The macro takes a plain integer flag.
                    val="1" if self.re_execute else "0",
                ),
                Operand(
                    type=OperandType.IMM,
                    name="skip_pc_check",
                    val="1" if self.skip_pc_check else "0",
                ),
                Operand(
                    type=OperandType.IMM,
                    name="disable_triggers_after",
                    val="1" if self.disable_triggers_after else "0",
                ),
                Operand(
                    type=OperandType.IMM,
                    name="force_machine",
                    val="1" if self.force_machine else "0",
                ),
                Operand(
                    type=OperandType.IMM,
                    name="force_supervisor",
                    val="1" if self.force_supervisor else "0",
                ),
                Operand(
                    type=OperandType.IMM,
                    name="force_user",
                    val="1" if self.force_user else "0",
                ),
                Operand(
                    type=OperandType.IMM,
                    name="expected_spp",
                    val=str(expected_bit(self.expected_spp, "expected_spp")),
                ),
                Operand(
                    type=OperandType.IMM,
                    name="expected_spv",
                    val=str(expected_bit(self.expected_spv, "expected_spv")),
                ),
                Operand(
                    type=OperandType.IMM,
                    name="expected_spvp",
                    val=str(expected_bit(self.expected_spvp, "expected_spvp")),
                ),
            ],
            formatter=(
                "OS_SETUP_CHECK_EXCP {cause}, {excp_label}, {excp_ret_label}, {tval}, {htval}, {skip_pc_check}, 0, 0, "
                "{gva_check}, {expected_mode}, {re_execute}, {disable_triggers_after}, {force_machine}, {force_supervisor}, {force_user}, "
                "{expected_spp}, {expected_spv}, {expected_spvp}"
            ),
            clobbers=[get_register("t0").name, get_register("t1").name, get_register("t2").name, get_register("t3").name, "x31"],
        )
        return macro
