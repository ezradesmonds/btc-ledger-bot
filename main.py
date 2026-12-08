# BTC Ledger bot: slow trend-following on BTC-quoted 15-minute candles.
#
# Strategy (see STRATEGY.md): per asset, buy 30% of total holdings when the
# 12-candle SMA is at least 0.5% above the 48-candle SMA (a confirmed uptrend,
# not a one-candle wiggle); exit 100% when the 12-SMA falls back under the
# 48-SMA, or on a 3% stop-loss against the fill price. After an exit, wait
# 12 steps (3h) before re-entering the same asset. No trailing stop, no
# mean reversion, no randomness, no fitted parameters beyond the two SMAs
# and the 0.5% strength filter (chosen on the practice window, see
# STRATEGY.md for the walk-forward numbers; revised 8 Dec 2026 from 0.3%
# after the first version bled on quiet days — stronger confirmation,
# fewer chop entries, practice score 1.029 -> 1.032).
#
# The protocol (agent-fun/btc-ledger/v1), one JSON object per line each way:
#   In:  {"asset":"ETH","t":<close ms>,"open":"...","high":"...","low":"...",
#         "close":"...","volume":"0"}  prices are integer strings in pBTC
#         (10^-12 BTC) per whole unit; one line per asset per step, in the
#         order ETH, SOL, RAY.
#   Out: exactly one decision per input line, for that line's asset:
#         {"action":"hold"} | {"action":"buy","pct":N} | {"action":"sell","pct":N}
#         (N a whole number 20 to 100). Anything else counts as a hold.
#   Read lines until EOF, then exit. Deterministic: same input, same output.
#
# What it keeps of the rules, only as far as its decisions need:
#   - An order decided on an asset's line fills at the open of that asset's
#     next candle (t + 15 min). When the asset's next line closes at exactly
#     t + 15 min the order filled: a buy leaves it holding at that open, a
#     sell of 100% leaves it holding none. When the next line is later the
#     order was rejected (no_candle) and nothing changed. An order on the
#     last step never fills.
#   - It mirrors the replay's balances in exact integers (pBTC, 10^-12
#     units) so a buy is only sent when its spend fits the BTC balance less
#     the spends of buys still waiting to fill; a rejected buy is a wasted
#     signal, so the mirror keeps it from happening.
#   - Prices are compared as Python integers; SMAs are plain float means
#     of the integer closes (deterministic on the same input).
#
# Laid out like an entrant's repository: the grader runs
# `python3 -P -s /bot/main.py` with this directory mounted at /bot.
# Python 3.13, standard library only, no network, no files read.

import json
import sys

STEP_MS = 15 * 60_000
PBTC = 10 ** 12
QTY_PER_UNIT = 10 ** 12
FEE_NUM = 9970  # 0.3% fee: keep 9970/10000

FAST = 12   # ~3h SMA
SLOW = 48   # ~12h SMA
STRENGTH = 0.005   # fast must clear slow by 0.5% to enter (revised 8 Dec 2026 from 0.003)
BUY_PCT = 30       # percent of total holdings per buy
STOP = 0.03        # 3% stop-loss against the fill (open) price
COOLDOWN = 12      # steps (3h) to wait after an exit before re-entering

HOLD = {"action": "hold"}


def after_fee(x):
    return (x * FEE_NUM) // 10000


def value(qty, price):
    return (qty * price) // QTY_PER_UNIT


class Asset:
    __slots__ = ("closes", "held", "pending", "entry", "cool")

    def __init__(self):
        self.closes = []    # closes, pBTC per unit (ints)
        self.held = False
        self.pending = None  # (side, amount, t) amount: buy=spend pBTC, sell=qty
        self.entry = None    # fill open price (pBTC per unit) of the open position
        self.cool = 0        # steps left before re-entry is allowed


class Bot:
    def __init__(self):
        self.assets = {}
        self.btc = PBTC          # mirrored BTC balance, pBTC
        self.qty = {}            # asset -> qty held, 10^-12 units
        self.latest = {}         # asset -> latest close, pBTC per unit

    def equity(self):
        e = self.btc
        for a, q in self.qty.items():
            if q > 0:
                e += value(q, self.latest[a])
        return e

    def apply_fill(self, asset, t, open_):
        """The pending order for this asset filled at this candle's open
        (this line is exactly one step after it was decided)."""
        view = self.assets[asset]
        side, amount, _pt = view.pending
        view.pending = None
        if side == "buy":
            q = (after_fee(amount) * QTY_PER_UNIT) // open_
            if q == 0:
                return  # rejected at the fill (zero_qty): nothing changes
            self.btc -= amount
            self.qty[asset] = self.qty.get(asset, 0) + q
            view.held = True
            view.entry = open_
        else:
            gross = value(amount, open_)
            self.btc += after_fee(gross)
            self.qty[asset] = self.qty.get(asset, 0) - amount
            view.held = False
            view.entry = None

    def decide(self, line):
        try:
            c = json.loads(line)
        except (ValueError, RecursionError):
            return HOLD
        if not isinstance(c, dict):
            return HOLD
        asset, t, open_, close = c.get("asset"), c.get("t"), c.get("open"), c.get("close")
        if not isinstance(asset, str) or type(t) is not int:
            return HOLD
        if not (isinstance(open_, str) and open_.isascii() and open_.isdigit()
                and isinstance(close, str) and close.isascii() and close.isdigit()):
            return HOLD
        if len(open_) > 20 or len(close) > 20:
            return HOLD
        o, k = int(open_), int(close)
        view = self.assets.setdefault(asset, Asset())
        self.latest[asset] = k
        view.closes.append(k)

        # Settle the pending order: it filled at this candle's open when this
        # is the very next step; a later line means it was rejected.
        if view.pending is not None:
            if t == view.pending[2] + STEP_MS:
                self.apply_fill(asset, t, o)
            elif t > view.pending[2] + STEP_MS:
                view.pending = None

        closes = view.closes
        if len(closes) < SLOW + 1:
            return HOLD
        fast = sum(closes[-FAST:]) / FAST
        slow = sum(closes[-SLOW:]) / SLOW

        if view.held and view.pending is None:
            if view.entry is not None and k * 100 < view.entry * 97:
                # 3% stop-loss against the fill price.
                view.pending = ("sell", self.qty.get(asset, 0), t)
                view.cool = COOLDOWN
                return {"action": "sell", "pct": 100}
            if fast < slow:
                view.pending = ("sell", self.qty.get(asset, 0), t)
                view.cool = COOLDOWN
                return {"action": "sell", "pct": 100}
            return HOLD

        if not view.held and view.pending is None:
            if view.cool > 0:
                view.cool -= 1
                return HOLD
            if fast > slow * (1.0 + STRENGTH):
                spend = (self.equity() * BUY_PCT) // 100
                waiting = sum(
                    v.pending[1] for v in self.assets.values()
                    if v.pending is not None and v.pending[0] == "buy")
                if spend <= 0 or spend > self.btc - waiting:
                    return HOLD
                view.pending = ("buy", spend, t)
                return {"action": "buy", "pct": BUY_PCT}
            return HOLD

        return HOLD


def main():
    """Answer every line on stdin with one decision line on stdout,
    flushed at once, until end of input."""
    bot = Bot()
    src = sys.stdin.buffer
    out = sys.stdout
    while True:
        raw = src.readline()
        if not raw:
            return
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        out.write(json.dumps(bot.decide(line), separators=(",", ":")) + "\n")
        out.flush()


main()
