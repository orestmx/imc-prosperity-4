import string
import json
import math
from typing import Any, List

from datamodel import Listing, Observation, Order, OrderDepth, ProsperityEncoder, Symbol, Trade, TradingState


class Logger:
    def __init__(self) -> None:
        self.logs = ""
        self.max_log_length = 3750

    def print(self, *objects: Any, sep: str = " ", end: str = "\n") -> None:
        self.logs += sep.join(map(str, objects)) + end

    def flush(self, state: TradingState, orders: dict[Symbol, list[Order]], conversions: int, trader_data: str) -> None:
        base_length = len(
            self.to_json(
                [
                    self.compress_state(state, ""),
                    self.compress_orders(orders),
                    conversions,
                    "",
                    "",
                ]
            )
        )

        # We truncate state.traderData, trader_data, and self.logs to the same max. length to fit the log limit
        max_item_length = (self.max_log_length - base_length) // 3

        print(
            self.to_json(
                [
                    self.compress_state(state, self.truncate(state.traderData, max_item_length)),
                    self.compress_orders(orders),
                    conversions,
                    self.truncate(trader_data, max_item_length),
                    self.truncate(self.logs, max_item_length),
                ]
            )
        )

        self.logs = ""

    def compress_state(self, state: TradingState, trader_data: str) -> list[Any]:
        return [
            state.timestamp,
            trader_data,
            self.compress_listings(state.listings),
            self.compress_order_depths(state.order_depths),
            self.compress_trades(state.own_trades),
            self.compress_trades(state.market_trades),
            state.position,
            self.compress_observations(state.observations),
        ]

    def compress_listings(self, listings: dict[Symbol, Listing]) -> list[list[Any]]:
        compressed = []
        for listing in listings.values():
            compressed.append([listing.symbol, listing.product, listing.denomination])

        return compressed

    def compress_order_depths(self, order_depths: dict[Symbol, OrderDepth]) -> dict[Symbol, list[Any]]:
        compressed = {}
        for symbol, order_depth in order_depths.items():
            compressed[symbol] = [order_depth.buy_orders, order_depth.sell_orders]

        return compressed

    def compress_trades(self, trades: dict[Symbol, list[Trade]]) -> list[list[Any]]:
        compressed = []
        for arr in trades.values():
            for trade in arr:
                compressed.append(
                    [
                        trade.symbol,
                        trade.price,
                        trade.quantity,
                        trade.buyer,
                        trade.seller,
                        trade.timestamp,
                    ]
                )

        return compressed

    def compress_observations(self, observations: Observation) -> list[Any]:
        conversion_observations = {}
        for product, observation in observations.conversionObservations.items():
            conversion_observations[product] = [
                observation.bidPrice,
                observation.askPrice,
                observation.transportFees,
                observation.exportTariff,
                observation.importTariff,
                observation.sugarPrice,
                observation.sunlightIndex,
            ]

        return [observations.plainValueObservations, conversion_observations]

    def compress_orders(self, orders: dict[Symbol, list[Order]]) -> list[list[Any]]:
        compressed = []
        for arr in orders.values():
            for order in arr:
                compressed.append([order.symbol, order.price, order.quantity])

        return compressed

    def to_json(self, value: Any) -> str:
        return json.dumps(value, cls=ProsperityEncoder, separators=(",", ":"))

    def truncate(self, value: str, max_length: int) -> str:
        lo, hi = 0, min(len(value), max_length)
        out = ""

        while lo <= hi:
            mid = (lo + hi) // 2

            candidate = value[:mid]
            if len(candidate) < len(value):
                candidate += "..."

            encoded_candidate = json.dumps(candidate)

            if len(encoded_candidate) <= max_length:
                out = candidate
                lo = mid + 1
            else:
                hi = mid - 1

        return out

logger = Logger()

STATIC_SYMBOL = 'INTARIAN_PEPPER_ROOT'
DYNAMIC_SYMBOL = 'ASH_COATED_OSMIUM'

POS_LIMITS = {
    STATIC_SYMBOL: 80,
    DYNAMIC_SYMBOL: 80
}

LONG, NEUTRAL, SHORT = 1, 0, -1

