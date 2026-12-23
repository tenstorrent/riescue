# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

import json
from pathlib import Path
from typing import Optional

from riescue.lib.feature_discovery import MARCH_EXTENSIONS
from riescue.lib.rand import RandNum

# FIXME: This relies heavily on one generator front end. It should move there or be made generic


def csr_asm_name(csr_key: str, csr_obj: "CsrConfig") -> str:
    """Return the CSR token for use in assembly. Tenstorrent-custom CSRs use their hex
    address because GAS only knows standard RISC-V CSR names. This covers the "Custom",
    "CFG" (e.g. pmacfg*/lscfg*/fecfg) and "uArch" register types -- none of which the
    assembler recognizes by name (the pma_pmacfg_tt plan accesses pmacfg via "0x7E5").
    "ISA" and "Debug Control" CSRs keep their standard names, which GAS does know.

    RV32-only registers (the high halves, odd-numbered pmpcfg) get the same treatment for a
    related reason: on an RV64 target GAS encodes the name by number but clang rejects it
    outright ("system register 'hedelegh' is RV32 only"), and clang resolves the name against
    its own table before it looks at symbols, so an equate cannot paper over it either.

    CSRs gated on a multi-letter extension the toolchain can't take in -march (not in
    :data:`MARCH_EXTENSIONS`, e.g. smrnmi's mnstatus/mncause) are numeric too: the assembler
    knows the name but rejects it without that extension ("system register use requires an
    option to be enabled"), and the derived -march can never include it."""
    if csr_obj.config.get("rv32_only"):
        try:
            return f"0x{int(str(csr_obj.config.get('address', '')), 16):03X}"
        except (ValueError, TypeError):
            pass
    required_feature = csr_obj.config.get("required_feature")
    needs_number = isinstance(required_feature, str) and len(required_feature) > 1 and required_feature not in MARCH_EXTENSIONS
    if needs_number or csr_obj.config.get("type") in ("Custom", "CFG", "uArch"):
        addr = csr_obj.config.get("address", "")
        try:
            return f"0x{int(str(addr), 16):03X}"
        except (ValueError, TypeError):
            pass
    return csr_key.lower()


class FieldConfig:
    "CSR and field Config"

    def __init__(self, config_dict: dict):
        self.field_config = config_dict


class CsrConfig:

    def __init__(self, config_dict: dict):
        self.config = config_dict
        self.Fields = {}

    def add_subfield(self, field_name: str, config_dict: dict):
        field_config = FieldConfig(config_dict)
        field_name_config = {field_name: field_config}
        self.Fields.update(field_name_config)


