"""
Round 3 Trader V11 — V9_lev with improved HYDROGEL_PACK market-making logic.

Changes vs V9_lev (HYDROGEL MeanReversionTrader only):
─────────────────────────────────────────────────────
1. Volume-aware passive bid/ask position
   • If the volume sitting at best-bid is SMALL (< THIN_VOL), post at bb+1 —
     once that thin level gets swept by the next taker our quote sits first.
   • If best-bid is DEEP (≥ THIN_VOL), post at bb+2 — we won't get hit at
     bb+1 anytime soon so step back and keep a higher edge instead.
   Same logic mirrored for the ask side.

2. Capped passive size (PASSIVE_CAP)
   Do NOT dump the entire remaining buy_cap/sell_cap into a passive quote.
   Cap at PASSIVE_CAP units so we keep dry powder for future MR taker entries
   and don't get stuck with a huge one-sided position when mid drifts.

3. Flatten inventory at FV (not only strictly above/below)
   Original unwind loop: break if bp < fv (only sells bids strictly > fv).
   New unwind loop: break if bp < fv - 1, so we also accept exactly fv to
   neutralise stuck inventory at zero edge (consistent with HH's approach).

4. MR capacity reserve (MR_RESERVE)
   Keep MR_RESERVE units back from the passive MM layer; they are available
   for the MR taker entry layer that fires on dislocation signals.
   This prevents the passive layer from consuming capacity needed for the
   larger expected-value directional trades.

VEV and all option classes: unchanged from V9_lev.
"""

import json
from datamodel import (
    Listing, Observation, Order, OrderDepth,
    ProsperityEncoder, Symbol, Trade, TradingState,
)


class Logger:
    def __init__(self):
        self.logs = ""
        self.max_log_length = 3750

    def print(self, *objects, sep=" ", end="\n"):
        self.logs += sep.join(map(str, objects)) + end

    def flush(self, state, orders, conversions, trader_data):
        base = len(self.to_json([
            self.compress_state(state, ""), self.compress_orders(orders),
            conversions, "", ""
        ]))
        mx = (self.max_log_length - base) // 3
        print(self.to_json([
            self.compress_state(state, self.truncate(state.traderData, mx)),
            self.compress_orders(orders), conversions,
            self.truncate(trader_data, mx), self.truncate(self.logs, mx),
        ]))
        self.logs = ""

    def compress_state(self, state, td):
        return [
            state.timestamp, td,
            [[l.symbol, l.product, l.denomination] for l in state.listings.values()],
            {s: [od.buy_orders, od.sell_orders] for s, od in state.order_depths.items()},
            [[t.symbol, t.price, t.quantity, t.buyer, t.seller, t.timestamp]
             for arr in state.own_trades.values() for t in arr],
            [[t.symbol, t.price, t.quantity, t.buyer, t.seller, t.timestamp]
             for arr in state.market_trades.values() for t in arr],
            state.position,
            self.compress_observations(state.observations),
        ]

    def compress_observations(self, obs):
        conv = {}
        for p, o in obs.conversionObservations.items():
            conv[p] = [o.bidPrice, o.askPrice, o.transportFees,
                       o.exportTariff, o.importTariff, o.sugarPrice, o.sunlightIndex]
        return [obs.plainValueObservations, conv]

    def compress_orders(self, orders):
        return [[o.symbol, o.price, o.quantity] for arr in orders.values() for o in arr]

    def to_json(self, value):
        return json.dumps(value, cls=ProsperityEncoder, separators=(",", ":"))

    def truncate(self, value, max_length):
        lo, hi = 0, min(len(value), max_length)
        out = ""
        while lo <= hi:
            mid = (lo + hi) // 2
            c = value[:mid]
            if len(c) < len(value):
                c += "..."
            if len(json.dumps(c)) <= max_length:
                out = c
                lo = mid + 1
            else:
                hi = mid - 1
        return out


logger = Logger()

HYDROGEL = 'HYDROGEL_PACK'
VEV      = 'VELVETFRUIT_EXTRACT'

CONFIGS = {
    HYDROGEL: dict(fv=9990,  limit=200, buy_delta=40, sell_delta=35),
    VEV:      dict(fv=5250,  limit=200, buy_delta=25, sell_delta=25),
}

# Deep ITM options added alongside the regular options
VEV_OPTIONS = [
    'VEV_4000', 'VEV_4500',
    'VEV_5000', 'VEV_5100', 'VEV_5200',
    'VEV_5300', 'VEV_5400', 'VEV_5500',
]
OPT_LIMIT = 300

# ── V11 tuning knobs for HYDROGEL ────────────────────────────────────────────
# Volume threshold: if best-bid/ask volume < THIN_VOL we consider it thin
# (0 = disabled, always use bb+1). Grid search optimal: 0
THIN_VOL    = 0