class ProductTrader:

    def __init__(self, name, state, new_trader_data, product_group=None):

        self.orders = []

        self.name = name
        self.state = state
        self.new_trader_data = new_trader_data
        self.product_group = name if product_group is None else product_group

        self.last_traderData = self.get_last_traderData()

        self.position_limit = POS_LIMITS.get(self.name, 0)
        self.initial_position = self.state.position.get(self.name, 0) # position at beginning of round

        self.expected_position = self.initial_position # update this if you expect a certain change in position e.g. to already hedge

        self.mkt_buy_orders, self.mkt_sell_orders = self.get_order_depth()
        self.bid_wall, self.wall_mid, self.ask_wall = self.get_walls()
        self.best_bid, self.best_ask = self.get_best_bid_ask()

        self.max_allowed_buy_volume, self.max_allowed_sell_volume = self.get_max_allowed_volume() # gets updated when order created
        self.total_mkt_buy_volume, self.total_mkt_sell_volume = self.get_total_market_buy_sell_volume()

    def get_last_traderData(self):

        last_traderData = {}
        try:
            if self.state.traderData != '':
                last_traderData = json.loads(self.state.traderData)
        except: logger.print("ERROR: traderData parse failed")

        return last_traderData


    def get_best_bid_ask(self):

        best_bid = best_ask = None

        try:
            if len(self.mkt_buy_orders) > 0:
                best_bid = max(self.mkt_buy_orders.keys())
            if len(self.mkt_sell_orders) > 0:
                best_ask = min(self.mkt_sell_orders.keys())
        except: pass

        return best_bid, best_ask


    def get_walls(self):

        bid_wall = wall_mid = ask_wall = None

        try: bid_wall = min([x for x,_ in self.mkt_buy_orders.items()])
        except: pass

        try: ask_wall = max([x for x,_ in self.mkt_sell_orders.items()])
        except: pass

        try: wall_mid = (bid_wall + ask_wall) / 2
        except: pass

        return bid_wall, wall_mid, ask_wall

    def get_total_market_buy_sell_volume(self):

        market_bid_volume = market_ask_volume = 0

        try:
            market_bid_volume = sum([v for p, v in self.mkt_buy_orders.items()])
            market_ask_volume = sum([v for p, v in self.mkt_sell_orders.items()])
        except: pass

        return market_bid_volume, market_ask_volume


    def get_max_allowed_volume(self):
        max_allowed_buy_volume = self.position_limit - self.initial_position
        max_allowed_sell_volume = self.position_limit + self.initial_position
        return max_allowed_buy_volume, max_allowed_sell_volume

    def get_order_depth(self):

        order_depth, buy_orders, sell_orders = {}, {}, {}

        try: order_depth: OrderDepth = self.state.order_depths[self.name]
        except: pass
        try: buy_orders = {bp: abs(bv) for bp, bv in sorted(order_depth.buy_orders.items(), key=lambda x: x[0], reverse=True)}
        except: pass
        try: sell_orders = {sp: abs(sv) for sp, sv in sorted(order_depth.sell_orders.items(), key=lambda x: x[0])}
        except: pass

        return buy_orders, sell_orders


    def bid(self, price, volume, logging=True):
        abs_volume = min(abs(int(volume)), self.max_allowed_buy_volume)
        order = Order(self.name, int(price), abs_volume)
        if logging: logger.print(f"BUYO {self.name} p={int(price)} v={int(volume)}")
        self.max_allowed_buy_volume -= abs_volume
        self.orders.append(order)

    def ask(self, price, volume, logging=True):
        abs_volume = min(abs(int(volume)), self.max_allowed_sell_volume)
        order = Order(self.name, int(price), -abs_volume)
        if logging: logger.print(f"SELLO {self.name} p={int(price)} v={int(volume)}")
        self.max_allowed_sell_volume -= abs_volume
        self.orders.append(order)

    def get_orders(self):
        # overwrite this in each trader
        return {}


