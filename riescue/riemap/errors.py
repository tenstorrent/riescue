# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""Structured, human-readable failures produced by RieMap.

The public fields are deliberately simple values so callers can inspect a
failure without parsing its text.  ``str(error)`` remains useful in an uncaught
traceback: it leads with the summary message, then adds a compact
explanation, participants, context, and possible remedies.
"""

from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Iterable, Mapping, Optional, Tuple, Union

import riescue.lib.enums as RV
from riescue.riemap.conflict import Blocker, ConflictExplanation, OptionAttempt
from riescue.riemap.request import AddrSpec, AttrDomain, DerivedFrom, MemoryRegion, OffsetFrom, Page, PTNode, SameAs, Space, Stage


class FailurePhase(Enum):
    """The page-table generation phase that rejected a request."""

    DECLARATION = "declaration"
    COLORING = "coloring"
    ALLOCATION = "allocation"
    TOPOLOGY = "topology"
    PLANNING = "planning"
    EMISSION = "emission"


class FailureKind(Enum):
    """Stable machine-readable categories for expected RieMap failures."""

    CONSTRAINT = "constraint"
    DUPLICATE_SOURCE = "constraint.duplicate_source"
    LEAF_LEAF = "topology.leaf_leaf"
    POINTER_POINTER = "topology.pointer_pointer"
    LEAF_POINTER = "topology.leaf_pointer"
    REQUIRED_TRANSLATION = "topology.required_translation"
    MISSING_GSTAGE_TRANSLATION = "topology.missing_gstage_translation"
    CLAIM_OVERLAP = "allocation.claim_overlap"
    UNSATISFIABLE = "allocation.unsatisfiable_constraints"
    RELATION_CYCLE = "allocation.relation_cycle"
    ADDRESS_SPACE_EXHAUSTED = "allocation.address_space_exhausted"
    REGION_EXHAUSTED = "allocation.region_exhausted"
    COLORING_EXHAUSTED = "coloring.address_space_exhausted"
    SEARCH_EXHAUSTED = "planning.search_exhausted"
    FRAME_PLANNING = "planning.no_feasible_assignment"
    PTE_SLOT = "emission.pte_slot"
    LEAF_DEEPER = "emission.leaf_deeper"
    FRAME_OVERPACKED = "emission.frame_overpacked"
    GSTAGE_IDENTITY = "emission.gstage_identity"


@dataclass(frozen=True)
class Phrase:
    """Text that names declarations, rendered with the error's labels at report time.

    ``parts`` are literal strings and ``_Ref`` subjects; build one with :func:`phrase`.
    Labels are attached after an error is raised, so a description that names another
    declaration must stay unrendered until then.
    """

    parts: Tuple[Any, ...] = ()

    def render(self, name: Callable[[Any], str]) -> str:
        return "".join(part if isinstance(part, str) else name(part.subject) for part in self.parts)

    def __str__(self) -> str:
        return self.render(_fallback_name)


@dataclass(frozen=True)
class _Ref:
    subject: Any


def phrase(*parts: Any) -> Phrase:
    """A :class:`Phrase` from strings (literal), phrases (inlined) and subjects (named)."""

    flat = []
    for part in parts:
        if isinstance(part, Phrase):
            flat.extend(part.parts)
        elif isinstance(part, str):
            flat.append(part)
        else:
            flat.append(_Ref(part))
    return Phrase(tuple(flat))


Text = Union[str, Phrase]


def _fallback_name(subject: Any, name: Optional[Callable[[Any], str]] = None) -> str:
    name = name or _fallback_name
    if isinstance(subject, Page):
        return f"unnamed {subject.pagesize} page in {name(subject.space)}"
    if isinstance(subject, Space):
        return f"{subject.stage.value}-stage {subject.paging_mode.name} space"
    if isinstance(subject, MemoryRegion):
        where = "floating" if subject.base is None else f"at 0x{subject.base:x}"
        return f"unnamed 0x{subject.size:x}-byte region {where}"
    if isinstance(subject, AttrDomain):
        return "unnamed attribute domain"
    if isinstance(subject, PTNode):
        return "unnamed page-table frame"
    if isinstance(subject, tuple) and len(subject) == 2 and isinstance(subject[0], Space):
        level = "" if subject[1] is None else f" (g-level {subject[1]} table)"
        return f"page-table root frame of {name(subject[0])}{level}"
    return repr(subject)


def frame_label(level: int, space: Space, sources: Iterable[Any]) -> Phrase:
    """Name a builder-allocated page-table frame after the declarations whose walk reaches it.

    ``space`` is the space whose table the frame holds; ``sources`` are the mapped source
    pages (or mappings). Attach it with ``error.add_labels({frame_page: frame_label(...)})``
    so consumer labels on the sources apply.
    """

    stage = {Stage.VS: "VS level", Stage.G: "G-stage level"}.get(space.stage, "level")
    sources = list(dict.fromkeys(sources))
    more = f" (and {len(sources) - 1} more)" if len(sources) > 1 else ""
    head = phrase(sources[0], more) if sources else phrase("an unnamed mapping")
    return phrase("page-table frame for ", head, f" at {stage} {level}")


@dataclass(frozen=True)
class FailureParticipant:
    """One declaration or internal object involved in a failure."""

    subject: Any
    role: str = ""
    description: Text = ""


@dataclass(frozen=True)
class FailureSite:
    """Architectural location of a page-table conflict."""

    space: Any = None
    level: Optional[int] = None
    slot: Optional[int] = None
    table_prefix: Optional[int] = None
    frame: Optional[int] = None
    address: Optional[int] = None
    span: Optional[Tuple[int, int]] = None


def _format_value(name: str, value: Any) -> str:
    if isinstance(value, int) and not isinstance(value, bool):
        hex_fields = ("addr", "address", "base", "end", "frame", "mask", "size", "span", "start", "target", "value")
        if any(field in name.lower() for field in hex_fields):
            return f"0x{value:x}"
    return str(value)


class RieMapError(Exception):
    """Base class for expected, structured RieMap failures."""

    def __init__(
        self,
        message: str,
        *,
        kind: FailureKind = FailureKind.CONSTRAINT,
        phase: FailurePhase = FailurePhase.DECLARATION,
        summary: Optional[str] = None,
        reason: Optional[Text] = None,
        participants: Iterable[FailureParticipant] = (),
        site: Optional[FailureSite] = None,
        context: Optional[Mapping[str, Any]] = None,
        hints: Iterable[Text] = (),
    ):
        super().__init__(message)
        #: The one-line message ``str(error)`` leads with.
        self.summary_message = message
        self.kind = kind
        self.phase = phase
        self.summary = summary or message
        self._reason = reason
        self.participants = tuple(participants)
        self.site = site
        self.context = dict(context or {})
        self.hints = tuple(hints)
        self.labels: dict[int, Text] = {}
        #: The search conflict this failure reports, when it came from one.
        self.explanation: Optional[ConflictExplanation] = None

    @property
    def reason(self) -> Optional[str]:
        return None if self._reason is None else self._render(self._reason)

    def add_labels(self, labels: Mapping[Any, Text]) -> "RieMapError":
        """Attach consumer names to otherwise anonymous declaration objects."""

        self.labels.update({id(subject): label for subject, label in labels.items()})
        cause = self.__cause__
        if isinstance(cause, RieMapError):
            cause.add_labels(labels)
        return self

    def _subject_name(self, subject: Any) -> str:
        label = self.labels.get(id(subject))
        if isinstance(label, Phrase):
            return label.render(self._subject_name)
        if label is not None:
            return label
        src = getattr(subject, "src", None)
        dst = getattr(subject, "dst", None)
        if src is not None and dst is not None:
            return f"{self._subject_name(src)} -> {self._subject_name(dst)}"
        return _fallback_name(subject, self._subject_name)

    def _render(self, text: Any, name: str = "") -> str:
        if isinstance(text, Phrase):
            return text.render(self._subject_name)
        return _format_value(name, text)

    def format_diagnostic(self) -> str:
        """Render a concise report suitable for a traceback or CLI."""

        lines = [
            f"RieMap failure [{self.kind.value}]",
            f"  Phase: {self.phase.value}",
            f"  Summary: {self.summary}",
        ]
        reason = self.reason
        if reason and reason != self.summary:
            lines.append(f"  Why: {reason}")

        site = self.site
        if site is not None:
            values = []
            if site.space is not None:
                values.append(f"space={site.space!r}")
            if site.level is not None:
                values.append(f"level={site.level}")
            if site.slot is not None:
                values.append(f"slot=0x{site.slot:x}")
            if site.table_prefix is not None:
                values.append(f"table_prefix=0x{site.table_prefix:x}")
            if site.frame is not None:
                values.append(f"frame=0x{site.frame:x}")
            if site.address is not None:
                values.append(f"address=0x{site.address:x}")
            if site.span is not None:
                values.append(f"span=[0x{site.span[0]:x}, 0x{site.span[1]:x})")
            if values:
                lines.append("  Site: " + ", ".join(values))

        if self.participants:
            lines.append("  Participants:")
            for participant in self.participants:
                role = f"{participant.role}: " if participant.role else ""
                description = f" — {self._render(participant.description)}" if participant.description else ""
                lines.append(f"    - {role}{self._subject_name(participant.subject)}{description}")

        if self.context:
            lines.append("  Context:")
            for name, value in self.context.items():
                if isinstance(value, (list, tuple)) and value and all(isinstance(item, (str, Phrase)) for item in value):
                    lines.append(f"    {name}:")
                    lines.extend(f"      - {self._render(item)}" for item in value)
                else:
                    lines.append(f"    {name}: {self._render(value, name)}")

        if self.hints:
            lines.append("  Possible fixes:")
            lines.extend(f"    - {self._render(hint)}" for hint in self.hints)
        return "\n".join(lines)

    def __str__(self) -> str:
        diagnostic = self.format_diagnostic()
        if diagnostic == self.summary_message:
            return self.summary_message
        return f"{self.summary_message}\n{diagnostic}"


class ConstraintConflict(RieMapError, ValueError):
    """Declarations that cannot all be true in one page-table layout."""


class AddrGenError(RieMapError):
    """Base class for address generation and allocation failures."""


class AllocationConflict(AddrGenError, ValueError):
    """Address constraints contradict an existing placement or each other."""


class AddressSpaceExhausted(AddrGenError, ValueError):
    """A placement domain has insufficient compatible address capacity."""


class AddressDomainEmpty(AddrGenError, ValueError):
    """No address satisfies a constraint's width, masks and qualifiers, whatever is placed."""