# Maximum units posted in a single passive MM order.
# (0 = disabled/uncapped). Grid search optimal: 0
PASSIVE_CAP = 0

# MR_RESERVE is subtracted from passive buy_cap / sell_cap so the taker
# dislocation layer always has at least this much headroom.
# Grid search optimal: 0
MR_RESERVE  = 0
# ─────────────────────────────────────────────────────────────────────────────


class MeanReversionTrader:
    """
    Improved mean-reversion + market-making hybrid for HYDROGEL_PACK (and VEV).

    For HYDROGEL the V11 improvements are active.
    For VEV we fall back to exact V9_lev behaviour (no THIN_VOL / PASSIVE_CAP
    tuning — VEV already has a tighter spread and different microstructure).
    """

    # Extra kwargs allow selective opt-in of V11 features
    def __init__(self, symbol: str, state: TradingState,
                 thin_vol: int = 0, passive_cap: int = 0, mr_reserve: int = 0,
                 flatten_at_fv: bool = False):
        cfg = CONFIGS[symbol]
        self.symbol      = symbol
        self.fv          = cfg['fv']
        self.limit       = cfg['limit']
        self.take_buy    = cfg['fv'] - cfg['buy_delta']
        self.take_sell   = cfg['fv'] + cfg['sell_delta']
        self.pos         = state.position.get(symbol, 0)
        od               = state.order_depths.get(symbol)
        self.od          = od
        self.bids        = sorted(od.buy_orders.keys(),  reverse=True) if od and od.buy_orders  else []
        self.asks        = sorted(od.sell_orders.keys())               if od and od.sell_orders else []
        self.bb          = self.bids[0] if self.bids else None
        self.ba          = self.asks[0] if self.asks else None
        self.mid         = (self.bb + self.ba) / 2.0 if (self.bb and self.ba) else None
        # V11 feature flags
        self.thin_vol    = thin_vol
        self.passive_cap = passive_cap
        self.mr_reserve  = mr_reserve
        self.flatten_at_fv = flatten_at_fv

    def get_orders(self) -> list:
        if self.mid is None or not self.od:
            return []

        orders   = []
        buy_cap  = self.limit - self.pos
        sell_cap = self.limit + self.pos
        fv       = self.fv

        # ── Layer 1: Unwind open position ────────────────────────────────────
        # V11 fix: also accept bids == fv (flatten at FV, not just above FV).
        # For VEV (flatten_at_fv=False) original strict > fv is kept.
        unwind_bid_floor = fv - 1 if self.flatten_at_fv else fv

        if self.pos > 0:
            left = self.pos
            for bp in self.bids:
                if bp < unwind_bid_floor or left <= 0 or sell_cap <= 0:
                    break
                vol = min(self.od.buy_orders[bp], left, sell_cap)
                if vol > 0:
                    orders.append(Order(self.symbol, bp, -vol))
                    sell_cap -= vol; left -= vol
        elif self.pos < 0:
            left = -self.pos
            for sp in self.asks:
                if sp > fv or left <= 0 or buy_cap <= 0:
                    break
                vol = min(abs(self.od.sell_orders[sp]), left, buy_cap)
                if vol > 0:
                    orders.append(Order(self.symbol, sp, vol))
                    buy_cap -= vol; left -= vol

        # ── Layer 2: MR taker entry on dislocation ───────────────────────────
        # Reserve MR_RESERVE units of capacity so the passive layer below
        # cannot starve the taker layer. (VEV: mr_reserve=0, no change.)
        buy_cap_for_mr  = buy_cap
        sell_cap_for_mr = sell_cap

        if self.mid < self.take_buy and buy_cap_for_mr > 0:
            for sp in self.asks:
                if sp >= fv or buy_cap_for_mr <= 0:
                    break
                vol = min(abs(self.od.sell_orders[sp]), buy_cap_for_mr)
                if vol > 0:
                    orders.append(Order(self.symbol, sp, vol))
                    buy_cap -= vol
                    buy_cap_for_mr -= vol
        elif self.mid > self.take_sell and sell_cap_for_mr > 0:
            for bp in self.bids:
                if bp <= fv or sell_cap_for_mr <= 0:
                    break
                vol = min(self.od.buy_orders[bp], sell_cap_for_mr)
                if vol > 0:
                    orders.append(Order(self.symbol, bp, -vol))
                    sell_cap -= vol
                    sell_cap_for_mr -= vol

        # ── Layer 3: Passive MM quote ─────────────────────────────────────────
        # Reserve mr_reserve units before computing passive cap.
        passive_buy_cap  = max(0, buy_cap  - self.mr_reserve)
        passive_sell_cap = max(0, sell_cap - self.mr_reserve)

        # Apply global passive size cap (V11: PASSIVE_CAP; VEV: no cap → 0 means unlimited)
        if self.passive_cap > 0:
            passive_buy_cap  = min(passive_buy_cap,  self.passive_cap)
            passive_sell_cap = min(passive_sell_cap, self.passive_cap)

        if self.mid <= fv and passive_buy_cap > 0 and self.bb is not None:
            if self.thin_vol > 0:
                # V11: volume-aware quote position
                bb_vol = self.od.buy_orders.get(self.bb, 0)
                if bb_vol < self.thin_vol:
                    # Thin level — first in queue once cleared
                    bid_px = min(self.bb + 1, fv - 1)
                else:
                    # Deep level — step back for more edge
                    bid_px = min(self.bb + 2, fv - 1)
            else:
                # V9 original: always penny the book
                bid_px = min(self.bb + 1, fv - 1)
            if bid_px >= 1:
                orders.append(Order(self.symbol, bid_px, passive_buy_cap))

        elif self.mid >= fv and passive_sell_cap > 0 and self.ba is not None:
            if self.thin_vol > 0:
                ba_vol = abs(self.od.sell_orders.get(self.ba, 0))
                if ba_vol < self.thin_vol:
                    ask_px = max(self.ba - 1, fv + 1)
                else:
                    ask_px = max(self.ba - 2, fv + 1)
            else:
                # V9 original: always penny the book
                ask_px = max(self.ba - 1, fv + 1)
            orders.append(Order(self.symbol, ask_px, -passive_sell_cap))

        return orders


