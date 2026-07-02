"""
v30O — v28O + dynamic MM on basket legs (gated by basket position).

Adds a dynamic MM layer on basket legs (the previously-excluded products):
  • Basket legs MM-eligible with reduced cap (DYN_CAP_BASKET) so the basket
    keeps its full ±max_basket=8 of position headroom.
  • MM dispatch GATED by current basket position: if any basket holds the
    leg this tick, MM yields entirely. Re-quoting against an entered basket
    bleeds the spread back to basket exit cost.
  • MM dispatch uses extend (not overwrite) for DYN products only — keeps
    v28O's lag-vs-MM behavior intact on MICROCHIPs.
  • Asymmetric cap math in _mm_orders provides the "liquidate when over
    cap" behavior automatically — no explicit liquidation logic needed.

User-asked configs that didn't pan out (left here as documentation):
  • PEBBLES sniper extended to all 5 (M, S added). Day 2 PEBBLES_M alone
    went from +15.7k → -0.6k. Sniper at ±10 fights B7 at ±8 via whole-order
    cancellations on basket entries. Reverted.
  • MM on PANEL_1X2 / GS_SOLAR_FLAMES (lonely products). Lost -8.8k and
    -9.6k respectively on day 2 — naive penny-the-book bleeds in those
    illiquid books. Excluded.
  • MM dispatch unconditional extend. Caused -37k on day 4 MICROCHIPs
    because lag overlay's aggressive entries started firing alongside MM,
    creating position whiplash. Reverted to selective extend (DYN only).

────────────── v28O background ──────────────
v28O — v27O (v20O + Layer A multileg) + lead-lag MICROCHIP overlay.

Adds two phase-2 grid-search winners on top of v27O:
  • SLEEP_POD → MICROCHIP   K=200, thr=0.008, size=10, profit_thr=0.004
  • PANEL     → MICROCHIP   K=200, thr=0.008, size=10, profit_thr=0.001

MICROCHIP_RECTANGLE is excluded from the lag follower set — B7 basket holds it
at ±8 and the combined would breach the ±10 limit. Lag trades only the four
remaining MICROCHIPs: CIRCLE, OVAL, SQUARE, TRIANGLE.

DESIGN NOTE — MM-skip gate dropped after testing.
  Initial design disabled v20O default MM on the 4 lag-followed MICROCHIPs
  whenever any lag pair was in-position. This catastrophically failed (-253k
  on day 2 alone). Reason: v23O's lag uplift (+11,722) was measured against
  v8O which doesn't MM these products. On top of v20O, disabling MM forfeits
  ~80k+/day of MM revenue per 4 products — far larger than the lag's gross
  positive contribution.

  Final design: lag and MM coexist on the same products. Both compute
  positions based on `state.position`, both submit orders. The exchange
  matches them naturally. Result on day 4 OOS: +6,521 uplift over v27O,
  with days 2-3 essentially unchanged (MM-dominated, lag fires rarely have
  net effect).

Run order in run():
  1. PEBBLES sniper (XL/L/XS)
  2. B4 + B7 baskets
  3. v20O MM dispatch (no lag skip — MM and lag coexist)
  4. Layer A multileg overlay (UV target)
  5. Lead-lag MICROCHIP overlay (NEW)
"""
import json
import math
from datamodel import Order, ProsperityEncoder, TradingState


class Logger:
    def __init__(self):
        self.logs = ""
        self.max_log_length = 3750
    def print(self, *o, sep=" ", end="\n"):
        self.logs += sep.join(map(str, o)) + end
    def flush(self, state, orders, conv, td):
        base = len(self.to_json([self.compress_state(state, ""), self.compress_orders(orders), conv, "", ""]))
        mx = (self.max_log_length - base) // 3
        print(self.to_json([
            self.compress_state(state, self.truncate(state.traderData, mx)),
            self.compress_orders(orders), conv,
            self.truncate(td, mx), self.truncate(self.logs, mx)]))
        self.logs = ""
    def compress_state(self, state, td):
        return [state.timestamp, td,
            [[l.symbol, l.product, l.denomination] for l in state.listings.values()],
            {s: [od.buy_orders, od.sell_orders] for s, od in state.order_depths.items()},
            [[t.symbol,t.price,t.quantity,t.buyer,t.seller,t.timestamp] for arr in state.own_trades.values() for t in arr],
            [[t.symbol,t.price,t.quantity,t.buyer,t.seller,t.timestamp] for arr in state.market_trades.values() for t in arr],
            state.position, self.compress_observations(state.observations)]
    def compress_observations(self, obs):
        conv = {p: [o.bidPrice, o.askPrice, o.transportFees, o.exportTariff, o.importTariff, o.sugarPrice, o.sunlightIndex]
                for p, o in obs.conversionObservations.items()}
        return [obs.plainValueObservations, conv]
    def compress_orders(self, orders):
        return [[o.symbol, o.price, o.quantity] for arr in orders.values() for o in arr]
    def to_json(self, v):
        return json.dumps(v, cls=ProsperityEncoder, separators=(",", ":"))
    def truncate(self, v, mx):
        lo, hi = 0, min(len(v), mx); out = ""
        while lo <= hi:
            m = (lo + hi) // 2; c = v[:m]
            if len(c) < len(v): c += "..."
            if len(json.dumps(c)) <= mx: out = c; lo = m + 1
            else: hi = m - 1
        return out