class PepperTrader(ProductTrader):
    """
    Two-phase strategy for INTARIAN_PEPPER_ROOT with auto-detected direction.

    Direction k is determined after 20 mid-price ticks via linear regression.
    If slope < 0 → k = -0.001 (short); otherwise k = +0.001 (long).

    LONG  (k = +0.001): Phase 1 buys to +76, Phase 2 trades 4-unit buffer long.
    SHORT (k = -0.001): Phase 1 sells to -76, Phase 2 trades 4-unit buffer short.

    Phase 2 buffer rules (symmetric):
      - Take  : lift asks (long) / hit bids (short) that breach true_price.
      - Make  : passive bid at min(eff_bid+1, ceil(true)−1);
                passive ask at max(eff_ask−1, ceil(true)).
      Missing best_bid/ask fall back to the previous tick's value.
    """

    STATIC_TARGET = 60
    TRADING_CAP   = 20
    ABS_K         = 0.001

    def __init__(self, state, new_trader_data):
        super().__init__(STATIC_SYMBOL, state, new_trader_data)

        td = self.last_traderData.get(self.name, {})

        self.b        = td.get('b')
        self.prev_bid = td.get('pb')
        self.prev_ask = td.get('pa')

        # k defaults to +ABS_K immediately; confirmed or reversed after 20 observations.
        # k is locked once it has been stored AND the regression sums have been dropped
        # (i.e. 'k' in td but 'n' not in td).
        self.k    = td.get('k', self.ABS_K)
        k_locked  = 'k' in td and 'n' not in td

        # Online regression sums (kept only until k is locked)
        n   = td.get('n',   0)
        sx  = td.get('sx',  0.0)
        sy  = td.get('sy',  0.0)
        sx2 = td.get('sx2', 0.0)
        sxy = td.get('sxy', 0.0)

        # Detect b from first valid wall_mid
        if self.b is None and self.wall_mid is not None:
            self.b = round(self.wall_mid, -2)

        # Accumulate regression and confirm/reverse k when enough data
        if not k_locked:
            if self.best_bid is not None and self.best_ask is not None:
                mid = (self.best_bid + self.best_ask) / 2
                t    = state.timestamp
                n   += 1
                sx  += t;     sy  += mid
                sx2 += t * t; sxy += t * mid

            if n >= 20:
                denom = n * sx2 - sx * sx
                slope = (n * sxy - sx * sy) / denom if denom != 0 else 1.0
                self.k   = -self.ABS_K if slope < 0 else self.ABS_K
                k_locked = True

        # Update fallback prices for next tick
        if self.best_bid is not None: self.prev_bid = self.best_bid
        if self.best_ask is not None: self.prev_ask = self.best_ask

        # Persist state (drop regression sums once k is locked)
        nxt = {'b': self.b, 'k': self.k, 'pb': self.prev_bid, 'pa': self.prev_ask}
        if not k_locked:
            nxt.update({'n': n, 'sx': sx, 'sy': sy, 'sx2': sx2, 'sxy': sxy})
        self.new_trader_data[self.name] = nxt

    def get_orders(self):
        if self.b is None:
            return {self.name: self.orders}

        pos         = self.initial_position
        true_price  = self.k * self.state.timestamp + self.b
        eff_bid     = self.best_bid if self.best_bid is not None else self.prev_bid
        eff_ask     = self.best_ask if self.best_ask is not None else self.prev_ask

        return self._long_orders(pos, true_price, eff_bid, eff_ask) \
               if self.k > 0 else \
               self._short_orders(pos, true_price, eff_bid, eff_ask)

    # ── helpers ──────────────────────────────────────────────────────────────

    def _long_orders(self, pos, true_price, eff_bid, eff_ask):
        # Phase 1: accumulate to +STATIC_TARGET
        if pos < self.STATIC_TARGET:
            rem_vol = self.STATIC_TARGET - pos
            if self.best_ask is not None:
                take_vol = min(rem_vol, self.mkt_sell_orders[self.best_ask])
                if take_vol > 0:
                    self.bid(self.best_ask, take_vol, logging=False)
                    rem_vol -= take_vol
            
            # Post passive limit for the remainder to catch incoming market sells
            if rem_vol > 0 and eff_bid is not None:
                self.bid(min(eff_bid + 1, math.ceil(true_price) - 1), rem_vol, logging=False)
                
            return {self.name: self.orders}

        # Phase 2: 4-unit long buffer
        trading_held = pos - self.STATIC_TARGET
        buy_cap      = self.TRADING_CAP - trading_held

        for sp, sv in self.mkt_sell_orders.items():           # take asks < true_price
            if sp >= true_price or buy_cap <= 0: break
            vol = min(sv, buy_cap)
            self.bid(sp, vol, logging=False)
            buy_cap -= vol

        if buy_cap > 0 and eff_bid is not None:              # passive bid
            self.bid(min(eff_bid + 1, math.ceil(true_price) - 1), buy_cap, logging=False)

        if trading_held > 0 and eff_ask is not None:         # passive ask
            self.ask(max(eff_ask - 1, math.ceil(true_price)), trading_held, logging=False)

        return {self.name: self.orders}

    def _short_orders(self, pos, true_price, eff_bid, eff_ask):
        # Phase 1: accumulate to -STATIC_TARGET
        if pos > -self.STATIC_TARGET:
            rem_vol = self.STATIC_TARGET + pos
            if self.best_bid is not None:
                take_vol = min(rem_vol, self.mkt_buy_orders[self.best_bid])
                if take_vol > 0:
                    self.ask(self.best_bid, take_vol, logging=False)
                    rem_vol -= take_vol

            # Post passive limit for the remainder to catch incoming market buys
            if rem_vol > 0 and eff_ask is not None:
                self.ask(max(eff_ask - 1, math.floor(true_price) + 1), rem_vol, logging=False)

            return {self.name: self.orders}

        # Phase 2: 4-unit short buffer
        trading_short = -(pos + self.STATIC_TARGET)          # extra shorts held (0-4)
        short_cap     = self.TRADING_CAP - trading_short

        for bp, bv in self.mkt_buy_orders.items():           # take bids > true_price
            if bp <= true_price or short_cap <= 0: break
            vol = min(bv, short_cap)
            self.ask(bp, vol, logging=False)
            short_cap -= vol

        if short_cap > 0 and eff_ask is not None:            # passive ask
            self.ask(max(eff_ask - 1, math.ceil(true_price)), short_cap, logging=False)

        if trading_short > 0 and eff_bid is not None:        # passive buy-back
            self.bid(min(eff_bid + 1, math.ceil(true_price) - 1), trading_short, logging=False)

        return {self.name: self.orders}