class PlanningExhausted(AddrGenError):
    """The search ran out of backtracks, or a page-table frame could not be placed."""


# --- conflict explanations ------------------------------------------------

_BINARY_UNITS = (("TiB", 1 << 40), ("GiB", 1 << 30), ("MiB", 1 << 20), ("KiB", 1 << 10))

_CONFLICT_HINTS = {
    "capacity": (
        "Allow smaller pagesize choices for these frames or pages (for example 2 MiB or 4 KiB alternatives).",
        "Declare fewer mappings that need their own frames or aligned windows.",
        "Enlarge the DRAM window or declare an additional one.",
    ),
    "mask": ("Relax the and_mask / or_mask / bits constraints so some aligned base satisfies them.",),
    "region": ("Enlarge the region, or move some of its pages out of it.",),
    "overlap": ("Separate the conflicting declarations, or give them a common share key if they are meant to alias.",),
    "unsatisfiable": ("Relax one of the constraints listed above.",),
}


def _size_text(size: int) -> str:
    for unit, scale in _BINARY_UNITS:
        if size >= scale and size % scale == 0:
            return f"{size // scale} {unit}"
    return f"0x{size:x} bytes"


def _span_text(span: Tuple[int, int]) -> str:
    return f"[0x{span[0]:x}, 0x{span[1]:x})"


