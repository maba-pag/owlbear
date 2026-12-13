"""The evidence line shared by saving and the curator's first pass."""


def has_seen_line(content: str) -> bool:
    """Whether the last nonblank line starts with ``Seen: `` followed by text."""
    lines = content.rstrip().splitlines()
    return bool(lines and lines[-1].startswith("Seen: ") and lines[-1][len("Seen: ") :].strip())
