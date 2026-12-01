"""The saved brief as draft fields and the labelled material brief readers compare."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from owlbear_delivery_next.change_contracts.brief_review import Snapshot

if TYPE_CHECKING:
    from collections.abc import Iterable

    from pydantic import JsonValue

    from owlbear_delivery_next.change_contracts.models import Change


def draft(c: Change) -> dict[str, Any]:
    """Every saved field the shaper may send back, using the draft's displayed criterion keys."""
    b = c.brief
    places = {k.id: f"AC-{i}" for i, k in enumerate(b.criteria, 1)}
    return {
        "change": c.handle,
        "title": b.title,
        "problem": b.problem,
        "outcome": b.outcome,
        "criteria": [k.text for k in b.criteria],
        "scope": b.scope,
        "non_goals": b.non_goals,
        "decisions": [d.model_dump(exclude={"id", "replaces"}) for d in b.decisions],
        "specified": [places[k] for k in b.specified if k in places],
        "person_checks": [
            {
                "name": p.id,
                "steps": p.steps,
                "expect": p.expect,
                "visual": p.visual,
                "served": p.served,
                "covers": [places.get(k, k) for k in p.criteria],
                "owner": f"check:{p.id}" in b.specified,
            }
            for p in c.checks
        ],
        "ui": b.ui,
        "visual": [
            {"name": s.name, "path": s.path, "expect": s.expect, "owner": f"screen:{s.name}" in b.specified}
            for s in b.visual
        ],
        "steps": [{"state": s.name, **step.model_dump()} for s in b.visual for step in s.steps],
        "recipe": b.recipe.model_dump() if b.recipe else None,
        "preparation": b.preparation,
    }


def snapshot(c: Change) -> Snapshot:
    """The numbered map of content and proof, without capture or save bookkeeping."""
    d = draft(c)
    criteria = {f"AC-{i}": text for i, text in enumerate(d["criteria"], 1)}
    items = {
        "Title": d["title"],
        "Problem": d["problem"],
        "Outcome": d["outcome"],
        **criteria,
        **{f"Scope {i}": text for i, text in enumerate(d["scope"], 1)},
        **{f"Non-goals {i}": text for i, text in enumerate(d["non_goals"], 1)},
        **{f"Shaping choices: {x['question']}": x for x in d["decisions"]},
        "Owner intent": c.intent.words,
        "Owner-stated items": [
            *d["specified"],
            *(f"check:{p['name']}" for p in d["person_checks"] if p["owner"]),
            *(f"screen:{s['name']}" for s in d["visual"] if s["owner"]),
        ],
        **{f"check:{p['name']}": p | {"covered_texts": [criteria[k] for k in p["covers"]]} for p in d["person_checks"]},
        "UI change": d["ui"],
        **{
            f"screen:{s['name']}": s | {"steps": [x for x in d["steps"] if x["state"] == s["name"]]}
            for s in d["visual"]
        },
        "Render recipe": d["recipe"],
        "Preparation": d["preparation"],
    }
    return Snapshot(version=c.brief.version, items=items)


@dataclass(frozen=True)
class Edit:
    """The old and new labels of one item in a diff."""

    before: str = ""
    after: str = ""


def _same(a: JsonValue, b: JsonValue) -> bool:
    if isinstance(a, dict) and isinstance(b, dict) and "covered_texts" in a:
        a, b = {"served": True} | a, {"served": True} | b  # a snapshot saved before checks had it: served
        return {k: v for k, v in a.items() if k != "covers"} == {k: v for k, v in b.items() if k != "covers"}
    return a == b


def edits(old: Snapshot, new: Snapshot) -> list[Edit]:
    """Pair unchanged list entries before comparing positions, so shifting keys do not masquerade as edits."""
    before, after = dict(old.items), dict(new.items)
    for key in old.items.keys() & new.items.keys():
        if _same(before[key], after[key]):
            del before[key], after[key]
    moved = []
    for prefix in ("AC-", "Scope ", "Non-goals "):
        for key in list(before):
            if not key.startswith(prefix):
                continue
            match = next((k for k, v in after.items() if k.startswith(prefix) and v == before[key]), "")
            if match:
                del before[key], after[match]
                if prefix == "AC-":
                    moved.append(Edit(key, match))
    same_keys = {k for k in before.keys() & after.keys() if not k.startswith(("Scope ", "Non-goals "))}
    changed = [Edit(k, k if k in same_keys else "") for k in before]
    return moved + changed + [Edit("", k) for k in after if k not in same_keys]


def key_of(place: str, keys: Iterable[str]) -> str:
    """A label may be followed by the sentence the reader quoted."""
    for key in sorted(keys, key=len, reverse=True):
        if place.casefold() == key.casefold() or (
            place.casefold().startswith(key.casefold()) and place[len(key)] in ": \n\"'"
        ):
            return key
    return place


def keys_at(place: str, items: dict[str, JsonValue]) -> list[str]:
    """A named item or all items under a collection heading."""
    key = key_of(place, items)
    if key in items:
        return [key]
    fields = {
        "Acceptance criteria": "AC-",
        "Scope": "Scope ",
        "Non-goals": "Non-goals ",
        "Shaping choices": "Shaping choices: ",
        "Person-only checks": "check:",
        "Visual states": "screen:",
    }
    return [k for k in items if k.startswith(prefix)] if (prefix := fields.get(key_of(place, fields))) else []
