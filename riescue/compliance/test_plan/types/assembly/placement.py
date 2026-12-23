# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""RiescueD directive keys for a coretp ``Memory``'s PMP / PMA placement."""

from typing import Mapping, Optional, Union

from coretp.rv_enums import PteFrame
from coretp.step import PmaSpec, PmpSpec

Keys = dict[str, Union[str, int]]


def pmp_keys(spec: PmpSpec, suffix: str = "") -> Keys:
    """``pmp_<perm><suffix>`` keys."""
    return {f"pmp_read{suffix}": int(spec.read), f"pmp_write{suffix}": int(spec.write), f"pmp_execute{suffix}": int(spec.execute)}


def pma_keys(spec: PmaSpec, suffix: str = "") -> Keys:
    """``pma_<attr><suffix>`` keys for the attributes ``spec`` sets."""
    return {f"pma_{attr}{suffix}": int(value) if isinstance(value, bool) else value for attr, value in spec.attrs().items()}


def data_keys(pmp: Optional[PmpSpec], pma: Optional[PmaSpec]) -> Keys:
    """Physical ``;#random_addr`` keys placing the data."""
    keys: Keys = {}
    if pma is not None:
        keys.update(pma_keys(pma))
    if pmp is not None:
        keys.update(pmp_keys(pmp))
    return keys


def page_table_keys(pte_pmp: Mapping[PteFrame, PmpSpec], pte_pma: Mapping[PteFrame, PmaSpec]) -> Keys:
    """``;#page_mapping`` keys placing the page-table frames; ``PteFrame.LEAF`` is the unsuffixed form."""
    keys: Keys = {}
    for frame, pma in pte_pma.items():
        keys.update(pma_keys(pma, _suffix(frame)))
    for frame, pmp in pte_pmp.items():
        keys.update(pmp_keys(pmp, _suffix(frame)))
    return keys


def format_keys(keys: Keys) -> str:
    """``k=v`` pairs joined for a directive, each preceded by ``, ``."""
    return "".join(f", {key}={value}" for key, value in keys.items())


def _suffix(frame: PteFrame) -> str:
    return "" if frame is PteFrame.LEAF else f"_{frame.value}"
