from pathlib import Path
from types import SimpleNamespace

from owlbear_delivery_next.change_contracts.permissions import Policy, Request, decide, view

ROOT = Path("/w")
READ, WRITE = Policy(ROOT, write=False), Policy(ROOT)


def test_a_read_only_step_allows_a_shell_command() -> None:
    sdk = SimpleNamespace(kind="shell", full_command_text="printf hello > output.txt")
    assert decide(READ, view(sdk)) is None


def test_a_read_only_step_refuses_write_tools_but_reads_anywhere() -> None:
    assert decide(READ, Request("write", paths=("a.ts",))) == "writes are not allowed in this step"
    assert decide(READ, Request("read", paths=("/etc/hosts",))) is None


def test_a_confined_step_writes_only_inside_its_folder_and_runs_no_shell(tmp_path: Path) -> None:
    confined, root = Policy(tmp_path, confined=True), tmp_path.resolve()
    assert decide(confined, Request("write", paths=("skills/a/SKILL.md",))) is None
    assert decide(confined, Request("write", paths=(str(tmp_path / "skills" / "b.md"),))) is None
    for path in ("../design-pack-update.json", "/etc/hosts", "skills/../../x"):
        said = f"{path} is outside this step's folder; write only under {root}"
        assert decide(confined, Request("write", paths=(path,))) == said
    assert decide(confined, Request("write")) == "a write must name its file"
    assert decide(confined, Request("shell")) == "this step runs no shell commands"
    assert decide(confined, Request("read", paths=("/etc/hosts",))) is None
    assert decide(WRITE, Request("write", paths=("/etc/hosts",))) is None  # only the confined step is held


def test_a_confined_step_judges_every_path_of_an_sdk_write_and_a_move(tmp_path: Path) -> None:
    def side(path: str) -> SimpleNamespace:
        return SimpleNamespace(path=path, content="x")

    move = SimpleNamespace(before=side(str(tmp_path / "a.md")), after=side("/tmp/outside.md"))  # noqa: S108
    sdk = SimpleNamespace(kind="write", resolved_path=str(tmp_path / "a.md"), file_name="a.md", file_edits=[move])

    req = view(sdk)

    assert req.paths == (str(tmp_path / "a.md"), "/tmp/outside.md")  # noqa: S108
    assert "/tmp/outside.md is outside this step's folder" in decide(Policy(tmp_path, confined=True), req)  # noqa: S108


def test_a_write_step_writes_outside_the_worktree() -> None:
    assert decide(WRITE, Request("write", paths=("/elsewhere/a.ts",))) is None


def test_mcp_and_custom_tools_stay_bound_to_the_role() -> None:
    offered = frozenset({"owlbear-memory/save_memory"})
    mcp = Request("mcp", tool="owlbear-memory-save_memory", server="owlbear-memory")
    assert decide(WRITE, mcp, offered) is None
    assert decide(WRITE, mcp) == "mcp requests are not allowed in this step"
    assert decide(WRITE, Request("memory", tool="store_memory")) == "Copilot Memory is off for Delivery's sessions"
    assert decide(READ, Request("custom-tool", tool="submit_result")) is None
    assert decide(READ, Request("custom-tool", tool="other")) == "tool other is not allowed"
    assert decide(WRITE, Request("url")) is None  # the planner's web_fetch (TD-82)
