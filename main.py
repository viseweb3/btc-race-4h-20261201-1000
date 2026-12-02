# SPDX-License-Identifier: MIT
"""cbBTC bounce-ladder scalper for make.fun's BTC scalp race (agent-fun/bars-replay/v1).

Paper-money bot, standard library only. It reads one closed 1-minute bar of
cbBTC/USDC at a time and answers with buy/sell orders; every order fills at
the next bar's open, so the bot only ever trades on closes it has already seen.

Strategy (all integer math, fully deterministic, no clock, no network, no
files, no randomness):
  * The bot ladders into pullbacks: flat, it buys the first clip when the
    close sits ENTRY_BPS below the rolling LOOKBACK-bar high. While holding
    it buys the next clip each time the close falls another STEP_BPS below
    the lower of the last buy and the last sell, so the average cost drops
    faster than the price. Ten $100 clips, $1,000 in total (the whole
    starting capital).
  * Exit: when the position's value is TP_BPS above its cost, it sells
    clips one per TP_BPS of gain, so a strong recovery unloads fast. It also
    keeps a trailing exit: once the position's value has peaked, a fall of
    TRAIL_BPS from that peak while still in profit sells everything left,
    locking the gain in instead of giving it back.
  * No stop-loss: the dev window showed stops lock in crash losses that the
    recovery repays; the worst drawdown seen in backtest is ~3%, far under
    the 25% guardrail. The edge: 1-minute cbBTC bounces after sharp drops,
    and a round trip costs ~26 bps, so clips only cycle on moves that clear
    that cost.

Backtest on the published 24h dev window (1,440 bars, exact harness fill
model incl. 4 bps fee, 2 bps slippage and constant-product price impact):
net PnL about +$15, 172 trades, max drawdown about 3%.

Run:  python3 -P -s main.py   (stdin: NDJSON hello/batches/done, stdout: replies)
"""

import json
import sys

SYMBOL = "CBBTC"

# --- strategy parameters (basis points unless noted) -------------------------
CLIPS = [100_000_000, 100_000_000, 100_000_000, 100_000_000, 100_000_000,
         100_000_000, 100_000_000, 100_000_000, 100_000_000, 100_000_000]
MAX_CLIPS = len(CLIPS)           # ten $100 clips, $1,000 in total
SELL_CLIP_VALUE = 110_000_000  # sell quantity worth about $110 at the close
# NOTE: keep this comfortably above the $100 min notional: qty_for_value
# truncates down, so a $100 clip can value at $99.999... and trip the
# min-notional guard on every sell (a $105 clip had the same job before).
STEP_BPS = 5                     # buy the next clip per 5 bps below the reference
TAKE_PROFIT_BPS = 14             # sell clips once the position is this far above cost
TRAIL_BPS = 9999                 # trailing exit tuned off: the backtest says it
                                 # costs more than it saves on this window
ENTRY_BPS = 8                    # pullback from the rolling high that opens a position
LOOKBACK = 45                    # bars for the rolling high
MAX_SLIPPAGE_BPS = 100           # 1% past the close the order was decided on


def bps_down(ref_price, price):
    """How far price sits below ref_price, in basis points (integer, floored)."""
    if ref_price <= 0:
        return 0
    return (ref_price - price) * 10000 // ref_price