# Following are the functions of the class CsrManager
# 1)parse :- Converts XLSX to json
# 2)build :- Creates class objects for each CSR out of the csr json file specified
# 3)UserAPIs  :- Some handly user APIs to perform functions like filter csrs according to the requirement,
#                 and give out instructions to access a csr
class CsrManager:
    def __init__(self, rng: RandNum, feature_discovery=None):
        self.rng = rng
        self.CSR_Reg = {}
        self.utils = CsrManagerUtils()
        self.Instruction_helper = None
        # Feature provider with ``is_feature_enabled(name) -> bool``. Used by ``lookup_csrs``
        # to drop CSRs whose ``required_feature`` (declared in csr_config.json) is not enabled.
        # ``None`` disables feature filtering (backward-compatible).
        self.feature_discovery = feature_discovery

    def create_csr_config(self, csr_name: str, config_dict: dict):
        csr_config = CsrConfig(config_dict)
        csr_name_config = {csr_name: csr_config}
        self.CSR_Reg.update(csr_name_config)
        return csr_config

    def build(self, override_json_path=Path(__file__).parent / "csr_config.json"):
        with open(override_json_path, "r") as json_file:
            input_json = json.load(json_file)

        for csr, csr_config in input_json.items():
            sub_fields = csr_config.pop("sub-fields")
            csr_obj = self.create_csr_config(csr, csr_config)
            for field, field_config in sub_fields.items():
                csr_obj.add_subfield(field, field_config)

    # User APIs
    def lookup_csrs(self, match: dict, exclude: dict = {}):
        # RV32-only registers do not exist on RV64, so they can never be a legal random
        # pick. Tests that want one (to prove the access traps) ask for it by name or
        # address, which goes through lookup_csr_by_name/lookup_csr_by_address instead.
        exclude = {**exclude, "rv32_only": True}
        csr_config_dict = self.utils.utils_get_csrs(self.CSR_Reg, match, exclude)
        fd = self.feature_discovery
        if fd is not None:
            csr_config_dict = {name: csr for name, csr in csr_config_dict.items() if csr.config.get("required_feature") is None or fd.is_feature_enabled(csr.config["required_feature"])}
        return csr_config_dict

    def get_random_csr(self, match: dict, exclude: dict = {}):
        csr_configs = self.lookup_csrs(match, exclude)
        random_csr = self.rng.random_entry_in(list(csr_configs))
        config = csr_configs[random_csr]
        return {random_csr: config}

    def csr_access(
        self,
        instruction_helper,
        access_type,
        csr_config,
        value: Optional[int] = None,
        imm: Optional[int] = None,
        rs: str = "",
        rd: str = "",
        subfield: dict[str, str] = {},
        value_in_reg: bool = False,
    ) -> str:
        reg1 = instruction_helper.get_random_gpr_reserve("int")
        reg2 = instruction_helper.get_random_gpr_reserve("int")
        instruction = None

        if value is None and len(rs) == 0:
            # force none if rs is empty or unreserved, assume RS already has something
            value = self.rng.get_rand_bits(64)
        if imm is None:
            imm = self.rng.get_rand_bits(5)

        _csr_key = list(csr_config.keys())[0]
        _csr_obj = list(csr_config.values())[0]
        csr_name = csr_asm_name(_csr_key, _csr_obj)

        if len(rd) == 0:
            rd = reg2

        if len(rs) == 0:
            rs = reg1

        if access_type == "write_subfield":

            csr_config_ = list(csr_config.values())[0]
            csr_name = csr_asm_name(list(csr_config.keys())[0], csr_config_)
            subfield_name = list(subfield.keys())[0]
            subfield_val = list(subfield.values())[0]
            value_from_reg = value_in_reg

            if subfield_name in csr_config_.Fields:
                field_config_ = csr_config_.Fields[subfield_name]
                field_range = field_config_.field_config["fields-range"]
                if ":" in field_range:
                    higher, lower = map(int, field_range.split(":"))
                else:
                    higher = lower = int(field_range)
                width = higher - lower + 1
                field_mask = (1 << width) - 1
                and_mask = ~(field_mask << lower) & 0xFFFFFFFFFFFFFFFF

                instruction = f"li  {reg1}, {and_mask}\n"
                instruction += self.utils.utils_access_csr(inst="csrr", csr=csr_name, rd=reg2)
                instruction += f"and {reg2}, {reg2}, {reg1}\n"
                if value_from_reg:
                    instruction += f"andi {rs}, {rs}, {field_mask}\n"
                    instruction += f"slli {rs}, {rs}, {lower}\n"
                    instruction += f"or {reg2}, {reg2}, {rs}\n"
                else:
                    val = int(subfield_val) if subfield_val is not None and subfield_val != "" else 0
                    _, or_mask = self.utils.utils_and_or_mask(field_range, val)
                    instruction += f"li {reg1}, {or_mask}\n"
                    instruction += f"or {reg2}, {reg2}, {reg1}\n"
                instruction += self.utils.utils_access_csr(inst="csrrw", rs=reg2, rd="x0", csr=csr_name, value=None)
            else:
                print("Error : sub field not found")

        if access_type == "write":
            instruction = self.utils.utils_access_csr(inst="csrrw", rs=rs, rd=rd, csr=csr_name, value=value)

        if access_type == "set":
            instruction = self.utils.utils_access_csr(inst="csrrs", rs=rs, rd=rd, csr=csr_name, value=value)

        if access_type == "clear":
            instruction = self.utils.utils_access_csr(inst="csrrc", rs=rs, rd=rd, csr=csr_name, value=value)

        if access_type == "write_imm":
            instruction = self.utils.utils_access_csr(inst="csrrwi", imm=str(imm), rd=rd, csr=csr_name)

        if access_type == "clear_imm":
            instruction = self.utils.utils_access_csr(inst="csrrci", imm=str(imm), rd=rd, csr=csr_name)

        if access_type == "set_imm":
            instruction = self.utils.utils_access_csr(inst="csrrsi", imm=str(imm), rd=rd, csr=csr_name)

        if access_type == "read":
            instruction = self.utils.utils_access_csr(inst="csrr", rd=rd, csr=csr_name)

        if access_type == "read_subfield":
            csr_config_ = list(csr_config.values())[0]
            subfield_name = list(subfield.keys())[0]
            if subfield_name in csr_config_.Fields:
                field_config_ = csr_config_.Fields[subfield_name]
                field_range = field_config_.field_config["fields-range"]
                if ":" in field_range:
                    higher, lower = map(int, field_range.split(":"))
                else:
                    higher = lower = int(field_range)
                width = higher - lower + 1
                mask = (1 << width) - 1
                instruction = self.utils.utils_access_csr(inst="csrr", rd=rd, csr=csr_name)
                instruction += f"srli {rd}, {rd}, {lower}\n"
                instruction += f"andi {rd}, {rd}, {mask}\n"
            else:
                raise Exception(f"subfield {subfield_name} not found in {csr_name}")

        regs = [reg1, reg2]
        instruction_helper.unreserve_regs(regs)
        if instruction is None:
            raise Exception(f"No instruction generated for {access_type} of {csr_name}")

        return instruction


