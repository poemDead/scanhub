#!/bin/bash
# 编译并安装 ScanHubHelper.app（注册 scanhub:// 协议，并作为静默 iCloud 同步宿主）。
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
APP_DIR="${1:-$HOME/Applications/ScanHubHelper.app}"

mkdir -p "$APP_DIR/Contents/MacOS"
cp "$SCRIPT_DIR/Info.plist" "$APP_DIR/Contents/Info.plist"

swiftc -O -framework AppKit "$SCRIPT_DIR/ScanHubHelper.swift" -o "$APP_DIR/Contents/MacOS/ScanHubHelper"
codesign --force --deep --sign - "$APP_DIR"

LSREG="/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister"
if [ -x "$LSREG" ]; then
  "$LSREG" -f "$APP_DIR"
fi

echo "已安装：$APP_DIR"
echo "如需后台静默同步 iCloud，请在 系统设置 → 隐私与安全性 → 完全磁盘访问权限 中添加并勾选 ScanHubHelper.app"
