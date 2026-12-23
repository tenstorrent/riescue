# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""What a demand source tells the placement search.

Some decisions exist only because of earlier placements: a page-table frame is needed
once the first mapping walking through it is placed. A demand source (the frame
planner) turns each placement into an :class:`Expansion` of such decisions, and the
search places them like any other request. These records are the whole interface; the
search reaches the source only through the methods its ``demands`` argument has.
"""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Hashable, Optional, Tuple

if TYPE_CHECKING:
    from riescue.riemap.allocator import PlacementRequest
    from riescue.riemap.conflict import Blocker
    from riescue.riemap.errors import RieMapError
    from riescue.riemap.request import Page


@dataclass(frozen=True)
class Demand:
    """A decision created by earlier placements.

    ``key`` identifies it across branches and restarts. ``request`` is its provisional
    geometry, which orders it among the ready requests and counts toward capacity; the
    request placed is the one the source materializes when the search reaches it.
    ``causes`` are the placed pages that created or constrain it, blamed with it. Its
    source's ``waits_for`` names a page that must be placed before it can be
    materialized, asked each time the search reaches it.
    """

    key: Hashable
    request: "PlacementRequest"
    causes: Tuple["Page", ...] = ()


@dataclass(frozen=True)
class Rejection:
    """Why a placement, a materialization or the finished search was refused.

    ``owners`` are the trail objects to blame; ``blockers`` the reservations behind it, if
    any. ``redraw`` says whether another candidate of the placement being made could
    succeed; when not, the placement's option fails at once. ``fatal`` rejections cannot
    be undone by any search and ``error`` is raised; otherwise ``error`` is what reports
    the failure when nothing blamed can be revised. ``variant`` is ``(owner, payload)``
    when an owner is blamed only for the variant it was placed with, not its address.
    """

    owners: Tuple[Any, ...]
    outcome: str
    error: "RieMapError"
    blockers: Tuple["Blocker", ...] = ()
    fatal: bool = False
    redraw: bool = True
    variant: Optional[Tuple[Any, Any]] = None


@dataclass(frozen=True)
class Expansion:
    """What one placement did to the dynamic decisions: new ``demands``, the keys of
    demands no placement needs any longer, or a ``rejection`` of the placement."""

    demands: Tuple[Demand, ...] = ()
    retracted: Tuple[Hashable, ...] = ()
    rejection: Optional[Rejection] = None
