"""Bounce Ladder: a cbBTC scalp bot for the make.fun 4h BTC race.

Idea: bitcoin on 1-minute bars spends most of its time wiggling inside a
narrow band, so the bot buys the dip in small fixed clips and dumps the
whole batch once the blended position is far enough in the green.

- A trailing high over the last LOOKBACK_BARS closes is the anchor. The
  first clip is bought when the close sits FIRST_RUNG_BPS below that
  high; every further clip waits for another STEP_BPS of pullback, so
  the buys ladder down as the price falls: rung k needs a drop of
  FIRST_RUNG_BPS + k * STEP_BPS below the anchor.
- At most MAX_CLIPS clips of CLIP_NOTIONAL each are held, one buy per
  bar at most, so the worst case is fully invested after a deep slide.
- Exit is all-or-nothing per batch: when the position's blended gain
  (marked at the latest close, cost basis fees included) reaches
  TAKE_PROFIT_BPS, every clip is sold in the same reply, in
  SELL_CLIP_NOTIONAL slices, the last slice taking whatever is left.
  Selling in $110 slices instead of $100 ones keeps every partial
  slice safely above the $100 minimum notional after truncation.

Everything is integer math on the harness's own units, no clock, no
randomness, no environment reads, so two runs on the same bars answer
identically. Orders fill at the next bar's open; the bot only ever
decides on the bar it was just sent.
"""

import os
import sys

sys.path.insert(
    0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor")
)

import makefun_bars

SYMBOL = "CBBTC"

# Ladder geometry, in basis points of the trailing high.
STEP_BPS = 6
TAKE_PROFIT_BPS = 25
FIRST_RUNG_BPS = 8
LOOKBACK_BARS = 60

# Sizing, in quote units (1 USDC = 1_000_000 units).
MAX_CLIPS = 10
CLIP_NOTIONAL = 100_000_000
SELL_CLIP_NOTIONAL = 110_000_000
MAX_SLIPPAGE_BPS = 100

# How many closes to remember; a little more than the lookback so the
# anchor window is always full once trading starts.
HISTORY_BARS = 64


class BounceLadder:
    """One run's worth of ladder state.

    The harness is the source of truth for cash and positions; this
    object only remembers what the harness cannot tell the bot: the
    recent closes, how many clips are held or in flight, and which
    client ids belong to which side so fills can be reconciled.
    """

    def __init__(self, state):
        self.state = state
        self.closes = []
        self.clip_qtys = []
        self.inflight_buys = 0
        self.pending = {}
        self.order_no = 0

    def next_id(self, side):
        """A fresh client id for one order, remembered with its side.

        The pending map keys on the full side ("buy"/"sell"), never on
        the one-letter id prefix: note_fills reconciles fills by that
        side, so a clipped label here would strand every fill and the
        clip bookkeeping would freeze after ten buys.
        """
        self.order_no += 1
        cid = "%s%d" % ("b" if side == "buy" else "s", self.order_no)
        self.pending[cid] = side
        return cid

    def note_fills(self, batch):
        """Fold the previous reply's fills into the clip bookkeeping.

        A buy that filled adds one clip (its filled qty); a buy that
        was rejected never becomes one. A sell that filled drains the
        oldest clips first, so the clip list always mirrors the live
        position. The harness reports every order exactly once.
        """
        for fill in batch.get("fills", []):
            cid = fill.get("client_id")
            side = self.pending.pop(cid, None)
            if fill.get("status") == "filled":
                if side == "buy":
                    self.inflight_buys -= 1
                    qty = int(fill["qty"])
                    if qty > 0:
                        self.clip_qtys.append(qty)
                elif side == "sell":
                    self._drain_clips(int(fill["qty"]))
            elif fill.get("status") == "rejected":
                if side == "buy":
                    self.inflight_buys -= 1

    def _drain_clips(self, qty):
        left = qty
        while left > 0 and self.clip_qtys:
            head = self.clip_qtys[0]
            if head <= left:
                left -= head
                self.clip_qtys.pop(0)
            else:
                self.clip_qtys[0] = head - left
                left = 0

    @property
    def committed(self):
        """Clips held plus clips bought but not yet reported filled."""
        return len(self.clip_qtys) + self.inflight_buys

    def clip_qty_for(self, close):
        """The quantity worth SELL_CLIP_NOTIONAL at `close`.

        Scales come from the hello message, never hardcoded, and the
        truncation always lands a touch under the target, still far
        above the $100 minimum notional.
        """
        sym = self.state.symbols[SYMBOL]
        scale = 10 ** (sym["qty_scale"] + sym["price_scale"])
        quote = 10 ** self.state.hello["capital"]["quote_scale"]
        return SELL_CLIP_NOTIONAL * scale // (close * quote)

    def exit_orders(self, holding, close):
        """Sell the whole position in $110 slices, last slice the rest."""
        orders = []
        remaining = holding.qty
        slice_qty = self.clip_qty_for(close)
        while remaining > 0:
            if slice_qty <= 0 or self.state.value(SYMBOL, remaining) <= SELL_CLIP_NOTIONAL:
                qty = remaining
            else:
                qty = slice_qty if slice_qty < remaining else remaining
            orders.append(
                {
                    "side": "sell",
                    "client_id": self.next_id("sell"),
                    "symbol": SYMBOL,
                    "qty": qty,
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                }
            )
            remaining -= qty
        return orders

    def decide(self, batch):
        """The orders for this batch, possibly none."""
        self.note_fills(batch)
        bar = None
        for candidate in batch.get("bars", []):
            if candidate.get("symbol") == SYMBOL:
                bar = candidate
                break
        if bar is None:
            return []
        close = int(bar["c"])
        self.closes.append(close)
        if len(self.closes) > HISTORY_BARS:
            self.closes = self.closes[-HISTORY_BARS:]
        if self.state.warming_up:
            return []
        if len(self.closes) < LOOKBACK_BARS:
            return []

        holding = self.state.positions.get(SYMBOL)
        if holding is not None and holding.qty > 0 and holding.cost > 0:
            value = self.state.value(SYMBOL, holding.qty)
            gain_bps = (value - holding.cost) * 10000 // holding.cost
            if gain_bps >= TAKE_PROFIT_BPS:
                return self.exit_orders(holding, close)

        if self.committed >= MAX_CLIPS:
            return []
        if self.state.cash < CLIP_NOTIONAL:
            return []
        anchor = max(self.closes[-LOOKBACK_BARS:])
        rung_bps = FIRST_RUNG_BPS + STEP_BPS * self.committed
        trigger = anchor * (10000 - rung_bps) // 10000
        if close > trigger:
            return []
        order = {
            "side": "buy",
            "client_id": self.next_id("buy"),
            "symbol": SYMBOL,
            "notional_quote_units": CLIP_NOTIONAL,
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }
        self.inflight_buys += 1
        return [order]


BOT = None


def on_hello(state):
    global BOT
    BOT = BounceLadder(state)


def on_batch(state, batch):
    return BOT.decide(batch)


makefun_bars.run(on_batch, on_hello=on_hello)
