"""Router's Cursor view: the model names Cursor setup writes.

Router computes every Cursor name (``ramp-opus-5-5``, ``ramp-gpt-6-1-sol``,
``ramp-opus-5-5-xhigh``) and serves them from ``GET /v1/models`` with
``X-Gateway-Client: cursor``; setup copies the ids and never forms one.
The choice saved for later runs is which list (Router's recommended list or
every model) and whether the effort variants come too.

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
EFFORTS_ON = "on"
EFFORTS_OFF = "off"
# Where ramp-cli 0.2.108 kept the effort-variant aliases it created.
LEGACY_VARIANTS_FILENAME = "router-cursor-variants.json"


@dataclass(frozen=True)
class ModelScope:
    """Which models Cursor lists: Router's recommended list or all, and
    whether each model's effort variants come with it."""

    view: str = VIEW_ALL
    efforts: bool = False

    def to_json(self) -> dict:
        return {"view": self.view, "efforts": self.efforts}

    @classmethod
    def from_json(cls, raw: object) -> ModelScope | None:
        if not isinstance(raw, dict) or raw.get("view") not in (
            VIEW_COMPACT,
            VIEW_ALL,
        ):
            return None
        return cls(view=raw["view"], efforts=raw.get("efforts") is True)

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
            )
        )
    return models


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def names(models: Iterable[CursorModel], efforts: bool) -> list[str]:
    """The names Cursor lists, in Router's order, each variant right after
    its model; variants only when ``efforts`` is on."""
    rows = list(models)
    bases = [model for model in rows if not model.is_variant]
    variants: dict[str, list[str]] = {}
    for model in rows:
        if model.is_variant and efforts:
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
