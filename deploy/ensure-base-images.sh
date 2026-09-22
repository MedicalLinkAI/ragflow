#!/usr/bin/env bash
# ============================================================================
# 确保钉死的 base 镜像在本地存在；缺失时从私服（Harbor）拉取。
# 三态：local-hit（0 秒）/ pull（私服 LAN）/ 失败明确报错退出。
# 见 deploy/base-images.lock 获取 digest 审计链。
# ============================================================================
set -euo pipefail

REFS=(
  "container-registry.dev.futurefab.cn/kca-medlinkai/ubuntu:69cecf4-20260920"
  "container-registry.dev.futurefab.cn/kca-medlinkai/ragflow-deps:e69762c-20260920"
  "container-registry.dev.futurefab.cn/kca-medlinkai/nginx:31bad00-20260920"
)

for ref in "${REFS[@]}"; do
  if docker image inspect "$ref" >/dev/null 2>&1; then
    echo "[ensure] local-hit  $ref"
  else
    echo "[ensure] pulling   $ref"
    docker pull "$ref"
  fi
done
