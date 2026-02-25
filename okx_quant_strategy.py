#!/usr/bin/env python3
"""OKX 多品种永续分钟策略示例。

重要说明：
1. 任何策略都无法保证“稳定盈利”或“回撤绝对小于 10%”。
2. 本脚本提供的是一个可运行、可扩展的量化交易框架，默认走模拟盘。
3. 请先回测+小资金实盘验证，再考虑放大资金。
"""

from __future__ import annotations

import base64
import dataclasses
import datetime as dt
import hashlib
import hmac
import json
import logging
import os
import time
from typing import Dict, List, Optional

import requests


@dataclasses.dataclass
class Config:
    # 交易标的（OKX 永续合约）
    instruments: List[str] = dataclasses.field(
        default_factory=lambda: ["BTC-USDT-SWAP", "ETH-USDT-SWAP", "SOL-USDT-SWAP"]
    )
    bar: str = "1m"
    lookback: int = 240

    # 策略参数
    ema_fast: int = 20
    ema_slow: int = 60
    atr_window: int = 14
    risk_per_trade: float = 0.005  # 单笔风险占权益 0.5%
    stop_atr_multiplier: float = 2.0
    take_profit_rr: float = 2.2

    # 账户风控
    max_total_positions: int = 3
    max_drawdown: float = 0.10
    loop_interval_seconds: int = 10

    # API 配置
    base_url: str = "https://www.okx.com"
    simulated: bool = True  # True=模拟盘，False=实盘


def ema(values: List[float], period: int) -> List[float]:
    if not values:
        return []
    alpha = 2 / (period + 1)
    out = [values[0]]
    for v in values[1:]:
        out.append(alpha * v + (1 - alpha) * out[-1])
    return out


def true_ranges(highs: List[float], lows: List[float], closes: List[float]) -> List[float]:
    trs = []
    for i in range(len(closes)):
        if i == 0:
            trs.append(highs[i] - lows[i])
        else:
            trs.append(max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1])))
    return trs


def atr(highs: List[float], lows: List[float], closes: List[float], period: int) -> List[float]:
    trs = true_ranges(highs, lows, closes)
    return ema(trs, period)


class OkxClient:
    def __init__(self, base_url: str, api_key: str, secret_key: str, passphrase: str, simulated: bool = True):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.secret_key = secret_key
        self.passphrase = passphrase
        self.simulated = simulated
        self.session = requests.Session()

    def _timestamp(self) -> str:
        return dt.datetime.utcnow().isoformat(timespec="milliseconds") + "Z"

    def _sign(self, ts: str, method: str, path: str, body: str = "") -> str:
        msg = f"{ts}{method.upper()}{path}{body}".encode()
        mac = hmac.new(self.secret_key.encode(), msg, hashlib.sha256).digest()
        return base64.b64encode(mac).decode()

    def _headers(self, method: str, path: str, body: str = "") -> Dict[str, str]:
        ts = self._timestamp()
        headers = {
            "OK-ACCESS-KEY": self.api_key,
            "OK-ACCESS-SIGN": self._sign(ts, method, path, body),
            "OK-ACCESS-TIMESTAMP": ts,
            "OK-ACCESS-PASSPHRASE": self.passphrase,
            "Content-Type": "application/json",
        }
        if self.simulated:
            headers["x-simulated-trading"] = "1"
        return headers

    def get_history_candles(self, inst_id: str, bar: str = "1m", limit: int = 240) -> List[dict]:
        path = f"/api/v5/market/history-candles?instId={inst_id}&bar={bar}&limit={limit}"
        url = self.base_url + path
        resp = self.session.get(url, timeout=15)
        resp.raise_for_status()
        payload = resp.json()
        if payload.get("code") != "0":
            raise RuntimeError(f"history-candles error: {payload}")
        return payload["data"]

    def get_balance(self, ccy: str = "USDT") -> float:
        path = "/api/v5/account/balance"
        url = self.base_url + path
        headers = self._headers("GET", path)
        resp = self.session.get(url, headers=headers, timeout=15)
        resp.raise_for_status()
        payload = resp.json()
        if payload.get("code") != "0":
            raise RuntimeError(f"balance error: {payload}")
        details = payload["data"][0].get("details", [])
        for d in details:
            if d.get("ccy") == ccy:
                return float(d.get("eq", 0.0))
        return float(payload["data"][0].get("totalEq", 0.0))

    def place_order(
        self,
        inst_id: str,
        side: str,
        pos_side: str,
        size: float,
        reduce_only: bool = False,
    ) -> dict:
        path = "/api/v5/trade/order"
        url = self.base_url + path
        body_obj = {
            "instId": inst_id,
            "tdMode": "cross",
            "side": side,
            "posSide": pos_side,
            "ordType": "market",
            "sz": str(round(size, 4)),
            "reduceOnly": "true" if reduce_only else "false",
        }
        body = json.dumps(body_obj)
        headers = self._headers("POST", path, body)
        resp = self.session.post(url, headers=headers, data=body, timeout=15)
        resp.raise_for_status()
        payload = resp.json()
        if payload.get("code") != "0":
            raise RuntimeError(f"order error: {payload}")
        return payload