class AshTrader(ProductTrader):
    EMA_ALPHA = 0.0001
    MAX_SKEW = 1.0

    def __init__(self, state, new_trader_data):
        super().__init__(DYNAMIC_SYMBOL, state, new_trader_data)
        td = self.last_traderData.get(self.name, {})
        self.prev_mid = td.get('pm', 10000)
        self.ema = td.get('ema', 10000)
        current_mid = self.wall_mid if self.wall_mid is not None else self.prev_mid
        self.prev_mid = current_mid
        self.ema = self.EMA_ALPHA * current_mid + (1 - self.EMA_ALPHA) * self.ema
        self.new_trader_data[self.name] = {'pm': self.prev_mid, 'ema': self.ema}

    def get_orders(self):
        skew = (self.initial_position / self.position_limit) * self.MAX_SKEW
        fv = self.ema - skew

        total_bid_vol = sum(self.mkt_buy_orders.values())
        total_ask_vol = sum(-sv for sv in self.mkt_sell_orders.values())
        obi = 0.0
        if total_bid_vol + total_ask_vol > 0:
            obi = (total_bid_vol - total_ask_vol) / (total_bid_vol + total_ask_vol)
        
        obi_signal_buy = obi > 0.8  # only aggro take
        obi_signal_sell = obi < -0.8
        
        take_buy = fv + 1 if obi_signal_buy else fv
        take_sell = fv - 1 if obi_signal_sell else fv

        for sp, sv in self.mkt_sell_orders.items():
            if sp >= take_buy: break
            self.bid(sp, sv, logging=False)

        for bp, bv in self.mkt_buy_orders.items():
            if bp <= take_sell: break
            self.ask(bp, bv, logging=False)

        if self.best_bid is not None and self.best_ask is not None:
            spread = self.best_ask - self.best_bid
            bid_price = self.best_bid + 1 if spread >= 3 else self.best_bid
            ask_price = self.best_ask - 1 if spread >= 3 else self.best_ask
        elif self.best_bid is not None:
            bid_price = self.best_bid + 1
            ask_price = math.ceil(fv) + 2
        elif self.best_ask is not None:
            bid_price = math.floor(fv) - 2
            ask_price = self.best_ask - 1
        else:
            bid_price = math.floor(fv) - 2
            ask_price = math.ceil(fv) + 2

        bid_price = min(bid_price, math.ceil(fv) - 1)
        ask_price = max(ask_price, math.floor(fv) + 1)

        self.bid(bid_price, self.max_allowed_buy_volume)
        self.ask(ask_price, self.max_allowed_sell_volume)

        return {self.name: self.orders}


class Trader:

    def bid(self):
        return 1500

    def run(self, state: TradingState):
        new_trader_data = {}

        logger.print(f"timestamp={state.timestamp} positions={state.position}")

        product_traders = {
            STATIC_SYMBOL: PepperTrader,
            DYNAMIC_SYMBOL: AshTrader,
        }

        result, conversions = {}, 0
        for symbol, product_trader in product_traders.items():
            if symbol in state.order_depths:

                try:
                    trader = product_trader(state, new_trader_data)
                    result.update(trader.get_orders())
                except: pass

        try: final_trader_data = json.dumps(new_trader_data)
        except: final_trader_data = ''

        logger.flush(state, result, conversions, final_trader_data)
        return result, conversions, final_trader_data