logger = Logger()


# ────────────── v20O config (carried forward from v27O) ──────────────
PEBBLES_ALL    = ['PEBBLES_XL', 'PEBBLES_L', 'PEBBLES_M', 'PEBBLES_S', 'PEBBLES_XS']
# Note: tested PEBBLES_TRADE = list(PEBBLES_ALL) per user request — sniper
# at ±10 collides with B7 ±8 hold of M and S, day 2 lost -16k on M alone.
PEBBLES_TRADE  = ['PEBBLES_XL', 'PEBBLES_L', 'PEBBLES_XS']
PEBBLES_TARGET = 50000
PEBBLES_EDGE   = 8

# v30O: dynamic-MM cap on basket legs. Basket holds ±max_basket=8, so cap=2
# leaves the basket its full range and lets MM round-trip the spread when
# the basket is flat (gated below).
DYN_CAP_BASKET = 2

POSITION_LIMIT = 10
EMA_SPAN = 100
VOL_SPAN = 20
Z_MIN    = 0.0
ALPHA_M  = 2 / (EMA_SPAN + 1)
ALPHA_V  = 2 / (VOL_SPAN + 1)

LIMIT = 10

BASKETS = [
    dict(name="B4",
         legs=[(+1, 'GALAXY_SOUNDS_DARK_MATTER'), (+1, 'SLEEP_POD_LAMB_WOOL'),
               (-1, 'SNACKPACK_RASPBERRY'),       (-1, 'SNACKPACK_VANILLA')],
         fv=753.0, delta_in=200, delta_out=0, max_basket=8, layer2_cap=3),
    dict(name="B7",
         legs=[(+1, 'MICROCHIP_RECTANGLE'), (+1, 'PEBBLES_M'), (+1, 'PEBBLES_S'),
               (+1, 'ROBOT_DISHES'), (+1, 'ROBOT_LAUNDRY'), (+1, 'ROBOT_MOPPING'),
               (+1, 'SNACKPACK_STRAWBERRY')],
         fv=69576.0, delta_in=400, delta_out=0, max_basket=8, layer2_cap=3),
]
BASKET_LEGS = {sym for b in BASKETS for _, sym in b['legs']}
# v30O: PEBBLES still skipped (sniper). Basket legs (non-PEBBLES) MM-eligible.
# PANEL_1X2 and GS_SOLAR_FLAMES tested with MM — lost -8.8k and -9.6k day 2,
# kept skipped.
SKIP_MM = set(PEBBLES_ALL) | {'PANEL_1X2', 'GALAXY_SOUNDS_SOLAR_FLAMES'}
DYN_MM_BASKET = BASKET_LEGS - set(PEBBLES_ALL)

ADAPTIVE_MM_PRODUCTS = {
    'TRANSLATOR_SPACE_GRAY','TRANSLATOR_ASTRO_BLACK','TRANSLATOR_ECLIPSE_CHARCOAL',
    'TRANSLATOR_GRAPHITE_MIST','TRANSLATOR_VOID_BLUE',
    'PANEL_2X2','PANEL_1X4','PANEL_4X4',
    'ROBOT_LAUNDRY','MICROCHIP_TRIANGLE',
}
SKIP_PRODUCTS = {'SLEEP_POD_LAMB_WOOL','PANEL_1X2','GALAXY_SOUNDS_SOLAR_FLAMES'}

# ────────────── Layer A multileg config (from v25O) ──────────────
UV_SYMS = ['UV_VISOR_YELLOW','UV_VISOR_AMBER','UV_VISOR_ORANGE','UV_VISOR_RED','UV_VISOR_MAGENTA']
GS_SYMS = ['GALAXY_SOUNDS_DARK_MATTER','GALAXY_SOUNDS_BLACK_HOLES','GALAXY_SOUNDS_PLANETARY_RINGS','GALAXY_SOUNDS_SOLAR_WINDS','GALAXY_SOUNDS_SOLAR_FLAMES']
RB_SYMS = ['ROBOT_VACUUMING','ROBOT_MOPPING','ROBOT_DISHES','ROBOT_LAUNDRY','ROBOT_IRONING']
TR_SYMS = ['TRANSLATOR_SPACE_GRAY','TRANSLATOR_ASTRO_BLACK','TRANSLATOR_ECLIPSE_CHARCOAL','TRANSLATOR_GRAPHITE_MIST','TRANSLATOR_VOID_BLUE']
SP_SYMS = ['SLEEP_POD_SUEDE','SLEEP_POD_LAMB_WOOL','SLEEP_POD_POLYESTER','SLEEP_POD_NYLON','SLEEP_POD_COTTON']

