# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

from typing import TYPE_CHECKING, Optional

from coretp import Instruction, StepIR
from coretp.step import AssertReadChanges

from riescue.compliance.test_plan.actions import Action, ArithmeticAction, LabelAction
from riescue.compliance.test_plan.context import LoweringContext
from .assertion_base import AssertionBase, AssertionJumpToFail


class BranchNotEqualAction(AssertionBase):
    """``bne val1, val2, label``"""

    register_fields = ["val1", "val2"]

    def __init__(self, val1: str, val2: str, label: str, **kwargs):
        super().__init__(**kwargs)
        self.val1 = val1
        self.val2 = val2
        self.label = label

    def repr_info(self) -> str:
        return f"{self.val1} != {self.val2} -> {self.label}"

    def pick_instruction(self, ctx: LoweringContext) -> Instruction:
        bne = ctx.instruction_catalog.get_instruction("bne")
        for operand_name, value in (("rs1", self.val1), ("rs2", self.val2), ("offset", self.label)):
            operand = bne.get_source(operand_name)
            if operand is None:
                raise ValueError(f"bne instruction has no {operand_name} operand")
            operand.val = value
        return bne


class AssertReadChangesAction(AssertionBase):
    """
    AssertReadChanges action.

    Unrolls ``max_reads`` reads, each followed by a forward ``bne`` to a common label, so every
    value keeps a linear live range for the allocator:

    .. code-block:: asm

        <op> r1
        bne r1, src, changed
        ...
        <op> rN
        bne rN, src, changed
        j local_test_failed
        changed:
    """

    register_fields = ["src"]

    def __init__(self, src: str, op: str, max_reads: int, **kwargs):
        super().__init__(**kwargs)
        self.src = src
        self.op = op
        self.max_reads = max_reads
        self.expanded = False

    def repr_info(self) -> str:
        return f"{self.op} != {self.src} within {self.max_reads} reads"

    @classmethod
    def from_step(cls, step_id: str, step: StepIR, **kwargs) -> "Action":
        if TYPE_CHECKING:
            assert isinstance(step.step, AssertReadChanges)
        if len(step.inputs) != 1 or not isinstance(step.inputs[0], str):
            raise ValueError(f"{cls.__name__} {step} expects a single step reference input, got {step.inputs}")
        if step.step.max_reads < 1:
            raise ValueError(f"{cls.__name__} {step} needs max_reads >= 1, got {step.step.max_reads}")
        return cls(step_id=step_id, src=step.inputs[0], op=step.step.op, max_reads=step.step.max_reads, **kwargs)

    def expand(self, ctx: LoweringContext) -> Optional[list[Action]]:
        if self.expanded:
            return None
        self.expanded = True

        changed_label = ctx.unique_label("read_changed")
        actions: list[Action] = []
        for _ in range(self.max_reads):
            read = ArithmeticAction(step_id=ctx.new_value_id(), op=self.op)
            actions.append(read)
            actions.append(BranchNotEqualAction(step_id=ctx.new_value_id(), val1=read.step_id, val2=self.src, label=changed_label))
        actions.append(AssertionJumpToFail(step_id=ctx.new_value_id()))
        actions.append(LabelAction(step_id=ctx.new_label(), name=changed_label))
        return actions

    def pick_instruction(self, ctx: LoweringContext) -> Instruction:
        raise RuntimeError(f"{type(self).__name__} is replaced by its expansion and has no instruction")
