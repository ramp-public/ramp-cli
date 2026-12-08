"""Router's Cursor view: the model names Cursor setup writes.

Router computes every Cursor name (``ramp-claude-opus-5-5``,
``ramp-gpt-6-1-sol``, ``ramp-claude-opus-5-5-xhigh``) and serves them from
``GET /v1/models`` with ``X-Gateway-Client: cursor``; setup copies the ids and
never forms one. The choice saved for later runs is which list (Router's
recommended list or every model) and which effort variants come too: none,
Router's recommended ones, or the chosen levels.

This module holds the choice, reads the view, and reads what an older
setup left behind; the prompts and output live with the commands in
``router.py``.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from ramp_cli.config.settings import config_dir

GATEWAY_CLIENT = "cursor"
VIEW_COMPACT = "compact"
VIEW_ALL = "all"
RECOMMENDED = "recommended"
# Kept as another name for "recommended", so scripts from before still run.
EFFORTS_ON = "on"
EFFORTS_OFF = "off"
EFFORT_LEVELS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
# The levels of Router's recommended variants, above each model's default.
RECOMMENDED_LEVELS = ("high", "xhigh")
# Asks Router's Cursor view for a variant at every level each model serves
# exactly, not only the recommended ones. Sent only for chosen levels; a
# Router that predates it ignores it.
EFFORTS_HEADER = "X-Gateway-Cursor-Efforts"
EFFORTS_HEADER_ALL = "all"
# Where ramp-cli 0.2.108 kept the effort-variant aliases it created.
LEGACY_VARIANTS_FILENAME = "router-cursor-variants.json"


@dataclass(frozen=True)
class ModelScope:
    """Which models Cursor lists: Router's recommended list or all, and
    which effort variants come with them."""

    view: str = VIEW_ALL
    efforts: bool = False
    # The levels each model Router recommends effort names for gets; None
    # for Router's recommended variants, as choosing high and xhigh (its
    # levels) counts.
    effort_levels: tuple[str, ...] | None = None

    def __post_init__(self) -> None:
        levels = self.effort_levels
        if levels is not None:
            levels = tuple(level for level in EFFORT_LEVELS if level in levels)
            if not levels:
                object.__setattr__(self, "efforts", False)
        if not self.efforts or levels == RECOMMENDED_LEVELS:
            levels = None
        object.__setattr__(self, "effort_levels", levels)

    @property
    def needs_every_level(self) -> bool:
        """Whether Router must list every level, not only its recommended."""
        return self.effort_levels is not None

    def to_json(self) -> dict:
        # Router's recommended variants keep the format older releases read.
        saved: dict = {"view": self.view, "efforts": self.efforts}
        if self.effort_levels is not None:
            saved["effort_levels"] = list(self.effort_levels)
        return saved

    @classmethod
    def from_json(cls, raw: object) -> ModelScope | None:
        if not isinstance(raw, dict) or raw.get("view") not in (
            VIEW_COMPACT,
            VIEW_ALL,
        ):
            return None
        levels = raw.get("effort_levels")
        known = (
            tuple(level for level in levels if level in EFFORT_LEVELS)
            if isinstance(levels, list)
            else ()
        )
        return cls(
            view=raw["view"],
            efforts=raw.get("efforts") is True,
            effort_levels=known or None,
        )

    def describe(self) -> str:
        if self.view == VIEW_COMPACT:
            return "recommended models"
        return "all available models"


@dataclass(frozen=True)
class CursorModel:
    """One row of Router's Cursor view."""

    # The exact name Cursor lists.
    id: str
    base_model: str
    # The effort a variant pins; "" for a base model.
    reasoning_effort: str = ""
    # The id of the base model a variant pins an effort on; "" for a model.
    variant_of: str = ""
    recommended: bool = False
    display_name: str = ""
    # Router marks the variants it recommends only when asked for every
    # level (EFFORTS_HEADER); a Router that predates the mark lists only
    # those.
    recommended_effort: bool = False

    @property
    def is_variant(self) -> bool:
        return bool(self.variant_of)


