#!/bin/sh
# Builds touchd as a static ARMv7 binary for the Kindle (Paperwhite 3: i.MX6 SoloLite, Cortex-A9,
# 32-bit kernel 3.0) with Zig's bundled clang + musl: no Kindle toolchain needed, works on
# Windows (Git Bash), Linux and macOS.
#
#   sh kindle/touchd/build.sh            # -> kindle/touchd/touchd (commit it)
#   ZIG=/path/to/zig sh kindle/touchd/build.sh
#   sh kindle/touchd/build.sh host       # -> a host build for test_touchd.py (gcc or cc)
set -e
HERE=$(cd "$(dirname "$0")" && pwd)
if [ "$1" = host ]; then
    out=${2:-$HERE/touchd-host}
    ${CC:-cc} -std=c99 -D_DEFAULT_SOURCE -O2 -Wall -Wextra -Werror -o "$out" "$HERE/touchd.c"
    echo "built $out"
    exit 0
fi
ZIG=${ZIG:-zig}
command -v "$ZIG" > /dev/null 2>&1 || { echo "zig not found: install it or set ZIG=/path/to/zig" >&2; exit 1; }
# keep Zig's cache next to the repo's other build output, not in the user profile
export ZIG_GLOBAL_CACHE_DIR=${ZIG_GLOBAL_CACHE_DIR:-$HERE/.zig-cache}
export ZIG_LOCAL_CACHE_DIR=${ZIG_LOCAL_CACHE_DIR:-$ZIG_GLOBAL_CACHE_DIR}
"$ZIG" cc -target arm-linux-musleabihf -mcpu=cortex_a9 -static -Os -s -std=c99 -D_DEFAULT_SOURCE \
    -Wall -Wextra -Werror -o "$HERE/touchd" "$HERE/touchd.c"
echo "built $HERE/touchd ($(wc -c < "$HERE/touchd") bytes)"
