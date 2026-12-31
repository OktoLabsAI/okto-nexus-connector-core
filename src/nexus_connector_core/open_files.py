"""Room for the open files of a host that runs many sessions."""

from __future__ import annotations

OPEN_FILES = 8192


def allow_many_open_files() -> int | None:
    """Raise the limit of open files of this process and return it.

    Every session needs pipes, a socket and database files. A macOS terminal
    gives a program only 256 of them and Linux 1024, although both let it ask
    for more. A host calls this once, before it serves. The limit never goes
    down, and the maximum that the system set stays. Windows has no such limit.
    """
    try:
        import resource
    except ImportError:
        return None
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    unlimited = resource.RLIM_INFINITY
    wanted = OPEN_FILES if hard == unlimited else min(OPEN_FILES, hard)
    if soft == unlimited or soft >= wanted:
        return soft
    try:
        resource.setrlimit(resource.RLIMIT_NOFILE, (wanted, hard))
    except (OSError, ValueError):  # The host still works, with less room.
        return soft
    return wanted