@dataclasses.dataclass
class Position:
    side: str
    entry: float
    size: float
    stop_loss: float
    take_profit: float


class StrategyEngine:
    def __init__(self, client: OkxClient, cfg: Config):
        self.client = client
        self.cfg = cfg
        self.positions: Dict[str, Position] = {}
        self.equity_peak: Optional[float] = None
        self.halted = False

    def _parse_ohlc(self, raw: List[dict]) -> Dict[str, List[float]]:
        # OKX 返回为倒序，转正序后计算指标
        candles = list(reversed(raw))
        opens = [float(row[1]) for row in candles]
        highs = [float(row[2]) for row in candles]
        lows = [float(row[3]) for row in candles]
        closes = [float(row[4]) for row in candles]
        return {"open": opens, "high": highs, "low": lows, "close": closes}

    def _signal(self, closes: List[float], highs: List[float], lows: List[float]) -> str:
        if len(closes) < max(self.cfg.ema_slow + 3, self.cfg.atr_window + 3):
            return "FLAT"

        ef = ema(closes, self.cfg.ema_fast)
        es = ema(closes, self.cfg.ema_slow)
        a = atr(highs, lows, closes, self.cfg.atr_window)

        trend_up = ef[-1] > es[-1] and ef[-2] > es[-2]
        trend_down = ef[-1] < es[-1] and ef[-2] < es[-2]

        # 轻量 breakout 过滤，避免无趋势噪音
        breakout_up = closes[-1] > max(closes[-10:-1])
        breakout_down = closes[-1] < min(closes[-10:-1])

        vol_ok = a[-1] > 0

        if trend_up and breakout_up and vol_ok:
            return "LONG"
        if trend_down and breakout_down and vol_ok:
            return "SHORT"
        return "FLAT"

    def _position_size(self, equity: float, last_price: float, atr_val: float) -> float:
        risk_amount = equity * self.cfg.risk_per_trade
        stop_distance = max(atr_val * self.cfg.stop_atr_multiplier, last_price * 0.001)
        size = risk_amount / stop_distance
        return max(size, 0)

    def _risk_check(self, equity: float) -> bool:
        if self.equity_peak is None:
            self.equity_peak = equity
        self.equity_peak = max(self.equity_peak, equity)
        drawdown = (self.equity_peak - equity) / self.equity_peak if self.equity_peak > 0 else 0
        if drawdown >= self.cfg.max_drawdown:
            self.halted = True
            logging.warning("触发最大回撤保护: %.2f%%，停止开新仓", drawdown * 100)
            return False
        return True

    def on_tick(self) -> None:
        equity = self.client.get_balance("USDT")
        logging.info("当前权益: %.2f USDT", equity)

        if not self._risk_check(equity):
            return

        for inst in self.cfg.instruments:
            raw = self.client.get_history_candles(inst, self.cfg.bar, self.cfg.lookback)
            ohlc = self._parse_ohlc(raw)
            closes, highs, lows = ohlc["close"], ohlc["high"], ohlc["low"]
            signal = self._signal(closes, highs, lows)

            last_price = closes[-1]
            current_atr = atr(highs, lows, closes, self.cfg.atr_window)[-1]
            pos = self.positions.get(inst)

            if pos is None and signal in {"LONG", "SHORT"}:
                if len(self.positions) >= self.cfg.max_total_positions:
                    logging.info("仓位数量已达上限，跳过 %s", inst)
                    continue

                size = self._position_size(equity, last_price, current_atr)
                if size <= 0:
                    continue

                if signal == "LONG":
                    stop = last_price - self.cfg.stop_atr_multiplier * current_atr
                    tp = last_price + self.cfg.take_profit_rr * (last_price - stop)
                    side, pos_side = "buy", "long"
                else:
                    stop = last_price + self.cfg.stop_atr_multiplier * current_atr
                    tp = last_price - self.cfg.take_profit_rr * (stop - last_price)
                    side, pos_side = "sell", "short"

                order_resp = self.client.place_order(inst, side, pos_side, size=size)
                self.positions[inst] = Position(
                    side=signal,
                    entry=last_price,
                    size=size,
                    stop_loss=stop,
                    take_profit=tp,
                )
                logging.info("开仓 %s %s size=%.4f 响应=%s", inst, signal, size, order_resp)

            elif pos is not None:
                hit_stop = (pos.side == "LONG" and last_price <= pos.stop_loss) or (
                    pos.side == "SHORT" and last_price >= pos.stop_loss
                )
                hit_tp = (pos.side == "LONG" and last_price >= pos.take_profit) or (
                    pos.side == "SHORT" and last_price <= pos.take_profit
                )
                reverse = (pos.side == "LONG" and signal == "SHORT") or (pos.side == "SHORT" and signal == "LONG")

                if hit_stop or hit_tp or reverse:
                    if pos.side == "LONG":
                        side, pos_side = "sell", "long"
                    else:
                        side, pos_side = "buy", "short"
                    order_resp = self.client.place_order(inst, side, pos_side, size=pos.size, reduce_only=True)
                    logging.info(
                        "平仓 %s reason=%s 响应=%s",
                        inst,
                        "STOP" if hit_stop else "TP" if hit_tp else "REVERSE",
                        order_resp,
                    )
                    self.positions.pop(inst, None)