def _payload_text(payload: Any) -> str:
    if isinstance(payload, RV.RiscvPageSizes):
        return f"{_size_text(RV.RiscvPageSizes.memory(payload))} pages"
    if isinstance(payload, Enum):
        return payload.name
    return str(payload)


def _request_page(failing: Any) -> Any:
    return failing if isinstance(failing, Page) else failing.page


def _exact(subject: Any) -> Optional[int]:
    return subject.addr.exact if isinstance(subject, Page) else None


def _pinned(subject: Any) -> bool:
    return isinstance(subject, Page) and (subject.addr.exact is not None or subject.addr.pinned)


def _relation_name(relation: Any) -> str:
    if isinstance(relation, OffsetFrom):
        sign = "-" if relation.delta < 0 else "+"
        return f"OffsetFrom({sign}0x{abs(relation.delta):x})"
    return type(relation).__name__


def _relation_text(relation: Any) -> Phrase:
    if isinstance(relation, SameAs):
        return phrase("at the same address as ", relation.target)
    if isinstance(relation, OffsetFrom):
        return phrase(f"at {_relation_name(relation)} of ", relation.target)
    if isinstance(relation, DerivedFrom):
        masks = [f"and_mask=0x{relation.and_mask:x}"]
        if relation.or_mask:
            masks.append(f"or_mask=0x{relation.or_mask:x}")
        return phrase("derived from ", relation.target, f" ({', '.join(masks)})")
    return phrase(f"related to {relation!r}")


