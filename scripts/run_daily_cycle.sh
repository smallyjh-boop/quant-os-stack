#!/usr/bin/env bash
set -euo pipefail

MARKETS="${1:-crypto,us,set}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$SCRIPT_DIR"

echo "[$(date -Iseconds)] Running data pipeline for: $MARKETS"
docker compose -f docker-compose.yml -f docker-compose.research.yml --profile research run --rm   data-pipeline python -m services.data_pipeline.pipeline --markets "$MARKETS"

echo "[$(date -Iseconds)] Running Qlib WFO research engine for: $MARKETS"
docker compose -f docker-compose.yml -f docker-compose.research.yml --profile research run --rm   research-engine python -m services.research_engine.qlib_pipeline --markets "$MARKETS"

echo "[$(date -Iseconds)] Daily cycle finished."
