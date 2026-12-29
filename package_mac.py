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

README_MAC = """=== The Elf Calculator 局域网计算节点 (macOS 原生版 v2.0) ===

内置 Apple Silicon (M1 / M2 / M3 / M4) 与 Intel Mac 双原生 C++20 可执行文件，
无需安装 Python、Homebrew 或任何第三方依赖！

【使用方法】
1. 解压本压缩包到任意文件夹；
2. 双击「启动Elf计算节点.command」即可启动：
   - 如果 macOS 首次拦截“无法验证开发者”，请**右键**该文件 -> 选择「打开」-> 点击「打开」；
   - 或在“终端”进入解压目录执行：
     xattr -dr com.apple.quarantine . && ./启动Elf计算节点.command
3. 程序会自动在局域网扫描并发现你的 Windows Host 主机 IP：
   - 直接按回车即可连接（也可手动输入主机 IP，如 192.168.1.186）；
   - 输入并发线程数（直接回车使用推荐值）即可全核开算！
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