def _addr_constraints(addr: AddrSpec) -> list:
    parts: list = []
    if addr.exact is not None:
        parts.append(f"pinned exact 0x{addr.exact:x}")
    elif addr.pinned:
        parts.append("pinned")
    if addr.relation is not None:
        parts.append(_relation_text(addr.relation))
    if addr.and_mask is not None and addr.and_mask != 0xFFFFFFFFFFFFFFFF:
        parts.append(f"and_mask=0x{addr.and_mask:x}")
    if addr.or_mask:
        parts.append(f"or_mask=0x{addr.or_mask:x}")
    if addr.bits is not None:
        parts.append(f"within {addr.bits}-bit addresses")
    if addr.region is not None:
        parts.append(phrase("inside region ", addr.region))
    if addr.within:
        parts.append(phrase("within ", _joined(addr.within, " or ")))
    if addr.qualifiers:
        parts.append("qualifiers " + "/".join(sorted(q.name for q in addr.qualifiers)))
    return parts


def _joined(parts: Iterable[Any], sep: str = ", ") -> Phrase:
    out: list = []
    for index, part in enumerate(parts):
        if index:
            out.append(sep)
        out.append(part)
    return phrase(*out)


def _describe_request(failing: Any) -> Phrase:
    page = _request_page(failing)
    if page is failing:
        size, addr, align, addr_type = RV.RiscvPageSizes.memory(page.pagesize), page.addr, None, None
    else:
        size, addr, align, addr_type = failing.size, failing.addr, failing.align, failing.addr_type
    head = f"needs {_size_text(size)}"
    if addr_type is not None:
        head += f" of {addr_type.name.lower()} address space"
    parts: list = [head]
    if isinstance(page, Page):
        parts.append(f"{_size_text(max(align or 0, RV.RiscvPageSizes.memory(page.pagesize)))}-aligned")
    elif align:
        parts.append(f"{_size_text(align)}-aligned")
    parts.extend(_addr_constraints(addr))
    return _joined(parts)


def _share_key_text(key: Any) -> Phrase:
    if isinstance(key, tuple):
        return phrase("(", _joined(_share_key_text(item) for item in key), ")")
    if isinstance(key, Enum):
        return phrase(str(key.value))
    if isinstance(key, (str, int, bool)) or key is None:
        return phrase(repr(key))
    return phrase(key)


def _describe_blocker(owner: Any, blockers: Tuple[Blocker, ...], chain: Tuple[str, ...]) -> Phrase:
    parts: list = []
    exact = _exact(owner)
    if exact is not None:
        parts.append(f"pinned exact 0x{exact:x}")
    for blocker in blockers:
        claim = f"holds {_span_text(blocker.span)}"
        if blocker.domain is not None:
            parts.append(phrase(claim, " (a region of ", blocker.domain, "; regions of one domain may not overlap)"))
            continue
        detail = []
        if blocker.addr_type is not None:
            detail.append(blocker.addr_type.name.lower())
        if blocker.kind is not None:
            detail.append(f"{blocker.kind.value if isinstance(blocker.kind, Enum) else blocker.kind} claim")
        if detail:
            claim += f" ({' '.join(detail)})"
        parts.append(claim)
        if blocker.share_key is not None:
            parts.append(phrase("refuses to share: its share key ", _share_key_text(blocker.share_key), " differs"))
    parts.extend(step for step in chain if step not in parts)
    return _joined(parts, "; ")


def _blocker_role(owner: Any, only: bool) -> str:
    if _pinned(owner):
        return "pins"
    if isinstance(owner, MemoryRegion):
        return "fixed region"
    if not isinstance(owner, Page):
        return "reserved span"
    return "occupies the only candidates" if only else "blocks candidates"


def _chain_participants(page: Any, seen: set) -> list:
    """``implied by`` entries walking ``page``'s relation back to its free root."""

    out = []
    while isinstance(page, Page) and page.addr.relation is not None:
        target = page.addr.relation.target
        if target in seen:
            break
        seen.add(target)
        role = "pins" if _pinned(target) else "implied by"
        own = _addr_constraints(target.addr) or ["a free placement"]
        out.append(FailureParticipant(target, role, phrase("decides the address of ", page, f" through {_relation_name(page.addr.relation)}; ", _joined(own))))
        page = target
    return out