ML_ALPHA   = 4041.2553
ML_BETA_GS = 0.145399
ML_BETA_RB = 0.246752
ML_BETA_TR = 0.139240
ML_BETA_SP = 0.080750
ML_SIGMA   = 83.9686

ML_N_UV = 10
ML_N_GS = 1
ML_N_RB = 2
ML_N_TR = 1
ML_N_SP = 1

ML_K_IN   = 2.0
ML_K_OUT  = 0.5
ML_K_STOP = 99.0

ML_TARGET_PRODUCTS = set(UV_SYMS)

ML_HEDGE_RESERVE = {}
for sym in GS_SYMS: ML_HEDGE_RESERVE[sym] = ML_N_GS
for sym in RB_SYMS: ML_HEDGE_RESERVE[sym] = ML_N_RB
for sym in TR_SYMS: ML_HEDGE_RESERVE[sym] = ML_N_TR
for sym in SP_SYMS: ML_HEDGE_RESERVE[sym] = ML_N_SP

_BASE_MAX_SIZE = {
    'SNACKPACK_CHOCOLATE': 10, 'SNACKPACK_VANILLA': 10, 'SNACKPACK_PISTACHIO': 10,
    'SNACKPACK_STRAWBERRY': 10, 'SNACKPACK_RASPBERRY': 10,
    'UV_VISOR_YELLOW': 10, 'UV_VISOR_ORANGE': 10, 'UV_VISOR_MAGENTA': 10,
    'GALAXY_SOUNDS_DARK_MATTER': 10, 'GALAXY_SOUNDS_BLACK_HOLES': 10,
    'GALAXY_SOUNDS_PLANETARY_RINGS': 10, 'GALAXY_SOUNDS_SOLAR_WINDS': 10,
    'OXYGEN_SHAKE_MORNING_BREATH': 10, 'OXYGEN_SHAKE_EVENING_BREATH': 10,
    'OXYGEN_SHAKE_MINT': 10, 'OXYGEN_SHAKE_CHOCOLATE': 9, 'OXYGEN_SHAKE_GARLIC': 10,
    'MICROCHIP_CIRCLE': 10, 'MICROCHIP_TRIANGLE': 7,
    'ROBOT_VACUUMING': 10, 'ROBOT_MOPPING': 10, 'ROBOT_DISHES': 6,
    'ROBOT_LAUNDRY': 10, 'ROBOT_IRONING': 10,
    'PEBBLES_M': 7, 'PEBBLES_L': 7,
    'TRANSLATOR_SPACE_GRAY': 6, 'TRANSLATOR_ASTRO_BLACK': 6,
    'TRANSLATOR_ECLIPSE_CHARCOAL': 6, 'TRANSLATOR_GRAPHITE_MIST': 6,
    'TRANSLATOR_VOID_BLUE': 6,
    'PANEL_2X2': 10, 'PANEL_1X4': 10, 'PANEL_2X4': 10, 'PANEL_4X4': 10,
    'SLEEP_POD_NYLON': 10, 'SLEEP_POD_COTTON': 10,
    'SLEEP_POD_POLYESTER': 10, 'SLEEP_POD_SUEDE': 10,
}
MAX_SIZE = {sym: max(0, sz - ML_HEDGE_RESERVE.get(sym, 0)) for sym, sz in _BASE_MAX_SIZE.items()}
# v30O: shrink MAX_SIZE for basket legs so MM doesn't overpower the basket.
for _sym in DYN_MM_BASKET: MAX_SIZE[_sym] = DYN_CAP_BASKET

INV_SKEW_K    = 0
IMB_THRESHOLD = 99.0


# ──────────── v28O: lead-lag MICROCHIP overlay config ────────────
# Phase-2 grid-search winners (ROUND_5/grid_search_v23O_phase2.csv).
# RECTANGLE excluded — owned by B7 at ±8, would breach ±10 if lag also held.
GROUPS_FOR_LAG = {
    'SLEEP_POD': SP_SYMS,                                                # full 5 — leader, basket-mid only
    'PANEL':     ['PANEL_1X2','PANEL_2X2','PANEL_1X4','PANEL_2X4','PANEL_4X4'],   # full 5 — leader
    'MICROCHIP': ['MICROCHIP_CIRCLE','MICROCHIP_OVAL','MICROCHIP_SQUARE','MICROCHIP_TRIANGLE'],
}

