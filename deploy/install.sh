#!/bin/bash
# 让服务器拉 GitHub 上最新的代码，重建并重启容器。先 git push，再跑这个。
# 用法：SCANHUB_SSH=my-server deploy/install.sh
set -euo pipefail
ssh "${SCANHUB_SSH:?设置 SCANHUB_SSH=服务器的 ssh 主机名}" 'set -e; cd "${SCANHUB_DIR:-/opt/scanhub}" && git pull --ff-only && sudo docker compose up -d --build --remove-orphans
  for i in $(seq 1 30); do curl -sf -m3 http://127.0.0.1:8110/api/health && echo && break; sleep 2; done
  sudo docker compose ps --format "table {{.Name}}\t{{.Status}}"'
