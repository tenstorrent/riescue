# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

import logging
from typing import Any, TYPE_CHECKING, Optional

from riescue.compliance.test_plan.types import Page, DataPage
from riescue.dtest_framework.pool import alias_guest_phys_name
from riescue.compliance.config import TpCfg

if TYPE_CHECKING:
    from riescue.compliance.test_plan.actions import MemoryAction, CodePageAction
    from riescue.compliance.test_plan.context import LoweringContext

log = logging.getLogger(__name__)


class MemoryRegistry:
    """
    Registry for memory labels and page information.

    Contains data and code pages.

    :param code: list of code page labels
    :param data: list of data page labels

    """

    def __init__(self, cfg: Optional[TpCfg] = None, verbose: bool = True):
        self._data: dict[str, DataPage] = {}
        self._code: dict[str, Page] = {}
        # alias sources whose GPA is shared with an alias: source name -> guest_phys_name
        self._shared_guest_phys: dict[str, str] = {}
        self.verbose = verbose

        if cfg is None:
            self.cfg = TpCfg()
        else:
            self.cfg = cfg

    def allocate_data(self, name: str, data_memory: "MemoryAction", ctx: Optional["LoweringContext"] = None, **kwargs: Any) -> None:
        # Resolve a fixed PA hint when the MemoryAction carries one (either an
        # explicit literal or a key resolved via FeatMgr). When set, the
        # generated assembler directives use ;#reserve_memory at this address
        # instead of ;#random_addr -- this is what wires Memory(base_pa=...)
        # through to actual page allocation. ctx is only required when the
        # MemoryAction stores a key that needs FeatMgr resolution.
        base_pa: Optional[int] = None
        if hasattr(data_memory, "resolve_base_pa"):
            base_pa = data_memory.resolve_base_pa(ctx)
        start_addr = base_pa

        # VA->PA aliasing: when the action aliases another Memory step, share that source page's
        # physical name so the two regions map to the same physical page. The alias takes its own
        # (random) VA but never pins/declares its own PA, so clear any start_addr.
        aliased_phys_name: Optional[str] = None
        guest_phys_name: Optional[str] = self._shared_guest_phys.get(name)
        alias_of = getattr(data_memory, "alias_of", None)
        if alias_of is not None:
            aliased_phys_name = f"{alias_of}_phys"
            start_addr = None
            # alias_same_guest_phys: alias and source share one GPA, named on both page mappings.
            if data_memory.alias_same_guest_phys:
                guest_phys_name = self._shared_guest_phys.setdefault(alias_of, alias_guest_phys_name(alias_of))
                if alias_of in self._data:
                    self._data[alias_of].guest_phys_name = guest_phys_name

        self._data[name] = DataPage(
            name=name,
            size=data_memory.size,
            start_addr=start_addr,
            lin_addr=data_memory.base_va,
            aliased_phys_name=aliased_phys_name,
            guest_phys_name=guest_phys_name,
            page_size=data_memory.page_size,
            flags=data_memory.flags,
            exclude_flags=data_memory.exclude_flags,
            data=data_memory.data,
            num_pages=data_memory.num_pages,
            modify=data_memory.modify,
            modify_leaf=data_memory.modify_leaf,
            modify_nonleaf=data_memory.modify_nonleaf,
            or_mask=data_memory.or_mask,
            secure=data_memory.secure,
            pmp=data_memory.pmp,
            pma=data_memory.pma,
            pbmt=data_memory.pbmt,
            pte_pmp=data_memory.pte_pmp,
            pte_pma=data_memory.pte_pma,
            phys_alignment=data_memory.phys_alignment,
            # Pass inline g-stage and nonleaf fields
            nonleaf_flags=data_memory.nonleaf_flags,
            nonleaf_exclude_flags=data_memory.nonleaf_exclude_flags,
            leaf_gleaf_flags=data_memory.leaf_gleaf_flags,
            leaf_gleaf_exclude_flags=data_memory.leaf_gleaf_exclude_flags,
            vleaf_page_size=data_memory.vleaf_page_size,
            nonleaf_gleaf_flags=data_memory.nonleaf_gleaf_flags,
            nonleaf_gleaf_exclude_flags=data_memory.nonleaf_gleaf_exclude_flags,
            vnonleaf_page_size=data_memory.vnonleaf_page_size,
            leaf_gnonleaf_flags=data_memory.leaf_gnonleaf_flags,
            leaf_gnonleaf_exclude_flags=data_memory.leaf_gnonleaf_exclude_flags,
            nonleaf_gnonleaf_flags=data_memory.nonleaf_gnonleaf_flags,
            nonleaf_gnonleaf_exclude_flags=data_memory.nonleaf_gnonleaf_exclude_flags,
            **kwargs,
        )

    def allocate_code(self, name: str, code_page: "CodePageAction") -> None:
        self._code[name] = Page(
            name=name,
            size=code_page.size,
            page_size=code_page.page_size,
            flags=code_page.flags,
            exclude_flags=code_page.exclude_flags,
            num_pages=code_page.num_pages,
            modify=code_page.modify,
            modify_leaf=code_page.modify_leaf,
            modify_nonleaf=code_page.modify_nonleaf,
            or_mask=code_page.or_mask,
            secure=code_page.secure,
            pmp=code_page.pmp,
            pma=code_page.pma,
            pbmt=code_page.pbmt,
            pte_pmp=code_page.pte_pmp,
            pte_pma=code_page.pte_pma,
            # Pass inline g-stage and nonleaf fields
            nonleaf_flags=code_page.nonleaf_flags,
            nonleaf_exclude_flags=code_page.nonleaf_exclude_flags,
            leaf_gleaf_flags=code_page.leaf_gleaf_flags,
            leaf_gleaf_exclude_flags=code_page.leaf_gleaf_exclude_flags,
            vleaf_page_size=code_page.vleaf_page_size,
            nonleaf_gleaf_flags=code_page.nonleaf_gleaf_flags,
            nonleaf_gleaf_exclude_flags=code_page.nonleaf_gleaf_exclude_flags,
            vnonleaf_page_size=code_page.vnonleaf_page_size,
            leaf_gnonleaf_flags=code_page.leaf_gnonleaf_flags,
            leaf_gnonleaf_exclude_flags=code_page.leaf_gnonleaf_exclude_flags,
            nonleaf_gnonleaf_flags=code_page.nonleaf_gnonleaf_flags,
            nonleaf_gnonleaf_exclude_flags=code_page.nonleaf_gnonleaf_exclude_flags,
        )

    def request_successful(self, name: str) -> bool:
        "Checks if a request was successful."
        return name in self._data

    @property
    def data(self) -> list[DataPage]:
        return list(self._data.values())

    @property
    def code(self) -> list[Page]:
        return list(self._code.values())

    def get_data_page(self, name: str) -> DataPage:
        if name not in self._data:
            raise IndexError(f"No data page with label {name} found in registry")
        return self._data[name]

    def get_code_page(self, name: str) -> Page:
        if name not in self._code:
            raise IndexError(f"No code page with label {name} found in registry")
        return self._code[name]

    def is_memory_label(self, name: str) -> bool:
        return name in self._data or name in self._code
