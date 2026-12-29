"""
build.py - builds the programs of the swarm with Zig (a C++ compiler for all systems in one folder).

    python -X utf8 build.py [windows] [mac] [--zig PATH]          default: windows and mac
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


def find_zig():
    for f in (os.environ.get("ZIG", ""), HERE.parent / ".buildtools" / "ziglang" / "zig.exe", shutil.which("zig") or ""):
        if f and Path(f).is_file():
            return str(f)
    sys.exit("zig 0.13 is needed: https://ziglang.org/download/ (set ZIG to its path)")


def run(*command):
    r = subprocess.run([str(c) for c in command], cwd=HERE / "cpp", capture_output=True, text=True, encoding="utf8", errors="replace")
    if r.returncode:
        sys.exit(r.stderr[-6000:])


def windows(zig):
    out, res = HERE / "ElfSwarm.exe", HERE / "cpp" / "app" / "elf.res"
    new = out.with_name("ElfSwarm.new.exe")
    run(zig, "rc", "app/elf.rc", "app/elf.res")
    run(zig, "c++", "-target", "x86_64-windows-gnu", "-std=c++20", "-O3", "-flto", "-DNDEBUG", "-D_WIN32_WINNT=0x0A00", "-DUNICODE", "-D_UNICODE", "-s", "elf_worker.cpp", res, "-o", new, "-Wl,--subsystem,windows",
        *(f"-l{x}" for x in ("ws2_32", "iphlpapi", "shell32", "d2d1", "dwrite", "dwmapi", "comctl32", "ole32", "advapi32", "gdi32", "user32")))
    res.unlink()
    for f in (new.with_suffix(".pdb"), HERE / "cpp" / "elf_worker.lib", HERE / "elf_worker.lib"):
        f.unlink(missing_ok=True)
    try:
        os.replace(new, out)
    except PermissionError:
        sys.exit(f"{out.name} is running, the new program is {new.name}")
    print(f"{out.name}: {out.stat().st_size:,} bytes")


def mac(zig):
    for target, name in (("aarch64-macos", "arm64"), ("x86_64-macos", "x64")):
        run(zig, "c++", "-target", target, "-std=c++20", "-O3", "-DNDEBUG", "-s", "elf_worker.cpp", "-o", HERE / "dist" / f"ElfSwarmWorker-mac-{name}")
    import package_mac
    package_mac.main()
    for name in ("arm64", "x64"):
        (HERE / "dist" / f"ElfSwarmWorker-mac-{name}").unlink()


if __name__ == "__main__":
    what = [a for a in sys.argv[1:] if a in ("windows", "mac")] or ["windows", "mac"]
    zig = find_zig()
    for w in what:
        {"windows": windows, "mac": mac}[w](zig)
