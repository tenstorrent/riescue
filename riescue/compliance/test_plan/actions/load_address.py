# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

from typing import TYPE_CHECKING, Any

from coretp import Instruction, StepIR
from coretp.rv_enums import AddressKind
from coretp.step import LoadAddress
from riescue.compliance.test_plan.actions import Action
from riescue.compliance.test_plan.context import LoweringContext


class LoadAddressAction(Action):
    """
    Load Address Action

    Loads the VA, PA (the host-physical address when virtualized) or GPA of a Memory step
    into a register, e.g. to build pmacfg/pmpaddr values from where memory landed.

    The action generates an 'li' of the memory's label (``memX``), physical equate
    (``memX__phys``) or GPA equate (``memX__gpa``), resolved during assembly generation.
    The value is not shifted; callers shift it as needed.
    """

    register_fields = ["memory_step_id"]
    SYMBOL_SUFFIX = {AddressKind.VA: "", AddressKind.PA: "__phys", AddressKind.GPA: "__gpa"}

    def __init__(self, step_id: str, memory_step_id: str, kind: AddressKind = AddressKind.VA):
        super().__init__(step_id=step_id)
        self.memory_step_id = memory_step_id
        self.kind = kind

    def repr_info(self) -> str:
        return f"memory={self.memory_step_id}, kind={self.kind.name}"

    @classmethod
    def from_step(cls, step_id: str, step: StepIR, **kwargs: Any) -> "LoadAddressAction":
        if TYPE_CHECKING:
            assert isinstance(step.step, LoadAddress)

        # The Memory step is passed as the only input during lowering
        if len(step.inputs) != 1:
            raise ValueError(f"LoadAddress expects exactly 1 input (Memory step), got {len(step.inputs)}")

        memory_step_id = step.inputs[0]
        if not isinstance(memory_step_id, str):
            raise ValueError(f"LoadAddress input must be a step ID string, got {type(memory_step_id)}")

        return cls(step_id=step_id, memory_step_id=memory_step_id, kind=step.step.kind)

    def pick_instruction(self, ctx: LoweringContext) -> Instruction:
        selected_instruction = ctx.instruction_catalog.get_instruction("li")

        if len(selected_instruction.source) != 1:
            raise ValueError(f"Expected li to have 1 source operand, but {selected_instruction.name} has {selected_instruction.source}")

        selected_instruction.source[0].val = f"{self.memory_step_id}{self.SYMBOL_SUFFIX[self.kind]}"

        return selected_instruction
