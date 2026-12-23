# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""Defaults for MagicMock FeatMgr instances used in generator unit tests."""

from riescue.dtest_framework.config.cpu_config import AllocatedCodePages, AllocatedDataPages


def wire_allocated_section_pages(featmgr) -> None:
    featmgr.allocated_code_pages = AllocatedCodePages()
    featmgr.allocated_data_pages = AllocatedDataPages()
