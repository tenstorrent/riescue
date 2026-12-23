# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""
Sdtrig (Trigger Module) helper for Riescue-D.

Encodes tdata1 values for mcontrol6, icount, itrigger, and etrigger trigger
types per RISC-V Debug Spec.
"""

from enum import Enum
from typing import Sequence

from riescue.lib.enums import Xlen

# Trigger type encodings (tdata1[63:60])
TDATA1_TYPE_MCONTROL6 = 6
TDATA1_TYPE_ICOUNT = 3
TDATA1_TYPE_ITRIGGER = 4
TDATA1_TYPE_ETRIGGER = 5

# Size encoding per Whisper's mcontrol6 implementation:
#   0=any size, 1=1B, 2=2B, 3=4B, 4=unsupported, 5=8B
SIZE_ANY = 0
SIZE_1B = 1
SIZE_2B = 2
SIZE_4B = 3
SIZE_8B = 5


class TriggerType(Enum):
    """RISC-V Debug Spec trigger type identifiers."""

    EXECUTE = "execute"
    LOAD = "load"
    STORE = "store"
    LOAD_STORE = "load_store"
    ICOUNT = "icount"
    ITRIGGER = "itrigger"
    ETRIGGER = "etrigger"

    @classmethod
    def str_to_enum(cls, s: str) -> "TriggerType":
        try:
            return cls(s.lower())
        except ValueError:
            raise ValueError(f"Unknown trigger type: {s!r}. Valid: {[e.value for e in cls]}")


class TriggerAction(Enum):
    """Trigger action encodings (tdata1 action field value).

    The enum value IS the tdata1 bit encoding:
      mcontrol6: bits [22:20] (3-bit), icount/itrigger/etrigger: bits [5:0] (6-bit)
    """

    BREAKPOINT = 0
    DEBUG_MODE = 1
    TRACE_ON = 2
    TRACE_OFF = 3
    TRACE_NOTIFY = 4

    @classmethod
    def str_to_enum(cls, s: str) -> "TriggerAction":
        _map = {
            "breakpoint": cls.BREAKPOINT,
            "debug_mode": cls.DEBUG_MODE,
            "trace_on": cls.TRACE_ON,
            "trace_off": cls.TRACE_OFF,
            "trace_notify": cls.TRACE_NOTIFY,
        }
        try:
            return _map[s.lower()]
        except KeyError:
            raise ValueError(f"Unknown trigger action: {s!r}. Valid: {list(_map)}")


class TriggerMatch(Enum):
    """mcontrol6 match type encodings (tdata1[18:15]).

    The enum value IS the tdata1 bit encoding.
    """

    EQUAL = 0
    NAPOT = 1
    GE = 2
    LT = 3
    MASK_LOW = 4
    MASK_HIGH = 5
    NE = 8
    NOT_NAPOT = 9
    NOT_MASK_LOW = 12
    NOT_MASK_HIGH = 13

    @classmethod
    def str_to_enum(cls, s: str) -> "TriggerMatch":
        _map = {
            "equal": cls.EQUAL,
            "napot": cls.NAPOT,
            "lt": cls.LT,
            "ge": cls.GE,
            "mask_low": cls.MASK_LOW,
            "mask_high": cls.MASK_HIGH,
            "ne": cls.NE,
            "not_napot": cls.NOT_NAPOT,
            "not_mask_low": cls.NOT_MASK_LOW,
            "not_mask_high": cls.NOT_MASK_HIGH,
        }
        try:
            return _map[s.lower()]
        except KeyError:
            raise ValueError(f"Unknown trigger match: {s!r}. Valid: {list(_map)}")


# Trigger types --set_trigger can arm (--set_trigger_types); execute is opt-in, see SET_TRIGGER_DEFAULT_TYPES
SET_TRIGGER_TYPES = ("execute", "load", "store", "load_store", "icount")
SET_TRIGGER_DEFAULT_TYPES = ("load", "store", "load_store", "icount")

# Valid privilege mode tokens
_VALID_MODES = {"m", "s", "u", "vs", "vu"}
_ALL_MODES = ("m", "s", "u", "vs", "vu")
_DEFAULT_PRIV_MODE = ("m", "s", "u", "vs", "vu")


# Trigger slots are type-specialized: a slot's tdata1 write mask only exposes the access-type bits it
# implements, so programming a type onto the wrong slot leaves those bits 0 and silently arms nothing.
# Mirrors the "triggers" array masks in dtest_framework/lib/whisper_config.json:
#   slots 0-3  mask 0x...01c077dc  execute[2] writable, load[0]/store[1] read-only 0
#   slots 4-7  mask 0x...01c077db  load[0]/store[1] writable, execute[2] read-only 0
#   slot  8    mask 0x...07ffffc7  icount (only slot with the 14-bit count field at [23:10])
EXEC_TRIGGER_SLOTS = range(0, 4)
LOAD_STORE_TRIGGER_SLOTS = range(4, 8)

# Testbench-provided trigger points (runtime/tb_trigger_points.py): offset of the per-hart blocks inside the cpuconfig's
# mmap.io.trickbox when it gives no trigger_points_offset. trickbox 0x9000000 + 0x70000 = rv_tester's trigger-point window
# (+trigger_points_addr default, 32 KiB). The older store_dm_rand block at +0x80500 is a different layout.
DEFAULT_TRIGGER_POINTS_OFFSET = 0x70000
#: Bytes between two harts' blocks (rv_tester +trigger_points_stride default); hart block = base + mhartid * stride
DEFAULT_TRIGGER_POINTS_STRIDE = 0x200
#: One hart's block: header doubleword + 12 points (4 PCs, 4 loads, 4 stores) of 3 doublewords (VA, tag, PA)
TRIGGER_POINTS_BLOCK_BYTES = 8 + 3 * 4 * 24
ICOUNT_TRIGGER_SLOTS = range(8, 9)

_SLOT_CAPABILITY: dict = {
    TriggerType.EXECUTE: EXEC_TRIGGER_SLOTS,
    TriggerType.LOAD: LOAD_STORE_TRIGGER_SLOTS,
    TriggerType.STORE: LOAD_STORE_TRIGGER_SLOTS,
    TriggerType.LOAD_STORE: LOAD_STORE_TRIGGER_SLOTS,
    TriggerType.ICOUNT: ICOUNT_TRIGGER_SLOTS,
}


def slot_supports(index: int, trigger_type: TriggerType) -> bool:
    """Return True if trigger slot *index* can hold *trigger_type*.

    itrigger/etrigger are not in the standard slot map (no slot advertises them in tinfo), so they
    are reported as supported everywhere and left to the ISS/DUT to mask.
    """
    slots = _SLOT_CAPABILITY.get(trigger_type)
    return True if slots is None else index in slots


def legal_slots_for(trigger_type: TriggerType) -> list:
    """Return the list of slot indices that implement *trigger_type* (empty if unconstrained)."""
    slots = _SLOT_CAPABILITY.get(trigger_type)
    return [] if slots is None else list(slots)


def modes_to_priv_bits(priv_mode: Sequence[str]) -> dict:
    """
    Convert a list of privilege mode strings to a dict of individual enable bits.

    Accepts ``"any"`` as a shorthand for all five modes.

    :param priv_mode: sequence such as ``["m", "s", "u"]`` or ``["any"]``
    :returns: dict with keys ``m, s, u, vs, vu``, each 0 or 1
    :raises ValueError: for unknown mode tokens
    """
    expanded: set[str] = set()
    for token in priv_mode:
        if token == "any":
            expanded.update(_ALL_MODES)
        elif token in _VALID_MODES:
            expanded.add(token)
        else:
            raise ValueError(f"Unknown priv_mode token: {token!r}. Valid: {list(_VALID_MODES)} or 'any'")
    return {mode: (1 if mode in expanded else 0) for mode in _ALL_MODES}


def size_to_encoding(size: int) -> int:
    """Map access size in bytes to tdata1 size field encoding.

    0 (or unknown) → SIZE_ANY (match any size), 1 → SIZE_1B, 2 → SIZE_2B,
    4 → SIZE_4B, 8 → SIZE_8B.
    """
    if size == 0:
        return SIZE_ANY
    if size == 1:
        return SIZE_1B
    if size == 2:
        return SIZE_2B
    if size == 4:
        return SIZE_4B
    if size == 8:
        return SIZE_8B
    return SIZE_ANY  # default: match any size (safe for CBO / unknown widths)


def _encode_action(action: TriggerAction) -> int:
    """Return the tdata1 bit encoding for a TriggerAction."""
    return action.value


def build_tdata1_mcontrol6(
    trigger_type: TriggerType,
    action: TriggerAction = TriggerAction.BREAKPOINT,
    size: int = 4,
    chain: int = 0,
    match: TriggerMatch = TriggerMatch.EQUAL,
    priv_mode: Sequence[str] = _DEFAULT_PRIV_MODE,
    xlen: Xlen = Xlen.XLEN64,
    dmode: int = 0,
) -> int:
    """
    Build tdata1 value for mcontrol6 trigger.

    mcontrol6 (type=6) layout of the RISC-V Debug Spec 1.0 (shown for XLEN=64; type and dmode sit
    at the top bits of an XLEN-bit tdata1):

      [63:60] type=6, [59] dmode, [26] uncertain, [25] hit1, [24] vs, [23] vu, [22] hit0,
      [21] select, [18:16] size, [15:12] action, [11] chain, [10:7] match,
      [6] m, [5] uncertainen, [4] s, [3] u, [2] execute, [1] store, [0] load

    This function writes hit0/hit1, select, uncertain and uncertainen as 0. The hart sets hit0 when
    the trigger matches; a handler finds the trigger that fired by reading it back.

    :param trigger_type: TriggerType.EXECUTE, LOAD, STORE, or LOAD_STORE
    :param action: TriggerAction enum value
    :param size: Access size 1, 2, 4, or 8 bytes, or 0 for any size. Implementations may hard-wire the field to 0.
    :param chain: 0 or 1
    :param match: TriggerMatch enum value
    :param priv_mode: privilege modes in which the trigger is active, e.g. ["m", "s", "u"].
                      Use ["any"] to enable all modes.
    :param xlen: tdata1 width; type/dmode sit at the top bits
    :param dmode: Debug-mode bit [59]. Only writable from debug mode; a write from M-mode is ignored.
    :returns: XLEN-bit tdata1 value
    """
    bits = modes_to_priv_bits(priv_mode)

    # type[63:60] = 6
    val = TDATA1_TYPE_MCONTROL6 << (xlen - 4)
    # dmode[59]
    val |= (dmode & 1) << (xlen - 5)
    # action[15:12]
    val |= (_encode_action(action) & 0xF) << 12
    # size[18:16]
    val |= (size_to_encoding(size) & 7) << 16
    # chain[11]
    val |= (chain & 1) << 11
    # match[10:7]
    val |= (match.value & 0xF) << 7
    # m[6], s[4], u[3]; vs[24], vu[23]
    val |= bits["m"] << 6
    val |= bits["s"] << 4
    val |= bits["u"] << 3
    val |= bits["vs"] << 24
    val |= bits["vu"] << 23
    # load[0], store[1], execute[2]
    if trigger_type == TriggerType.EXECUTE:
        val |= 1 << 2
    elif trigger_type == TriggerType.LOAD:
        val |= 1 << 0
    elif trigger_type == TriggerType.STORE:
        val |= 1 << 1
    elif trigger_type == TriggerType.LOAD_STORE:
        val |= (1 << 0) | (1 << 1)
    else:
        raise ValueError(f"Unsupported trigger_type for mcontrol6: {trigger_type!r}")
    return val & ((1 << xlen) - 1)


def build_tdata1_icount(
    count: int,
    action: TriggerAction = TriggerAction.BREAKPOINT,
    priv_mode: Sequence[str] = _DEFAULT_PRIV_MODE,
    pending: int = 0,
    hit: int = 0,
    dmode: int = 0,
    xlen: Xlen = Xlen.XLEN64,
) -> int:
    """
    Build tdata1 value for icount trigger (type=3).

    Fires after *count* instructions retire in the enabled privilege modes.

    :param count: Instruction count (14-bit value, bits [23:10])
    :param action: TriggerAction enum value
    :param priv_mode: privilege modes in which instructions are counted, e.g. ["m", "s", "u"].
                      Use ["any"] to count in all modes.
    :param pending: Pending bit — holds trigger for one extra cycle before firing
    :param hit: Hit bit [24]. Hardware sets it on a fire; software may preset it.
    :param dmode: Debug-mode bit [59]. Only writable from debug mode; a write from M-mode is ignored.
    :param xlen: tdata1 width; type/dmode sit at the top bits
    :returns: XLEN-bit tdata1 value
    """
    bits = modes_to_priv_bits(priv_mode)

    # type[63:60] = 3
    val = TDATA1_TYPE_ICOUNT << (xlen - 4)
    val |= (dmode & 1) << (xlen - 5)
    # vs[26], vu[25], hit[24]
    val |= bits["vs"] << 26
    val |= bits["vu"] << 25
    val |= (hit & 1) << 24
    # count[23:10] (14 bits)
    val |= (count & 0x3FFF) << 10
    # m[9], pending[8], s[7], u[6]
    val |= bits["m"] << 9
    val |= (pending & 1) << 8
    val |= bits["s"] << 7
    val |= bits["u"] << 6
    # action[5:0]
    val |= _encode_action(action) & 0x3F
    return val & ((1 << xlen) - 1)


def build_tdata1_itrigger(
    action: TriggerAction = TriggerAction.BREAKPOINT,
    priv_mode: Sequence[str] = _DEFAULT_PRIV_MODE,
    xlen: Xlen = Xlen.XLEN64,
) -> int:
    """
    Build tdata1 value for itrigger (interrupt trigger, type=4).

    tdata2 holds the interrupt cause bitmask (bit N = cause N).

    :param action: TriggerAction enum value
    :param priv_mode: privilege modes in which the trigger is active.
    :param xlen: tdata1 width; type/dmode sit at the top bits
    :returns: XLEN-bit tdata1 value
    """
    bits = modes_to_priv_bits(priv_mode)

    # type[63:60] = 4
    val = TDATA1_TYPE_ITRIGGER << (xlen - 4)
    # dmode[59] = 0
    # vs[12], vu[11], nmi[10] (nmi not set here)
    val |= bits["vs"] << 12
    val |= bits["vu"] << 11
    # m[9], (bit 8 reserved), s[7], u[6]
    val |= bits["m"] << 9
    val |= bits["s"] << 7
    val |= bits["u"] << 6
    # action[5:0]
    val |= _encode_action(action) & 0x3F
    return val & ((1 << xlen) - 1)


def build_tdata1_etrigger(
    action: TriggerAction = TriggerAction.BREAKPOINT,
    priv_mode: Sequence[str] = _DEFAULT_PRIV_MODE,
    xlen: Xlen = Xlen.XLEN64,
) -> int:
    """
    Build tdata1 value for etrigger (exception trigger, type=5).

    tdata2 holds the exception cause bitmask (bit N = cause N).

    :param action: TriggerAction enum value
    :param priv_mode: privilege modes in which the trigger is active.
    :param xlen: tdata1 width; type/dmode sit at the top bits
    :returns: XLEN-bit tdata1 value
    """
    bits = modes_to_priv_bits(priv_mode)

    # type[63:60] = 5
    val = TDATA1_TYPE_ETRIGGER << (xlen - 4)
    # dmode[59] = 0
    # vs[12], vu[11], (bit 10 reserved)
    val |= bits["vs"] << 12
    val |= bits["vu"] << 11
    # m[9], (bit 8 reserved), s[7], u[6]
    val |= bits["m"] << 9
    val |= bits["s"] << 7
    val |= bits["u"] << 6
    # action[5:0]
    val |= _encode_action(action) & 0x3F
    return val & ((1 << xlen) - 1)
