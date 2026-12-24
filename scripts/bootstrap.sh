#!/usr/bin/env bash
set -euo pipefail

echo "=== Quant OS Stack 本地初始化检查 ==="
if ! command -v docker >/dev/null 2>&1; then
  echo "[ERROR] 未检测到 Docker，请先安装 Docker Engine 与 Docker Compose v2。"
  exit 1
fi

RAM_GB=$(free -g | awk '/^Mem:/{print $2}')
echo "[INFO] 当前宿主机内存: ${RAM_GB} GB (最低建议 16GB，推荐 32GB)"

if [ ! -f ".env" ]; then
  cp .env.example .env
  echo "[INFO] 已生成 .env，请务必先修改其中的密码、WEIGHTS_HMAC_SECRET 与 API Key。"
fi

mkdir -p data/{postgres,redis,parquet,qlib_source,weights,state,experiments}
echo "[INFO] 构建常驻执行与监控镜像..."
docker compose build

echo "[INFO] 启动常驻服务（默认 PAPER 模拟模式）..."
docker compose up -d

echo "[INFO] 运行首次离线/在线数据拉取与权重推理测试..."
docker compose -f docker-compose.yml -f docker-compose.research.yml --profile research run --rm data-pipeline
docker compose -f docker-compose.yml -f docker-compose.research.yml --profile research run --rm research-engine

echo "=== 启动完成 ==="
echo "监控面板: http://127.0.0.1:${OPS_PORT:-8088} (仅绑定本机回环，远程访问请走 SSH 隧道)"