def _classify(explanation: ConflictExplanation, owners: list) -> str:
    kind = explanation.kind
    if kind not in ("", "unsatisfiable"):
        return kind
    if "needed" in explanation.capacity and "available" in explanation.capacity:
        return "capacity"
    if _pinned(_request_page(explanation.failing)) or any(_pinned(owner) for owner in owners):
        return "pin"
    if any(isinstance(owner, MemoryRegion) for owner in owners):
        return "region"
    if owners:
        return "overlap"
    addr = _request_page(explanation.failing).addr if isinstance(_request_page(explanation.failing), Page) else None
    if addr is not None and (addr.and_mask is not None or addr.or_mask or addr.bits is not None):
        return "mask"
    return "unsatisfiable"


def _capacity_sentence(capacity: Mapping[str, Any]) -> Optional[str]:
    if "needed" not in capacity or "available" not in capacity:
        return None
    unit = capacity.get("unit", "placements")
    granule = capacity.get("granule")
    aligned = f"{_size_text(granule)}-aligned windows" if granule else "windows"
    sentence = f"{capacity['needed']} {unit} need {aligned}, {capacity['available']} available"
    window = capacity.get("window")
    if window is not None:
        sentence += f" in {_span_text(window)}"
    return sentence


def _failing_span(failing: Any) -> Optional[Tuple[int, int]]:
    page = _request_page(failing)
    exact = _exact(page)
    if exact is None:
        return None
    size = failing.size if page is not failing else RV.RiscvPageSizes.memory(page.pagesize)
    return exact, exact + size


def _shared_span(span: Optional[Tuple[int, int]], blockers: Iterable[Blocker]) -> Optional[Tuple[int, int]]:
    for blocker in blockers:
        if span is None:
            return blocker.span
        lo, hi = max(span[0], blocker.span[0]), min(span[1], blocker.span[1])
        if lo < hi:
            return lo, hi
    return None


def _reason(kind: str, failing_page: Any, root: Any, owners: list, shared: Optional[Tuple[int, int]], explanation: ConflictExplanation) -> Phrase:
    tried = len(explanation.attempts)
    options = f" None of its {tried} options fit." if tried > 1 else ""
    via = phrase(" Its address follows ", root, ", so moving it means moving that decision.") if root is not failing_page else phrase()
    holders = _joined(owners, ", ") if owners else phrase("an existing reservation")
    if kind == "capacity":
        sentence = _capacity_sentence(explanation.capacity)
        return phrase(failing_page, " cannot be placed because the address space runs out of room: ", sentence or "no free window is left", ".", options)
    if kind == "pin" and _exact(failing_page) is not None:
        where = f"both claim {_span_text(shared)}" if shared else "their spans overlap"
        if all(_pinned(owner) for owner in owners):
            return phrase(failing_page, " and ", holders, " are pinned to exact addresses and ", where, "; a pinned span cannot move, so they cannot all hold.")
        return phrase(failing_page, " is pinned to an exact address, but ", holders, " already holds its span (", where, "); a pinned span cannot move.")
    if kind == "pin":
        where = f" {_span_text(shared)}" if shared else " a span"
        return phrase("Every candidate address for ", failing_page, " overlaps", where, " pinned by ", holders, ", and a pin cannot move.", via, options)
    if kind == "region":
        return phrase(failing_page, " must lie inside ", holders, ", but the region has no free room left that satisfies its constraints.", options)
    if kind == "mask":
        return phrase("No address satisfies the and_mask / or_mask / bits constraints of ", failing_page, " inside its window.", options)
    domains = list(dict.fromkeys(blocker.domain for blocker in explanation.blockers if blocker.domain is not None))
    if kind == "overlap" and domains:
        return phrase(
            "No candidate address for ",
            failing_page,
            " leaves room for its needs-region of ",
            _joined(domains, ", "),
            " inside the page clear of ",
            holders,
            ": regions of one domain may not overlap.",
            via,
            options,
        )
    if kind == "overlap":
        return phrase("Every candidate address for ", failing_page, " overlaps a span held by ", holders, ", and they may not share it.", via, options)
    return phrase(failing_page, " cannot be placed under the constraints below.", via, options)


