"""Package macOS Apple Silicon (arm64) + Intel (x64) native workers into double-click ElfSwarmWorker-mac.zip."""

import zipfile
from pathlib import Path

DIST = Path(__file__).resolve().parent / "dist"

CMD_SH = """#!/bin/bash
cd "$(dirname "$0")"
ARCH=$(uname -m)
if [ "$ARCH" = "arm64" ]; then
    BIN="./ElfSwarmWorker-mac-arm64"
else
    BIN="./ElfSwarmWorker-mac-x64"
fi
chmod +x "$BIN" 2>/dev/null || true
xattr -dr com.apple.quarantine "$BIN" 2>/dev/null || true
exec "$BIN" "$@"
"""

README_MAC = """=== Elf 蜂群 3.0，Mac 计算端 ===

让这台 Mac 加入局域网里的主机一起计算。M 系列芯片和 Intel 都行，不用安装 Python、Homebrew 或别的东西。

1. 把压缩包解压到任意文件夹。
2. 右键点“启动Elf计算节点.command”，选“打开”，再点一次“打开”。
   仍被拦截时，打开“终端”，进入这个文件夹，运行：
   xattr -dr com.apple.quarantine . && ./启动Elf计算节点.command
3. 它会在局域网里自动找主机，找到后直接按回车；找不到就输入主机的地址（主机网页的“部署”里写着）。
4. 问线程数时按回车，用推荐的数目。

窗口开着就一直算，按 Ctrl+C 停止。进度和战果在主机的网页上看：http://主机的地址:18765/
"""


def main():
    zpath = DIST / "ElfSwarmWorker-mac.zip"
    arm_bin = DIST / "ElfSwarmWorker-mac-arm64"
    x64_bin = DIST / "ElfSwarmWorker-mac-x64"
    assert arm_bin.is_file() and x64_bin.is_file(), "Missing compiled macOS binaries"

    # Verify Mach-O magic bytes (0xFEEDFACF for 64-bit little-endian Mach-O)
    for b in (arm_bin, x64_bin):
        magic = b.read_bytes()[:4]
        assert magic == b"\xcf\xfa\xed\xfe", f"{b.name} is not 64-bit Mach-O! magic={magic.hex()}"

    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as zf:
        for arcname, content, is_exec in [
            ("ElfSwarmWorker-mac/ElfSwarmWorker-mac-arm64", arm_bin.read_bytes(), True),
            ("ElfSwarmWorker-mac/ElfSwarmWorker-mac-x64", x64_bin.read_bytes(), True),
            ("ElfSwarmWorker-mac/启动Elf计算节点.command", CMD_SH.encode("utf8"), True),
            ("ElfSwarmWorker-mac/Mac使用说明.txt", README_MAC.encode("utf8"), False),
        ]:
            zi = zipfile.ZipInfo(arcname)
            zi.create_system = 3  # Unix
            zi.external_attr = ((0o100755 if is_exec else 0o100644) << 16)
            zf.writestr(zi, content)

    print(f"[PASS] Verified Mach-O headers & created {zpath} ({zpath.stat().st_size:,} bytes)")


if __name__ == "__main__":
    main()