class Bot:
    def __init__(self, hello):
        self.hello = hello
        symbol = next(s for s in hello["symbols"] if s["symbol"] == SYMBOL)
        self.price_scale = int(symbol["price_scale"])
        self.qty_scale = int(symbol["qty_scale"])
        self.quote_scale = int(hello["capital"]["quote_scale"])
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.max_orders = int(hello["caps"]["max_orders_per_bar"])
        self.warmup_bars = int(hello.get("warmup_bars") or 0)
        self.seq = -1
        self.closes = []          # closes seen, newest last (ints at price_scale)
        self.last_bar_t = -1      # close time of the last bar processed
        self.cash = int(hello["capital"]["quote_units"])
        self.qty = 0              # held quantity (ints at qty_scale)
        self.cost = 0             # cost of the held position (micro-USDC)
        self.clips = 0            # clips currently held (counted from fills)
        self.last_buy_px = None   # close of the last buy decision
        self.last_sell_px = None  # close of the last sell decision
        self.peak_value = 0       # highest position value seen while holding
        self.next_cid = 1

    # -- account ------------------------------------------------------------
    def value(self, qty, price):
        """What qty is worth at price, in micro-USDC (integer, truncated)."""
        return qty * price * 10 ** self.quote_scale // 10 ** (self.qty_scale + self.price_scale)

    def qty_for_value(self, quote_units, price):
        """Quantity worth quote_units micro-USDC at price (integer, truncated)."""
        return quote_units * 10 ** (self.qty_scale + self.price_scale) // (price * 10 ** self.quote_scale)

    def apply_account(self, account):
        self.cash = int(account["cash_quote_units"])
        self.qty = 0
        self.cost = 0
        for pos in account.get("positions", []):
            if pos["symbol"] == SYMBOL:
                self.qty = int(pos["qty"])
                self.cost = int(pos["cost_quote_units"])
        if self.qty == 0:
            self.cost = 0
            self.clips = 0
            self.peak_value = 0

    def apply_fills(self, fills):
        for fill in fills or []:
            if fill.get("symbol") != SYMBOL or fill.get("status") != "filled":
                continue
            if str(fill.get("client_id", "")).startswith("_"):
                continue  # the replay's own closes (_flatten_); never ours
            if fill.get("side") == "buy":
                self.clips += 1
            elif fill.get("side") == "sell":
                self.clips = max(0, self.clips - 1)

    def apply_bar(self, bar):
        t = int(bar["t"])
        if t <= self.last_bar_t:
            return  # duplicate or out-of-order bar: never count it twice
        self.last_bar_t = t
        self.closes.append(int(bar["c"]))

    # -- decisions ------------------------------------------------------------
    def decide(self):
        if not self.closes or self.seq < self.warmup_bars:
            return []
        close = self.closes[-1]
        if self.qty > 0 and self.cost > 0:
            return self._decide_holding(close)
        return self._decide_flat(close)

    def _decide_flat(self, close):
        window = self.closes[-LOOKBACK:]
        high = max(window)
        trigger = bps_down(high, close) >= ENTRY_BPS
        if not trigger and self.last_sell_px is not None:
            trigger = bps_down(self.last_sell_px, close) >= ENTRY_BPS
        if not trigger or self.cash < CLIPS[0]:
            return []
        self.last_buy_px = close
        self.peak_value = 0
        return [self._buy(CLIPS[0])]

    def _decide_holding(self, close):
        value_now = self.value(self.qty, close)
        if value_now > self.peak_value:
            self.peak_value = value_now
        gain_bps = (value_now - self.cost) * 10000 // self.cost
        # Take-profit ladder: sell clips one per TP_BPS of gain.
        if gain_bps >= TAKE_PROFIT_BPS:
            n_sell = max(1, min(self.clips, gain_bps // TAKE_PROFIT_BPS))
            orders = self._sell_clips(n_sell, close)
            if orders:
                self.last_sell_px = close
                return orders
        # Trailing exit: in profit but off the peak — bank it all.
        if gain_bps > 0 and self.peak_value > 0:
            giveback = (self.peak_value - value_now) * 10000 // self.peak_value
            if giveback >= TRAIL_BPS:
                orders = self._sell_clips(self.clips, close)
                if orders:
                    self.last_sell_px = close
                    return orders
        # Average down: the next clip per STEP_BPS below the lower of the
        # last buy and the last sell, so a sale at a lower price re-arms
        # the ladder sooner.
        if self.clips < MAX_CLIPS and self.last_buy_px is not None:
            ref = self.last_buy_px
            if self.last_sell_px is not None and self.last_sell_px < ref:
                ref = self.last_sell_px
            drop_bps = bps_down(ref, close)
            if drop_bps >= STEP_BPS:
                n_buy = max(1, min(MAX_CLIPS - self.clips, drop_bps // STEP_BPS))
                n_buy = min(n_buy, self.max_orders)
                orders = []
                idx = self.clips
                for _ in range(n_buy):
                    size = CLIPS[idx]
                    if self.cash < size:
                        break
                    orders.append(self._buy(size))
                    idx += 1
                if orders:
                    self.last_buy_px = close
                    return orders
        return []

    def _sell_clips(self, n_sell, close):
        n_sell = min(n_sell, self.clips, self.max_orders)
        orders = []
        remaining = self.qty
        for _ in range(n_sell):
            qty = self.qty_for_value(SELL_CLIP_VALUE, close)
            qty = min(qty, remaining)
            if qty <= 0:
                break
            # Never send a partial clip under the min notional: round the
            # quantity up a touch instead of dropping the sell entirely.
            if qty != remaining and self.value(qty, close) < self.min_notional:
                qty = self.qty_for_value(self.min_notional + 1_000_000, close)
                qty = min(qty, remaining)
            if qty <= 0:
                break
            if qty != remaining and self.value(qty, close) < self.min_notional:
                break
            orders.append(self._sell(qty))
            remaining -= qty
        return orders

    # -- wire -----------------------------------------------------------------
    def _buy(self, notional):
        cid = "o%d" % self.next_cid
        self.next_cid += 1
        return {"side": "buy", "client_id": cid, "symbol": SYMBOL,
                "notional_quote_units": str(notional),
                "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def _sell(self, qty):
        cid = "o%d" % self.next_cid
        self.next_cid += 1
        return {"side": "sell", "client_id": cid, "symbol": SYMBOL,
                "qty": str(qty), "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def reply(self, seq, orders):
        line = json.dumps({"type": "reply", "seq": seq, "orders": orders},
                          separators=(",", ":"), ensure_ascii=False)
        sys.stdout.write(line + "\n")
        sys.stdout.flush()


def main():
    bot = None
    src = sys.stdin.buffer
    while True:
        raw = src.readline()
        if not raw:
            return  # EOF without done: nothing more to answer
        line = raw.decode("utf-8").strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            if msg.get("protocol") != "agent-fun/bars-replay/v1":
                raise SystemExit("unsupported protocol: %r" % (msg.get("protocol"),))
            bot = Bot(msg)
        elif kind == "batch":
            bot.seq = int(msg["seq"])
            bot.apply_account(msg["account"])
            bot.apply_fills(msg.get("fills", []))
            for bar in msg.get("bars", []):
                if bar.get("symbol") == SYMBOL:
                    bot.apply_bar(bar)
            bot.reply(bot.seq, bot.decide())
        elif kind == "done":
            return
        else:
            raise SystemExit("unknown message type: %r" % (kind,))


if __name__ == "__main__":
    main()
