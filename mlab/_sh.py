"""The single subprocess choke point. Tests patch `mlab._sh.run`."""
from __future__ import annotations

import os
import subprocess


class ShellError(RuntimeError):
    """A command failed; str() shows argv, return code and stderr."""

    def __init__(self, argv: list[str], returncode: int, stdout: str, stderr: str) -> None:
        self.argv, self.returncode = argv, returncode
        self.stdout, self.stderr = stdout, stderr
        super().__init__(
            f"command failed (rc={returncode}): {' '.join(argv)}: {(stderr or '').strip()}")


def priv(argv: list[str]) -> list[str]:
    """Prefix argv with sudo unless already root."""
    geteuid = getattr(os, "geteuid", None)
    if geteuid is not None and geteuid() == 0:
        return list(argv)
    return ["sudo", *argv]


def run(argv: list[str], check: bool = True, timeout: float | None = 600) -> str:
    """Run argv, return stdout. Raises ShellError if check and rc != 0, or rc -9 on timeout."""
    try:
        p = subprocess.run(argv, capture_output=True, text=True, check=False, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        def _txt(b):
            return b.decode(errors="replace") if isinstance(b, bytes) else (b or "")
        raise ShellError(argv, -9, _txt(e.stdout),
                         _txt(e.stderr) or f"timed out after {timeout}s") from None
    if check and p.returncode != 0:
        raise ShellError(argv, p.returncode, p.stdout, p.stderr)
    return p.stdout
