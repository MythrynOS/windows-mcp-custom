#!/bin/sh
# 重新生成协议绑定并编译 Wayland 虚拟指针 helper（需要 gcc + wayland-client + wayland-scanner）
set -eu
cd "$(dirname "$0")"
wayland-scanner client-header wlr-virtual-pointer-unstable-v1.xml wlr-virtual-pointer-unstable-v1-client-protocol.h
wayland-scanner private-code wlr-virtual-pointer-unstable-v1.xml wlr-virtual-pointer-unstable-v1-protocol.c
mkdir -p ../../src/linux_mcp/bin
gcc -O2 -Wall -Wextra -o ../../src/linux_mcp/bin/vptr vptr.c wlr-virtual-pointer-unstable-v1-protocol.c $(pkg-config --cflags --libs wayland-client)