LAG_PAIRS_V28 = [
    # Phase-2 winners over v8O. Tested four configs ON TOP OF v27O (which has MM
    # running on MICROCHIPs); the longer K=500 K-only configs from phase-3
    # underperform in this context because MM erodes long-held positions:
    #   PANEL K=500 alone:                         +2,307 over v27O
    #   PANEL + SLEEP_POD K=500 (both K-only):     +2,787 over v27O
    #   PANEL K=500 + SLEEP_POD K=200 pthr=0.004:  +2,998 over v27O
    #   PANEL K=200 pthr=0.001 + SLEEP_POD K=200 pthr=0.004:  +6,521 over v27O   ← winner
    # Phase-3 K=500 winners are optimal vs v8O baseline (no MM); shorter K with
    # profit_thr exit captures the move before MM clobbers positions in v27O context.
    {"lead": "SLEEP_POD", "follow": "MICROCHIP", "W": 50, "K": 200, "thr": 0.008, "size": 10, "profit_thr": 0.004},
    {"lead": "PANEL",     "follow": "MICROCHIP", "W": 50, "K": 200, "thr": 0.008, "size": 10, "profit_thr": 0.001},
]

# Symbols that the lag overlay may take positions on. MM is skipped on these
# whenever any lag pair is in-position (`_lag_active=1` from prev tick).
LAG_FOLLOWER_SYMS = set(GROUPS_FOR_LAG['MICROCHIP'])


