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

# ── HYDROGEL config (V12_main) ────────────────────────────────────────────────
HGP_FV          = 10000
HGP_LIMIT       = 200
HGP_BUY_DELTA   = 22    # take_buy  = FV - 22 = 9978
HGP_SELL_DELTA  = 22    # take_sell = FV + 22 = 10022
HGP_MM_THRESH   = 25    # near-FV zone: |mid - FV| < 25
HGP_MM_CAP      = 15    # max units per side in symmetric MM mode
HGP_LAYER2_CAP  = 10    # max taker units per tick
HGP_SAFETY_PTS  = 15    # safety exit threshold

# ── VEV config ────────────────────────────────────────────────────────────────
CONFIGS = {
    VEV: dict(fv=5250, limit=200, buy_delta=22, sell_delta=22, unwind_long=12, unwind_short=12),
}

OPT_LIMIT = 300
VEV_OPEN_REGIME_THRESHOLD = 5250

# High-open regime symmetric params — patched by grid-search
VEV_HI_DELTA  = 22   # buy_delta == sell_delta for high-open
VEV_HI_UNWIND = 12   # unwind_long == unwind_short for high-open

# state.market_trades is recent tape, not current-book clairvoyance. Keep this
# tiny and robust: Mark 55 was followable; Mark 14 was better faded.
VEV_TAPE_WEIGHTS = {'Mark 55': 1.0, 'Mark 14': -1.0}
VEV_TAPE_SCALE = 40
VEV_TAPE_CAP = 5


class HydrogelTrader:
    """V12_main's 3-regime hybrid MM/MR logic for HYDROGEL_PACK."""

    def __init__(self, state: TradingState):
        self.pos  = state.position.get(HYDROGEL, 0)
        od        = state.order_depths.get(HYDROGEL)
        self.od   = od
        self.bids = sorted(od.buy_orders.keys(),  reverse=True) if od and od.buy_orders  else []
        self.asks = sorted(od.sell_orders.keys())               if od and od.sell_orders else []
        self.bb   = self.bids[0] if self.bids else None
        self.ba   = self.asks[0] if self.asks else None
        self.mid  = (self.bb + self.ba) / 2.0 if (self.bb and self.ba) else None

    def _safety_breached(self) -> bool:
        if self.mid is None or self.pos == 0:
            return False
        if self.pos > 0 and self.mid < HGP_FV - HGP_SAFETY_PTS:
            return True
        if self.pos < 0 and self.mid > HGP_FV + HGP_SAFETY_PTS:
            return True
        return False

    def get_orders(self) -> list:
        if self.mid is None or not self.od:
            return []

        orders   = []
        buy_cap  = HGP_LIMIT - self.pos
        sell_cap = HGP_LIMIT + self.pos
        fv       = HGP_FV
        take_buy  = fv - HGP_BUY_DELTA
        take_sell = fv + HGP_SELL_DELTA

        dist    = abs(self.mid - fv)
        near_fv = dist < HGP_MM_THRESH

        # ── Layer 1: Unwind ───────────────────────────────────────────────────
        if self.pos > 0:
            left = self.pos
            for bp in self.bids:
                if bp < fv - 1 or left <= 0 or sell_cap <= 0:
                    break
                vol = min(self.od.buy_orders[bp], left, sell_cap)
                if vol > 0:
                    orders.append(Order(HYDROGEL, bp, -vol))
                    sell_cap -= vol; left -= vol

        elif self.pos < 0:
            left = -self.pos
            for sp in self.asks:
                if sp > fv or left <= 0 or buy_cap <= 0:
                    break
                vol = min(abs(self.od.sell_orders[sp]), left, buy_cap)
                if vol > 0:
                    orders.append(Order(HYDROGEL, sp, vol))
                    buy_cap -= vol; left -= vol

        # ── Layer 2: MR taker (only when dislocated) ─────────────────────────
        if not near_fv:
            l2_buy  = HGP_LAYER2_CAP
            l2_sell = HGP_LAYER2_CAP

            if self.mid < take_buy and buy_cap > 0:
                for sp in self.asks:
                    if sp >= fv or buy_cap <= 0 or l2_buy <= 0:
                        break
                    vol = min(abs(self.od.sell_orders[sp]), buy_cap, l2_buy)
                    if vol > 0:
                        orders.append(Order(HYDROGEL, sp, vol))
                        buy_cap -= vol; l2_buy -= vol

            elif self.mid > take_sell and sell_cap > 0:
                for bp in self.bids:
                    if bp <= fv or sell_cap <= 0 or l2_sell <= 0:
                        break
                    vol = min(self.od.buy_orders[bp], sell_cap, l2_sell)
                    if vol > 0:
                        orders.append(Order(HYDROGEL, bp, -vol))
                        sell_cap -= vol; l2_sell -= vol

        # ── Layer 3: Passive quote ────────────────────────────────────────────
        if near_fv:
            mm_buy  = min(buy_cap,  HGP_MM_CAP)
            mm_sell = min(sell_cap, HGP_MM_CAP)
            if mm_buy > 0 and self.bb is not None:
                bid_px = min(self.bb + 1, fv - 1)
                if bid_px >= 1:
                    orders.append(Order(HYDROGEL, bid_px, mm_buy))
            if mm_sell > 0 and self.ba is not None:
                ask_px = max(self.ba - 1, fv + 1)
                orders.append(Order(HYDROGEL, ask_px, -mm_sell))
        else:
            if self.mid <= fv and buy_cap > 0 and self.bb is not None:
                bid_px = min(self.bb + 1, fv - 1)
                if bid_px >= 1:
                    orders.append(Order(HYDROGEL, bid_px, buy_cap))
            elif self.mid >= fv and sell_cap > 0 and self.ba is not None:
                ask_px = max(self.ba - 1, fv + 1)
                orders.append(Order(HYDROGEL, ask_px, -sell_cap))

        return orders


