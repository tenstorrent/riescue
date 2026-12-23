# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""The RieMap attribute domains of a test's PMA and PMP entries, and what its needs carry."""

from __future__ import annotations
from dataclasses import dataclass
from enum import Enum
from typing import Optional

from riescue.riemap.request import AttrDomain


class RegionOption(Enum):
    """A property a region has beyond its attributes (``Need.option`` / ``Host.option``)."""

    MASKED = "masked"  #: the entry ignores address bits above its size


class RegionShare(Enum):
    """Which requests may share one created region (``Need.share``)."""

    MEMBER = "member"  #: an address or page-table frame placed inside the region
    SPAN_MEMBER = "span_member"  #: an address beside an exact-size entry


@dataclass(frozen=True)
class NeedOwner:
    """The directive a need comes from.

    ``name`` is what its region is called after (``pma_<name>`` / ``pmp_<name>``), ``source``
    the directive for messages, ``addr`` the ``;#random_addr`` it is, when it is one, and
    ``frame`` the page-table frame of a ``;#page_mapping`` it asks for, when it asks for one.
    """

    name: str
    source: str
    addr: Optional[str] = None
    frame: Optional[str] = None


@dataclass(frozen=True)
class AttrDomains:
    """The two domains of one test (``Page.needs`` keys)."""

    pma: AttrDomain
    pmp: AttrDomain