# ────────────── v20O MM helpers (verbatim from v27O) ──────────────
def _mm_orders(symbol, state, max_size, prev_bb, prev_ba, inv_skew_k, imb_threshold):
    pos = state.position.get(symbol, 0)
    od = state.order_depths.get(symbol)
    bb_now = max(od.buy_orders) if od and od.buy_orders else None
    ba_now = min(od.sell_orders) if od and od.sell_orders else None
    bv = od.buy_orders[bb_now]      if (od and bb_now is not None) else 0
    av = abs(od.sell_orders[ba_now]) if (od and ba_now is not None) else 0
    new_bb = bb_now if bb_now is not None else prev_bb
    new_ba = ba_now if ba_now is not None else prev_ba
    eff_bb = new_bb; eff_ba = new_ba
    if eff_bb is None or eff_ba is None:
        return [], new_bb, new_ba
    if eff_ba - eff_bb < 2:
        return [], new_bb, new_ba
    if bb_now is not None: bid_quote = bb_now + 1; bid_can_skew = True
    else: bid_quote = prev_bb; bid_can_skew = False
    if ba_now is not None: ask_quote = ba_now - 1; ask_can_skew = True
    else: ask_quote = prev_ba; ask_can_skew = False
    if inv_skew_k > 0 and pos != 0:
        mag = min(2, abs(pos) // inv_skew_k)
        shift = -mag if pos > 0 else mag
        if bid_can_skew: bid_quote += shift
        if ask_can_skew: ask_quote += shift
    if imb_threshold <= 1.0:
        tot = bv + av
        if tot > 0:
            imb = (bv - av) / tot
            if imb >  imb_threshold:
                if bid_can_skew: bid_quote += 1
                if ask_can_skew: ask_quote += 1
            elif imb < -imb_threshold:
                if bid_can_skew: bid_quote -= 1
                if ask_can_skew: ask_quote -= 1
    bid_quote = min(bid_quote, eff_ba - 1)
    ask_quote = max(ask_quote, eff_bb + 1)
    if bb_now is None: bid_quote = min(bid_quote, prev_bb)
    if ba_now is None: ask_quote = max(ask_quote, prev_ba)
    if bid_quote >= ask_quote:
        return [], new_bb, new_ba
    buy_cap  = max(0, min(max_size - pos, max_size))
    sell_cap = max(0, min(max_size + pos, max_size))
    orders = []
    if buy_cap > 0:  orders.append(Order(symbol, bid_quote,  buy_cap))
    if sell_cap > 0: orders.append(Order(symbol, ask_quote, -sell_cap))
    return orders, new_bb, new_ba


class AdaptiveMMTrader:
    def __init__(self, symbol, state, max_size=LIMIT):
        self.symbol = symbol
        self.pos = state.position.get(symbol, 0)
        od = state.order_depths.get(symbol)
        self.bb = max(od.buy_orders) if od and od.buy_orders else None
        self.ba = min(od.sell_orders) if od and od.sell_orders else None
        self.max_size = max_size
    def get_orders(self):
        if self.bb is None or self.ba is None: return []
        spread = self.ba - self.bb
        if spread < 2: return []
        size = max(2, min(spread - 1, self.max_size))
        buy_cap  = max(0, min(size - self.pos, size))
        sell_cap = max(0, min(size + self.pos, size))
        orders = []
        if buy_cap > 0:  orders.append(Order(self.symbol, self.bb + 1,  buy_cap))
        if sell_cap > 0: orders.append(Order(self.symbol, self.ba - 1, -sell_cap))
        return orders


# ────────────── BasketTrader (verbatim from v20O / v27O) ──────────────
class BasketTrader:
    def __init__(self, name, state, legs, fv, delta_in, delta_out, max_basket, layer2_cap):
        self.name = name; self.legs = legs; self.fv = fv
        self.delta_in = delta_in; self.delta_out = delta_out
        self.max_basket = max_basket; self.layer2_cap = layer2_cap
        self.signs = {sym: sgn for sgn, sym in legs}
        self.pos = {sym: state.position.get(sym, 0) for _, sym in legs}
        self.bids = {}; self.asks = {}; self.bb = {}; self.ba = {}; self.mid = {}
        ok = True
        for _, sym in legs:
            od = state.order_depths.get(sym)
            if od and od.buy_orders and od.sell_orders:
                self.bb[sym] = max(od.buy_orders)
                self.ba[sym] = min(od.sell_orders)
                self.mid[sym] = (self.bb[sym] + self.ba[sym]) / 2.0
                self.bids[sym] = sorted(od.buy_orders.items(), reverse=True)
                self.asks[sym] = sorted((p, abs(v)) for p, v in od.sell_orders.items())
            else: ok = False
        self.ok = ok
        self.B = sum(self.signs[sym] * self.mid[sym] for _, sym in legs) if ok else None
        signed = [self.signs[sym] * self.pos[sym] for _, sym in legs]
        if all(s >= 0 for s in signed): self.basket_pos = min(signed)
        elif all(s <= 0 for s in signed): self.basket_pos = max(signed)
        else: self.basket_pos = 0
        self.orders = {sym: [] for _, sym in legs}
        self._pos_after = dict(self.pos)
    def _cap_long(self):
        cap = self.max_basket - self.basket_pos
        if cap <= 0: return 0
        for sgn, sym in self.legs:
            if sgn > 0: cap = min(cap, LIMIT - self._pos_after[sym])
            else:       cap = min(cap, LIMIT + self._pos_after[sym])
        return max(0, cap)
    def _cap_short(self):
        cap = self.max_basket + self.basket_pos
        if cap <= 0: return 0
        for sgn, sym in self.legs:
            if sgn > 0: cap = min(cap, LIMIT + self._pos_after[sym])
            else:       cap = min(cap, LIMIT - self._pos_after[sym])
        return max(0, cap)
    def _take(self, n_units, direction):
        if n_units <= 0: return 0
        achievable = n_units
        for sgn, sym in self.legs:
            leg_dir = direction * sgn
            book = self.asks[sym] if leg_dir > 0 else self.bids[sym]
            avail = sum(v for _, v in book)
            achievable = min(achievable, avail)
        if achievable <= 0: return 0
        for sgn, sym in self.legs:
            leg_dir = direction * sgn
            book = self.asks[sym] if leg_dir > 0 else self.bids[sym]
            left = achievable
            for px, vol in book:
                if left <= 0: break
                fill = min(vol, left)
                qty = fill if leg_dir > 0 else -fill
                self.orders[sym].append(Order(sym, int(px), int(qty)))
                self._pos_after[sym] += qty
                left -= fill
        return achievable
    def get_orders(self):
        if not self.ok: return self.orders
        fv = self.fv; traded_l1 = 0
        if self.basket_pos > 0 and self.B >= fv - self.delta_out:
            n = min(self.basket_pos, self._cap_short()); traded_l1 = self._take(n, -1)
        elif self.basket_pos < 0 and self.B <= fv + self.delta_out:
            n = min(-self.basket_pos, self._cap_long()); traded_l1 = self._take(n, +1)
        if traded_l1 == 0:
            if self.B < fv - self.delta_in:
                n = min(self.layer2_cap, self._cap_long()); self._take(n, +1)
            elif self.B > fv + self.delta_in:
                n = min(self.layer2_cap, self._cap_short()); self._take(n, -1)
        return self.orders


class Trader:
    # ── PEBBLES sniper (verbatim from v27O) ──
    def _run_pebbles_sniper(self, state, tick, past_state, current_state, result):
        current_mids = {}
        for sym in PEBBLES_ALL:
            if sym not in state.order_depths: continue
            od = state.order_depths[sym]
            best_bid = None; best_ask = None
            used_past_bid = False; used_past_ask = False
            if od.buy_orders: best_bid = max(od.buy_orders.keys())
            elif sym in past_state and "bb" in past_state[sym]:
                best_bid = past_state[sym]["bb"]; used_past_bid = True
            if od.sell_orders: best_ask = min(od.sell_orders.keys())
            elif sym in past_state and "ba" in past_state[sym]:
                best_ask = past_state[sym]["ba"]; used_past_ask = True
            if best_bid is None or best_ask is None: continue
            mid = (best_bid + best_ask) / 2
            current_mids[sym] = mid
            bid_wall = min(od.buy_orders.keys()) if od.buy_orders else best_bid
            ask_wall = max(od.sell_orders.keys()) if od.sell_orders else best_ask
            wall_mid = (bid_wall + ask_wall) / 2
            prev = past_state.get(sym, {})
            old_ema = prev.get("ema", wall_mid); old_vol = prev.get("vol", 0.0)
            new_ema = ALPHA_M * wall_mid + (1 - ALPHA_M) * old_ema
            new_vol = ALPHA_V * abs(wall_mid - new_ema) + (1 - ALPHA_V) * old_vol
            current_state[sym] = {"bb": best_bid, "ba": best_ask, "mid": mid, "wm": wall_mid,
                                  "ema": new_ema, "vol": new_vol,
                                  "upb": used_past_bid, "upa": used_past_ask}
        if len(current_mids) != len(PEBBLES_ALL): return
        sum_mids = sum(current_mids.values())
        diff_sum = PEBBLES_TARGET - sum_mids
        entered = set()
        if tick >= VOL_SPAN:
            z = {sym: (current_state[sym]["wm"] - current_state[sym]["ema"]) /
                      max(current_state[sym]["vol"], 1.0)
                 for sym in PEBBLES_TRADE if sym in current_state}
            if z:
                if diff_sum > 0:
                    target_sym = min(z, key=z.get)
                    s = current_state[target_sym]
                    hs = (s["ba"] - s["bb"]) / 2.0
                    if diff_sum > hs + PEBBLES_EDGE and abs(z[target_sym]) >= Z_MIN:
                        pos = state.position.get(target_sym, 0)
                        if pos < POSITION_LIMIT:
                            result.setdefault(target_sym, []).append(
                                Order(target_sym, s["ba"], POSITION_LIMIT - pos))
                            entered.add(target_sym)
                elif diff_sum < 0:
                    target_sym = max(z, key=z.get)
                    s = current_state[target_sym]
                    hs = (s["ba"] - s["bb"]) / 2.0
                    if -diff_sum > hs + PEBBLES_EDGE and abs(z[target_sym]) >= Z_MIN:
                        pos = state.position.get(target_sym, 0)
                        if pos > -POSITION_LIMIT:
                            result.setdefault(target_sym, []).append(
                                Order(target_sym, s["bb"], -POSITION_LIMIT - pos))
                            entered.add(target_sym)
        for sym in PEBBLES_TRADE:
            if sym not in current_state: continue
            pos = state.position.get(sym, 0)
            if pos == 0 or sym in entered: continue
            s = current_state[sym]
            fair_mid = s["mid"] + diff_sum
            if pos > 0:
                tsp = math.ceil(fair_mid)
                sp = max(tsp, s["ba"] - 1)
                if s["upa"]: sp = max(tsp, s["ba"])
                result.setdefault(sym, []).append(Order(sym, sp, -pos))
            else:
                tbp = math.floor(fair_mid)
                bp = min(tbp, s["bb"] + 1)
                if s["upb"]: bp = min(tbp, s["bb"])
                result.setdefault(sym, []).append(Order(sym, bp, -pos))

    # ── Layer A multileg (target = UV) ──
    def _basket_mid(self, syms, state):
        mids = []
        for sym in syms:
            od = state.order_depths.get(sym)
            if od is None or not od.buy_orders or not od.sell_orders:
                return None
            mids.append((max(od.buy_orders.keys()) + min(od.sell_orders.keys())) / 2.0)
        return sum(mids) / len(mids)

    def _run_multileg(self, state, past_state, current_state, result):
        uv = self._basket_mid(UV_SYMS, state)
        gs = self._basket_mid(GS_SYMS, state)
        rb = self._basket_mid(RB_SYMS, state)
        tr = self._basket_mid(TR_SYMS, state)
        sp = self._basket_mid(SP_SYMS, state)
        if None in (uv, gs, rb, tr, sp):
            return
        spread = uv - ML_ALPHA - ML_BETA_GS*gs - ML_BETA_RB*rb \
                                - ML_BETA_TR*tr - ML_BETA_SP*sp
        z = spread / ML_SIGMA
        prev_pp = past_state.get('ml_A', 0)
        new_pp = prev_pp
        if prev_pp == 0:
            if   z < -ML_K_IN: new_pp =  1
            elif z >  ML_K_IN: new_pp = -1
        else:
            target_hit = abs(z) < ML_K_OUT
            stop_hit = (prev_pp == 1 and z < -ML_K_STOP) or (prev_pp == -1 and z > ML_K_STOP)
            if target_hit or stop_hit:
                new_pp = 0
        current_state['ml_A'] = new_pp

        targets_uv = new_pp * ML_N_UV
        targets_gs = -new_pp * ML_N_GS
        targets_rb = -new_pp * ML_N_RB
        targets_tr = -new_pp * ML_N_TR
        targets_sp = -new_pp * ML_N_SP

        for sym in UV_SYMS:
            cur = state.position.get(sym, 0)
            qty = targets_uv - cur
            if qty == 0: continue
            od = state.order_depths.get(sym)
            if od is None: continue
            if qty > 0:
                if not od.sell_orders: continue
                px = min(od.sell_orders.keys())
            else:
                if not od.buy_orders: continue
                px = max(od.buy_orders.keys())
            result.setdefault(sym, []).append(Order(sym, px, qty))

        for sym, q in [(s, targets_gs) for s in GS_SYMS] + \
                      [(s, targets_rb) for s in RB_SYMS] + \
                      [(s, targets_tr) for s in TR_SYMS] + \
                      [(s, targets_sp) for s in SP_SYMS]:
            if sym in SKIP_PRODUCTS: continue
            if sym in BASKET_LEGS:   continue
            cur = state.position.get(sym, 0)
            prev_layer_q = past_state.get('ml_A_q', {}).get(sym, 0)
            delta = q - prev_layer_q
            if delta == 0: continue
            od = state.order_depths.get(sym)
            if od is None: continue
            if delta > 0:
                if not od.sell_orders: continue
                px = min(od.sell_orders.keys())
            else:
                if not od.buy_orders: continue
                px = max(od.buy_orders.keys())
            result.setdefault(sym, []).append(Order(sym, px, delta))
        current_state['ml_A_q'] = {
            **{s: targets_gs for s in GS_SYMS},
            **{s: targets_rb for s in RB_SYMS},
            **{s: targets_tr for s in TR_SYMS},
            **{s: targets_sp for s in SP_SYMS},
        }

    # ── Lead-lag MICROCHIP overlay (NEW in v28O — ported from trader_v23O.py) ──
    def _group_mean_mid_lag(self, group_name, state):
        """Mean of mid prices across all listed products in GROUPS_FOR_LAG[group_name],
        or None if any product has empty book."""
        mids = []
        for sym in GROUPS_FOR_LAG[group_name]:
            od = state.order_depths.get(sym)
            if od is None or not od.buy_orders or not od.sell_orders:
                return None
            mids.append((max(od.buy_orders.keys()) + min(od.sell_orders.keys())) / 2.0)
        return sum(mids) / len(mids)

    def _run_lagged_block(self, state, tick, past_state, current_state, result):
        if not LAG_PAIRS_V28:
            current_state['_lag_active'] = 0
            return

        needed_leads = {p["lead"] for p in LAG_PAIRS_V28}
        max_W = max(p["W"] for p in LAG_PAIRS_V28)

        new_buffers = {}
        for lead in needed_leads:
            mean_mid = self._group_mean_mid_lag(lead, state)
            buf_key = f"_lag_{lead}"
            prev = past_state.get(buf_key, [])
            if mean_mid is None:
                if prev:
                    new_buffers[lead] = prev[-(max_W + 1):]
                continue
            new_buf = list(prev) + [int(round(mean_mid * 10))]
            new_buf = new_buf[-(max_W + 1):]
            new_buffers[lead] = new_buf
        for lead, buf in new_buffers.items():
            current_state[f"_lag_{lead}"] = buf

        owned_by_pair = {}
        any_active = 0

        for idx, pair in enumerate(LAG_PAIRS_V28):
            W = pair["W"]; K = pair["K"]; thr = pair["thr"]
            size = pair["size"]; lead = pair["lead"]; follow = pair["follow"]
            profit_thr = pair["profit_thr"]

            buf = new_buffers.get(lead)
            if buf is None or len(buf) < W + 1:
                pkey = f"_lag_p{idx}"
                if pkey in past_state:
                    current_state[pkey] = past_state[pkey]
                    if past_state[pkey].get("d", 0) != 0:
                        any_active = 1
                continue

            old = buf[-(W + 1)] / 10.0
            new = buf[-1] / 10.0
            if old <= 0 or new <= 0:
                continue
            cumret = math.log(new / old)

            pkey = f"_lag_p{idx}"
            pstate = past_state.get(pkey, {"d": 0, "e": -1, "p": 0})
            pos_dir = pstate.get("d", 0)
            entry_tick = pstate.get("e", -1)
            entry_price = pstate.get("p", 0) / 10.0

            follow_now = self._group_mean_mid_lag(follow, state)

            target_dir = pos_dir
            new_entry_tick = entry_tick
            new_entry_price = entry_price

            if pos_dir != 0:
                held = tick - entry_tick
                if held >= K:
                    target_dir = 0
                elif (profit_thr is not None
                      and follow_now is not None
                      and entry_price > 0):
                    move = math.log(follow_now / entry_price)
                    if pos_dir == 1 and move >= profit_thr:
                        target_dir = 0
                    elif pos_dir == -1 and -move >= profit_thr:
                        target_dir = 0
            elif pos_dir == 0 and follow_now is not None:
                if cumret > thr:
                    target_dir = 1
                    new_entry_tick = tick
                    new_entry_price = follow_now
                elif cumret < -thr:
                    target_dir = -1
                    new_entry_tick = tick
                    new_entry_price = follow_now

            current_state[pkey] = {
                "d": target_dir,
                "e": new_entry_tick,
                "p": int(round(new_entry_price * 10)),
            }
            if target_dir != 0:
                any_active = 1

            for sym in GROUPS_FOR_LAG[follow]:
                if sym in owned_by_pair:
                    continue
                cur_pos = state.position.get(sym, 0)
                target_pos = target_dir * size
                target_pos = max(-POSITION_LIMIT, min(POSITION_LIMIT, target_pos))
                qty = target_pos - cur_pos
                if qty == 0:
                    continue
                od = state.order_depths.get(sym)
                if od is None:
                    continue
                if qty > 0:
                    if not od.sell_orders: continue
                    px = min(od.sell_orders.keys())
                else:
                    if not od.buy_orders: continue
                    px = max(od.buy_orders.keys())
                result.setdefault(sym, []).append(Order(sym, px, qty))
                owned_by_pair[sym] = (idx, target_pos)

        current_state['_lag_active'] = any_active

    # ── orchestrator ──
    def run(self, state: TradingState):
        result = {}
        tick = state.timestamp // 100
        past_state = {}
        if state.traderData:
            try: past_state = json.loads(state.traderData)
            except: pass
        current_state = {}

        # 1. Lead-lag MICROCHIP overlay FIRST — concurrent with MM (no skip).
        try: self._run_lagged_block(state, tick, past_state, current_state, result)
        except Exception as e: logger.print(f"lag err: {e}")

        # 2. PEBBLES sniper on XS/L/XL
        try: self._run_pebbles_sniper(state, tick, past_state, current_state, result)
        except Exception as e: logger.print(f"sniper err: {e}")

        # 3. Basket traders B4 and B7. v30O: also collect per-tick set of legs
        # held by an active basket so dynamic MM can yield on those products.
        active_basket_legs = set()
        for cfg in BASKETS:
            try:
                bt = BasketTrader(cfg['name'], state, cfg['legs'],
                                  cfg['fv'], cfg['delta_in'], cfg['delta_out'],
                                  cfg['max_basket'], cfg['layer2_cap'])
                for sym, orders in bt.get_orders().items():
                    if orders: result.setdefault(sym, []).extend(orders)
                if bt.basket_pos != 0:
                    for _, sym in cfg['legs']:
                        active_basket_legs.add(sym)
            except Exception as e: logger.print(f"basket {cfg['name']} err: {e}")

        # 4. MM dispatch.
        # v30O: (a) yield on basket legs when basket is holding (active_basket_legs);
        # (b) for DYN basket-leg products use extend so basket orders survive;
        # (c) keep overwrite for everything else (preserves v28O lag-vs-MM behavior
        # — extend there causes MICROCHIP whiplash, -37k day 4).
        prev_mm = past_state.get("_mm", {})
        new_mm = {}
        for sym in state.order_depths:
            if sym in SKIP_MM: continue
            if sym in SKIP_PRODUCTS: continue
            if sym in ML_TARGET_PRODUCTS: continue       # UV owned by Layer A
            if sym in active_basket_legs: continue       # basket owns this leg right now
            max_sz = MAX_SIZE.get(sym, LIMIT)
            is_dyn = sym in DYN_MM_BASKET
            try:
                if sym in ADAPTIVE_MM_PRODUCTS:
                    orders = AdaptiveMMTrader(sym, state, max_sz).get_orders()
                    if orders:
                        if is_dyn: result.setdefault(sym, []).extend(orders)
                        else:      result[sym] = orders
                else:
                    prev_bb, prev_ba = (prev_mm.get(sym) or [None, None])
                    orders, nb, na = _mm_orders(
                        sym, state, max_sz, prev_bb, prev_ba,
                        INV_SKEW_K, IMB_THRESHOLD)
                    if orders:
                        if is_dyn: result.setdefault(sym, []).extend(orders)
                        else:      result[sym] = orders
                    if nb is not None or na is not None:
                        new_mm[sym] = [nb, na]
            except Exception as e: logger.print(f"{sym} err: {e}")
        current_state["_mm"] = new_mm

        # 5. Layer A multileg overlay (UV + small hedge deltas)
        try: self._run_multileg(state, past_state, current_state, result)
        except Exception as e: logger.print(f"multileg err: {e}")

        next_state = json.dumps(current_state)
        logger.flush(state, result, 0, next_state)
        return result, 0, next_state