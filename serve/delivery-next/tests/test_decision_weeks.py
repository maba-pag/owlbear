"""The Decisions list's weekly growth (`weeks`): the scope's decisions per calendar week, counted from the files."""

from __future__ import annotations

import subprocess
from datetime import UTC, date, datetime, timedelta
from itertools import cycle
from types import SimpleNamespace

from fastapi.testclient import TestClient

from owlbear_decisions import Decision, Origin, Scope, State, new_id, read, write
from owlbear_delivery_next.git.git_executable import resolve_git_executable
from owlbear_delivery_next.local_system.codebase import CURRENT
from owlbear_delivery_next.local_system.data_repo import DataRepo
from owlbear_delivery_next.project_host import api, decision_routes
from owlbear_delivery_next.project_host.host import HostRecord
from owlbear_delivery_next.state_store.store import Store

NOW = datetime(2026, 12, 9, 12, tzinfo=UTC)  # a Wednesday: its week began on Monday 2026-12-07
MONDAYS = [(date(2026, 12, 7) - timedelta(weeks=n)).isoformat() for n in range(8)]
PROJECT = "shop-site"
RETIRED = {State.REPLACED, State.WITHDRAWN, State.SPENT}


class Host:
    maintenance = None
    wake = SimpleNamespace(set=lambda: None)
    record = HostRecord(url="http://127.0.0.1:9/", token="t", pid=1, started_at=NOW, code=CURRENT)  # noqa: S106


def _seed(shared: DataRepo) -> Decision:
    """Decisions over ten weeks in every layer, origin and state, and three at the window's edges; the one to drop."""
    layers = cycle([
        {"scope": Scope.GLOBAL}, {"scope": Scope.PROJECT, "project": PROJECT},
        {"scope": Scope.CHANGE, "project": PROJECT, "change": "c1"}, {"scope": Scope.PROJECT, "project": "owlbear"},
        {"scope": Scope.CHANGE, "project": "owlbear", "change": "c2"},
    ])  # fmt: skip
    origins, states = cycle(Origin), cycle([*State, State.IN_FORCE])  # periods prime to the five layers
    dates = [NOW - timedelta(days=d, hours=h) for d in range(0, 70, 3) for h in (0, 30)]
    dates += [NOW - timedelta(days=53), NOW + timedelta(days=7), NOW + timedelta(days=2)]  # before, after, later now
    made = []
    for n, at in enumerate(dates):
        made.append(Decision(
            id=new_id(), title=f"Rule {n}", statement=f"Rule {n} about SQLite notes.", topic="storage" if n % 2 else "",
            origin=next(origins), actor="shaper", state=next(states), created_at=at, **next(layers),
        ))  # fmt: skip
    for d in made:
        folder = shared.root / d.project if d.project else shared.root
        write(d, folder / "changes" / d.change if d.change else folder)
    for args in (("add", "-A"), ("commit", "-qm", "seed"), ("push", "-q", "origin", "HEAD")):
        subprocess.run(  # noqa: S603 - fixed git argv over the test's own repository
            [resolve_git_executable(), *args], cwd=shared.root, check=True, capture_output=True
        )
    return made[1]  # the project's own, in force, never read back, recorded on Tuesday of the current week


def _counted(shared: DataRepo, folders: list[str]) -> list[dict[str, object]]:
    """The weeks as the test counts them itself from the decision files under *folders* ("" for Global's)."""
    found = [read(p) for f in folders for p in (shared.root / f).glob("**/decisions/*.md" if f else "decisions/*.md")]
    weeks = {m: {"week": m, **dict.fromkeys(("decided", "approved", "autonomous", "recorded"), 0),
                 "in_force": 0, "retired": 0} for m in MONDAYS}  # fmt: skip
    for d in found:
        year, week, _ = d.created_at.isocalendar()
        if (row := weeks.get(date.fromisocalendar(year, week, 1).isoformat())) is None:
            continue
        row[d.origin.value] += 1
        row["recorded"] += 1
        row["in_force"] += d.state is State.IN_FORCE
        row["retired"] += d.state in RETIRED
    return list(weeks.values())


def test_the_weeks_count_every_decision_of_the_scope_from_the_files_whatever_the_filters(
    tmp_path, shared_repo, monkeypatch
) -> None:
    shared = DataRepo(shared_repo[0])
    shared.claim(PROJECT, "github.com/acme/shop-site")
    dropped = _seed(shared)
    monkeypatch.setattr(decision_routes, "_now", lambda: NOW)
    filters = [{"state": "draft"}, {"retired": "true"}, {"topic": "storage"}, {"origin": "decided"},
               {"text": "SQLite"}, {"read_back": "pending"}]  # fmt: skip
    scopes = {"global": [""], "project": [PROJECT], "all": ["", PROJECT], "owlbear": ["", "owlbear"]}
    asked = [(w, {}) for w in scopes] + list(zip(cycle(scopes), filters))  # each filter once, read_back on project's
    store = Store(tmp_path / "store", shared, PROJECT)
    app = api.create_app(store, "t", Host())
    with TestClient(app, base_url="http://127.0.0.1", headers={"authorization": "Bearer t"}) as http:
        listed = [(w, f, http.get("/api/next/decisions", params={"where": w, **f}).json()) for w, f in asked]

    expected = {where: _counted(shared, folders) for where, folders in scopes.items()}
    for weeks in expected.values():
        assert [w["week"] for w in weeks] == MONDAYS
        assert sum(w["recorded"] for w in weeks) > sum(w["in_force"] + w["retired"] for w in weeks) > 0
    assert [(w, f, got["weeks"]) for w, f, got in listed] == [(w, f, expected[w]) for w, f in asked]
    unread = next(got for w, f, got in listed if f == {"read_back": "pending"} and w == "project")
    assert dropped.id not in {d["id"] for d in unread["decisions"]}
    assert dropped.id in {d["id"] for d in listed[list(scopes).index("project")][2]["decisions"]}
    assert dropped.created_at.date().isoformat() >= MONDAYS[0]  # its week's counts stay, as compared above
