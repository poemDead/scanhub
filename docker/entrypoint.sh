#!/bin/sh
# 生成 sane 配置：只加载 airscan 后端、写死打印机的 eSCL 地址、关掉自动发现（启动快，也不需要 mDNS）
set -e
mkdir -p /tmp/sane.d
printf '[devices]\n"Brother eSCL" = %s, eSCL\n[options]\ndiscovery = disable\n' "${SCANHUB_ESCL:?缺 SCANHUB_ESCL}" > /tmp/sane.d/airscan.conf
echo airscan > /tmp/sane.d/dll.conf
export SANE_CONFIG_DIR=/tmp/sane.d:
export HOME=${HOME:-/var/lib/scanhub}
exec python /app/scanhub.py