def conflict_error(
    explanation: ConflictExplanation,
    *,
    kind: FailureKind = FailureKind.UNSATISFIABLE,
    phase: FailurePhase = FailurePhase.ALLOCATION,
    error_cls: Optional[type] = None,
    message: Optional[str] = None,
    summary: Optional[str] = None,
    context: Optional[Mapping[str, Any]] = None,
    hints: Iterable[Text] = (),
) -> RieMapError:
    """A :class:`RieMapError` stating why the declarations in ``explanation`` contradict.

    Participants are the failing declaration ("cannot be placed"), the declarations its
    address is derived from ("implied by"), and every blocking owner ("pins", "fixed
    region", "reserved span", "occupies the only candidates" / "blocks candidates") with
    its own derivation chain. ``explanation.kind`` selects the reason and hints:
    ``capacity``, ``pin``, ``region``, ``overlap``, ``mask``; ``unsatisfiable`` is
    classified from the blockers and capacity. ``capacity`` keys ``needed``,
    ``available``, ``unit``, ``granule`` and ``window`` form the capacity sentence; any
    other key is reported as-is. ``message`` (the summary message) defaults to the summary.
    ``context`` and ``hints`` are appended to the generated ones.
    """

    error_cls = error_cls or AllocationConflict
    failing_page = _request_page(explanation.failing)
    grouped: dict = {}
    for blocker in explanation.blockers:
        grouped.setdefault(blocker.owner, []).append(blocker)
    owners = list(grouped)
    conflict_kind = _classify(explanation, owners)

    seen = {failing_page}
    participants = [FailureParticipant(failing_page, "cannot be placed", _describe_request(explanation.failing))]
    participants.extend(_chain_participants(failing_page, seen))
    root = participants[-1].subject
    blocked_attempts = [attempt for attempt in explanation.attempts if attempt.blockers] or explanation.attempts
    for owner, blockers in grouped.items():
        if owner in seen:
            continue
        seen.add(owner)
        only = all(any(b.owner is owner for b in attempt.blockers) for attempt in blocked_attempts) if blocked_attempts else True
        chain = tuple(explanation.chains.get(owner, ()))
        participants.append(FailureParticipant(owner, _blocker_role(owner, only), _describe_blocker(owner, tuple(blockers), chain)))
        participants.extend(_chain_participants(owner, seen))

    shared = _shared_span(_failing_span(explanation.failing), explanation.blockers)
    reason = _reason(conflict_kind, failing_page, root, owners, shared, explanation)

    details: dict = {}
    if explanation.attempts:
        details["options tried"] = [_attempt_text(attempt) for attempt in explanation.attempts]
    sentence = _capacity_sentence(explanation.capacity)
    if sentence is not None:
        details["capacity"] = sentence
    for name, value in explanation.capacity.items():
        if name not in ("needed", "available", "unit", "granule", "window"):
            details[name] = value
    details.update(context or {})

    generated: list = []
    if conflict_kind == "pin":
        generated.extend(phrase("Remove or move the pin on ", owner, ".") for owner in owners if _pinned(owner))
        if _exact(failing_page) is not None:
            generated.append(phrase("Remove or move the pin on ", failing_page, "."))
        if root is not failing_page and not _pinned(root):
            generated.append(phrase("Constrain ", root, " away from the pinned span."))
    else:
        generated.extend(_CONFLICT_HINTS.get(conflict_kind, _CONFLICT_HINTS["unsatisfiable"]))

    summary = summary or "The declared address constraints contradict each other."
    error = error_cls(
        message or summary,
        kind=kind,
        phase=phase,
        summary=summary,
        reason=reason,
        participants=participants,
        site=FailureSite(span=shared) if shared is not None else None,
        context=details,
        hints=tuple(generated) + tuple(hints),
    )
    error.explanation = explanation
    return error


def _attempt_text(attempt: OptionAttempt) -> Phrase:
    head = f"option {attempt.variant + 1}"
    if attempt.payload is not None:
        head += f" ({_payload_text(attempt.payload)})"
    parts: list = [f"{head}: {attempt.outcome}"]
    if attempt.candidates_tried:
        parts.append(f"; {attempt.candidates_tried} candidate(s) tried")
    owners = list({b.owner: b for b in attempt.blockers}.values())
    if owners:
        parts.append("; blocked by ")
        parts.append(_joined((phrase(b.owner, f" {_span_text(b.span)}") for b in owners), ", "))
    return phrase(*parts)
