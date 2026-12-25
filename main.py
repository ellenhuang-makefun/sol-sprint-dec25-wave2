"""Solana 1H paper bot: breadth-scaled relative strength with a dip sleeve.

Idea, in one paragraph: over a 72-hour forward window there is no time to
wait for a slow trend to prove itself, and no room to churn through the
15 bps fee-plus-slippage toll (plus pool impact) on every bar. So the bot
waits six bars, then every twelve bars ranks the seven symbols by
volatility-normalised momentum over two horizons, adds a bounded bonus for
a name that has dipped below its 12-bar mean without breaking its longer
trend, and holds the best four. Gross exposure scales with market breadth:
when most names are rising it is nearly fully invested, when most are
falling it keeps most of the paper capital in cash, which is how it tries
to beat an equal-weight buy-and-hold baseline in a down tape while still
capturing a rally. Positions are sized by inverse volatility under the
25 percent weight cap, entered in two tranches, protected by a
volatility-scaled stop, and sold names cool down before they can return.

Deterministic: no clock, no randomness, no network. Decisions on bar k
only use bars up to k; the harness fills them at bar k+1's open.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

FIRST_TRADE_BAR = 6
REBALANCE_EVERY = 12
TOP_K = 4
MAX_TARGET_WEIGHT = 0.24
MIN_TARGET_WEIGHT = 0.09
RESIZE_BAND = 0.07
BUY_SLIPPAGE_BPS = 190
SELL_SLIPPAGE_BPS = 320
STOP_SLIPPAGE_BPS = 600
MIN_ORDER_USD = 45.0
COOLDOWN_BARS = 10


def log_return(hist, bars):
    """Log return over the last `bars` bars, or None without enough history."""
    if len(hist) <= bars or hist[-1 - bars] <= 0:
        return None
    return math.log(hist[-1] / hist[-1 - bars])


def realised_vol(hist, window=24):
    """Per-bar stdev of log returns over the trailing window, floored."""
    rets = []
    start = max(1, len(hist) - window)
    for i in range(start, len(hist)):
        if hist[i - 1] > 0 and hist[i] > 0:
            rets.append(math.log(hist[i] / hist[i - 1]))
    if len(rets) < 3:
        return 0.008
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return max(math.sqrt(var), 0.0025)


def mean_of(hist, window):
    tail = hist[-window:]
    return sum(tail) / len(tail) if tail else 0.0


def score_symbol(hist):
    """Vol-normalised two-horizon momentum plus a bounded dip bonus.

    Returns (score, vol, r_long) or None when history is too short.
    Horizons shrink early in the window so the first decision at bar 6
    already uses everything seen so far instead of waiting for bar 18.
    """
    n = len(hist)
    if n < 4:
        return None
    h_fast = min(6, n - 1)
    h_slow = min(18, n - 1)
    r_fast = log_return(hist, h_fast)
    r_slow = log_return(hist, h_slow)
    if r_fast is None or r_slow is None:
        return None
    vol = realised_vol(hist)
    z_fast = r_fast / (vol * math.sqrt(h_fast))
    z_slow = r_slow / (vol * math.sqrt(h_slow))
    score = 0.55 * z_fast + 0.45 * z_slow
    return score, vol, r_slow, r_fast


def dip_bonus(hist, vol, r_slow):
    """Bonus for a pullback inside an intact trend, never for a freefall.

    A name a few percent under its 12-bar mean, whose 18-bar return is not
    deeply negative and which still sits near its 36-bar mean, has often
    just handed back part of a move rather than started a collapse. The
    bonus is capped so a dip can lift a name into the top four but cannot
    outrank a genuinely strong trend on its own.
    """
    if len(hist) < 12 or r_slow < -0.02:
        return 0.0
    px = hist[-1]
    mean12 = mean_of(hist, 12)
    if px >= mean12:
        return 0.0
    if len(hist) >= 24 and px < mean_of(hist, min(36, len(hist))) * 0.93:
        return 0.0
    depth_z = (mean12 - px) / px / (vol * math.sqrt(12))
    return 0.45 * min(depth_z, 0.9)


def breakout_bonus(hist, r_fast):
    """Small bonus for pressing the trailing high with fast momentum."""
    if len(hist) < 12 or r_fast <= 0:
        return 0.0
    window = hist[-18:]
    if hist[-1] >= max(window) * 0.998:
        return 0.25
    return 0.0


def full_score(hist):
    base = score_symbol(hist)
    if base is None:
        return None
    score, vol, r_slow, r_fast = base
    score += dip_bonus(hist, vol, r_slow)
    score += breakout_bonus(hist, r_fast)
    return score, vol, r_slow


class Bot:
    def __init__(self):
        self.hist = {}
        self.entry_px = {}
        self.peak_px = {}
        self.entry_bar = {}
        self.cooldown_until = {}
        self.pending_buys = []      # (symbol, target_weight) deferred one bar after sells
        self.pending_tranche = []   # (symbol, target_weight) second entry tranche
        self.fills_seen = 0

    def record(self, state, batch):
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.fills_seen += 1
        for info in state.hello["symbols"]:
            sym = info["symbol"]
            close = state.close(sym)
            if close is None:
                continue
            px = close / (10 ** info["price_scale"])
            self.hist.setdefault(sym, []).append(px)
            if sym in state.positions:
                self.peak_px[sym] = max(self.peak_px.get(sym, px), px)
                self.entry_px.setdefault(sym, px)
                self.entry_bar.setdefault(sym, state.seq)

    def held_weight(self, state, sym):
        pos = state.positions.get(sym)
        if pos is None or state.equity <= 0:
            return 0.0
        return state.value(sym, pos.qty) / state.equity


    def buy_order(self, state, sym, target_weight):
        """Buy up to target_weight, respecting cash, weight cap and impact."""
        equity = state.equity
        if equity <= 0:
            return None
        want = int(target_weight * equity) - state.value(
            sym, state.positions[sym].qty) if sym in state.positions else int(target_weight * equity)
        room = int(state.weight_room(sym) * 0.98)
        amount = min(want, room, int(state.cash * 0.995))
        # Impact guard: shrink until modelled impact is at most ~28 bps.
        for _ in range(6):
            if amount <= 0:
                return None
            impact = state.impact_bps(sym, amount)
            if impact is None or impact <= 28:
                break
            amount = amount * 28 // max(impact, 1)
        min_units = int(state.hello["fees"]["min_notional_quote_units"])
        if amount < max(min_units, int(MIN_ORDER_USD * 1_000_000)):
            return None
        return {"side": "buy", "symbol": sym,
                "notional_quote_units": amount,
                "max_slippage_bps": BUY_SLIPPAGE_BPS}

    def sell_order(self, state, sym, fraction=1.0, urgent=False):
        pos = state.positions.get(sym)
        if pos is None or pos.qty <= 0:
            return None
        qty = pos.qty if fraction >= 1.0 else int(pos.qty * fraction)
        if qty <= 0:
            return None
        return {"side": "sell", "symbol": sym, "qty": qty,
                "max_slippage_bps": STOP_SLIPPAGE_BPS if urgent else SELL_SLIPPAGE_BPS}

    def forget(self, sym):
        self.entry_px.pop(sym, None)
        self.peak_px.pop(sym, None)
        self.entry_bar.pop(sym, None)


    def stop_orders(self, state):
        """Volatility-scaled stop: cut a name that breaks from entry or peak.

        The band widens with realised vol so a naturally jumpy memecoin is
        not shaken out by one ordinary bar, while a quiet name is cut
        sooner. A stopped name cools down for ten bars; re-entering the
        same falling knife on the next rebalance is how paper accounts
        bleed fees.
        """
        orders = []
        for sym in list(state.positions):
            hist = self.hist.get(sym, [])
            if len(hist) < 3:
                continue
            px = hist[-1]
            vol = realised_vol(hist)
            entry = self.entry_px.get(sym, px)
            peak = self.peak_px.get(sym, px)
            held_bars = state.seq - self.entry_bar.get(sym, state.seq)
            entry_band = max(0.040, 3.2 * vol)
            peak_band = max(0.058, 4.4 * vol)
            if held_bars >= 2 and (px < entry * (1 - entry_band)
                                   or px < peak * (1 - peak_band)):
                order = self.sell_order(state, sym, 1.0, urgent=True)
                if order:
                    orders.append(order)
                    self.cooldown_until[sym] = state.seq + COOLDOWN_BARS
                    self.forget(sym)
                    self.pending_tranche = [t for t in self.pending_tranche
                                            if t[0] != sym]
        return orders


    def rank_symbols(self, state):
        scored = []
        for info in state.hello["symbols"]:
            sym = info["symbol"]
            result = full_score(self.hist.get(sym, []))
            if result is None:
                continue
            score, vol, r_slow = result
            scored.append((sym, score, vol, r_slow))
        scored.sort(key=lambda row: (-row[1], row[0]))
        return scored

    def gross_exposure(self, scored):
        """Breadth-scaled gross: near-full in a broad rise, defensive else."""
        if not scored:
            return 0.0
        breadth = sum(1 for _, _, _, r in scored if r > 0) / len(scored)
        median_r = sorted(r for _, _, _, r in scored)[len(scored) // 2]
        exposure = 0.24 + 0.74 * breadth
        if breadth <= 2 / 7 and median_r < -0.015:
            exposure = min(exposure, 0.26)
        if breadth >= 6 / 7 and median_r > 0.01:
            exposure = 0.97
        return max(0.22, min(0.97, exposure))

    def pick_targets(self, state, scored):
        """Top four by score with hysteresis for names already held."""
        exposure = self.gross_exposure(scored)
        rank = {sym: i for i, (sym, _, _, _) in enumerate(scored)}
        picks = []
        # Hysteresis first: a held name that is still in the top six and
        # not deeply negative stays, so the book does not churn on noise.
        for sym, score, vol, _ in scored:
            if len(picks) >= TOP_K:
                break
            if sym in state.positions and rank[sym] <= 5 and score > -0.55:
                if self.cooldown_until.get(sym, -1) <= state.seq:
                    picks.append((sym, score, vol, False))
        for sym, score, vol, _ in scored:
            if len(picks) >= TOP_K:
                break
            if sym in [p[0] for p in picks]:
                continue
            if self.cooldown_until.get(sym, -1) > state.seq:
                continue
            if score > 0.0:
                picks.append((sym, score, vol, False))
        # Scout slots: if fewer than four qualify, add the next best names
        # at small weight rather than concentrating in one or two names.
        if len(picks) < TOP_K:
            for sym, score, vol, _ in scored:
                if len(picks) >= TOP_K:
                    break
                if sym in [p[0] for p in picks]:
                    continue
                if self.cooldown_until.get(sym, -1) > state.seq:
                    continue
                picks.append((sym, score, vol, True))
        if not picks:
            return {}
        raw = {sym: 1.0 / vol for sym, _, vol, _ in picks}
        total = sum(raw.values())
        targets = {}
        for sym, _, _, scout in picks:
            weight = exposure * raw[sym] / total
            if scout:
                weight = min(weight, 0.07)
            targets[sym] = max(0.05 if scout else MIN_TARGET_WEIGHT,
                               min(MAX_TARGET_WEIGHT, weight))
        return targets


    def rebalance(self, state):
        scored = self.rank_symbols(state)
        if not scored:
            return []
        targets = self.pick_targets(state, scored)
        sells = []
        buys = []
        intended = []
        # Exit held names that fell out of the target set.
        for sym in list(state.positions):
            if sym not in targets:
                order = self.sell_order(state, sym, 1.0)
                if order:
                    sells.append(order)
                    self.forget(sym)
        # Trim or add where the gap to target beats the resize band;
        # smaller gaps are left alone so fees do not eat the signal.
        for sym, target in targets.items():
            current = self.held_weight(state, sym)
            if current == 0.0:
                # New name: 60 percent now, 40 percent next bar, so one
                # bad open cannot fill the whole position at a spike.
                first = target * 0.6
                intended.append(sym)
                order = self.buy_order(state, sym, first)
                if order:
                    buys.append(order)
                    self.pending_tranche.append((sym, target))
                    hist = self.hist.get(sym, [])
                    if hist:
                        self.entry_px[sym] = hist[-1]
                        self.peak_px[sym] = hist[-1]
                        self.entry_bar[sym] = state.seq
            elif target - current > RESIZE_BAND:
                intended.append(sym)
                order = self.buy_order(state, sym, target)
                if order:
                    buys.append(order)
            elif current - target > RESIZE_BAND + 0.02:
                fraction = (current - target) / current
                order = self.sell_order(state, sym, fraction)
                if order:
                    sells.append(order)
        if not sells:
            # Never promise more cash than the account holds in one reply.
            affordable = []
            spent = 0
            for order in buys:
                if spent + order["notional_quote_units"] <= state.cash:
                    affordable.append(order)
                    spent += order["notional_quote_units"]
            buys = affordable
        if sells:
            # Sell proceeds cannot fund buys in the same reply; defer the
            # buys one bar instead of sending orders that would bounce.
            self.pending_buys = [(sym, targets[sym]) for sym in intended
                                 if sym in targets]
            # Tranche bookkeeping for deferred new names moves with them.
            deferred = {sym for sym, _ in self.pending_buys}
            self.pending_tranche = [t for t in self.pending_tranche
                                    if t[0] not in deferred]
            return sells
        return buys


    def execute_pending(self, state):
        """Deferred buys (after sells) and second entry tranches."""
        orders = []
        spent = 0
        tranches, self.pending_tranche = self.pending_tranche, []
        queue, self.pending_buys = self.pending_buys, []
        for sym, target in queue:
            if self.cooldown_until.get(sym, -1) > state.seq:
                continue
            first = target * 0.6 if sym not in state.positions else target
            order = self.buy_order(state, sym, first)
            if order and spent + order["notional_quote_units"] <= state.cash:
                orders.append(order)
                spent += order["notional_quote_units"]
                if sym not in state.positions:
                    self.pending_tranche.append((sym, target))
                    hist = self.hist.get(sym, [])
                    if hist:
                        self.entry_px[sym] = hist[-1]
                        self.peak_px[sym] = hist[-1]
                        self.entry_bar[sym] = state.seq
        for sym, target in tranches:
            if sym in [o["symbol"] for o in orders]:
                self.pending_tranche.append((sym, target))
                continue
            hist = self.hist.get(sym, [])
            entry = self.entry_px.get(sym)
            if hist and entry and hist[-1] > entry * 1.025:
                continue  # do not chase a name that already ran 2.5 percent
            order = self.buy_order(state, sym, target)
            if order and spent + order["notional_quote_units"] <= state.cash:
                orders.append(order)
                spent += order["notional_quote_units"]
        return orders


    def on_batch(self, state, batch):
        self.record(state, batch)
        if state.warming_up:
            return []
        rel = state.seq - state.warmup_bars
        if rel < FIRST_TRADE_BAR:
            return []
        stops = self.stop_orders(state)
        if stops:
            # Exits first; any pending buys wait for the proceeds bar.
            return stops
        if self.pending_buys or self.pending_tranche:
            orders = self.execute_pending(state)
            if orders:
                return orders
        if (rel - FIRST_TRADE_BAR) % REBALANCE_EVERY == 0:
            return self.rebalance(state)
        return []


BOT = Bot()


def on_batch(state, batch):
    return BOT.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bars.run(on_batch)
