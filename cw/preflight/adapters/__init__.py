from __future__ import annotations

from typing import Any

from cw.preflight.adapters.executable import ExecutableProbeAdapter

_EXECUTABLE = ExecutableProbeAdapter()
_REGISTRY = {
    "executable.present": _EXECUTABLE,
    "executable.version": _EXECUTABLE,
}


def adapter_for(probe_type: str) -> Any:
    """Return a fixed, in-process adapter for a closed public probe type."""
    return _REGISTRY.get(probe_type)
