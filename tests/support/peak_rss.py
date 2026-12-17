"""The peak resident size of a process's own memory, in bytes.

Linux carries ru_maxrss over fork and exec: a child that a large test worker starts reports at
least the worker's peak, so two children compared with each other both report the worker's
memory (about 1 GB under coverage) and their difference is the worker's growth, not theirs.
VmHWM in /proc/self/status is the peak of the process's own memory, as
app/core/plugin_validation.py reads it. macOS reports ru_maxrss in bytes, other systems in KiB.
`SOURCE` defines `own_peak_rss()` for a child started with -I -S that imports nothing of ours;
this module defines the same function from the same text.
"""

from __future__ import annotations

from collections.abc import Callable

SOURCE = """
def own_peak_rss():
    import resource
    import sys

    if sys.platform == "linux":
        with open("/proc/self/status") as status:
            for line in status:
                if line.startswith("VmHWM:"):
                    value, unit = line.split()[1:]
                    if unit != "kB":
                        raise ValueError(line)
                    return int(value) * 1024
        raise ValueError("no VmHWM line in /proc/self/status")
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return rss * (1 if sys.platform == "darwin" else 1024)
"""

_defined: dict[str, Callable[[], int]] = {}
exec(SOURCE, _defined)  # noqa: S102 - the fixed text above, the one the children run
own_peak_rss: Callable[[], int] = _defined["own_peak_rss"]