def parse_view(payload: object) -> list[CursorModel] | None:
    """Router's Cursor view, or None when the response isn't one.

    Every row of the view carries ``router.cursor``. A Router that predates
    the view answers with its usual listing instead, so any row without it
    means the view isn't served, and nothing may be written from it.
    """
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list) or not rows:
        return None
    models: list[CursorModel] = []
    for row in rows:
        router = row.get("router") if isinstance(row, dict) else None
        meta = router.get("cursor") if isinstance(router, dict) else None
        identifier = row.get("id") if isinstance(row, dict) else None
        if not isinstance(meta, dict) or not isinstance(identifier, str):
            return None
        identifier = identifier.strip()
        if not identifier:
            return None
        models.append(
            CursorModel(
                id=identifier,
                base_model=_text(meta.get("base_model")),
                reasoning_effort=_text(meta.get("reasoning_effort")),
                variant_of=_text(meta.get("variant_of")),
                recommended=meta.get("recommended") is True,
                display_name=_text(router.get("display_name")),
                recommended_effort=meta.get("recommended_effort") is True,
            )
        )
    return models


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def parse_levels(value: str) -> str | tuple[str, ...]:
    """``--cursor-efforts``: ``recommended`` (or ``on``), ``off``, or
    comma-separated levels, in Router's order. Raises ValueError naming the
    valid values."""
    text = value.strip().lower()
    if text in (RECOMMENDED, EFFORTS_ON):
        return RECOMMENDED
    if text == EFFORTS_OFF:
        return EFFORTS_OFF
    if text == "none":
        # A level, but on its own it reads as "no effort names".
        raise ValueError(
            "'none' is the effort level that turns reasoning off; did you mean "
            f"{EFFORTS_OFF!r}? List 'none' with other levels, such as none,high, "
            "to get names at it."
        )
    picked = [part.strip() for part in text.split(",") if part.strip()]
    unknown = [level for level in picked if level not in EFFORT_LEVELS]
    if unknown or not picked:
        problem = (
            "unknown effort level " + ", ".join(repr(level) for level in unknown)
            if unknown
            else "no effort level given"
        )
        raise ValueError(
            f"{problem}. Use {RECOMMENDED}, {EFFORTS_OFF}, or comma-separated "
            f"levels from: {', '.join(EFFORT_LEVELS)}."
        )
    return tuple(level for level in EFFORT_LEVELS if level in picked)


def _listed_variants(rows: list[CursorModel], scope: ModelScope) -> set[str]:
    """The variant ids ``scope`` lists: none, every one Router lists without
    the opt-in (its recommended ones), or the chosen levels of each model
    Router recommends a variant of."""
    variants = [model for model in rows if model.is_variant] if scope.efforts else []
    if scope.effort_levels is None:
        return {model.id for model in variants}
    # With none marked, Router ignored the opt-in (it predates it) and lists
    # only its recommended variants, all on models on its recommended list.
    owners = {model.variant_of for model in variants if model.recommended_effort} or {
        model.variant_of for model in variants if model.recommended
    }
    return {
        model.id
        for model in variants
        if model.variant_of in owners and model.reasoning_effort in scope.effort_levels
    }


def names(models: Iterable[CursorModel], scope: ModelScope) -> list[str]:
    """The names Cursor lists, in Router's order, each variant right after
    its model; only the variants ``scope`` picks."""
    rows = list(models)
    bases = [model for model in rows if not model.is_variant]
    listed_variants = _listed_variants(rows, scope)
    variants: dict[str, list[str]] = {}
    for model in rows:
        if model.id in listed_variants:
            variants.setdefault(model.variant_of, []).append(model.id)
    listed: list[str] = []
    for model in bases:
        for name in (model.id, *variants.pop(model.id, [])):
            if name not in listed:
                listed.append(name)
    # A variant whose model the view left out still pins a model Router serves.
    for leftover in variants.values():
        listed.extend(name for name in leftover if name not in listed)
    return listed


# === What ramp-cli 0.2.108 left behind ===


def legacy_variants_path() -> Path:
    return config_dir() / LEGACY_VARIANTS_FILENAME


def legacy_variants() -> dict[str, tuple[str, str]]:
    """The effort variants 0.2.108 recorded as listed in Cursor:
    ``{name: (model, effort)}``, from its own receipt."""
    try:
        receipt = json.loads(legacy_variants_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    accounts = receipt.get("accounts") if isinstance(receipt, dict) else None
    found: dict[str, tuple[str, str]] = {}
    for account in accounts if isinstance(accounts, list) else []:
        if not isinstance(account, dict) or account.get("in_cursor") is False:
            continue
        variants = account.get("variants")
        for name, entry in (variants if isinstance(variants, dict) else {}).items():
            if not isinstance(entry, dict) or entry.get("in_cursor") is False:
                continue
            found[name] = (_text(entry.get("model")), _text(entry.get("effort")))
    return found


def legacy_variant_names() -> set[str]:
    return set(legacy_variants())


def renamed(
    models: Iterable[CursorModel],
    old_names: Iterable[str],
    variants: dict[str, tuple[str, str]],
) -> dict[str, str]:
    """Each name an older setup wrote, mapped to the view's id for the same
    model and effort; names the view lists as they are, or not at all, are
    left out.

    The match is by the view's ``base_model`` and ``reasoning_effort``, never
    by spelling: 0.2.108 wrote ``ramp-gpt-5.6-sol-high`` where the view lists
    ``ramp-gpt-5-6-sol-high``. A variant's model and effort come from 0.2.108's
    variants receipt; any other name it wrote raw is the model itself.
    """
    rows = list(models)
    ids = {model.id for model in rows}
    by_key = {(model.base_model, model.reasoning_effort): model.id for model in rows}
    mapped: dict[str, str] = {}
    for name in old_names:
        if name in ids:
            continue
        target = by_key.get(variants.get(name) or (name, ""))
        if target is not None:
            mapped[name] = target
    return mapped


def clear_legacy_variants() -> None:
    """Forget 0.2.108's variant receipt; Router owns those aliases now."""
    try:
        legacy_variants_path().unlink(missing_ok=True)
    except OSError:
        pass
