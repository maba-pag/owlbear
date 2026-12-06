"""Evidence from a check command tried in a clean copy of a commit."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Trial:
    """One install or check run in the detached worktree."""

    package: str
    command: str
    reason: str
    output: str
    exit_code: int | None
    elapsed_seconds: float

    def status(self) -> str:
        """The exit and duration, or the executor's diagnosis when no exit was observed."""
        if self.exit_code is None:
            return self.reason.partition("; it printed: ")[0]
        return f"exit {self.exit_code} after {self.elapsed_seconds:.0f} s"

    def line(self) -> str:
        """Identify this command and what happened when it ran."""
        return f"`{self.command}` in {self.package}: {self.status()}"


@dataclass(frozen=True)
class Proof:
    """The candidate and every command actually run, including an install that prevented the check."""

    commit: str
    command: str
    installs: tuple[Trial, ...]
    checked: Trial | None

    @property
    def last(self) -> Trial:
        """The last run, which is the check unless installation failed first."""
        return self.checked or self.installs[-1]

    @property
    def passed(self) -> bool:
        """The check ran and exited successfully."""
        return self.checked is not None and self.checked.exit_code == 0

    def output(self) -> str:
        """All the output, with the command identified when more than one ran."""
        if not self.installs:
            return self.last.output
        runs = (*self.installs, self.checked) if self.checked is not None else self.installs
        return "\n\n".join(f"{run.line()}\n{run.output}" for run in runs)

    def rejection(self) -> str:
        """Return the builder's field error for a failed proof."""
        why = self.last.status() if self.checked is not None else f"install {self.last.line()}"
        return (
            f"checks[0]: Delivery ran it in a clean copy of your commit: {why} - make it pass there: "
            f"it must install what it needs beyond the detected install commands\n{self.output()}"
        ).rstrip()
