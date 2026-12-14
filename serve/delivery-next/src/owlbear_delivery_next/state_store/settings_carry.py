"""Catch up to the shared repository without disturbing unsaved Global settings."""

import time
from typing import TYPE_CHECKING

from owlbear_delivery_next.local_system import data_repo

if TYPE_CHECKING:
    from owlbear_delivery_next.local_system.data_repo import DataRepo


def sync(shared: DataRepo) -> str:
    """Fetch and pull if behind; return a notice if the checkout cannot be brought current."""
    until = time.monotonic() + data_repo.SAVE_SECONDS
    with shared.locked():
        if shared.git("rev-parse", "--abbrev-ref", "@{upstream}", until=until).returncode:
            return "the shared repository's branch tracks no upstream, or it cannot be read"
        _checked(shared, until, "fetch", "-q")
        rel = shared.global_path.relative_to(shared.root).as_posix()
        if _checked(shared, until, "status", "--porcelain", "--", rel):
            return "the global settings have an edit that is not saved; nothing is pulled until it is saved or undone"
        if _checked(shared, until, "rev-list", "--count", "HEAD..@{upstream}") == "0":
            return ""
        return shared.pull(until)


def _checked(shared: DataRepo, until: float, *args: str) -> str:
    """Return one Git command's output, or raise with its complete error."""
    done = shared.git(*args, until=until)
    if done.returncode:
        msg = f"git {args[0]} failed in {shared.root}: {done.stderr.strip()}"
        raise data_repo.DataRepoError(msg)
    return done.stdout.strip()
