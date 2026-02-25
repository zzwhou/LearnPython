# OKX 多品种永续分钟策略（示例）

> ⚠️ 不能保证稳定盈利。本示例仅用于研究与工程落地参考。

## 功能
- 实时拉取 OKX 分钟级 K 线（默认 `1m`）。
- 支持多品种：`BTC-USDT-SWAP, ETH-USDT-SWAP, SOL-USDT-SWAP`。
- 策略逻辑：EMA 趋势 + breakout 过滤 + ATR 止损止盈。
- 风控：
  - 单笔风险固定比例（默认 0.5%）。
  - 最大总持仓数量限制。
  - 账户回撤保护（默认达到 10% 停止开新仓）。
- 自动下单（默认模拟盘，支持切到实盘）。

## 运行
```bash
pip install requests
export OKX_API_KEY='xxx'
export OKX_API_SECRET='xxx'
export OKX_API_PASSPHRASE='xxx'
python okx_quant_strategy.py
```

## 可选环境变量
- `OKX_SIMULATED=1`：模拟盘（默认）。设为 `0` 切实盘。
- `OKX_INSTRUMENTS="BTC-USDT-SWAP,ETH-USDT-SWAP,SOL-USDT-SWAP"`
- `RISK_PER_TRADE=0.005`
- `MAX_DRAWDOWN=0.10`
- `LOOKBACK=240`

## 上线前建议
1. 先做历史回测（至少 2~3 年，多市场状态）。
2. 再做模拟盘稳定性验证（网络中断、API 重试、滑点）。
3. 最后小资金实盘，分阶段扩大。
