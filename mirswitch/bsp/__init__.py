"""MirLab BSPs: one shared sonic_platform implementation, one platform_info per platform.

Source layout (not importable as-is; the shared code is a template):

  bsp/common/sonic_platform/*.py   shared implementation
  bsp/<alpha32|beta16>/platform_info.py   PLATFORM = "<PLATFORMS key>"

assemble(name, dest) builds the package SONiC imports: dest/sonic_platform/ holds
the shared files plus that platform's platform_info.py. The shared code finds its
Platform with `from . import platform_info`. Put dest on sys.path (a .pth file)
and `import sonic_platform` loads that platform's BSP. The BSP itself imports
mirswitch.env, so mirswitch must be importable too.
"""
import shutil
from pathlib import Path

HERE = Path(__file__).resolve().parent
COMMON = HERE / "common" / "sonic_platform"


def _platform_of(info_file):
    ns = {}
    exec(compile(info_file.read_text(), str(info_file), "exec"), ns)
    return ns["PLATFORM"]


def platform_dir(name):
    """bsp/<short>/ whose platform_info.py names PLATFORMS key `name`."""
    for info in sorted(HERE.glob("*/platform_info.py")):
        if _platform_of(info) == name:
            return info.parent
    raise KeyError(f"no BSP for platform {name!r}")


def assemble(name, dest):
    """Write dest/sonic_platform/ for platform `name`; return the package path."""
    src = platform_dir(name)
    pkg = Path(dest) / "sonic_platform"
    if pkg.exists():
        shutil.rmtree(pkg)
    pkg.mkdir(parents=True)
    for f in sorted(COMMON.glob("*.py")):
        shutil.copy2(f, pkg / f.name)
    shutil.copy2(src / "platform_info.py", pkg / "platform_info.py")
    return pkg