class MeanReversionTrader:
    """Three-layer mean-reversion market maker for VEV with a small tape bias."""

    def __init__(self, symbol: str, state: TradingState, vev_mode: str = ''):
        cfg = CONFIGS[symbol]
        self.symbol      = symbol
        self.fv          = cfg['fv']
        self.limit       = cfg['limit']
        self.take_buy    = cfg['fv'] - cfg['buy_delta']
        self.take_sell   = cfg['fv'] + cfg['sell_delta']
        self.unwind_hi   = cfg['fv'] + cfg['unwind_long']
        self.unwind_lo   = cfg['fv'] - cfg['unwind_short']

        self.pos  = state.position.get(symbol, 0)
        od        = state.order_depths.get(symbol)
        self.od   = od
        self.bids = sorted(od.buy_orders.keys(),  reverse=True) if od and od.buy_orders  else []
        self.asks = sorted(od.sell_orders.keys())               if od and od.sell_orders else []
        self.bb   = self.bids[0] if self.bids else None
        self.ba   = self.asks[0] if self.asks else None
        self.mid  = (self.bb + self.ba) / 2.0 if (self.bb and self.ba) else None

        if symbol == VEV and vev_mode == 'high_open':
            self.take_buy  = self.fv - VEV_HI_DELTA
            self.take_sell = self.fv + VEV_HI_DELTA
            self.unwind_hi = self.fv + VEV_HI_UNWIND
            self.unwind_lo = self.fv - VEV_HI_UNWIND

        if symbol == VEV:
            tape_signal = 0.0
            for trade in state.market_trades.get(VEV, []):
                tape_signal += VEV_TAPE_WEIGHTS.get(trade.buyer, 0.0) * trade.quantity
                tape_signal -= VEV_TAPE_WEIGHTS.get(trade.seller, 0.0) * trade.quantity
            tape_adj = max(-VEV_TAPE_CAP, min(VEV_TAPE_CAP, tape_signal / VEV_TAPE_SCALE))
            self.take_buy += tape_adj
            self.take_sell += tape_adj

    def get_orders(self) -> list:
        if self.mid is None or not self.od:
            return []

        orders   = []
        buy_cap  = self.limit - self.pos
        sell_cap = self.limit + self.pos
        fv       = self.fv

        # ── 1. UNWIND ────────────────────────────────────────────────────────
        if self.pos > 0:
            unwind_left = self.pos
            for bp in self.bids:
                if bp < self.unwind_hi or unwind_left <= 0 or sell_cap <= 0:
                    break
                vol = min(self.od.buy_orders[bp], unwind_left, sell_cap)
                if vol > 0:
                    orders.append(Order(self.symbol, bp, -vol))
                    sell_cap    -= vol
                    unwind_left -= vol

        elif self.pos < 0:
            unwind_left = -self.pos
            for sp in self.asks:
                if sp > self.unwind_lo or unwind_left <= 0 or buy_cap <= 0:
                    break
                vol = min(abs(self.od.sell_orders[sp]), unwind_left, buy_cap)
                if vol > 0:
                    orders.append(Order(self.symbol, sp, vol))
                    buy_cap     -= vol
                    unwind_left -= vol

        # ── 2. TAKER ─────────────────────────────────────────────────────────
        if self.mid < self.take_buy and buy_cap > 0:
            for sp in self.asks:
                if sp >= fv or buy_cap <= 0:
                    break
                vol = min(abs(self.od.sell_orders[sp]), buy_cap)
                if vol > 0:
                    orders.append(Order(self.symbol, sp, vol))
                    buy_cap -= vol

        elif self.mid > self.take_sell and sell_cap > 0:
            for bp in self.bids:
                if bp <= fv or sell_cap <= 0:
                    break
                vol = min(self.od.buy_orders[bp], sell_cap)
                if vol > 0:
                    orders.append(Order(self.symbol, bp, -vol))
                    sell_cap -= vol

        # ── 3. PASSIVE MM ────────────────────────────────────────────────────
        if self.mid <= fv and buy_cap > 0 and self.bb is not None:
            bid_px = min(self.bb + 1, fv - 1)
            if bid_px >= 1:
                orders.append(Order(self.symbol, bid_px, buy_cap))

        elif self.mid >= fv and sell_cap > 0 and self.ba is not None:
            ask_px = max(self.ba - 1, fv + 1)
            orders.append(Order(self.symbol, ask_px, -sell_cap))

        return orders