# Helper function for CsrManager
class CsrManagerUtils:

    def __init__(self):
        pass

    def utils_get_csrs(self, CSR_Reg: dict, match: dict, exclude: dict):

        matching_csrs = {}
        for key, nested_dict in CSR_Reg.items():
            is_matching = True
            for k, v in match.items():
                if k in nested_dict.config:
                    if nested_dict.config[k] != v:
                        is_matching = False
                        break
                else:
                    is_matching = False
                    break

            for k, v in exclude.items():
                if k in nested_dict.config:
                    if nested_dict.config[k] == v:
                        is_matching = False
                        break

            if is_matching:
                matching_csrs.update({key: nested_dict})

        assert matching_csrs, "No CSR with given constraint found"
        return matching_csrs

    def utils_access_csr(self, inst: str, rd: str, csr: str, value: Optional[int] = None, imm: str = "", rs: str = ""):
        # Assembler expects lowercase CSR names (e.g. tselect, tdata1, tinfo)
        csr_asm = csr.lower() if isinstance(csr, str) else csr
        instruction = ""
        if inst == "csrrw" or inst == "csrrs" or inst == "csrrc":
            assert value is not None or len(rs) != 0, "Neither Value nor source register specified along with csrr w/s/c instruction"
            if value is not None:
                instruction = f"li {rs}, {value}\n"
            instruction += f"{inst} {rd}, {csr_asm}, {rs}\n"
            return instruction
        elif inst == "csrrwi" or inst == "csrrsi" or inst == "csrrci":
            return f"{inst} {rd}, {csr_asm}, {imm}\n"
        elif inst == "csrr":
            return f"{inst} {rd}, {csr_asm}\n"
        else:
            assert False, f"No csr access instruction named : {inst} found"

    def utils_and_or_mask(self, subfield_range: str, value):

        if ":" not in subfield_range:
            subfield_range = f"{subfield_range}:{subfield_range}"

        higher, lower = map(int, subfield_range.split(":"))

        # Create a mask with ones in the specified range (x to y)
        and_mask = ((1 << (higher - lower + 1)) - 1) << lower

        # Clear the bits in the range
        and_mask = ~and_mask

        # Set the new bits in the range
        or_mask = value << lower

        return and_mask, or_mask
