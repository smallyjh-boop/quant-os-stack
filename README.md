# Quant OS Stack（三市场本地私有化 AI 量化集成栈）

一套面向 **数字货币（Binance/OKX/Bybit）+ 美股（IBKR）+ 泰国股市（SET / Settrade Open API）** 的本地私有化、研执分离量化交易工程。

## 架构特点
- **研执彻底解耦**：`research-engine`（Qlib WFO + RD-Agent）与执行引擎通过带 **HMAC-SHA256 签名与失效时间戳**的 `target_weights_<market>.json` 通信，杜绝回测与实盘代码撕裂。
- **16GB 内存友好**：常驻执行 + 监控 + PG/Redis 仅占约 4～6GB 内存；重算力的 `data-pipeline` 与 `research-engine` 通过 `--profile research` 按需定时拉起，跑完即释放内存（升级至 32GB 后可放宽 `docker-compose.research.yml` 中的 `mem_limit`）。
- **默认全模拟盘 + 双重实盘锁**：默认 `TRADING_MODE=PAPER`；切实盘必须同时修改 `TRADING_MODE=LIVE` 并填入 `LIVE_CONFIRM_TOKEN`，且执行层内置单票上限、总仓位上限、日换手率上限和回撤熔断（Kill Switch）。
- **三市场网络隔离**：`quant_internal` 严禁出网（保护 PG/Redis），`egress_global` 适配固定洁净 IP（或 `sing-box` 代理），`egress_th` 直连泰国本地券商。

## 快速部署步骤（Ubuntu Server NUC）

1. **解压并配置环境变量**
   ```bash
   unzip quant-os-stack.zip && cd quant-os-stack
   cp .env.example .env
   nano .env
   ```
   务必修改 `POSTGRES_PASSWORD`、`REDIS_PASSWORD`、`WEIGHTS_HMAC_SECRET`、`OPS_API_TOKEN`，并填入你的 LLM API Key（如 `DEEPSEEK_API_KEY` 或 `ANTHROPIC_API_KEY`）。

2. **一键初始化并启动（默认 PAPER 模式）**
   ```bash
   chmod +x scripts/*.sh
   ./scripts/bootstrap.sh
   ```
   启动后通过 SSH 端口转发访问本地监控面板：
   ```bash
   ssh -L 8088:127.0.0.1:8088 <user>@<nuc-ip>
   # 浏览器打开 http://127.0.0.1:8088
   ```

3. **配置每日定时调度（`crontab -e`）**
   ```cron
   30 7 * * * /path/to/quant-os-stack/scripts/run_daily_cycle.sh crypto >> /var/log/quant_crypto.log 2>&1
   15 9 * * 1-5 /path/to/quant-os-stack/scripts/run_daily_cycle.sh set >> /var/log/quant_set.log 2>&1
   45 20 * * 1-5 /path/to/quant-os-stack/scripts/run_daily_cycle.sh us >> /var/log/quant_us.log 2>&1
   ```

4. **按需运行 RD-Agent 自动因子挖掘（建议周末错峰）**
   在 `services/research_engine/requirements.txt` 取消 `pyqlib` 与 `rdagent` 的注释并重新构建后运行：
   ```bash
   docker compose -f docker-compose.yml -f docker-compose.research.yml      --profile research run --rm research-engine      python -m services.research_engine.rd_agent_runner --task fin_factor --steps 10
   ```

5. **一键熔断（Kill Switch）**
   ```bash
   curl -X POST "http://127.0.0.1:8088/api/kill-switch/global?active=true&reason=manual_stop"      -H "X-Ops-Token: <你的OPS_API_TOKEN>"
   ```

## 从模拟盘切换到实盘的检查清单
1. 三个市场均已在 `PAPER` 模式下稳定运行至少 2～4 周，核对过每日成交与对账无异常。
2. 交易所 API Key 已**关闭提现权限**并绑定固定出口 IP 白名单。
3. 美股实盘：使用 `docker compose --profile ibkr up -d` 启动 `ib-gateway`，确认手机端 IB Key 2FA 登录正常。
4. 泰股实盘：在 `services/exec_settrade/requirements.txt` 取消 `settrade-v2` 注释并填入泰国券商签发的 `SETTRADE_*` 凭据。
5. 修改 `.env` 中的 `TRADING_MODE=LIVE` 和 `LIVE_CONFIRM_TOKEN=I_UNDERSTAND_LIVE_TRADING_RISK`，先用总资金 2%～5% 小仓位试跑。