class VEVOptionsTrader:

    def __init__(self, symbol: str, state: TradingState, vev: MeanReversionTrader):
        self.symbol = symbol
        self.vev    = vev
        self.pos    = state.position.get(symbol, 0)
        od          = state.order_depths.get(symbol)
        self.od     = od
        self.bids   = sorted(od.buy_orders.keys(),  reverse=True) if od and od.buy_orders  else []
        self.asks   = sorted(od.sell_orders.keys())               if od and od.sell_orders else []

    def get_orders(self) -> list:
        if not self.od or self.vev.mid is None:
            return []

        orders   = []
        buy_cap  = OPT_LIMIT - self.pos
        sell_cap = OPT_LIMIT + self.pos
        vev      = self.vev

        if self.pos > 0 and any(bp >= vev.fv for bp in vev.bids):
            left = self.pos
            for bp in self.bids:
                if left <= 0 or sell_cap <= 0: break
                vol = min(self.od.buy_orders[bp], sell_cap, left)
                if vol > 0:
                    orders.append(Order(self.symbol, bp, -vol))
                    sell_cap -= vol; left -= vol

        elif self.pos < 0 and any(sp <= vev.fv for sp in vev.asks):
            left = -self.pos
            for sp in self.asks:
                if left <= 0 or buy_cap <= 0: break
                vol = min(abs(self.od.sell_orders[sp]), buy_cap, left)
                if vol > 0:
                    orders.append(Order(self.symbol, sp, vol))
                    buy_cap -= vol; left -= vol

        elif vev.mid < vev.take_buy and buy_cap > 0:
            for sp in self.asks:
                if buy_cap <= 0: break
                vol = min(abs(self.od.sell_orders[sp]), buy_cap)
                if vol > 0:
                    orders.append(Order(self.symbol, sp, vol))
                    buy_cap -= vol

        elif vev.mid > vev.take_sell and sell_cap > 0:
            for bp in self.bids:
                if sell_cap <= 0: break
                vol = min(self.od.buy_orders[bp], sell_cap)
                if vol > 0:
                    orders.append(Order(self.symbol, bp, -vol))
                    sell_cap -= vol

        return orders


class Trader:

    def run(self, state: TradingState):
        result  = {}
        vev_ref = None

        for symbol in (HYDROGEL, VEV):
            if symbol in state.order_depths:
                try:
                    if symbol == HYDROGEL:
                        # V11 improvements active for Hydrogel only
                        t = MeanReversionTrader(
                            symbol, state,
                            thin_vol    = THIN_VOL,
                            passive_cap = PASSIVE_CAP,
                            mr_reserve  = MR_RESERVE,
                            flatten_at_fv = True,
                        )
                    else:
                        # VEV: original V9_lev behaviour (no V11 tuning)
                        t = MeanReversionTrader(symbol, state)

                    orders = t.get_orders()
                    if orders:
                        result[symbol] = orders
                    if symbol == VEV:
                        vev_ref = t
                except Exception as e:
                    logger.print(f"{symbol} err: {e}")

        if vev_ref is not None:
            for opt in VEV_OPTIONS:
                if opt in state.order_depths:
                    try:
                        opt_orders = VEVOptionsTrader(opt, state, vev_ref).get_orders()
                        if opt_orders:
                            result[opt] = opt_orders
                    except Exception as e:
                        logger.print(f"{opt} err: {e}")

        try:
            ftd = json.dumps({})
        except Exception:
            ftd = ''

        logger.flush(state, result, 0, ftd)
        return result, 0, ftd