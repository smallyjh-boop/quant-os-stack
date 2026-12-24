"""
RD-Agent (Microsoft) 因子协同进化启动器
用法（建议每周六错峰运行，避免与实盘抢 16GB 内存）：
  docker compose -f docker-compose.yml -f docker-compose.research.yml \
    --profile research run --rm research-engine \
    python -m services.research_engine.rd_agent_runner --task fin_factor --steps 10
"""
from __future__ import annotations

import argparse
import logging
import os
import shutil
import subprocess
import sys

logging.basicConfig(level=logging.INFO, format="%(asctime)s [RD-AGENT] %(levelname)s %(message)s")
log = logging.getLogger("rd_agent_runner")


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Microsoft RD-Agent factor/model evolution")
    parser.add_argument("--task", choices=["fin_factor", "fin_model", "fin_quant"], default="fin_factor")
    parser.add_argument("--steps", type=int, default=10, help="Number of evolution iterations")
    args = parser.parse_args()

    provider = os.getenv("LLM_PROVIDER", "deepseek").lower()
    if provider == "deepseek" and not os.getenv("DEEPSEEK_API_KEY"):
        log.error("Missing DEEPSEEK_API_KEY in .env")
        return 1
    if provider == "anthropic" and not os.getenv("ANTHROPIC_API_KEY"):
        log.error("Missing ANTHROPIC_API_KEY in .env")
        return 1
    if provider == "openai" and not os.getenv("OPENAI_API_KEY"):
        log.error("Missing OPENAI_API_KEY in .env")
        return 1

    rdagent_bin = shutil.which("rdagent")
    if not rdagent_bin:
        log.error(
            "rdagent CLI is not installed in this image yet. "
            "Uncomment pyqlib & rdagent in services/research_engine/requirements.txt and rebuild."
        )
        return 2

    env = os.environ.copy()
    env.setdefault("CHAT_MODEL", os.getenv("LLM_MODEL", "deepseek/deepseek-reasoner"))
    cmd = [rdagent_bin, args.task, "--loop_n", str(args.steps)]
    log.info("Launching RD-Agent: %s", " ".join(cmd))
    return subprocess.call(cmd, env=env)


if __name__ == "__main__":
    sys.exit(main())