def load_config_from_env() -> Config:
    instruments_env = os.getenv("OKX_INSTRUMENTS")
    cfg = Config()
    if instruments_env:
        cfg.instruments = [x.strip() for x in instruments_env.split(",") if x.strip()]
    cfg.simulated = os.getenv("OKX_SIMULATED", "1") != "0"
    cfg.risk_per_trade = float(os.getenv("RISK_PER_TRADE", cfg.risk_per_trade))
    cfg.max_drawdown = float(os.getenv("MAX_DRAWDOWN", cfg.max_drawdown))
    cfg.lookback = int(os.getenv("LOOKBACK", cfg.lookback))
    return cfg


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(message)s",
    )

    api_key = os.getenv("OKX_API_KEY", "")
    secret = os.getenv("OKX_API_SECRET", "")
    passphrase = os.getenv("OKX_API_PASSPHRASE", "")

    if not (api_key and secret and passphrase):
        raise SystemExit("请先设置 OKX_API_KEY / OKX_API_SECRET / OKX_API_PASSPHRASE 环境变量")

    cfg = load_config_from_env()
    client = OkxClient(
        base_url=cfg.base_url,
        api_key=api_key,
        secret_key=secret,
        passphrase=passphrase,
        simulated=cfg.simulated,
    )
    engine = StrategyEngine(client, cfg)

    logging.info("启动策略，模拟盘=%s，品种=%s", cfg.simulated, ",".join(cfg.instruments))

    while True:
        start = time.time()
        try:
            engine.on_tick()
        except Exception as exc:
            logging.exception("策略循环异常: %s", exc)

        elapsed = time.time() - start
        sleep_for = max(cfg.loop_interval_seconds - elapsed, 1)
        time.sleep(sleep_for)


if __name__ == "__main__":
    main()