class VEVOptionsTrader:
    """V7's taker-only directional options trader mirroring VEV signals."""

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

        # ── 1. UNWIND ────────────────────────────────────────────────────────
        if self.pos > 0 and any(bp >= vev.unwind_hi for bp in vev.bids):
            unwind_left = self.pos
            for bp in self.bids:
                if unwind_left <= 0 or sell_cap <= 0:
                    break
                vol = min(self.od.buy_orders[bp], unwind_left, sell_cap)
                if vol > 0:
                    orders.append(Order(self.symbol, bp, -vol))
                    sell_cap    -= vol
                    unwind_left -= vol

        elif self.pos < 0 and any(sp <= vev.unwind_lo for sp in vev.asks):
            unwind_left = -self.pos
            for sp in self.asks:
                if unwind_left <= 0 or buy_cap <= 0:
                    break
                vol = min(abs(self.od.sell_orders[sp]), unwind_left, buy_cap)
                if vol > 0:
                    orders.append(Order(self.symbol, sp, vol))
                    buy_cap     -= vol
                    unwind_left -= vol

        # ── 2. TAKER ─────────────────────────────────────────────────────────
        elif vev.mid < vev.take_buy and buy_cap > 0:
            for sp in self.asks:
                if buy_cap <= 0:
                    break
                vol = min(abs(self.od.sell_orders[sp]), buy_cap)
                if vol > 0:
                    orders.append(Order(self.symbol, sp, vol))
                    buy_cap -= vol

        elif vev.mid > vev.take_sell and sell_cap > 0:
            for bp in self.bids:
                if sell_cap <= 0:
                    break
                vol = min(self.od.buy_orders[bp], sell_cap)
                if vol > 0:
                    orders.append(Order(self.symbol, bp, -vol))
                    sell_cap -= vol

        return orders


class Trader:

    def run(self, state: TradingState):
        result  = {}
        vev_ref = None
        try:
            memory = json.loads(state.traderData) if state.traderData else {}
        except Exception:
            memory = {}

        vev_mode = memory.get('vev_open_mode', '')
        if not vev_mode and VEV in state.order_depths:
            od = state.order_depths.get(VEV)
            if od and od.buy_orders and od.sell_orders:
                bb = max(od.buy_orders)
                ba = min(od.sell_orders)
                open_mid = (bb + ba) / 2.0
                vev_mode = 'low_open' if open_mid < VEV_OPEN_REGIME_THRESHOLD else 'high_open'
                memory['vev_open_mode'] = vev_mode

        # ── HYDROGEL: V12_main logic ─────────────────────────────────────────
        if HYDROGEL in state.order_depths:
            try:
                t = HydrogelTrader(state)
                orders = t.get_orders()
                if orders:
                    result[HYDROGEL] = orders
            except Exception as e:
                logger.print(f"{HYDROGEL} err: {e}")

        # ── VEV: V7 logic ────────────────────────────────────────────────────
        if VEV in state.order_depths:
            try:
                t = MeanReversionTrader(VEV, state, vev_mode)
                orders = t.get_orders()
                if orders:
                    result[VEV] = orders
                vev_ref = t
            except Exception as e:
                logger.print(f"{VEV} err: {e}")

        # ── VEV Options: V7 logic ────────────────────────────────────────────
        if vev_ref is not None:
            for opt in sorted(s for s in state.order_depths if s.startswith('VEV_') and s != VEV and s not in ('VEV_6000', 'VEV_6500')):
                try:
                    opt_orders = VEVOptionsTrader(opt, state, vev_ref).get_orders()
                    if opt_orders:
                        result[opt] = opt_orders
                except Exception as e:
                    logger.print(f"{opt} err: {e}")

        try:
            ftd = json.dumps(memory)
        except:
            ftd = ''

        logger.flush(state, result, 0, ftd)
        return result, 0, ftd