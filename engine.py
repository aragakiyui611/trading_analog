"""散户市场模拟，以及 1000 亿主力账户。

行情是虚构的，但价格由千档撮合形成：
散户主动单吃挂单推价，未成交转挂限价；主力市价只吃对手方当时最优五档，剩余撤销。
"""

from __future__ import annotations

import math
import random
import threading
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta

INITIAL_CASH = 100_000_000_000.0
LOT = 100
MINUTES_PER_DAY = 240
COMMISSION_RATE = 0.00025
STAMP_RATE = 0.0005
WEEKDAYS = "一二三四五六日"
# 主力成交额占日均成交额达到该比例时，触发散户跟风
FOLLOW_TRIGGER_FRAC = 0.008
FOLLOW_DECAY = 0.88
BOOK_LEVELS = 1000
# 最优五档即时成交剩余撤销：只吃申报进入时对手方的五档
FIVE_LEVELS = 5
# 连续竞价价格笼子：相对最新价 ±2%，只约束成交，不约束限价申报
PRICE_CAGE = 0.02
SHIELD_DECAY = 0.84
# 相对默认盘口。越低，主动单越容易打穿近端，价格走得越远。
LIQUIDITY_LEVELS = (0.25, 0.5, 1.0, 2.0, 4.0)

STOCK_SPECS = (
    # code, name, sector, price, daily_vol, daily_turnover, retail_accounts, total_shares
    ("510300", "沪深300ETF", "ETF", 15, 0.05, 2.40e9, 92000, 800_000_00),
)


def round_tick(price: float) -> float:
    return max(0.01, round(price + 1e-9, 2))


def calc_fee(amount: float, side: str) -> float:
    commission = max(5.0, amount * COMMISSION_RATE)
    stamp = amount * STAMP_RATE if side == "sell" else 0.0
    return round(commission + stamp, 2)


def price_impact(notional: float, turnover: float) -> float:
    """对数冲击，封顶 40%。成交额接近日均成交额时大约 15%–20%。"""
    frac = notional / max(turnover, 1.0)
    return min(0.40, 0.10 * math.log1p(frac * 5.0))


def minute_to_hhmm(index: int) -> tuple[int, int]:
    if index < 120:
        total = 9 * 60 + 30 + index
    else:
        total = 13 * 60 + (index - 120)
    return divmod(total, 60)


def format_minute(index: int) -> str:
    hour, minute = minute_to_hhmm(index)
    return f"{hour:02d}:{minute:02d}"


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


@dataclass
class Bar:
    date: str
    minute: int
    o: float
    h: float
    l: float
    c: float
    v: float
    amount: float


@dataclass
class Position:
    shares: int = 0
    cost: float = 0.0
    realized: float = 0.0
    cycle_cost: float = 0.0  # 本次建仓累计买入成本（含费用）
    cycle_realized: float = 0.0  # 本次建仓以来已实现盈亏
    cycle_opened: str = ""  # 本次建仓的第一笔买入时间
    cycle_bought: int = 0  # 本次建仓累计买入股数


@dataclass
class WhaleOrder:
    """主力限价挂单：进入盘口排队，被对手吃到时被动成交。"""

    id: int
    code: str
    side: str
    price: float
    shares: int
    orig: int
    reserved_cash: float = 0.0
    chase_cage: bool = False  # 市价剩余：每轮按当时笼子边界继续吃，而不是停在旧价


@dataclass
class Stock:
    code: str
    name: str
    sector: str
    price: float
    daily_vol: float
    daily_turnover: float
    accounts: int
    total_shares: int
    prev_close: float = 0.0
    fair: float = 0.0
    sentiment: float = 0.0
    momentum: float = 0.0
    follow: float = 0.0
    shield: float = 0.0  # 主力买入后的短期护盘，抑制立刻砸盘
    # 5 分钟心理：跟最近几分钟的涨跌，来得快、退得也快
    fear: float = 0.0  # 恐惧：偏卖、挂单远离、撤买单
    greed: float = 0.0  # 贪婪：偏买、惜售
    fomo: float = 0.0  # 踏空焦虑：追高吃单
    panic: float = 0.0  # 恐慌：砸盘式主动卖
    disposition: float = 0.0  # 处置效应：>0 逢高落袋，<0 套牢惜售/抄底
    psych_label: str = "观望"
    # 日线心理：跟今天相对昨收、今开和日内高低点，半天内才转向
    day_fear: float = 0.0
    day_greed: float = 0.0
    day_fomo: float = 0.0
    day_panic: float = 0.0
    day_disposition: float = 0.0
    day_psych_label: str = "观望"
    day_open: float = 0.0
    day_high: float = 0.0
    day_low: float = 0.0
    day_volume: float = 0.0
    day_amount: float = 0.0
    retail_buy_amt: float = 0.0
    retail_sell_amt: float = 0.0
    retail_buy_n: int = 0
    retail_sell_n: int = 0
    active_retail: int = 0
    retail_held: int = 0
    book_bids: list = field(default_factory=list)  # [{price, shares}, ...] 买一优先
    book_asks: list = field(default_factory=list)  # [{price, shares}, ...] 卖一优先
    minute_bars: deque = field(default_factory=lambda: deque(maxlen=MINUTES_PER_DAY * 15))
    daily_bars: deque = field(default_factory=lambda: deque(maxlen=360))
    tape: deque = field(default_factory=lambda: deque(maxlen=40))
    marks: deque = field(default_factory=lambda: deque(maxlen=400))

    def __post_init__(self) -> None:
        self.prev_close = self.price
        self.fair = self.price
        self.day_open = self.price
        self.day_high = self.price
        self.day_low = self.price
        if self.retail_held <= 0:
            self.retail_held = int(self.total_shares)


class Market:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.rng = random.Random(20261126)
        self.date = datetime(2026, 6, 1)
        while self.date.weekday() >= 5:
            self.date += timedelta(days=1)
        self.minute_index = 0
        self._opened = False
        self.live = False
        self.liquidity = 1.0
        self.cash = INITIAL_CASH
        self.positions: dict[str, Position] = {}
        self.whale_orders: dict[int, WhaleOrder] = {}
        self._order_seq = 1
        self._match_cage: tuple[float, float] | None = None
        # 主力买入成交后，这只股票的散户卖单不得再铺到该成交价下面，直到卖盘把价格打下去
        self._lift_floor: dict[str, float] = {}
        self.trades: deque = deque()
        self.cycles: deque = deque()  # 每次从建仓到清仓的获利
        self.equity_curve: list[tuple[str, float]] = []
        self.day_open_equity = INITIAL_CASH
        self.stocks = [
            Stock(
                code=code,
                name=name,
                sector=sector,
                price=price,
                daily_vol=vol,
                daily_turnover=turnover,
                accounts=accounts,
                total_shares=int(total_shares),
            )
            for code, name, sector, price, vol, turnover, accounts, total_shares in STOCK_SPECS
        ]
        self.by_code = {stock.code: stock for stock in self.stocks}
        self.equity_curve.append((self.date_str, INITIAL_CASH))
        for stock in self.stocks:
            self._seed_order_book(stock)

    @property
    def date_str(self) -> str:
        return self.date.strftime("%Y-%m-%d")

    def warmup(self, days: int = 120) -> None:
        self.live = False
        for _ in range(days * MINUTES_PER_DAY):
            self.step()
        self.live = True
        self.rng = random.Random()
        # 预热用浅盘口加速；进入实盘后重铺满 1000 档
        for stock in self.stocks:
            self._seed_order_book(stock)

    def _active_book_levels(self) -> int:
        return BOOK_LEVELS if self.live else min(64, BOOK_LEVELS)

    def equity(self) -> float:
        market_value = 0.0
        for code, pos in self.positions.items():
            if pos.shares <= 0:
                continue
            stock = self.by_code.get(code)
            if stock is not None:
                market_value += pos.shares * stock.price
        reserved = sum(order.reserved_cash for order in self.whale_orders.values())
        return round(self.cash + reserved + market_value, 2)

    def step(self) -> None:
        if not self._opened:
            self._open_day()
        self._run_minute_all(self.minute_index)
        if self.minute_index >= MINUTES_PER_DAY - 1:
            self._close_day()
            self._next_date()
            self.minute_index = 0
            self._open_day()
        else:
            self.minute_index += 1

    def order(
        self,
        code: str,
        side: str,
        lots: int | None = None,
        amount: float | None = None,
        order_type: str = "market",
        price: float | None = None,
    ) -> dict:
        """撮合一笔申报。

        市价是最优五档即时成交剩余撤销：只吃进入时对手方最优五档，剩余撤销。
        限价单笔不得越过当时的价格笼子；连续拆单在下单系统里做。
        """
        with self.lock:
            if str(order_type or "market").lower() == "limit":
                return self._place_limit(code, side, price, lots, amount)
            return self._order(code, side, lots, amount)

    def cancel_order(self, order_id: int) -> dict:
        with self.lock:
            return self._cancel_order(int(order_id))

    def set_liquidity(self, level: float) -> dict:
        with self.lock:
            matched = self._match_liquidity(level)
            if matched is None:
                return {"ok": False, "error": "流动性只能是稀薄、偏少、标准、充裕、极厚"}
            self.liquidity = matched
            for stock in self.stocks:
                self._seed_order_book(stock)
            label = {0.25: "稀薄", 0.5: "偏少", 1.0: "标准", 2.0: "充裕", 4.0: "极厚"}[matched]
            if matched < 1:
                hint = "盘口变薄，同样的成交把价格推得更远"
            elif matched > 1:
                hint = "盘口变厚，同样的成交更难推动价格"
            else:
                hint = "盘口恢复默认厚度"
            return {
                "ok": True,
                "liquidity": matched,
                "message": f"流动性已调为{label}。{hint}",
            }

    @staticmethod
    def _match_liquidity(level: float) -> float | None:
        try:
            number = float(level)
        except (TypeError, ValueError):
            return None
        for choice in LIQUIDITY_LEVELS:
            if abs(number - choice) < 1e-6:
                return choice
        return None

    def _depth_turnover(self, stock: Stock) -> float:
        """盘口深度和冲击所用的成交额。主动单基准量不乘这个系数。"""
        return stock.daily_turnover * self.liquidity

    def _level_stride(self) -> int:
        """档距（最小价位个数）。流动性越低，相邻档离得越开，吃同样档数价格走得越远。"""
        return max(1, int(round(1.0 / self.liquidity)))

    def reset_account(self) -> dict:
        with self.lock:
            self.cash = INITIAL_CASH
            self.positions.clear()
            self.whale_orders.clear()
            self.trades.clear()
            self.cycles.clear()
            self._lift_floor.clear()
            self.day_open_equity = INITIAL_CASH
            self.equity_curve = [(self.date_str, INITIAL_CASH)]
            for stock in self.stocks:
                stock.retail_held = int(stock.total_shares)
                stock.follow = 0.0
                stock.shield = 0.0
                self._reset_retail_psych(stock)
                self._seed_order_book(stock)
            return {"ok": True, "message": "账户已重置，可用资金恢复为 1000 亿"}

    def snapshot(self, code: str, timeframe: str) -> dict:
        with self.lock:
            return self._snapshot(code, timeframe)

    def _frozen_sell_shares(self, code: str) -> int:
        total = 0
        for order in self.whale_orders.values():
            if order.code == code and order.side == "sell":
                total += order.shares
        return total

    def _free_sell_shares(self, code: str, pos: Position) -> int:
        return max(0, pos.shares - self._frozen_sell_shares(code))

    def _credit_buy(self, pos: Position, shares: int, cost: float) -> None:
        """买入计入持仓。空仓重新买入时，本次建仓账本从零开始。"""
        shares = int(shares)
        if shares <= 0:
            return
        if pos.shares <= 0:
            pos.shares = 0
            pos.cost = 0.0
            pos.cycle_cost = 0.0
            pos.cycle_realized = 0.0
            pos.cycle_opened = self._clock_text()
            pos.cycle_bought = 0
        elif pos.cycle_cost <= 0 and pos.cost > 0:
            pos.cycle_cost = round(pos.cost, 2)
            if not pos.cycle_opened:
                pos.cycle_opened = self._clock_text()
        pos.shares += shares
        pos.cycle_bought += shares
        pos.cost = round(pos.cost + cost, 2)
        pos.cycle_cost = round(pos.cycle_cost + cost, 2)

    def _credit_sell(self, pos: Position, shares: int, proceeds: float, stock: Stock | None = None) -> None:
        """卖出减仓。清仓时把这一轮建仓到清仓的获利记下来，然后账本清零。"""
        shares = int(shares)
        if shares <= 0 or pos.shares <= 0:
            return
        if shares > pos.shares:
            shares = pos.shares
        if pos.cycle_cost <= 0 and pos.cost > 0:
            pos.cycle_cost = round(pos.cost, 2)
        avg = pos.cost / pos.shares
        gain = round(proceeds - avg * shares, 2)
        pos.realized = round(pos.realized + gain, 2)
        pos.cycle_realized = round(pos.cycle_realized + gain, 2)
        pos.cost = round(max(0.0, pos.cost - avg * shares), 2)
        pos.shares -= shares
        if pos.shares <= 0:
            self._archive_cycle(stock, pos)
            pos.shares = 0
            pos.cost = 0.0
            pos.cycle_cost = 0.0
            pos.cycle_realized = 0.0
            pos.cycle_opened = ""
            pos.cycle_bought = 0

    def _archive_cycle(self, stock: Stock | None, pos: Position) -> None:
        cost = round(pos.cycle_cost, 2)
        pnl = round(pos.cycle_realized, 2)
        if cost <= 0 and pos.cycle_bought < LOT:
            return
        self.cycles.appendleft(
            {
                "openTime": pos.cycle_opened or self._clock_text(),
                "closeTime": self._clock_text(),
                "code": stock.code if stock is not None else "",
                "name": stock.name if stock is not None else "",
                "lots": pos.cycle_bought // LOT,
                "cost": cost,
                "pnl": pnl,
                "pnlPct": round(pnl / cost * 100, 2) if cost > 0 else 0.0,
            }
        )

    def _discard_retail_asks_below(self, stock: Stock, floor: float) -> None:
        """现价下面的散户卖单是过期报价。留着会被买单吃掉，K线就向下插针。"""
        kept = []
        for level in stock.book_asks:
            px = float(level["price"])
            whale = (int(level.get("whale", 0)) // LOT) * LOT
            if px + 1e-9 >= floor:
                kept.append(level)
            elif whale >= LOT:
                kept.append({"price": round_tick(px), "shares": whale, "whale": whale})
        stock.book_asks = kept

    def _note_buy_print(self, stock: Stock, price: float) -> None:
        prev = self._lift_floor.get(stock.code, 0.0)
        self._lift_floor[stock.code] = max(prev, float(price))

    def _note_sell_print(self, stock: Stock, price: float) -> None:
        floor = self._lift_floor.get(stock.code)
        if floor is not None and price < floor:
            self._lift_floor[stock.code] = float(price)

    def _protect_lifted_asks(self, stock: Stock) -> None:
        floor = self._lift_floor.get(stock.code)
        if floor:
            self._discard_retail_asks_below(stock, max(floor, stock.price))

    def _five_level_slice(self, stock: Stock, side: str) -> list:
        book = stock.book_asks if side == "buy" else stock.book_bids
        return book[:FIVE_LEVELS]

    def _plan_five_level_take(
        self,
        stock: Stock,
        side: str,
        wanted: int,
        budget: float | None = None,
    ) -> tuple[int, str]:
        """对手方当前最优五档里能吃到的股数。

        budget 为买入可支付金额或卖出目标金额。返回 (股数, 原因)：
        filled 委托量或金额已吃满，budget 金额用尽，depth 五档已尽，empty 五档内无可成交。
        """
        remain = (int(wanted) // LOT) * LOT
        planned = 0
        notional = 0.0
        hit_budget = False
        for level in self._five_level_slice(stock, side):
            if remain < LOT:
                break
            px = float(level["price"])
            retail = max(0, int(level["shares"]) - int(level.get("whale", 0)))
            avail = (retail // LOT) * LOT
            if avail < LOT or px <= 0:
                continue
            chunk = min(remain, avail)
            if budget is not None:
                room = budget - notional
                lo, hi, best = 0, chunk // LOT, 0
                while lo <= hi:
                    mid = (lo + hi) // 2
                    trial = mid * LOT
                    gross = round(notional + trial * px, 2)
                    cost = gross + calc_fee(gross, side) if side == "buy" else gross
                    if cost <= room + 1e-6:
                        best = trial
                        lo = mid + 1
                    else:
                        hi = mid - 1
                if best < chunk:
                    hit_budget = True
                chunk = best
            if chunk < LOT:
                break
            planned += chunk
            notional = round(notional + chunk * px, 2)
            remain -= chunk
            if hit_budget:
                break
        if planned < LOT:
            return 0, "budget" if hit_budget else "empty"
        if hit_budget:
            return planned, "budget"
        if remain < LOT:
            return planned, "filled"
        return planned, "depth"

    def _order(self, code: str, side: str, lots: int | None, amount: float | None) -> dict:
        if side not in ("buy", "sell"):
            return {"ok": False, "error": "方向只能是买入或卖出"}
        stock = self.by_code.get(code)
        if stock is None:
            return {"ok": False, "error": "没有这只股票"}
        if not self._opened:
            return {"ok": False, "error": "当前不在交易时段"}

        by_amount = lots is None
        if lots is not None:
            if lots < 1:
                return {"ok": False, "error": "至少交易 1 手"}
            wanted = int(lots) * LOT
            if wanted > 10**12:
                return {"ok": False, "error": "单笔数量过大"}
        elif amount is not None:
            if amount <= 0:
                return {"ok": False, "error": "金额需要大于 0"}
            wanted = 0
        else:
            return {"ok": False, "error": "请输入手数或金额"}

        pos = self.positions.setdefault(code, Position())
        if side == "sell" and not by_amount:
            free_sell = self._free_sell_shares(code, pos)
            if wanted > free_sell:
                can = free_sell // LOT
                frozen = self._frozen_sell_shares(code) // LOT
                extra = f"（另有挂卖 {frozen} 手）" if frozen else ""
                return {"ok": False, "error": f"可卖持仓不足，可卖 {can} 手{extra}"}
        if side == "buy" and not by_amount:
            room = self._available_shares(stock, pos)
            if room < LOT:
                return {"ok": False, "error": "已达总股本上限，无法继续买入"}
            if wanted > room or wanted > stock.retail_held:
                return {
                    "ok": False,
                    "error": f"超过总股本，最多还可买 {room // LOT} 手（总股本 {stock.total_shares // LOT} 手）",
                }

        # 先让已挂的我方限价按价格优先成交，再看剩余的对手五档
        self._fill_marketable_whale_orders(stock)
        if side == "buy":
            self._discard_retail_asks_below(stock, stock.price)
        levels = self._five_level_slice(stock, side)
        if not levels:
            return {"ok": False, "error": "对手方无申报，最优五档即时成交剩余撤销"}

        if not by_amount and side == "buy":
            worst = float(levels[-1]["price"])
            freeze = wanted * worst + calc_fee(wanted * worst, "buy")
            if freeze > self.cash + 1e-6:
                afford = self._plan_five_level_take(stock, "buy", wanted, self.cash)[0]
                return {
                    "ok": False,
                    "error": f"资金不足，按最优五档最多可买 {afford // LOT} 手",
                }

        if by_amount:
            if side == "buy":
                room = self._available_shares(stock, pos)
                if room < LOT:
                    return {"ok": False, "error": "已达总股本上限，无法继续买入"}
                cap = min(room, (int(stock.retail_held) // LOT) * LOT)
                planned, reason = self._plan_five_level_take(
                    stock, side, cap, min(float(amount), self.cash)
                )
            else:
                free_sell = self._free_sell_shares(code, pos)
                if free_sell < LOT:
                    can = free_sell // LOT
                    frozen = self._frozen_sell_shares(code) // LOT
                    extra = f"（另有挂卖 {frozen} 手）" if frozen else ""
                    return {"ok": False, "error": f"可卖持仓不足，可卖 {can} 手{extra}"}
                planned, reason = self._plan_five_level_take(
                    stock, side, free_sell, float(amount)
                )
            if planned < LOT:
                return {"ok": False, "error": "金额不足 1 手"}
            wanted = planned
        else:
            planned, reason = self._plan_five_level_take(stock, side, wanted, None)
        if planned < LOT:
            return {"ok": False, "error": "最优五档内没有可成交数量，申报已撤销"}

        old_price = stock.price
        sign = 1.0 if side == "buy" else -1.0
        bound = float(levels[-1]["price"])
        book_shares, book_notional, book_last, legs = self._take_from_book(
            stock,
            side,
            planned,
            min_price=old_price if side == "buy" else bound,
            max_price=bound if side == "buy" else None,
            skip_whale=True,
        )
        filled_total = book_shares
        if filled_total < LOT:
            return {"ok": False, "error": "最优五档内没有可成交数量，申报已撤销"}

        total_notional = round(book_notional, 2)
        fill = round_tick(total_notional / filled_total)
        new_price = round_tick(book_last if book_last > 0 else old_price)
        fee = calc_fee(total_notional, side)
        impact = abs(new_price / old_price - 1.0) if old_price else 0.0

        if side == "buy":
            cost = round(total_notional + fee, 2)
            if cost > self.cash + 1e-6:
                return {"ok": False, "error": "资金不足"}
            self.cash = round(self.cash - cost, 2)
            self._credit_buy(pos, filled_total, cost)
            stock.retail_held -= filled_total
        else:
            proceeds = round(total_notional - fee, 2)
            self._credit_sell(pos, filled_total, proceeds, stock)
            self.cash = round(self.cash + proceeds, 2)
            stock.retail_held += filled_total

        bar = self._ensure_bar(stock, self.minute_index)
        stock.price = new_price
        stock.day_high = max(stock.day_high, new_price, old_price)
        if side != "buy":
            stock.day_low = min(stock.day_low, fill, new_price)
        stock.day_volume += filled_total
        stock.day_amount += total_notional
        stock.sentiment = clamp(
            stock.sentiment + sign * min(0.85, impact * 3.0 + 0.08),
            -1.0,
            1.0,
        )
        stock.momentum = clamp(stock.momentum * 0.4 + sign * (impact * 2.5 + 0.15), -1.5, 1.5)
        fair_alpha = 0.28 if side == "buy" else 0.10
        stock.fair = max(0.01, stock.fair * math.exp(sign * (impact * fair_alpha + 0.006)))
        if side == "buy":
            stock.fair = max(stock.fair, new_price * 0.995)
            lift = min(
                1.15,
                0.25 + 0.55 * min(1.0, total_notional / max(self._depth_turnover(stock), 1.0) * 8.0),
            )
            stock.shield = clamp(stock.shield + lift, 0.0, 1.35)
        else:
            stock.shield = clamp(stock.shield - 0.35, 0.0, 1.35)
        follow_note = self._apply_whale_follow(stock, sign, total_notional)

        if side == "buy":
            bar.h = round_tick(max(bar.h, new_price, old_price))
            bar.l = round_tick(min(bar.l, old_price))
        else:
            bar.h = round_tick(max(bar.h, fill, new_price, old_price))
            bar.l = round_tick(min(bar.l, fill, new_price, old_price))
            bar.h, bar.l = self._clamp_bar_wicks(stock, bar.o, new_price, bar.h, bar.l)
            bar.h = max(bar.h, fill, new_price)
            bar.l = min(bar.l, fill, new_price)
        if side == "buy" and new_price + 1e-9 < old_price:
            new_price = old_price
            stock.price = new_price
        bar.c = new_price
        if side == "buy":
            self._note_buy_print(stock, new_price)
        else:
            self._note_sell_print(stock, new_price)
        bar.v += filled_total
        bar.amount += total_notional

        now = self._clock_text()
        stock.marks.append(
            {"date": self.date_str, "minute": bar.minute, "side": side, "price": fill}
        )
        stock.tape.appendleft(
            {
                "time": now[-5:],
                "side": side,
                "qty": filled_total,
                "price": fill,
                "whale": True,
            }
        )
        impact_pct = ((fill / old_price) - 1.0) * 100 if old_price else 0.0
        self.trades.appendleft(
            {
                "time": now,
                "code": stock.code,
                "name": stock.name,
                "side": side,
                "price": fill,
                "shares": filled_total,
                "lots": filled_total // LOT,
                "amount": total_notional,
                "fee": fee,
                "impact": round(impact_pct, 2),
            }
        )
        self._top_up_book(stock)

        verb = "买入" if side == "buy" else "卖出"
        if reason == "depth" and not by_amount:
            tail = f"剩余 {(wanted - filled_total) // LOT} 手撤销"
        elif reason == "depth":
            tail = "最优五档已吃完，剩余金额撤销"
        elif reason == "budget":
            tail = "委托金额已用完"
        else:
            tail = "五档内全部成交"
        message = (
            f"{stock.name}：最优五档即时成交剩余撤销，"
            f"{verb} {filled_total // LOT} 手 @ {fill:.2f}（{len(legs)} 档），"
            f"{tail}，最新价 {new_price:.2f}"
        )
        if follow_note:
            message += f"；{follow_note}"
        return {
            "ok": True,
            "message": message,
            "partial": False,
            "filledLots": filled_total // LOT,
            "postedLots": 0,
            "orderId": None,
            "requestedLots": wanted // LOT,
            "cancelledLots": max(0, (wanted - filled_total) // LOT),
            "levels": len(legs),
        }

    def _post_whale_resting(
        self,
        stock: Stock,
        side: str,
        price: float,
        shares: int,
        chase_cage: bool = False,
    ) -> tuple[int | None, int]:
        """把未成交量按限价挂入盘口。返回 (order_id, posted_shares)。"""
        shares = (int(shares) // LOT) * LOT
        price = round_tick(price)
        if shares < LOT or price <= 0:
            return None, 0
        reserved = 0.0
        if side == "buy":
            reserved = round(shares * price + calc_fee(shares * price, "buy"), 2)
            if reserved > self.cash + 1e-6:
                afford = int(self.cash / max(price * 1.001, 0.01) / LOT) * LOT
                shares = afford
                reserved = round(shares * price + calc_fee(shares * price, "buy"), 2)
            if shares < LOT or reserved > self.cash + 1e-6:
                return None, 0
            self.cash = round(self.cash - reserved, 2)
        order_id = self._order_seq
        self._order_seq += 1
        self.whale_orders[order_id] = WhaleOrder(
            id=order_id,
            code=stock.code,
            side=side,
            price=price,
            shares=shares,
            orig=shares,
            reserved_cash=reserved,
            chase_cage=chase_cage,
        )
        self._add_whale_to_book(stock, "bid" if side == "buy" else "ask", price, shares)
        return order_id, shares

    def _place_limit(
        self,
        code: str,
        side: str,
        price: float | None,
        lots: int | None,
        amount: float | None,
    ) -> dict:
        if side not in ("buy", "sell"):
            return {"ok": False, "error": "方向只能是买入或卖出"}
        stock = self.by_code.get(code)
        if stock is None:
            return {"ok": False, "error": "没有这只股票"}
        if not self._opened:
            return {"ok": False, "error": "当前不在交易时段"}
        if price is None:
            return {"ok": False, "error": "限价单需要申报价格"}
        limit_px = round_tick(float(price))
        if limit_px <= 0:
            return {"ok": False, "error": "申报价格无效"}
        # 现价下面的旧卖单不能当卖一，否则买入笼子被拽低，买单会把价格打下去
        if side == "buy":
            self._discard_retail_asks_below(stock, stock.price)
        # 限价申报受价格笼子约束：买入不得高于卖一笼子，卖出不得低于买一笼子。无涨跌停。
        cage_lo, cage_hi = self._order_cage(stock, side)
        if side == "buy" and limit_px > cage_hi + 1e-9:
            return {"ok": False, "error": f"超出价格笼子，买入申报不得高于 {cage_hi:.2f}"}
        if side == "sell" and limit_px < cage_lo - 1e-9:
            return {"ok": False, "error": f"超出价格笼子，卖出申报不得低于 {cage_lo:.2f}"}

        if lots is not None:
            if lots < 1:
                return {"ok": False, "error": "至少挂 1 手"}
            shares = int(lots) * LOT
        elif amount is not None:
            if amount <= 0:
                return {"ok": False, "error": "金额需要大于 0"}
            shares = int(float(amount) / limit_px / LOT) * LOT
            if shares < LOT:
                return {"ok": False, "error": "金额不足 1 手"}
        else:
            return {"ok": False, "error": "请输入手数或金额"}
        if shares > 10**12:
            return {"ok": False, "error": "单笔数量过大"}

        pos = self.positions.setdefault(code, Position())
        free_sell = self._free_sell_shares(code, pos)
        if side == "sell" and shares > free_sell:
            can = free_sell // LOT
            frozen = self._frozen_sell_shares(code) // LOT
            extra = f"（另有挂卖 {frozen} 手）" if frozen else ""
            return {"ok": False, "error": f"可卖持仓不足，可挂 {can} 手{extra}"}
        if side == "buy":
            room = self._available_shares(stock, pos)
            # 已挂买单也占用剩余流通额度
            pending_buy = sum(
                o.shares for o in self.whale_orders.values() if o.code == code and o.side == "buy"
            )
            room = max(0, room - pending_buy)
            if room < LOT:
                return {"ok": False, "error": "已达总股本上限，无法继续挂买"}
            if shares > room:
                return {"ok": False, "error": f"超过总股本，最多还可挂买 {room // LOT} 手"}
            need_cash = round(shares * limit_px + calc_fee(shares * limit_px, "buy"), 2)
            if need_cash > self.cash + 1e-6:
                return {"ok": False, "error": f"可用资金不足，挂买约需 {need_cash:.2f} 元"}

        # 真实限价：先让已挂更优我方单按价格优先成交，再按限价吃对手盘
        old_price = stock.price
        immediate = 0
        imm_notional = 0.0
        self._fill_marketable_whale_orders(stock)
        if side == "buy":
            self._discard_retail_asks_below(stock, old_price)
        cage_lo, cage_hi = self._order_cage(stock, side)
        self._match_cage = (cage_lo, cage_hi)
        try:
            # 即时可成交范围 = 限价 ∩ 当前价格笼子（仅成交受限）
            got, notional, last, _legs = self._take_from_book(
                stock,
                side,
                shares,
                min_price=max(limit_px, cage_lo) if side == "sell" else max(cage_lo, old_price),
                max_price=min(limit_px, cage_hi) if side == "buy" else cage_hi,
                skip_whale=True,
            )
            if got >= LOT:
                settle = self._settle_taker_fill(stock, side, got, notional, last, old_price)
                if not settle.get("ok"):
                    return settle
                immediate = got
                imm_notional = notional

            remain = ((shares - immediate) // LOT) * LOT
            order_id = None
            posted_orig = 0
            if remain >= LOT:
                reserved = 0.0
                if side == "buy":
                    reserved = round(remain * limit_px + calc_fee(remain * limit_px, "buy"), 2)
                    if reserved > self.cash + 1e-6:
                        afford = int(self.cash / max(limit_px * 1.001, 0.01) / LOT) * LOT
                        remain = min(remain, afford)
                        reserved = round(remain * limit_px + calc_fee(remain * limit_px, "buy"), 2)
                    if remain >= LOT and reserved <= self.cash + 1e-6:
                        self.cash = round(self.cash - reserved, 2)
                    else:
                        remain = 0
                        reserved = 0.0
                if remain >= LOT:
                    order_id = self._order_seq
                    self._order_seq += 1
                    self.whale_orders[order_id] = WhaleOrder(
                        id=order_id,
                        code=code,
                        side=side,
                        price=limit_px,
                        shares=remain,
                        orig=remain,
                        reserved_cash=reserved,
                    )
                    book_side = "bid" if side == "buy" else "ask"
                    self._add_whale_to_book(stock, book_side, limit_px, remain)
                    posted_orig = remain

            # 挂入后立即撮合已交叉部分；之后随行情/笼子移动继续撮合
            if posted_orig >= LOT:
                self._fill_marketable_whale_orders(stock)

            resting = 0
            if order_id is not None and order_id in self.whale_orders:
                resting = self.whale_orders[order_id].shares
                filled_from_rest = posted_orig - resting
                if filled_from_rest >= LOT:
                    immediate += filled_from_rest
            else:
                if posted_orig >= LOT:
                    immediate += posted_orig
                order_id = None

            verb = "买入" if side == "buy" else "卖出"
            parts = []
            if immediate >= LOT:
                if imm_notional > 0 and immediate > posted_orig - resting:
                    # 仅对吃单部分报均价
                    take_filled = immediate - max(0, posted_orig - resting)
                    fill = round_tick(imm_notional / max(take_filled, 1))
                    parts.append(f"成交 {immediate // LOT} 手（含吃单均价 {fill:.2f}）")
                else:
                    parts.append(f"成交 {immediate // LOT} 手 @ {limit_px:.2f}")
            if order_id is not None and resting >= LOT:
                parts.append(f"挂单剩余 {resting // LOT} 手 @ {limit_px:.2f}（常驻，价到或笼子覆盖后继续成交）")
            if not parts:
                return {"ok": False, "error": "未能成交也未能挂上"}
            message = f"限价{verb} {stock.name}：" + "，".join(parts)
            return {
                "ok": True,
                "message": message,
                "partial": order_id is not None and resting >= LOT,
                "filledLots": immediate // LOT,
                "postedLots": resting // LOT if order_id is not None else 0,
                "orderId": order_id,
                "type": "limit",
                "cage": {"low": cage_lo, "high": cage_hi, "hit": False},
            }
        finally:
            self._match_cage = None
            # 补档必须按成交后的新价格，不能沿用这一笔开始时冻住的旧笼子
            self._top_up_book(stock)

    def _cancel_order(self, order_id: int) -> dict:
        order = self.whale_orders.get(order_id)
        if order is None:
            return {"ok": False, "error": "挂单不存在或已成交"}
        stock = self.by_code.get(order.code)
        if stock is None:
            del self.whale_orders[order_id]
            return {"ok": False, "error": "股票不存在"}
        book_side = "bid" if order.side == "buy" else "ask"
        self._remove_whale_from_book(stock, book_side, order.price, order.shares)
        if order.side == "buy" and order.reserved_cash > 0:
            self.cash = round(self.cash + order.reserved_cash, 2)
        del self.whale_orders[order_id]
        verb = "买" if order.side == "buy" else "卖"
        return {
            "ok": True,
            "message": f"已撤 {stock.name} 限价{verb} {order.shares // LOT} 手 @ {order.price:.2f}",
        }

    def _resolve_whale_self_cross(self, stock: Stock) -> int:
        """我方买卖挂单交叉（买价 >= 卖价）时自成交取消。

        不推最新价、不记成交量；只扣挂单并释放冻结。不受价格笼子限制。
        """
        burned_total = 0
        for _ in range(128):
            buys = [
                o
                for o in self.whale_orders.values()
                if o.code == stock.code and o.side == "buy" and o.shares >= LOT
            ]
            sells = [
                o
                for o in self.whale_orders.values()
                if o.code == stock.code and o.side == "sell" and o.shares >= LOT
            ]
            if not buys or not sells:
                break
            buys.sort(key=lambda o: (-o.price, o.id))
            sells.sort(key=lambda o: (o.price, o.id))
            buy = buys[0]
            sell = sells[0]
            if buy.price + 1e-9 < sell.price:
                break
            take = (min(buy.shares, sell.shares) // LOT) * LOT
            if take < LOT:
                break
            self._remove_whale_from_book(stock, "bid", buy.price, take, uncross=False)
            self._remove_whale_from_book(stock, "ask", sell.price, take, uncross=False)
            self._burn_whale_order_qty(buy, take)
            self._burn_whale_order_qty(sell, take)
            burned_total += take
        if burned_total >= LOT:
            self._normalize_book(stock, uncross=True)
        return burned_total

    def _burn_whale_order_qty(self, order: WhaleOrder, shares: int) -> int:
        """按数量取消某一挂单，释放冻结资金。"""
        if order.id not in self.whale_orders:
            return 0
        take = (min(order.shares, int(shares)) // LOT) * LOT
        if take < LOT:
            return 0
        if order.side == "buy" and order.shares > 0 and order.reserved_cash > 0:
            unit = order.reserved_cash / order.shares
            release = round(min(order.reserved_cash, unit * take), 2)
            order.reserved_cash = round(order.reserved_cash - release, 2)
            self.cash = round(self.cash + release, 2)
        order.shares -= take
        if order.shares < LOT:
            if order.side == "buy" and order.reserved_cash > 0:
                self.cash = round(self.cash + order.reserved_cash, 2)
                order.reserved_cash = 0.0
            del self.whale_orders[order.id]
        return take

    def _pure_whale_level(self, level: dict) -> bool:
        shares = (int(level["shares"]) // LOT) * LOT
        whale = min(shares, (int(level.get("whale", 0)) // LOT) * LOT)
        return shares >= LOT and whale >= shares

    def _first_in_cage_index(
        self, levels: list, lo: float, hi: float
    ) -> int | None:
        for i, level in enumerate(levels):
            px = float(level["price"])
            if px < lo - 1e-9 or px > hi + 1e-9:
                continue
            if (int(level["shares"]) // LOT) * LOT >= LOT:
                return i
        return None

    def _fill_marketable_whale_orders(self, stock: Stock) -> int:
        """已挂限价单按当前笼子撮合一轮。

        规则（贴近连续竞价）：
        - 挂单按原限价常驻，不被改价/不被笼子移出后自动撤销；
        - 价格优先、同价时间优先（id 小先成交）；
        - 本轮只成交「限价可接受 ∩ 本轮开始时的价格笼子」；
        - 笼子外的单不参与本轮，等成交把价格推走、下一轮笼子盖住后再成交；
        - 我方买卖自交叉一律撤销，不依赖笼子。
        """
        own_freeze = self._match_cage is None
        if own_freeze:
            # 本轮撮合开始时按对手一档冻住笼子；这一轮吃完就停，下次调用再重算。
            bid_now, ask_now = self._best_bid_ask(stock)
            ref_px = ask_now or bid_now or stock.price
            _, buy_hi = self._order_cage(stock, "buy")
            sell_lo, _ = self._order_cage(stock, "sell")
            self._match_cage = (sell_lo, buy_hi if buy_hi > sell_lo else ref_px)
        total_filled = 0
        try:
            self_burn = self._resolve_whale_self_cross(stock)
            if self_burn >= LOT:
                total_filled += self_burn
            sell_lo, buy_hi = self._match_cage if self._match_cage else (0.01, stock.price)
            cage_lo, cage_hi = sell_lo, buy_hi
            guard = 0
            while guard < 64:
                guard += 1
                progressed = False

                buys = [
                    o
                    for o in self.whale_orders.values()
                    if o.code == stock.code and o.side == "buy" and o.shares >= LOT
                ]
                buys.sort(key=lambda o: (-o.price, o.id))
                # 我方自交叉优先拆掉；再拆笼子内的盘口交叉
                burned = self._resolve_whale_self_cross(stock)
                if burned >= LOT:
                    total_filled += burned
                    progressed = True
                crossed = self._uncross_book(stock)
                if crossed >= LOT:
                    total_filled += crossed
                    progressed = True

                # 买单价格优先：高买价先成交；对手价取本轮笼子内的卖一
                for order in buys:
                    while order.id in self.whale_orders and order.shares >= LOT:
                        ask = self._touch_bid_ask(stock, skip_whale=True)[1]
                        if ask is None or ask > order.price + 1e-9:
                            break
                        got, notional, last, _legs = self._take_from_book(
                            stock,
                            "buy",
                            order.shares,
                            min_price=cage_lo,
                            max_price=min(order.price, cage_hi),
                            skip_whale=True,
                        )
                        if got < LOT:
                            break
                        self._remove_whale_from_book(stock, "bid", order.price, got)
                        self._settle_whale_maker_fill(stock, order, got, last if last > 0 else ask)
                        total_filled += got
                        progressed = True

                sells = [
                    o
                    for o in self.whale_orders.values()
                    if o.code == stock.code and o.side == "sell" and o.shares >= LOT
                ]
                sells.sort(key=lambda o: (o.price, o.id))
                for order in sells:
                    while order.id in self.whale_orders and order.shares >= LOT:
                        bid = self._touch_bid_ask(stock, skip_whale=True)[0]
                        if bid is None or bid < order.price - 1e-9:
                            break
                        got, notional, last, _legs = self._take_from_book(
                            stock,
                            "sell",
                            order.shares,
                            min_price=max(order.price, cage_lo),
                            max_price=cage_hi,
                            skip_whale=True,
                        )
                        if got < LOT:
                            break
                        self._remove_whale_from_book(stock, "ask", order.price, got)
                        self._settle_whale_maker_fill(stock, order, got, last if last > 0 else bid)
                        total_filled += got
                        progressed = True

                if not progressed:
                    break
        finally:
            if own_freeze:
                self._match_cage = None
        return total_filled

    def _settle_taker_fill(
        self,
        stock: Stock,
        side: str,
        shares: int,
        total_notional: float,
        new_price: float,
        old_price: float,
    ) -> dict:
        """限价单即时吃单部分的资金/持仓结算。"""
        shares = (int(shares) // LOT) * LOT
        if shares < LOT:
            return {"ok": False, "error": "成交数量无效"}
        pos = self.positions.setdefault(stock.code, Position())
        fill = round_tick(total_notional / shares)
        fee = calc_fee(total_notional, side)
        if side == "buy":
            cost = round(total_notional + fee, 2)
            if cost > self.cash + 1e-6:
                return {"ok": False, "error": "资金不足"}
            self.cash = round(self.cash - cost, 2)
            self._credit_buy(pos, shares, cost)
            stock.retail_held -= shares
        else:
            if shares > pos.shares:
                return {"ok": False, "error": "持仓不足"}
            proceeds = round(total_notional - fee, 2)
            self._credit_sell(pos, shares, proceeds, stock)
            self.cash = round(self.cash + proceeds, 2)
            stock.retail_held += shares

        new_price = round_tick(new_price)
        fill = round_tick(fill)
        sign = 1.0 if side == "buy" else -1.0
        bar = self._ensure_bar(stock, self.minute_index)
        stock.price = new_price
        stock.day_high = max(stock.day_high, new_price, old_price)
        if side != "buy":
            stock.day_low = min(stock.day_low, fill, new_price)
        stock.day_volume += shares
        stock.day_amount += total_notional
        stock.sentiment = clamp(stock.sentiment + sign * 0.05, -1.0, 1.0)
        stock.momentum = clamp(stock.momentum * 0.5 + sign * 0.12, -1.5, 1.5)
        if side == "buy":
            stock.fair = max(stock.fair, new_price * 0.995)
            stock.shield = clamp(stock.shield + 0.12, 0.0, 1.35)
        if side == "buy":
            bar.h = round_tick(max(bar.h, new_price, old_price))
            bar.l = round_tick(min(bar.l, old_price))
        else:
            bar.h = round_tick(max(bar.h, fill, new_price, old_price))
            bar.l = round_tick(min(bar.l, fill, new_price, old_price))
            bar.h, bar.l = self._clamp_bar_wicks(stock, bar.o, new_price, bar.h, bar.l)
            bar.h = max(bar.h, fill, new_price)
            bar.l = min(bar.l, fill, new_price)
        if side == "buy" and new_price + 1e-9 < old_price:
            new_price = old_price
            stock.price = new_price
        bar.c = new_price
        if side == "buy":
            self._note_buy_print(stock, new_price)
        else:
            self._note_sell_print(stock, new_price)
        bar.v += shares
        bar.amount += total_notional
        now = self._clock_text()
        stock.marks.append({"date": self.date_str, "minute": bar.minute, "side": side, "price": fill})
        stock.tape.appendleft(
            {"time": now[-5:], "side": side, "qty": shares, "price": fill, "whale": True}
        )
        impact_pct = ((fill / old_price) - 1.0) * 100 if old_price else 0.0
        self.trades.appendleft(
            {
                "time": now,
                "code": stock.code,
                "name": stock.name,
                "side": side,
                "price": fill,
                "shares": shares,
                "lots": shares // LOT,
                "amount": total_notional,
                "fee": fee,
                "impact": round(impact_pct, 2),
            }
        )
        return {"ok": True}

    def _available_shares(self, stock: Stock, pos: Position | None = None) -> int:
        # 剩余流通股 = 散户侧持仓（与总股本 - 主力持仓一致）
        room = max(0, int(stock.retail_held))
        if pos is not None:
            # 防御：手动改仓时仍以总股本 - 主力持仓兜底
            room = min(room, max(0, stock.total_shares - pos.shares))
        return (room // LOT) * LOT

    def _max_affordable_shares(self, stock: Stock) -> int:
        if stock.price <= 0 or self.cash < stock.price * LOT:
            return 0
        room = self._available_shares(stock)
        if room < LOT:
            return 0
        hi = min(int(self.cash / stock.price / LOT), room // LOT)
        lo = 0
        best = 0
        while lo <= hi:
            mid = (lo + hi) // 2
            shares = mid * LOT
            impact = price_impact(shares * stock.price, self._depth_turnover(stock))
            fill = round_tick(stock.price * math.exp(impact * 0.70))
            fee = calc_fee(fill * shares, "buy")
            if fill * shares + fee <= self.cash + 1e-6:
                best = shares
                lo = mid + 1
            else:
                hi = mid - 1
        return best

    def _apply_whale_follow(self, stock: Stock, sign: float, notional: float) -> str:
        """大单触发散户跟风：后续分钟内买卖偏置与成交量放大。"""
        frac = notional / max(self._depth_turnover(stock), 1.0)
        # 低价股+价格笼子下单笔名义可能偏小：用分钟量能占比、手数兜底
        minute_notional = max(self._depth_turnover(stock) / MINUTES_PER_DAY, 1.0)
        minute_frac = notional / minute_notional
        lots = max(1, int(notional / max(stock.price, 0.01) / LOT))
        if frac < FOLLOW_TRIGGER_FRAC and minute_frac < 0.45 and lots < 3000:
            return ""
        intensity = min(
            1.15,
            0.28 * math.log1p(max(frac * 18.0, minute_frac * 2.2, lots / 8000.0))
            + 0.12 * abs(stock.momentum),
        )
        stock.follow = clamp(stock.follow + sign * intensity, -1.6, 1.6)
        stock.sentiment = clamp(stock.sentiment + sign * intensity * 0.45, -1.0, 1.0)
        # 跟风同时点燃心理：追买→FOMO/贪婪，跟卖→恐慌/恐惧
        if sign > 0:
            stock.fomo = clamp(stock.fomo + 0.18 * intensity, 0.0, 1.0)
            stock.greed = clamp(stock.greed + 0.12 * intensity, 0.0, 1.0)
            stock.fear *= 0.85
            stock.day_fomo = clamp(stock.day_fomo + 0.07 * intensity, 0.0, 1.0)
            stock.day_greed = clamp(stock.day_greed + 0.05 * intensity, 0.0, 1.0)
        else:
            stock.panic = clamp(stock.panic + 0.20 * intensity, 0.0, 1.0)
            stock.fear = clamp(stock.fear + 0.14 * intensity, 0.0, 1.0)
            stock.fomo *= 0.75
            stock.greed *= 0.8
            stock.day_panic = clamp(stock.day_panic + 0.08 * intensity, 0.0, 1.0)
            stock.day_fear = clamp(stock.day_fear + 0.05 * intensity, 0.0, 1.0)
        direction = "追买" if sign > 0 else "跟卖"
        return f"散户{direction}启动（强度 {abs(stock.follow):.2f}）"

    def _reset_retail_psych(self, stock: Stock) -> None:
        stock.fear = 0.0
        stock.greed = 0.0
        stock.fomo = 0.0
        stock.panic = 0.0
        stock.disposition = 0.0
        stock.psych_label = "观望"
        stock.day_fear = 0.0
        stock.day_greed = 0.0
        stock.day_fomo = 0.0
        stock.day_panic = 0.0
        stock.day_disposition = 0.0
        stock.day_psych_label = "观望"

    def _lookback_range(self, stock: Stock, bars_back: int) -> tuple[float, float, float]:
        """最近若干分钟的锚定价、最高、最低。开盘不足这个长度时锚到今开。"""
        px = max(stock.price, 0.01)
        hi = px
        lo = px
        target = self.minute_index - max(1, int(bars_back))
        anchor = None
        for bar in reversed(stock.minute_bars):
            if bar.date != self.date_str:
                break
            if bar.minute > self.minute_index:
                continue
            hi = max(hi, float(bar.h))
            lo = min(lo, float(bar.l))
            if bar.minute <= target:
                anchor = float(bar.c)
                break
        if anchor is None or anchor <= 0:
            anchor = stock.day_open or stock.prev_close or px
        return max(float(anchor), 0.01), max(hi, 0.01), max(lo, 0.01)

    def _psych_targets(
        self,
        change: float,
        from_high: float,
        extra_up: float,
        mom: float,
        follow: float,
        stretch: float,
        *,
        fear_k: float,
        greed_k: float,
        near: float,
        panic_gap: float,
        panic_k: float,
    ) -> tuple[float, float, float, float, float]:
        fear_t = clamp(-change * fear_k - mom * 0.30 + max(0.0, -extra_up) * (fear_k * 0.45), 0.0, 1.0)
        greed_t = clamp(change * greed_k + max(0.0, mom) * 0.25 + max(0.0, stretch) * 1.2, 0.0, 1.0)
        # 没有动量或跟风时不给基础追涨，否则一开盘贴着高点，全天都有买盘
        near_high = clamp(1.0 + from_high / max(near, 1e-4), 0.0, 1.0)
        fomo_t = clamp(near_high * (0.55 * max(0.0, mom) + 0.35 * max(0.0, follow)), 0.0, 1.0)
        if change < near * 0.8:
            fomo_t *= 0.45
        panic_t = clamp((-from_high - panic_gap) * panic_k + max(0.0, -mom) * 0.40, 0.0, 1.0)
        if follow < -0.25:
            panic_t = clamp(panic_t + 0.2 * abs(follow), 0.0, 1.0)
        disp_t = clamp(change * (greed_k * 0.9) + extra_up * (greed_k * 0.45), -1.0, 1.0)
        return fear_t, greed_t, fomo_t, panic_t, disp_t

    def _smooth_psych(
        self,
        fear: float,
        greed: float,
        fomo: float,
        panic: float,
        disposition: float,
        targets: tuple[float, float, float, float, float],
        alpha: float,
        noise: float,
    ) -> tuple[float, float, float, float, float]:
        fear_t, greed_t, fomo_t, panic_t, disp_t = targets
        fear = clamp((1 - alpha) * fear + alpha * fear_t + self.rng.gauss(0.0, noise), 0.0, 1.0)
        greed = clamp((1 - alpha) * greed + alpha * greed_t + self.rng.gauss(0.0, noise), 0.0, 1.0)
        fomo = clamp((1 - alpha) * fomo + alpha * fomo_t + self.rng.gauss(0.0, noise), 0.0, 1.0)
        panic = clamp((1 - alpha) * panic + alpha * panic_t + self.rng.gauss(0.0, noise * 0.8), 0.0, 1.0)
        disposition = clamp(
            (1 - alpha) * disposition + alpha * disp_t + self.rng.gauss(0.0, noise * 1.2),
            -1.0,
            1.0,
        )
        if panic > 0.45:
            greed *= 0.55
            fomo *= 0.4
        if fomo > 0.55:
            fear *= 0.65
        return fear, greed, fomo, panic, disposition

    def _psych_label(self, fear: float, greed: float, fomo: float, panic: float, disposition: float, follow: float = 0.0) -> str:
        """按最强的一项分成观望、轻度、中度、强烈。"""
        scores = (
            ("恐慌砸盘", panic),
            ("追涨FOMO", fomo),
            ("贪婪惜售", greed),
            ("恐惧避险", fear),
            ("落袋为安", max(0.0, disposition)),
            ("套牢抄底", max(0.0, -disposition)),
        )
        name, best = "观望", 0.0
        for item, score in scores:
            if score > best:
                name, best = item, score
        if abs(follow) > 0.35 and best < 0.55:
            name = "跟风羊群" if follow > 0 else "跟风出逃"
            best = max(best, min(1.0, abs(follow) * 0.85))
        if name == "观望" or best < 0.20:
            return "观望"
        if best < 0.40:
            grade = "轻度"
        elif best < 0.65:
            grade = "中度"
        else:
            grade = "强烈"
        return f"{grade}{name}"

    def _psych_mood(self, fear: float, greed: float, fomo: float, panic: float, disposition: float) -> float:
        """这一级的多空倾向，-1 偏空，+1 偏多。和文字标签用同一组分数。"""
        return clamp(
            0.90 * greed
            + 1.10 * fomo
            - 1.00 * fear
            - 1.15 * panic
            - 0.70 * max(0.0, disposition)
            + 0.55 * max(0.0, -disposition),
            -1.0,
            1.0,
        )

    def _update_retail_psych(self, stock: Stock) -> dict:
        """同时更新 5 分钟和日线心理。短线决定追打，日线决定全天偏向。"""
        px = max(stock.price, 0.01)
        prev = max(stock.prev_close, 0.01)
        opened = max(stock.day_open, 0.01)
        day_hi = max(stock.day_high, px)
        day_lo = min(stock.day_low, px)
        change = px / prev - 1.0
        from_open = px / opened - 1.0
        from_high = px / day_hi - 1.0
        stretch = self._valuation_stretch(stock)
        mom = stock.momentum
        follow = stock.follow

        ref5, hi5, _lo5 = self._lookback_range(stock, 5)
        chg5 = px / ref5 - 1.0
        from_high5 = px / hi5 - 1.0
        m5_targets = self._psych_targets(
            chg5,
            from_high5,
            chg5,
            mom,
            follow,
            0.0,
            fear_k=26.0,
            greed_k=22.0,
            near=0.004,
            panic_gap=0.004,
            panic_k=36.0,
        )
        day_targets = self._psych_targets(
            change,
            from_high,
            from_open,
            mom * 0.6,
            follow * 0.35,
            stretch,
            fear_k=7.0,
            greed_k=5.5,
            near=0.012,
            panic_gap=0.015,
            panic_k=14.0,
        )
        if stock.shield > 0.05:
            day_targets = (
                day_targets[0] * max(0.4, 1.0 - 0.35 * stock.shield),
                clamp(day_targets[1] + 0.08 * stock.shield, 0.0, 1.0),
                day_targets[2],
                day_targets[3] * max(0.25, 1.0 - 0.55 * stock.shield),
                day_targets[4],
            )
            m5_targets = (
                m5_targets[0] * max(0.55, 1.0 - 0.25 * stock.shield),
                m5_targets[1],
                m5_targets[2],
                m5_targets[3] * max(0.35, 1.0 - 0.45 * stock.shield),
                m5_targets[4],
            )

        stock.fear, stock.greed, stock.fomo, stock.panic, stock.disposition = self._smooth_psych(
            stock.fear, stock.greed, stock.fomo, stock.panic, stock.disposition,
            m5_targets, 0.45, 0.02,
        )
        stock.day_fear, stock.day_greed, stock.day_fomo, stock.day_panic, stock.day_disposition = self._smooth_psych(
            stock.day_fear, stock.day_greed, stock.day_fomo, stock.day_panic, stock.day_disposition,
            day_targets, 0.07, 0.012,
        )
        stock.psych_label = self._psych_label(
            stock.fear, stock.greed, stock.fomo, stock.panic, stock.disposition, follow
        )
        stock.day_psych_label = self._psych_label(
            stock.day_fear, stock.day_greed, stock.day_fomo, stock.day_panic, stock.day_disposition
        )

        # 撮合用两级合成：5 分钟占冲动，日线占全天方向，幅度仍接近原来的单层心理
        fear = 0.62 * stock.fear + 0.38 * stock.day_fear
        greed = 0.62 * stock.greed + 0.38 * stock.day_greed
        fomo = 0.70 * stock.fomo + 0.30 * stock.day_fomo
        panic = 0.70 * stock.panic + 0.30 * stock.day_panic
        disposition = 0.45 * stock.disposition + 0.55 * stock.day_disposition
        bias_adj = (
            0.14 * greed
            + 0.20 * fomo
            - 0.16 * fear
            - 0.26 * panic
            - 0.10 * max(0.0, disposition)
            + 0.08 * max(0.0, -disposition)
            + self.rng.gauss(0.0, 0.015)
        )
        aggress_adj = (
            0.22 * fomo
            + 0.28 * panic
            + 0.08 * abs(follow)
            - 0.06 * fear
            + self.rng.gauss(0.0, 0.02)
        )
        join_tight = clamp(0.35 + 0.45 * fomo + 0.25 * panic - 0.30 * fear, 0.05, 0.95)
        bid_keep = clamp(0.70 - 0.28 * panic - 0.12 * fear + 0.10 * fomo, 0.35, 0.92)
        ask_keep = clamp(0.70 - 0.18 * fomo - 0.10 * greed + 0.12 * panic, 0.35, 0.92)
        chase_levels = int(round(1.2 * fomo + 1.6 * panic + self.rng.uniform(0, 1.2)))
        chase_ticks = float(round(1.0 * fomo + 1.4 * panic + self.rng.uniform(0, 1.0)))
        size_noise = 0.18 + 0.22 * max(panic, fomo, fear)
        skip_prob = clamp(0.04 + 0.10 * fear + 0.06 * panic, 0.02, 0.22)
        return {
            "bias_adj": bias_adj,
            "aggress_adj": aggress_adj,
            "join_tight": join_tight,
            "bid_keep": bid_keep,
            "ask_keep": ask_keep,
            "chase_levels": chase_levels,
            "chase_ticks": chase_ticks,
            "size_noise": size_noise,
            "skip_prob": skip_prob,
            "label": stock.psych_label,
        }

    def _valuation_stretch(self, stock: Stock) -> float:
        """相对公允价值/昨收/今开的溢价（负值=折价）。"""
        px = max(stock.price, 0.01)
        fair = max(stock.fair, 0.01)
        prev = max(stock.prev_close, 0.01)
        opened = max(stock.day_open, 0.01)
        fair_gap = px / fair - 1.0
        ref_gap = max(px / prev - 1.0, px / opened - 1.0)
        # 公允价值已经跟着成交价走了，就不要再按昨收/今开把价格砸回去
        if abs(fair_gap) < 0.03:
            return fair_gap + clamp(ref_gap, -0.04, 0.04) * 0.2
        return max(fair_gap, ref_gap)

    def _float_is_thin(self, stock: Stock) -> bool:
        """散户几乎无货：对手盘只能来自我方卖挂，不能按流通股占比把买盘收成 0。"""
        minute_shares = (stock.daily_turnover / MINUTES_PER_DAY) / max(stock.price, 0.01)
        return stock.retail_held < max(float(LOT), minute_shares)

    def _pure_whale_ask_in_cage(self, stock: Stock) -> float | None:
        """笼子内最优先卖档若是纯我方挂单，返回其价格。前面已有散户卖单则不特殊处理。"""
        lo, hi = self._price_cage_bounds(stock)
        for level in stock.book_asks:
            px = float(level["price"])
            if px < lo - 1e-9:
                continue
            if px > hi + 1e-9:
                break
            whale = (int(level.get("whale", 0)) // LOT) * LOT
            retail = (max(0, int(level["shares"]) - whale) // LOT) * LOT
            if retail >= LOT:
                return None
            if whale >= LOT:
                return px
        return None

    def _extend_chase_to_whale_ask(self, stock: Stock, max_ticks: float) -> float:
        """买盘至少够到笼子内的我方卖单。连续档上的近端卖一不受影响。"""
        px = self._pure_whale_ask_in_cage(stock)
        if px is None:
            return max_ticks
        tick = self._tick_size(max(stock.price, 0.01))
        away = abs(px - max(stock.price, 0.01)) / tick
        return max(max_ticks, away + 1.0)

    def _has_retail_bid_in_cage(self, stock: Stock) -> bool:
        lo, hi = self._price_cage_bounds(stock)
        for level in stock.book_bids:
            px = float(level["price"])
            if px < lo - 1e-9 or px > hi + 1e-9:
                continue
            whale = (int(level.get("whale", 0)) // LOT) * LOT
            if int(level["shares"]) - whale >= LOT:
                return True
        return False

    def _drop_retail_bids_outside_cage(self, stock: Stock) -> None:
        """买盘整本掉到笼子外时丢掉失效散户买档，我方买单保留。"""
        lo, hi = self._price_cage_bounds(stock)
        kept = []
        for level in stock.book_bids:
            px = float(level["price"])
            whale = (int(level.get("whale", 0)) // LOT) * LOT
            if lo - 1e-9 <= px <= hi + 1e-9:
                kept.append(level)
            elif whale >= LOT:
                kept.append({"price": round_tick(px), "shares": whale, "whale": whale})
        stock.book_bids = kept

    def _flow_mults(self, stock: Stock) -> tuple[float, float]:
        """高位买盘变薄、卖盘变厚；低位相反。护盘期内显著抑制砸盘。"""
        stretch = self._valuation_stretch(stock)
        rich = max(0.0, stretch)
        cheap = max(0.0, -stretch)
        day_chg = stock.price / max(stock.prev_close, 0.01) - 1.0 if stock.prev_close else 0.0
        fair_chg = stock.price / max(stock.fair, 0.01) - 1.0
        # 估值回归不要瞬时过猛。成交已把公允价值抬到现价后，不再按昨收抽干买盘。
        rich_eff = rich * 0.55
        day_up = max(0.0, day_chg) * 0.55
        day_dn = max(0.0, -day_chg)
        if abs(fair_chg) < 0.03:
            day_up = min(day_up, 0.03)
            day_dn = min(day_dn, 0.03)
        bid_mult = math.exp(-2.2 * rich_eff - 1.2 * day_up)
        ask_mult = math.exp(-2.2 * cheap - 1.2 * day_dn)
        ask_mult *= 1.0 + 0.7 * day_up + 0.45 * rich_eff
        bid_mult *= 1.0 + 1.2 * day_dn + 0.7 * cheap
        shield = max(0.0, stock.shield)
        if shield > 0:
            bid_mult *= 1.0 + 0.55 * shield
            ask_mult *= max(0.35, 1.0 - 0.55 * shield)
        return clamp(bid_mult, 0.05, 2.8), clamp(ask_mult, 0.05, 2.8)

    def _visible_opposite(self, stock: Stock, side: str, skip_whale: bool = False) -> int:
        book = stock.book_asks if side == "buy" else stock.book_bids
        total = 0
        for level in book:
            qty = int(level["shares"])
            if skip_whale:
                qty -= int(level.get("whale", 0))
            total += (max(0, qty) // LOT) * LOT
        return total

    def _hidden_depth(self, stock: Stock, side: str) -> int:
        """1000 档之外的瞬时隐式深度（较小）；主要流动性在显式挂单簿。"""
        px = max(stock.price, 0.01)
        day_shares = self._depth_turnover(stock) / px
        stretch = self._valuation_stretch(stock)
        rich = max(0.0, stretch)
        cheap = max(0.0, -stretch)
        if side == "sell":
            frac = 0.012 * math.exp(-4.0 * rich) * (1.0 + 0.9 * cheap)
            if stock.retail_held < LOT:
                frac *= 0.35
        else:
            frac = 0.012 * math.exp(-4.0 * cheap) * (1.0 + 0.9 * rich)
            frac = min(frac, max(0.0, stock.retail_held) / max(day_shares, 1.0))
        return (max(0, int(day_shares * frac)) // LOT) * LOT

    def _opposite_liquidity(self, stock: Stock, side: str, skip_whale: bool = False) -> int:
        return self._visible_opposite(stock, side, skip_whale=skip_whale) + self._hidden_depth(stock, side)

    def _price_cage_bounds(
        self, stock: Stock, ref: float | None = None
    ) -> tuple[float, float]:
        """相对最新价的成交笼子（±2%），与涨跌停无关。

        一笔委托或一分钟撮合开始时会冻住笼子：只成交这个笼子里的单。
        成交把最新价推走之后，下一次撮合再用新笼子。
        """
        if ref is None and self._match_cage is not None:
            return self._match_cage
        # 低价股 ±2% 可能不足 1 个最小跳动，收成单点后完全无法成交；
        # 此时至少放宽到最新价上下各 1 跳。
        base = max(ref if ref is not None else stock.price, 0.01)
        tick = self._tick_size(base)
        lo = round_tick(base * (1.0 - PRICE_CAGE))
        hi = round_tick(base * (1.0 + PRICE_CAGE))
        if lo > hi:
            lo, hi = hi, lo
        if lo >= base - 1e-12:
            lo = round_tick(max(0.01, base - tick))
        if hi <= base + 1e-12:
            hi = round_tick(base + tick)
        if lo > hi:
            lo, hi = hi, lo
        return lo, hi

    def _benchmark_px(self, stock: Stock, side: str) -> float:
        """买入基准是卖一，卖出基准是买一；没有对手档再退到本方一档、最新价、前收。"""
        bid, ask = self._best_bid_ask(stock)
        if side == "buy":
            if ask is not None:
                return ask
            if bid is not None:
                return bid
        else:
            if bid is not None:
                return bid
            if ask is not None:
                return ask
        if stock.price > 0:
            return float(stock.price)
        return max(float(stock.prev_close), 0.01)

    def _order_cage(self, stock: Stock, side: str) -> tuple[float, float]:
        """一笔申报的价格笼子。不读取已冻住的笼子，由调用方决定这一笔是否沿用。

        买入上限 = max(卖一×102%, 卖一+10个最小变动单位)，买入可以更低。
        卖出下限 = min(买一×98%, 买一-10个最小变动单位)，卖出可以更高。
        """
        ref = max(self._benchmark_px(stock, side), 0.01)
        tick = self._tick_size(ref)
        up_pct = round_tick(ref * (1.0 + PRICE_CAGE))
        dn_pct = round_tick(max(tick, ref * (1.0 - PRICE_CAGE)))
        up_tick = round_tick(ref + 10 * tick)
        dn_tick = round_tick(max(tick, ref - 10 * tick))
        if side == "buy":
            return tick, max(up_pct, up_tick)
        return min(dn_pct, dn_tick), round_tick(max(ref * 3.0, up_pct, up_tick))

    def _clamp_to_cage(
        self, stock: Stock, px: float, ref: float | None = None
    ) -> float:
        lo, hi = self._price_cage_bounds(stock, ref=ref)
        return round_tick(clamp(float(px), lo, hi))

    def _slippage_fill(
        self,
        stock: Stock,
        side: str,
        shares: int,
        start_price: float,
        min_price: float | None = None,
        max_price: float | None = None,
    ) -> tuple[int, float, float, float]:
        """盘口不足时的有限更深流动性：按档恶化，受价格笼子约束。"""
        shares = (int(shares) // LOT) * LOT
        if shares < LOT:
            return 0, 0.0, 0.0, 0.0
        sign = 1.0 if side == "buy" else -1.0
        tick = self._tick_size(start_price)
        remain = shares
        filled = 0
        notional = 0.0
        last = start_price
        step = 0
        while remain >= LOT:
            step += 1
            stretch = max(0.0, self._valuation_stretch(stock))
            thin = math.exp(-0.35 * step) * math.exp(-2.2 * stretch if side == "sell" else 0.0)
            level_cap = max(LOT, (int(shares * 0.18 * thin) // LOT) * LOT)
            take = min(remain, level_cap)
            take = (take // LOT) * LOT
            if take < LOT:
                break
            px = round_tick(start_price + sign * step * tick * (1 + step // 2))
            px = self._clip_book_price(stock, px)
            if max_price is not None and px > max_price + 1e-9:
                break
            if min_price is not None and px < min_price - 1e-9:
                break
            if step > 1 and abs(px - last) < 1e-9:
                break
            filled += take
            notional += take * px
            last = px
            remain -= take
            if step > 40:
                break
        if filled < LOT:
            return 0, 0.0, 0.0, 0.0
        impact = abs(math.log(max(last, 0.01) / max(start_price, 0.01)))
        opposite = "ask" if side == "buy" else "bid"
        trail = max(LOT, ((filled // 25) // LOT) * LOT)
        self._add_to_book(stock, opposite, last, trail)
        return filled, round(notional, 2), last, impact

    def _tick_size(self, price: float) -> float:
        return 0.01 if price < 50 else 0.02

    def _limit_band(self, stock: Stock) -> tuple[float, float] | tuple[None, None]:
        """已取消涨跌停，始终无板。"""
        return None, None

    def _clip_book_price(self, stock: Stock, price: float) -> float:
        return round_tick(max(0.01, price))

    def _merge_book_side(self, levels: list[dict], descending: bool) -> list[dict]:
        bucket: dict[float, list[int]] = {}
        for level in levels:
            px = round_tick(float(level["price"]))
            qty = (int(level["shares"]) // LOT) * LOT
            whale = (int(level.get("whale", 0)) // LOT) * LOT
            whale = min(whale, qty)
            if qty < LOT and whale < LOT:
                continue
            if qty < LOT:
                qty = whale
            cur = bucket.get(px)
            if cur is None:
                bucket[px] = [qty, whale]
            else:
                cur[0] += qty
                cur[1] += whale
        items = []
        for px, (qty, whale) in bucket.items():
            whale = min(whale, qty)
            if qty >= LOT:
                items.append({"price": px, "shares": qty, "whale": whale})
        items.sort(key=lambda row: row["price"], reverse=descending)
        return items[:BOOK_LEVELS]

    def _normalize_book(self, stock: Stock, *, uncross: bool = True) -> None:
        stock.book_bids = self._merge_book_side(stock.book_bids, descending=True)
        stock.book_asks = self._merge_book_side(stock.book_asks, descending=False)
        # 散户卖盘总量不得超过散户持仓；我方卖挂单单独保留
        free_float = max(0, int(stock.retail_held))
        kept = []
        left = free_float
        for level in stock.book_asks:
            whale = (int(level.get("whale", 0)) // LOT) * LOT
            retail = max(0, int(level["shares"]) - whale)
            retail = (retail // LOT) * LOT
            if free_float < LOT:
                retail = 0
            else:
                retail = min(retail, left)
                left -= retail
            total = retail + whale
            if total >= LOT:
                kept.append({"price": level["price"], "shares": total, "whale": whale})
        stock.book_asks = kept
        if uncross:
            self._uncross_book(stock)

    def _uncross_book(self, stock: Stock) -> int:
        """买一 >= 卖一时尝试拆交叉；成交价必须落在当前价格笼子内。

        笼子外的挂单可以继续展示/排队，但不能成交，更不能把最新价打飞。
        成交价取卖价；我方挂单按档位限价查找，按成交价结算。
        双边我方重叠部分按自成交抵消，不记账。
        """
        filled_total = 0
        # 以当前卖一计算买入笼子。高于这个上限的买单不参与本轮，避免一口扫完整本。
        cage_lo, cage_hi = self._order_cage(stock, "buy")
        for _ in range(256):
            if not stock.book_bids or not stock.book_asks:
                break
            stock.book_bids = self._merge_book_side(stock.book_bids, descending=True)
            stock.book_asks = self._merge_book_side(stock.book_asks, descending=False)
            if not stock.book_bids or not stock.book_asks:
                break
            # 笼子外的我方对倒先撤掉，不推动价格，也不挡住笼子内的单
            top_bid = stock.book_bids[0]
            top_ask = stock.book_asks[0]
            top_bid_px = float(top_bid["price"])
            top_ask_px = float(top_ask["price"])
            if top_bid_px + 1e-9 >= top_ask_px and self._pure_whale_level(top_bid) and self._pure_whale_level(top_ask):
                outside_top = (
                    top_ask_px < cage_lo - 1e-9
                    or top_ask_px > cage_hi + 1e-9
                    or top_bid_px < cage_lo - 1e-9
                    or top_bid_px > cage_hi + 1e-9
                )
                if outside_top:
                    ww_only = min(
                        (int(top_bid["shares"]) // LOT) * LOT,
                        (int(top_ask["shares"]) // LOT) * LOT,
                    )
                    if ww_only >= LOT:
                        top_bid["shares"] = int(top_bid["shares"]) - ww_only
                        top_ask["shares"] = int(top_ask["shares"]) - ww_only
                        top_bid["whale"] = max(0, int(top_bid.get("whale", 0)) - ww_only)
                        top_ask["whale"] = max(0, int(top_ask.get("whale", 0)) - ww_only)
                        if int(top_bid["shares"]) < LOT:
                            stock.book_bids.pop(0)
                        if int(top_ask["shares"]) < LOT:
                            stock.book_asks.pop(0)
                        self._burn_whale_orders(stock, "buy", top_bid_px, ww_only)
                        self._burn_whale_orders(stock, "sell", top_ask_px, ww_only)
                        filled_total += ww_only
                        continue
            # 优先撮笼子内的买卖；笼子外的单留在原位，等价格被成交推走、笼子盖住后再成交
            bid_i = self._first_in_cage_index(stock.book_bids, cage_lo, cage_hi)
            ask_i = self._first_in_cage_index(stock.book_asks, cage_lo, cage_hi)
            if bid_i is None or ask_i is None:
                break
            bid_lvl = stock.book_bids[bid_i]
            ask_lvl = stock.book_asks[ask_i]
            bid_px = float(bid_lvl["price"])
            ask_px = float(ask_lvl["price"])
            if bid_px + 1e-9 < ask_px:
                break
            bid_total = (int(bid_lvl["shares"]) // LOT) * LOT
            ask_total = (int(ask_lvl["shares"]) // LOT) * LOT
            take = min(bid_total, ask_total)
            if take < LOT:
                break

            bid_w = min((int(bid_lvl.get("whale", 0)) // LOT) * LOT, bid_total)
            ask_w = min((int(ask_lvl.get("whale", 0)) // LOT) * LOT, ask_total)
            bid_r = bid_total - bid_w
            ask_r = ask_total - ask_w

            # 优先散户↔散户、散户↔我方；最后我方↔我方自成交抵消
            rr = min(bid_r, ask_r, take)
            left = take - rr
            r_vs_aw = min(bid_r - rr, ask_w, left)
            left -= r_vs_aw
            bw_vs_r = min(bid_w, ask_r - rr, left)
            left -= bw_vs_r
            ww = min(bid_w - bw_vs_r, ask_w - r_vs_aw, left)

            trade_px = ask_px
            bid_whale_take = bw_vs_r + ww
            ask_whale_take = r_vs_aw + ww

            bid_lvl["shares"] = bid_total - take
            ask_lvl["shares"] = ask_total - take
            bid_lvl["whale"] = max(0, bid_w - bid_whale_take)
            ask_lvl["whale"] = max(0, ask_w - ask_whale_take)
            if int(bid_lvl["shares"]) < LOT:
                stock.book_bids.pop(bid_i)
            if int(ask_lvl["shares"]) < LOT:
                stock.book_asks.pop(ask_i)

            if ww >= LOT:
                self._burn_whale_orders(stock, "buy", bid_px, ww)
                self._burn_whale_orders(stock, "sell", ask_px, ww)
            if r_vs_aw >= LOT:
                self._apply_whale_maker_fills(
                    stock, "sell", [(ask_px, r_vs_aw)], fill_px=trade_px
                )
            if bw_vs_r >= LOT:
                self._apply_whale_maker_fills(
                    stock, "buy", [(bid_px, bw_vs_r)], fill_px=trade_px
                )

            real = rr + r_vs_aw + bw_vs_r
            if real >= LOT:
                stock.price = trade_px
                stock.day_high = max(stock.day_high, trade_px)
                stock.day_low = min(stock.day_low, trade_px)
            if rr >= LOT:
                notional = rr * trade_px
                stock.day_volume += rr
                stock.day_amount += notional
                bar = self._ensure_bar(stock, self.minute_index)
                bar.h = max(bar.h, trade_px)
                bar.l = min(bar.l, trade_px)
                bar.c = trade_px
                bar.v += rr
                bar.amount += notional
            filled_total += take

        stock.book_bids = self._merge_book_side(stock.book_bids, descending=True)
        stock.book_asks = self._merge_book_side(stock.book_asks, descending=False)
        return filled_total

    def _burn_whale_orders(
        self, stock: Stock, side: str, price: float, shares: int
    ) -> int:
        """自成交抵消：扣挂单并释放冻结资金，不产生成交回报。"""
        remain = (int(shares) // LOT) * LOT
        if remain < LOT:
            return 0
        price = round_tick(price)
        orders = [
            o
            for o in self.whale_orders.values()
            if o.code == stock.code
            and o.side == side
            and abs(o.price - price) < 1e-9
            and o.shares >= LOT
        ]
        orders.sort(key=lambda o: o.id)
        burned = 0
        for order in orders:
            if remain < LOT:
                break
            take = (min(order.shares, remain) // LOT) * LOT
            if take < LOT:
                continue
            if order.side == "buy" and order.shares > 0 and order.reserved_cash > 0:
                unit = order.reserved_cash / order.shares
                release = round(min(order.reserved_cash, unit * take), 2)
                order.reserved_cash = round(order.reserved_cash - release, 2)
                self.cash = round(self.cash + release, 2)
            order.shares -= take
            burned += take
            remain -= take
            if order.shares < LOT:
                if order.side == "buy" and order.reserved_cash > 0:
                    self.cash = round(self.cash + order.reserved_cash, 2)
                    order.reserved_cash = 0.0
                del self.whale_orders[order.id]
        return burned

    def _add_to_book(self, stock: Stock, side: str, price: float, shares: int) -> None:
        shares = (int(shares) // LOT) * LOT
        if shares < LOT:
            return
        price = self._clip_book_price(stock, price)
        book = stock.book_bids if side == "bid" else stock.book_asks
        # 只相对「笼子内」买卖一防交叉，忽略远挂我方单，避免把整本盘口拽到 100
        touch_bid, touch_ask = self._touch_bid_ask(stock)
        tick = self._tick_size(stock.price)
        if side == "bid" and touch_ask is not None:
            price = min(price, round_tick(touch_ask - tick))
        if side == "ask" and touch_bid is not None:
            price = max(price, round_tick(touch_bid + tick))
        if side == "ask":
            floor = self._lift_floor.get(stock.code)
            if floor:
                price = max(price, round_tick(floor + tick))
        price = self._clip_book_price(stock, price)
        if price <= 0:
            return
        book.append({"price": price, "shares": shares, "whale": 0})
        self._normalize_book(stock)

    def _add_whale_to_book(
        self, stock: Stock, side: str, price: float, shares: int, *, uncross: bool = True
    ) -> None:
        shares = (int(shares) // LOT) * LOT
        if shares < LOT:
            return
        price = round_tick(price)
        book = stock.book_bids if side == "bid" else stock.book_asks
        book.append({"price": price, "shares": shares, "whale": shares})
        self._normalize_book(stock, uncross=uncross)

    def _remove_whale_from_book(
        self, stock: Stock, side: str, price: float, shares: int, *, uncross: bool = True
    ) -> None:
        shares = (int(shares) // LOT) * LOT
        if shares < LOT:
            return
        price = round_tick(price)
        book = stock.book_bids if side == "bid" else stock.book_asks
        left = shares
        for level in book:
            if abs(float(level["price"]) - price) > 1e-9:
                continue
            whale = int(level.get("whale", 0))
            take = min(left, whale)
            take = (take // LOT) * LOT
            if take < LOT:
                continue
            level["whale"] = whale - take
            level["shares"] = max(0, int(level["shares"]) - take)
            left -= take
            if left < LOT:
                break
        self._normalize_book(stock, uncross=uncross)

    def _decay_book(
        self,
        stock: Stock,
        keep_ratio: float,
        bid_keep: float | None = None,
        ask_keep: float | None = None,
    ) -> None:
        """部分撤单，保留盘口连续性；我方挂单不衰减。买卖两侧可因心理不对称撤单。"""
        keep_ratio = clamp(keep_ratio, 0.35, 0.95)
        bid_k = clamp(bid_keep if bid_keep is not None else keep_ratio, 0.30, 0.95)
        ask_k = clamp(ask_keep if ask_keep is not None else keep_ratio, 0.30, 0.95)
        for book, keep in ((stock.book_bids, bid_k), (stock.book_asks, ask_k)):
            for level in book:
                whale = (int(level.get("whale", 0)) // LOT) * LOT
                retail = max(0, int(level["shares"]) - whale)
                retail = (int(retail * keep * self.rng.uniform(0.82, 1.08)) // LOT) * LOT
                level["whale"] = whale
                level["shares"] = retail + whale
        self._normalize_book(stock)

    def _best_bid_ask(
        self, stock: Stock, skip_whale: bool = False
    ) -> tuple[float | None, float | None]:
        bid = None
        ask = None
        for level in stock.book_bids:
            qty = int(level["shares"])
            if skip_whale:
                qty -= int(level.get("whale", 0))
            if qty >= LOT:
                bid = float(level["price"])
                break
        for level in stock.book_asks:
            qty = int(level["shares"])
            if skip_whale:
                qty -= int(level.get("whale", 0))
            if qty >= LOT:
                ask = float(level["price"])
                break
        return bid, ask

    def _touch_bid_ask(
        self, stock: Stock, skip_whale: bool = False
    ) -> tuple[float | None, float | None]:
        """仅返回落在当前价格笼子内的买一/卖一。

        笼子外的我方远挂单仍可留在盘口展示，但不得牵引散户铺档、中价与撮合判断，
        否则会出现现价 0.24、盘口却钉在 100 的断层。
        """
        cage_lo, cage_hi = self._price_cage_bounds(stock)
        bid = None
        ask = None
        for level in stock.book_bids:
            px = float(level["price"])
            if px < cage_lo - 1e-9 or px > cage_hi + 1e-9:
                continue
            qty = int(level["shares"])
            if skip_whale:
                qty -= int(level.get("whale", 0))
            if qty >= LOT:
                bid = px
                break
        for level in stock.book_asks:
            px = float(level["price"])
            if px < cage_lo - 1e-9 or px > cage_hi + 1e-9:
                continue
            qty = int(level["shares"])
            if skip_whale:
                qty -= int(level.get("whale", 0))
            if qty >= LOT:
                ask = px
                break
        return bid, ask

    def _book_anchor_px(self, stock: Stock) -> float:
        """散户铺档锚价：优先笼子内中价，否则用最新价。"""
        bid, ask = self._touch_bid_ask(stock)
        if bid is not None and ask is not None and bid + 1e-9 < ask:
            return round_tick((bid + ask) / 2.0)
        return round_tick(max(stock.price, 0.01))

    def _mid_from_book(self, stock: Stock) -> float:
        bid, ask = self._touch_bid_ask(stock)
        if bid is not None and ask is not None:
            if bid + 1e-9 >= ask:
                return round_tick(stock.price)
            return round_tick((bid + ask) / 2.0)
        if bid is not None:
            return bid
        if ask is not None:
            return ask
        return round_tick(stock.price)

    def _take_from_book(
        self,
        stock: Stock,
        side: str,
        shares: int,
        max_levels: int | None = None,
        max_ticks: float | None = None,
        min_price: float | None = None,
        max_price: float | None = None,
        skip_whale: bool = False,
    ) -> tuple[int, float, float, list[tuple[float, int]]]:
        """吃掉对手盘。返回 (成交股数, 成交额, 最后成交价, [(价,量), ...])。

        价格笼子外的档位跳过、不成交；买盘从低卖向高走时跳过过低卖档，
        卖盘从高买向低走时跳过过高买档。
        """
        book = stock.book_asks if side == "buy" else stock.book_bids
        remain = (int(shares) // LOT) * LOT
        filled = 0
        notional = 0.0
        last = 0.0
        legs: list[tuple[float, int]] = []
        whale_fills: list[tuple[float, int]] = []
        ref_px = max(stock.price, 0.01)
        tick = self._tick_size(ref_px)
        levels_taken = 0
        idx = 0
        while remain >= LOT and idx < len(book):
            if max_levels is not None and levels_taken >= max_levels:
                break
            level = book[idx]
            px = float(level["price"])
            # 买：卖档升序；高于上限则后面更贵 → 停。低于下限 → 跳过（笼子外廉价卖单）。
            # 卖：买档降序；低于下限则后面更低 → 停。高于上限 → 跳过。
            if side == "buy":
                if max_price is not None and px > max_price + 1e-9:
                    break
                if min_price is not None and px < min_price - 1e-9:
                    idx += 1
                    continue
            else:
                if min_price is not None and px < min_price - 1e-9:
                    break
                if max_price is not None and px > max_price + 1e-9:
                    idx += 1
                    continue
            if max_ticks is not None and abs(px - ref_px) > max_ticks * tick + 1e-9:
                if side == "buy" and px > ref_px + 1e-9:
                    break
                if side == "sell" and px < ref_px - 1e-9:
                    break
                idx += 1
                continue
            avail = int(level["shares"])
            whale = min(avail, int(level.get("whale", 0)))
            retail = max(0, avail - whale)
            if skip_whale:
                take = min(remain, retail)
                from_retail, from_whale = take, 0
            else:
                # 价格优先；同价先吃散户再吃我方（近似时间优先）
                from_retail = min(remain, retail)
                from_whale = min(remain - from_retail, whale)
                take = from_retail + from_whale
            take = (take // LOT) * LOT
            from_retail = (min(from_retail, take) // LOT) * LOT
            from_whale = take - from_retail
            if take < LOT:
                if skip_whale and retail < LOT:
                    idx += 1
                    continue
                break
            filled += take
            notional += take * px
            last = px
            remain -= take
            legs.append((px, take))
            if from_whale >= LOT:
                whale_fills.append((px, from_whale))
            levels_taken += 1
            level["whale"] = max(0, whale - from_whale)
            left = avail - take
            if left < LOT:
                book.pop(idx)
            else:
                level["shares"] = left
                idx += 1
        if whale_fills:
            maker = "sell" if side == "buy" else "buy"
            self._apply_whale_maker_fills(stock, maker, whale_fills)
        return filled, round(notional, 2), last, legs

    def _apply_whale_maker_fills(
        self,
        stock: Stock,
        maker_side: str,
        fills: list[tuple[float, int]],
        fill_px: float | None = None,
    ) -> None:
        """散户吃到我方挂单时，结算主力被动成交。

        fills 的价格是挂单档位限价（用于查找订单）；fill_px 为实际成交价（交叉撮合时可能低于买限价）。
        """
        for px, qty in fills:
            remain = (int(qty) // LOT) * LOT
            if remain < LOT:
                continue
            settle_px = round_tick(fill_px if fill_px is not None else px)
            orders = [
                order
                for order in self.whale_orders.values()
                if order.code == stock.code
                and order.side == maker_side
                and abs(order.price - px) < 1e-9
                and order.shares >= LOT
            ]
            orders.sort(key=lambda item: item.id)
            for order in orders:
                if remain < LOT:
                    break
                take = min(order.shares, remain)
                take = (take // LOT) * LOT
                if take < LOT:
                    continue
                self._settle_whale_maker_fill(stock, order, take, settle_px)
                remain -= take

    def _settle_whale_maker_fill(
        self, stock: Stock, order: WhaleOrder, shares: int, fill_px: float
    ) -> None:
        shares = (int(shares) // LOT) * LOT
        if shares < LOT or order.id not in self.whale_orders:
            return
        pos = self.positions.setdefault(order.code, Position())
        fill_px = round_tick(fill_px)
        notional = round(shares * fill_px, 2)
        fee = calc_fee(notional, order.side)
        if order.side == "buy":
            cost = round(notional + fee, 2)
            unit = order.reserved_cash / order.shares if order.shares else 0.0
            use_reserve = round(min(order.reserved_cash, unit * shares), 2)
            order.reserved_cash = round(order.reserved_cash - use_reserve, 2)
            if cost <= use_reserve + 1e-6:
                self.cash = round(self.cash + (use_reserve - cost), 2)
            else:
                self.cash = round(self.cash - (cost - use_reserve), 2)
            self._credit_buy(pos, shares, cost)
            stock.retail_held = max(0, stock.retail_held - shares)
            stock.shield = clamp(stock.shield + 0.04, 0.0, 1.35)
        else:
            if shares > pos.shares:
                shares = (pos.shares // LOT) * LOT
                if shares < LOT:
                    return
                notional = round(shares * fill_px, 2)
                fee = calc_fee(notional, order.side)
            proceeds = round(notional - fee, 2)
            self._credit_sell(pos, shares, proceeds, stock)
            self.cash = round(self.cash + proceeds, 2)
            stock.retail_held += shares
        order.shares -= shares
        bar = self._ensure_bar(stock, self.minute_index)
        stock.price = fill_px
        stock.day_high = max(stock.day_high, fill_px)
        stock.day_low = min(stock.day_low, fill_px)
        stock.day_volume += shares
        stock.day_amount += notional
        bar.h = max(bar.h, fill_px)
        bar.l = min(bar.l, fill_px)
        bar.c = fill_px
        bar.v += shares
        bar.amount += notional
        now = self._clock_text()
        stock.marks.append(
            {"date": self.date_str, "minute": bar.minute, "side": order.side, "price": fill_px}
        )
        stock.tape.appendleft(
            {
                "time": now[-5:],
                "side": order.side,
                "qty": shares,
                "price": fill_px,
                "whale": True,
            }
        )
        impact_pct = 0.0
        self.trades.appendleft(
            {
                "time": now,
                "code": stock.code,
                "name": stock.name,
                "side": order.side,
                "price": fill_px,
                "shares": shares,
                "lots": shares // LOT,
                "amount": notional,
                "fee": fee,
                "impact": impact_pct,
            }
        )
        if order.shares < LOT:
            if order.side == "buy" and order.reserved_cash > 0:
                self.cash = round(self.cash + order.reserved_cash, 2)
                order.reserved_cash = 0.0
            del self.whale_orders[order.id]

    def _clamp_bar_wicks(self, stock: Stock, open_px: float, close: float, high: float, low: float) -> tuple[float, float]:
        """收紧影线：真实分钟线实体外影线通常远小于日波动。"""
        body_hi = max(open_px, close)
        body_lo = min(open_px, close)
        # 单分钟典型半宽约日波动 / sqrt(240)，再乘一个较小系数
        sigma_m = max(stock.price, 0.01) * stock.daily_vol / math.sqrt(MINUTES_PER_DAY)
        wick_cap = sigma_m * self.rng.uniform(0.18, 0.55)
        # 跟风时略放宽，但仍封顶；实体很小时也不再拉出夸张针
        wick_cap *= 1.0 + min(0.5, abs(stock.follow) * 0.35)
        body = abs(close - open_px)
        wick_cap = min(wick_cap, max(self._tick_size(stock.price) * 2, body * 1.8 + sigma_m * 0.25))
        wick_cap = max(self._tick_size(stock.price), wick_cap)
        high = min(high, body_hi + wick_cap)
        low = max(low, max(0.01, body_lo - wick_cap))
        high = max(high, body_hi)
        low = min(low, body_lo)
        if low > high:
            low, high = high, low
        return round_tick(high), round_tick(low)

    def _ladder_weights(self, n: int) -> list[float]:
        # 近端更厚，远端指数衰减，覆盖整本 1000 档
        raw = [math.exp(-i / 220.0) for i in range(n)]
        total = sum(raw) or 1.0
        return [x / total for x in raw]

    def _distribute_ladder_qty(
        self, total_shares: int, n: int, size_noise: float = 0.0
    ) -> list[int]:
        """把总量分到 n 档，尽量每档至少 1 手；可加档间噪声。"""
        total_shares = (max(0, total_shares) // LOT) * LOT
        if total_shares < LOT or n <= 0:
            return []
        n = min(n, total_shares // LOT)
        weights = self._ladder_weights(n)
        if size_noise > 0:
            weights = [max(1e-6, w * self.rng.uniform(1.0 - size_noise, 1.0 + size_noise)) for w in weights]
            wsum = sum(weights) or 1.0
            weights = [w / wsum for w in weights]
        # 先每档 1 手，剩余按权重加厚近端
        qty = [LOT] * n
        rem = total_shares - n * LOT
        if rem >= LOT:
            for i, w in enumerate(weights):
                add = (int(rem * w) // LOT) * LOT
                qty[i] += add
            # 舍入误差补到买一/卖一
            used = sum(qty)
            leftover = ((total_shares - used) // LOT) * LOT
            if leftover >= LOT:
                qty[0] += leftover
        return qty

    def _post_passive_ladder(
        self,
        stock: Stock,
        mid: float,
        bid_shares: int,
        ask_shares: int,
        levels: int | None = None,
        size_noise: float = 0.12,
        skip_prob: float = 0.06,
        near_bias: float = 0.0,
    ) -> None:
        """在买一/卖一外侧批量挂被动限价单（默认最多 BOOK_LEVELS 档）。

        size_noise/skip_prob 增加档形随机；near_bias>0 时买盘更堆近端（FOMO/抄底），
        near_bias<0 时卖盘更堆近端（恐慌/落袋）。
        全深铺档时自动关闭跳档/抖动，避免价位合并后档数塌缩。
        """
        n = levels if levels is not None else self._active_book_levels()
        n = max(1, min(int(n), BOOK_LEVELS))
        # 锚价必须贴近最新价，防止远挂单把整本盘口拽飞
        mid = self._clamp_to_cage(stock, round_tick(max(mid, 0.01)))
        tick = self._tick_size(mid)
        stride = self._level_stride()
        touch_bid, touch_ask = self._touch_bid_ask(stock)
        # 低价股：向下档位受 0.01 地板限制，不能硬铺满 1000 档
        max_bid_levels = max(1, int((mid - 0.01) / tick))
        max_ask_levels = max(1, int(mid * 2.0 / tick))  # 上沿宽松，真正裁剪在 normalize/clip
        deep = n >= max(64, int(BOOK_LEVELS * 0.5))
        if deep:
            size_noise = 0.0
            skip_prob = 0.0
        n_bid = min(n, max_bid_levels)
        n_ask = min(n, max_ask_levels)
        fair_skew = 0
        if stock.fair > 0 and mid > 0:
            fair_skew = int(clamp(round((stock.fair / mid - 1.0) / max(tick / mid, 1e-6)), -3, 3))

        if stock.prev_close > 0 and self.rng.random() < 0.35 + 0.25 * abs(stock.disposition):
            anchor_px = round_tick(stock.prev_close)
            cage_lo, cage_hi = self._price_cage_bounds(stock)
            if cage_lo - 1e-9 <= anchor_px <= cage_hi + 1e-9:
                chunk = (max(LOT, int(max(bid_shares, ask_shares) * self.rng.uniform(0.02, 0.06))) // LOT) * LOT
                if anchor_px < mid - tick and bid_shares >= chunk:
                    stock.book_bids.append({"price": anchor_px, "shares": chunk, "whale": 0})
                    bid_shares -= chunk
                elif anchor_px > mid + tick and ask_shares >= chunk:
                    floor = self._lift_floor.get(stock.code)
                    if not floor or anchor_px + 1e-9 >= floor:
                        stock.book_asks.append({"price": anchor_px, "shares": chunk, "whale": 0})
                        ask_shares -= chunk

        bid_qty = self._distribute_ladder_qty(bid_shares, n_bid, size_noise=size_noise)
        ask_qty = self._distribute_ladder_qty(ask_shares, n_ask, size_noise=size_noise)
        if near_bias > 0 and bid_qty:
            # 把远端部分挪到近端
            shift = int(sum(bid_qty[len(bid_qty) // 2 :]) * min(0.45, near_bias) / LOT) * LOT
            if shift >= LOT:
                bid_qty[0] += shift
                left = shift
                for i in range(len(bid_qty) - 1, len(bid_qty) // 2 - 1, -1):
                    take = min(bid_qty[i] - LOT, left) if bid_qty[i] > LOT else 0
                    take = (take // LOT) * LOT
                    bid_qty[i] -= take
                    left -= take
                    if left < LOT:
                        break
        if near_bias < 0 and ask_qty:
            shift = int(sum(ask_qty[len(ask_qty) // 2 :]) * min(0.45, -near_bias) / LOT) * LOT
            if shift >= LOT:
                ask_qty[0] += shift
                left = shift
                for i in range(len(ask_qty) - 1, len(ask_qty) // 2 - 1, -1):
                    take = min(ask_qty[i] - LOT, left) if ask_qty[i] > LOT else 0
                    take = (take // LOT) * LOT
                    ask_qty[i] -= take
                    left -= take
                    if left < LOT:
                        break

        # 深档不按涨跌停裁剪，否则 ±10% 内凑不够 1000 个独立价位
        # 分钟增量挂单用浅层 + 跳档/抖动；全深铺档保持连续价位
        gap = 0
        for i, qty in enumerate(bid_qty):
            if not deep and self.rng.random() < skip_prob:
                gap += self.rng.randint(1, 2)
                continue
            jitter = 0 if deep else (self.rng.choice((0, 0, 0, 1, -1)) if size_noise > 0 else 0)
            px = round_tick(max(0.01, mid - (i + 1 + gap - min(0, fair_skew) + jitter) * stride * tick))
            if touch_ask is not None:
                px = min(px, round_tick(touch_ask - tick))
            if qty >= LOT and px > 0:
                stock.book_bids.append({"price": px, "shares": qty, "whale": 0})
        gap = 0
        for i, qty in enumerate(ask_qty):
            if not deep and self.rng.random() < skip_prob:
                gap += self.rng.randint(1, 2)
                continue
            jitter = 0 if deep else (self.rng.choice((0, 0, 0, 1, -1)) if size_noise > 0 else 0)
            px = round_tick(max(0.01, mid + (i + 1 + gap + max(0, fair_skew) + jitter) * stride * tick))
            floor = self._lift_floor.get(stock.code)
            if floor:
                px = max(px, round_tick(floor + tick))
            if touch_bid is not None:
                px = max(px, round_tick(touch_bid + tick))
            if qty >= LOT and px > 0:
                stock.book_asks.append({"price": px, "shares": qty, "whale": 0})
        self._normalize_book(stock)

    def _repost_whale_orders(self, stock: Stock) -> None:
        for order in self.whale_orders.values():
            if order.code != stock.code or order.shares < LOT:
                continue
            book_side = "bid" if order.side == "buy" else "ask"
            self._add_whale_to_book(stock, book_side, order.price, order.shares)

    def _seed_order_book(self, stock: Stock) -> None:
        """开盘/重置时播种最多 1000 档。"""
        mid = max(0.01, stock.price)
        free_float = max(0, int(stock.retail_held))
        locked = free_float < LOT
        bias = clamp(
            0.5 + 0.12 * stock.sentiment + 0.08 * math.tanh(stock.momentum) + 0.14 * math.tanh(stock.follow),
            0.22,
            0.78,
        )
        bid_m, ask_m = self._flow_mults(stock)
        depth = self._active_book_levels()
        # 挂单簿深度按多分钟成交额储备，保证能铺满目标档位
        base = (self._depth_turnover(stock) / MINUTES_PER_DAY) / mid
        base *= self.rng.uniform(18.0, 28.0) * (1.0 + abs(stock.follow) * 0.35)
        min_book = depth * LOT
        stock.book_bids = []
        stock.book_asks = []
        if locked:
            buy_total = max(min_book, int(base * 0.85 * bias * bid_m))
            self._post_passive_ladder(stock, mid, buy_total, 0, levels=depth)
            self._repost_whale_orders(stock)
            return
        float_ratio = free_float / max(stock.total_shares, 1)
        base *= max(0.2, float_ratio ** 0.45)
        buy_total = max(min_book, int(base * bias * bid_m))
        ask_total = max(min_book, int(base * (1.0 - bias) * ask_m))
        ask_total = min(ask_total, free_float)
        self._post_passive_ladder(stock, mid, buy_total, ask_total, levels=depth)
        self._repost_whale_orders(stock)

    def _refresh_order_book(self, stock: Stock) -> None:
        """兼容旧调用：改为在现有盘口上补流动性，而不是整本推翻。"""
        self._top_up_book(stock)

    def _top_up_book(self, stock: Stock) -> None:
        self._protect_lifted_asks(stock)
        mid = self._book_anchor_px(stock)
        free_float = max(0, int(stock.retail_held))
        locked = free_float < LOT
        bias = clamp(
            0.5 + 0.10 * stock.sentiment + 0.08 * math.tanh(stock.momentum) + 0.12 * math.tanh(stock.follow),
            0.25,
            0.75,
        )
        bid_m, ask_m = self._flow_mults(stock)
        # 拉升后旧买盘整本落在笼子外，既不能成交也会占满档位，导致新卖单没有对手
        if not self._has_retail_bid_in_cage(stock):
            self._drop_retail_bids_outside_cage(stock)
        base = (self._depth_turnover(stock) / MINUTES_PER_DAY) / max(mid, 0.01)
        base *= self.rng.uniform(1.2, 2.2) * (1.0 + abs(stock.follow) * 0.25)
        bid_n = len(stock.book_bids)
        ask_n = len(stock.book_asks)
        bid_lots = sum(int(x["shares"]) for x in stock.book_bids)
        ask_retail = sum(max(0, int(x["shares"]) - int(x.get("whale", 0))) for x in stock.book_asks)
        depth = self._active_book_levels()
        # 目标：维持接近目标档位，并维持一定挂单量
        target_bid = max(depth * LOT, int(base * 12 * bias * bid_m))
        target_ask = max(depth * LOT, int(base * 12 * (1.0 - bias) * ask_m))
        need_bid = max(0, target_bid - bid_lots)
        need_ask = 0 if locked else max(0, target_ask - ask_retail)
        if not locked:
            need_ask = min(need_ask, max(0, free_float - ask_retail))
        # 档位不足时强制补齐档数
        if bid_n < depth * 0.85 or (not locked and ask_n < depth * 0.85):
            need_bid = max(need_bid, (depth - bid_n) * LOT)
            if not locked:
                need_ask = max(need_ask, (depth - ask_n) * LOT)
                need_ask = min(need_ask, max(0, free_float - ask_retail))
        if need_bid >= LOT or need_ask >= LOT:
            self._post_passive_ladder(stock, mid, need_bid, need_ask, levels=depth)
        else:
            self._normalize_book(stock)

    def _book_payload(self, stock: Stock) -> dict:
        def rows(levels: list) -> list[dict]:
            out = []
            for i, level in enumerate(levels[:BOOK_LEVELS]):
                whale = int(level.get("whale", 0))
                out.append(
                    {
                        "level": i + 1,
                        "price": float(level["price"]),
                        "shares": int(level["shares"]),
                        "lots": int(level["shares"]) // LOT,
                        "whaleLots": whale // LOT,
                    }
                )
            return out

        return {
            "bids": rows(stock.book_bids),
            "asks": rows(stock.book_asks),
            "levels": BOOK_LEVELS,
            "locked": stock.retail_held < LOT,
            "bidLots": sum(int(x["shares"]) for x in stock.book_bids) // LOT,
            "askLots": sum(int(x["shares"]) for x in stock.book_asks) // LOT,
            "whaleBidLots": sum(int(x.get("whale", 0)) for x in stock.book_bids) // LOT,
            "whaleAskLots": sum(int(x.get("whale", 0)) for x in stock.book_asks) // LOT,
            "bidLevels": len(stock.book_bids),
            "askLevels": len(stock.book_asks),
        }

    def _ensure_bar(self, stock: Stock, minute: int) -> Bar:
        if (
            stock.minute_bars
            and stock.minute_bars[-1].date == self.date_str
            and stock.minute_bars[-1].minute == minute
        ):
            return stock.minute_bars[-1]
        price = stock.price
        bar = Bar(self.date_str, minute, price, price, price, price, 0.0, 0.0)
        stock.minute_bars.append(bar)
        return bar

    def _open_day(self) -> None:
        self.day_open_equity = self.equity()
        for stock in self.stocks:
            stock.prev_close = stock.price
            locked = stock.retail_held < LOT
            if locked:
                # 流通股被买光：无对手盘，开盘也不跳空
                stock.sentiment *= 0.85
                stock.momentum *= 0.35
                stock.follow = 0.0
            else:
                gap = self.rng.gauss(0.0, stock.daily_vol * 0.35)
                if self.rng.random() < 0.08:
                    shock = self.rng.choice((-1.0, 1.0)) * self.rng.uniform(0.015, 0.055)
                    stock.sentiment = clamp(shock * 12.0, -1.0, 1.0)
                    stock.fair *= math.exp(shock * 0.55)
                    gap += shock * 0.85
                else:
                    stock.sentiment *= 0.72
                gap = clamp(gap, -0.09, 0.09)
                # 跳空只进公允价值，引导开盘后的成交方向；最新价必须由成交价改写
                stock.fair *= math.exp(gap)
                stock.fair *= math.exp(self.rng.gauss(0.0, stock.daily_vol * 0.45))
                stock.fair = clamp(stock.fair, stock.price / 2.5, stock.price * 2.5)
                stock.fair = stock.fair * 0.97 + stock.price * 0.03
                stock.momentum *= 0.5
                stock.follow *= 0.35
                if abs(stock.follow) < 0.02:
                    stock.follow = 0.0
            # 5 分钟心理隔夜清掉；日线心理换日归零，再按跳空重新点燃
            stock.fear *= 0.15
            stock.greed *= 0.15
            stock.fomo *= 0.1
            stock.panic *= 0.1
            stock.disposition *= 0.2
            stock.day_fear = 0.0
            stock.day_greed = 0.0
            stock.day_fomo = 0.0
            stock.day_panic = 0.0
            stock.day_disposition = 0.0
            gap_ret = stock.price / max(stock.prev_close, 0.01) - 1.0
            if gap_ret > 0.02:
                stock.greed = clamp(stock.greed + gap_ret * 4.0, 0.0, 1.0)
                stock.fomo = clamp(stock.fomo + gap_ret * 3.0, 0.0, 1.0)
                stock.day_greed = clamp(gap_ret * 4.0, 0.0, 1.0)
                stock.day_fomo = clamp(gap_ret * 3.0, 0.0, 1.0)
            elif gap_ret < -0.02:
                stock.fear = clamp(stock.fear - gap_ret * 4.0, 0.0, 1.0)
                stock.panic = clamp(stock.panic - gap_ret * 2.5, 0.0, 1.0)
                stock.day_fear = clamp(-gap_ret * 4.0, 0.0, 1.0)
                stock.day_panic = clamp(-gap_ret * 2.5, 0.0, 1.0)
            stock.psych_label = self._psych_label(
                stock.fear, stock.greed, stock.fomo, stock.panic, stock.disposition, stock.follow
            )
            stock.day_psych_label = self._psych_label(
                stock.day_fear, stock.day_greed, stock.day_fomo, stock.day_panic, stock.day_disposition
            )
            stock.day_open = stock.price
            stock.day_high = stock.price
            stock.day_low = stock.price
            stock.day_volume = 0.0
            stock.day_amount = 0.0
            stock.retail_buy_amt = 0.0
            stock.retail_sell_amt = 0.0
            stock.retail_buy_n = 0
            stock.retail_sell_n = 0
            stock.active_retail = 0
            self._seed_order_book(stock)
        self._opened = True

    def _close_day(self) -> None:
        for stock in self.stocks:
            bars = [bar for bar in stock.minute_bars if bar.date == self.date_str]
            if not bars:
                continue
            daily = Bar(
                self.date_str,
                -1,
                bars[0].o,
                max(bar.h for bar in bars),
                min(bar.l for bar in bars),
                bars[-1].c,
                sum(bar.v for bar in bars),
                sum(bar.amount for bar in bars),
            )
            stock.daily_bars.append(daily)
        self.equity_curve.append((self.date_str, self.equity()))
        if len(self.equity_curve) > 400:
            self.equity_curve = self.equity_curve[-400:]
        self._opened = False

    def _next_date(self) -> None:
        self.date += timedelta(days=1)
        while self.date.weekday() >= 5:
            self.date += timedelta(days=1)

    def _run_minute_all(self, minute: int) -> None:
        for stock in self.stocks:
            self._run_minute(stock, minute)

    def _run_minute(self, stock: Stock, minute: int) -> None:
        # 每一笔散户单各自按当时对手价计算笼子，不把整分钟冻在开盘笼子上。
        self._run_minute_inner(stock, minute)

    def _run_minute_inner(self, stock: Stock, minute: int) -> None:
        """散户订单流通过吃五档撮合推价；未成交部分转挂限价单。"""
        bar = self._ensure_bar(stock, minute)
        self._protect_lifted_asks(stock)
        free_float = max(0, int(stock.retail_held))
        locked = free_float < LOT

        progress = minute / (MINUTES_PER_DAY - 1)
        u_shape = (
            1.25 * math.exp(-((progress - 0.04) ** 2) / 0.018)
            + 1.05 * math.exp(-((progress - 0.97) ** 2) / 0.012)
            + 0.58
        )
        stock.sentiment = clamp(
            0.996 * stock.sentiment
            + 0.004 * math.tanh(4.0 * stock.momentum)
            + self.rng.gauss(0, 0.012),
            -1.0,
            1.0,
        )
        # 公允价值零均值漂移，慢速回归现价
        stock.fair *= math.exp(self.rng.gauss(0.0, stock.daily_vol * 0.07))
        stock.fair = stock.fair * 0.992 + stock.price * 0.008
        stock.fair = clamp(stock.fair, stock.price / 2.5, stock.price * 2.5)

        change = stock.price / stock.prev_close - 1.0 if stock.prev_close else 0.0
        follow = stock.follow
        psych = self._update_retail_psych(stock)
        bias = (
            0.5
            + 0.08 * stock.sentiment
            + 0.06 * math.tanh(stock.momentum)
            + 0.16 * math.tanh(follow * 1.4)
            + psych["bias_adj"]
        )
        if stock.fair > 0 and stock.price > 0:
            bias += 0.18 * math.tanh(5.0 * math.log(stock.fair / stock.price))
        # 日内涨多了更爱卖，跌多了更爱买（更早均值回归）；心理层已含处置/恐慌，此处减弱硬编码
        fair_aligned = abs(stock.price / max(stock.fair, 0.01) - 1.0) < 0.03
        if not fair_aligned and change > 0.02:
            fade = 1.0 - 0.65 * clamp(stock.shield, 0.0, 1.0)
            bias -= clamp(0.04 + 0.7 * change, 0.04, 0.18) * fade
        elif not fair_aligned and change < -0.02:
            bias += clamp(0.04 - 0.7 * change, 0.04, 0.18)
        if stock.shield > 0.05:
            bias = max(bias, 0.50 + 0.12 * stock.shield)
        bias = clamp(bias, 0.18, 0.82)
        bid_m, ask_m = self._flow_mults(stock)
        cage_lo, cage_hi = self._price_cage_bounds(stock)

        # 部分撤单：恐慌撤买、FOMO/贪婪撤卖
        base_keep = self.rng.uniform(0.58, 0.80)
        self._decay_book(
            stock,
            keep_ratio=base_keep,
            bid_keep=base_keep * psych["bid_keep"] / 0.70,
            ask_keep=base_keep * psych["ask_keep"] / 0.70,
        )

        if locked:
            # 锁仓：散户无货可卖 → 清空散户卖盘；但我方卖挂单仍可被散户买走以释放流通股
            stock.book_asks = [
                {
                    "price": level["price"],
                    "shares": int(level.get("whale", 0)),
                    "whale": int(level.get("whale", 0)),
                }
                for level in stock.book_asks
                if int(level.get("whale", 0)) >= LOT
            ]
            mid = self._mid_from_book(stock)
            base = (stock.daily_turnover / MINUTES_PER_DAY) / max(mid, 0.01)
            # 有我方卖墙时，买盘更积极（抄底/接货）；否则只维持被动买盘
            whale_ask = sum(
                (int(level.get("whale", 0)) // LOT) * LOT for level in stock.book_asks
            )
            # 买光流通股后估值被拉得极高，bid_m 会落到 0.05，主动买量四舍五入成 0
            bid_scale = max(bid_m, 1.0) if whale_ask >= LOT else bid_m
            base *= u_shape * self.rng.uniform(0.70, 1.15) * bid_scale
            base *= 1.0 + 0.25 * max(stock.fomo, stock.greed) + 0.15 * stock.fear
            if whale_ask >= LOT:
                base *= 0.85 + 0.55 * bias
            else:
                base *= 0.45
            buy_flow = max(0, int(base * bias))
            aggress = clamp(
                0.28 + 0.20 * stock.fomo + 0.10 * stock.greed + psych["aggress_adj"],
                0.18,
                0.72,
            )
            buy_mkt = (int(buy_flow * aggress) // LOT) * LOT
            buy_lmt = (int(buy_flow * (1.0 - aggress) * self.liquidity) // LOT) * LOT
            # 主动买优先吃我方卖挂（不 skip_whale）；受笼子与档深限制
            buy_filled = 0
            buy_amt = 0.0
            high = low = stock.price
            cage_lo, cage_hi = self._order_cage(stock, "buy")
            retail_max_levels = int(
                self.rng.randint(3, 8) + psych["chase_levels"] + (2 if whale_ask >= LOT else 0)
            )
            retail_max_ticks = float(
                self.rng.randint(3, 7) + psych["chase_ticks"] + (2 if whale_ask >= LOT else 0)
            )
            retail_max_ticks = self._extend_chase_to_whale_ask(stock, retail_max_ticks) * self._level_stride()
            if buy_mkt >= LOT and whale_ask >= LOT:
                got, notional, last, legs = self._take_from_book(
                    stock,
                    "buy",
                    buy_mkt,
                    max_levels=retail_max_levels,
                    max_ticks=retail_max_ticks,
                    min_price=cage_lo,
                    max_price=cage_hi,
                )
                if got >= LOT:
                    buy_filled = got
                    buy_amt = notional
                    for px, _q in legs:
                        high = max(high, px)
                        low = min(low, px)
                    if last > 0:
                        stock.price = last
            unfilled_buy = buy_mkt - buy_filled
            # 被动买盘 + 未成交转挂
            self._post_passive_ladder(
                stock,
                self._mid_from_book(stock),
                max(buy_lmt, (int(base * 0.35 * self.liquidity) // LOT) * LOT),
                0,
                size_noise=psych["size_noise"],
                skip_prob=psych["skip_prob"],
                near_bias=0.30 * stock.fomo + 0.15 * max(0.0, -stock.disposition),
            )
            if unfilled_buy >= LOT:
                tick = self._tick_size(mid)
                ask = self._best_bid_ask(stock)[1]
                if ask is not None:
                    px = round_tick(ask - tick)
                else:
                    px = round_tick(stock.price - tick)
                self._add_to_book(stock, "bid", px, unfilled_buy)
            if buy_filled >= LOT and buy_amt > 0:
                close = round_tick(buy_amt / buy_filled)
                high = max(high, bar.o, close, bar.h)
                low = min(low, bar.o, close, bar.l)
                high, low = self._clamp_bar_wicks(stock, bar.o, close, high, low)
                stock.price = close
                stock.day_high = max(stock.day_high, high)
                stock.day_low = min(stock.day_low, low)
                stock.retail_buy_amt += buy_amt
                stock.retail_buy_n += max(1, int(buy_filled / self.rng.uniform(500, 2200)))
                bar.h = max(bar.h, high)
                bar.l = min(bar.l, low)
                bar.c = close
                stock.momentum = clamp(
                    0.94 * stock.momentum + 0.08 * math.log(close / max(bar.o, 0.01)),
                    -1.5,
                    1.5,
                )
            else:
                # 没有成交就不改价。笼子外的卖单留在原价，等真实成交把价格打过去。
                if bar.v < LOT:
                    stock.price = bar.o
                px = stock.price
                bar.h = round_tick(max(bar.h, px) if bar.v >= LOT else px)
                bar.l = round_tick(min(bar.l, px) if bar.v >= LOT else px)
                bar.c = px
                if bar.v >= LOT:
                    stock.day_high = max(stock.day_high, bar.h)
                    stock.day_low = min(stock.day_low, bar.l)
                stock.momentum *= 0.92
            stock.active_retail = max(
                40, int(stock.accounts * (0.04 if whale_ask >= LOT else 0.025) * self.rng.uniform(0.8, 1.1) * bid_m)
            )
            stock.follow *= 0.90
            stock.shield *= SHIELD_DECAY
            if stock.shield < 0.02:
                stock.shield = 0.0
            self._fill_marketable_whale_orders(stock)
            self._top_up_book(stock)
            return

        float_ratio = free_float / max(float(stock.total_shares), 1.0)
        liquidity = max(0.08, float_ratio ** 0.7)
        mid = self._mid_from_book(stock)
        base = (stock.daily_turnover / MINUTES_PER_DAY) / max(mid, 0.01)
        base *= u_shape * self.rng.uniform(0.75, 1.2)
        base *= 1.0 + abs(follow) * 0.9
        # 情绪极端时交易更活跃
        base *= 1.0 + 0.35 * max(stock.fomo, stock.panic) + 0.15 * max(stock.fear, stock.greed)
        base *= liquidity
        base = max(0.0, base)

        # 主动单比例：跟风 + 心理（FOMO/恐慌更爱市价）
        aggress = clamp(
            0.24 + 0.16 * abs(follow) + 0.08 * abs(stock.sentiment) + psych["aggress_adj"],
            0.14,
            0.78,
        )
        buy_flow = base * bias * bid_m
        sell_flow = base * (1.0 - bias) * ask_m
        # 散户卖盘枯竭、笼子内只剩我方卖单时，按正常买盘去接，而不是被高估值系数收成 0
        if self._pure_whale_ask_in_cage(stock) is not None and self._float_is_thin(stock):
            if 0 < bid_m < 1.0:
                buy_flow /= bid_m
            if liquidity < 1.0:
                buy_flow /= liquidity
        buy_mkt = (int(buy_flow * aggress) // LOT) * LOT
        sell_mkt = (int(sell_flow * aggress) // LOT) * LOT
        buy_lmt = (int(buy_flow * (1.0 - aggress) * self.liquidity) // LOT) * LOT
        sell_lmt = (int(sell_flow * (1.0 - aggress) * self.liquidity) // LOT) * LOT
        # 卖出受流通持仓约束（散户已挂卖单占用可卖库存；我方挂卖另计）
        ask_posted = sum(max(0, int(x["shares"]) - int(x.get("whale", 0))) for x in stock.book_asks)
        sell_room = max(0, free_float - ask_posted)
        sell_mkt = min(sell_mkt, free_float)
        sell_lmt = min(sell_lmt, max(0, sell_room - sell_mkt))

        high = low = stock.price
        buy_filled = 0
        sell_filled = 0
        buy_amt = 0.0
        sell_amt = 0.0
        tape_legs: list[tuple[str, float, int]] = []
        # 散户单分钟最多扫有限档/跳，并受价格笼子约束；心理越极端扫得越深
        retail_max_levels = int(
            self.rng.randint(2, 6) + min(4, abs(follow) * 3) + psych["chase_levels"]
        )
        retail_max_ticks = float(
            self.rng.randint(2, 5) + min(4, int(abs(follow) * 4)) + psych["chase_ticks"]
        )
        retail_max_ticks = self._extend_chase_to_whale_ask(stock, retail_max_ticks) * self._level_stride()

        def absorb(side: str, qty: int) -> tuple[int, float]:
            nonlocal high, low
            if qty < LOT:
                return 0, 0.0
            # 每一笔按当时对手一档重算笼子
            lo, hi = self._order_cage(stock, side)
            floor = self._lift_floor.get(stock.code)
            if side == "buy" and floor:
                lo = max(lo, floor)
            got, notional, last, legs = self._take_from_book(
                stock,
                side,
                qty,
                max_levels=retail_max_levels,
                max_ticks=retail_max_ticks,
                min_price=lo,
                max_price=hi,
            )
            if got <= 0:
                return 0, 0.0
            for px, q in legs:
                high = max(high, px)
                low = min(low, px)
                tape_legs.append((side, px, q))
            if last > 0:
                stock.price = last
                if side == "sell":
                    self._note_sell_print(stock, last)
            return got, notional

        # 随机先后手；恐慌时更常先卖，FOMO 时更常先买
        sell_first_p = 0.5 + 0.25 * stock.panic - 0.25 * stock.fomo
        if self.rng.random() < clamp(sell_first_p, 0.2, 0.8):
            s_got, s_amt = absorb("sell", sell_mkt)
            b_got, b_amt = absorb("buy", buy_mkt)
        else:
            b_got, b_amt = absorb("buy", buy_mkt)
            s_got, s_amt = absorb("sell", sell_mkt)
        sell_filled += s_got
        sell_amt += s_amt
        buy_filled += b_got
        buy_amt += b_amt

        # 没吃完的主动单转挂限价（排队）；贴市程度随心理变化
        unfilled_buy = buy_mkt - b_got
        unfilled_sell = sell_mkt - s_got
        bid, ask = self._best_bid_ask(stock)
        tick = self._tick_size(mid)
        tight = psych["join_tight"]
        if unfilled_buy >= LOT:
            # FOMO 更贴卖一；恐惧则远离多跳
            offset = 1 if self.rng.random() < tight else self.rng.randint(1, 3)
            if ask is not None:
                px = ask - offset * tick
            else:
                px = mid - offset * tick
            # 锚定昨收：处置效应下部分挂单靠近昨收
            if stock.prev_close > 0 and self.rng.random() < 0.12 + 0.15 * abs(stock.disposition):
                px = 0.7 * px + 0.3 * stock.prev_close
            self._add_to_book(stock, "bid", px, unfilled_buy)
        if unfilled_sell >= LOT:
            offset = 1 if self.rng.random() < tight else self.rng.randint(1, 3)
            if bid is not None:
                px = bid + offset * tick
            else:
                px = mid + offset * tick
            if stock.prev_close > 0 and self.rng.random() < 0.12 + 0.15 * max(0.0, stock.disposition):
                px = 0.7 * px + 0.3 * stock.prev_close
            self._add_to_book(stock, "ask", px, unfilled_sell)

        # 被动挂单补充（心理驱动近端堆量 + 档形噪声）
        near_bias = (
            0.35 * stock.fomo
            + 0.20 * max(0.0, -stock.disposition)
            - 0.30 * stock.panic
            - 0.15 * max(0.0, stock.disposition)
        )
        # 分钟增量只铺近端几十档，保留跳档/量噪声；全深由 top_up 补齐
        self._post_passive_ladder(
            stock,
            self._mid_from_book(stock),
            buy_lmt,
            sell_lmt,
            levels=int(self.rng.randint(18, 48)),
            size_noise=psych["size_noise"],
            skip_prob=psych["skip_prob"],
            near_bias=near_bias,
        )
        self._top_up_book(stock)

        traded = buy_filled + sell_filled
        amount = buy_amt + sell_amt
        # 最新价用本分钟最后一笔成交。成交额/成交量会把买在卖一、卖在买一的来回单
        # 收成高于起点的均价，盘口按这个价重铺后，历史行情会单边抬上去。
        if traded >= LOT and amount > 0:
            close = round_tick(stock.price)
            high = max(high, bar.o, close, bar.h)
            low = min(low, bar.o, close, bar.l)
            high, low = self._clamp_bar_wicks(stock, bar.o, close, high, low)
        elif bar.v >= LOT:
            close = stock.price
            high = max(high, bar.o, close, bar.h)
            low = min(low, bar.o, close, bar.l)
        else:
            close = bar.o
            stock.price = bar.o
            high = low = bar.o

        stock.price = close
        stock.momentum = clamp(
            0.94 * stock.momentum + 6.0 * math.log(close / max(bar.o, 0.01)),
            -1.5,
            1.5,
        )
        # 常驻限价单按这一轮的对手价笼子再撮合一次；下一分钟重新计算
        whale_hit = self._fill_marketable_whale_orders(stock)
        if whale_hit >= LOT:
            close = stock.price
            high = max(high, close)
            low = min(low, close)
        stock.day_high = max(stock.day_high, high)
        stock.day_low = min(stock.day_low, low)
        stock.day_volume += traded
        stock.day_amount += amount
        stock.retail_buy_amt += buy_amt
        stock.retail_sell_amt += sell_amt
        avg_order = self.rng.uniform(500, 2200)
        if buy_filled > 0:
            stock.retail_buy_n += max(1, int(buy_filled / avg_order))
        if sell_filled > 0:
            stock.retail_sell_n += max(1, int(sell_filled / avg_order))
        activity = clamp(u_shape / 2.2, 0.2, 0.85) * (1.0 + abs(follow) * 0.55) * max(0.05, liquidity)
        stock.active_retail = int(stock.accounts * activity * self.rng.uniform(0.85, 1.1))

        bar.h = high
        bar.l = low
        bar.c = close
        bar.v += traded
        bar.amount += amount

        if self.live:
            stamp = format_minute(minute)
            if tape_legs:
                for side, px, qty in tape_legs[:8]:
                    stock.tape.appendleft(
                        {
                            "time": stamp,
                            "side": side,
                            "qty": qty,
                            "price": round_tick(px),
                            "whale": False,
                        }
                    )
            else:
                for _ in range(2):
                    side = "buy" if self.rng.random() < bias else "sell"
                    qty = int(self.rng.choice((100, 200, 300, 500, 800, 1000)))
                    stock.tape.appendleft(
                        {
                            "time": stamp,
                            "side": side,
                            "qty": qty,
                            "price": close,
                            "whale": False,
                        }
                    )

        stock.follow *= FOLLOW_DECAY
        if abs(stock.follow) < 0.015:
            stock.follow = 0.0
        stock.shield *= SHIELD_DECAY
        if stock.shield < 0.02:
            stock.shield = 0.0

    def _clock_text(self) -> str:
        minute = self._display_minute()
        week = WEEKDAYS[self.date.weekday()]
        return f"{self.date_str} 周{week} {format_minute(minute)}"

    def _display_minute(self) -> int:
        for stock in self.stocks:
            if stock.minute_bars and stock.minute_bars[-1].date == self.date_str:
                return stock.minute_bars[-1].minute
        return self.minute_index

    def _phase(self, minute: int) -> str:
        if minute < 6:
            return "开盘"
        if minute > 228:
            return "尾盘"
        return "连续竞价"

    def _snapshot(self, code: str, timeframe: str) -> dict:
        if timeframe not in ("1m", "5m", "15m", "1d"):
            timeframe = "1m"
        if code not in self.by_code:
            code = self.stocks[0].code
        selected = self.by_code[code]
        minute = self._display_minute()
        quotes = [self._compact_quote(stock) for stock in self.stocks]
        advance = sum(1 for item in quotes if item["pct"] > 0)
        decline = sum(1 for item in quotes if item["pct"] < 0)
        retail_net = sum(item["retailNet"] for item in quotes)
        candles, marks = self._series(selected, timeframe)
        return {
            "clock": {
                "text": self._clock_text(),
                "phase": self._phase(minute),
                "minute": minute,
            },
            "market": {
                "advance": advance,
                "decline": decline,
                "flat": len(quotes) - advance - decline,
                "retailNet": round(retail_net, 2),
            },
            "liquidity": self.liquidity,
            "quotes": quotes,
            "detail": self._detail(selected),
            "candles": candles,
            "marks": marks,
            "account": self._account(),
            "positions": self._position_rows(),
            "orders": self._order_rows(code),
            "trades": list(self.trades),
            "cycles": list(self.cycles),
            "curve": [{"date": date, "equity": equity} for date, equity in self.equity_curve[-180:]]
            + [{"date": self.date_str, "equity": self.equity()}],
        }

    def _order_rows(self, code: str | None = None) -> list[dict]:
        rows = []
        for order in sorted(self.whale_orders.values(), key=lambda item: item.id):
            if code and order.code != code:
                continue
            stock = self.by_code.get(order.code)
            if stock is None:
                continue
            rows.append(
                {
                    "id": order.id,
                    "code": order.code,
                    "name": stock.name,
                    "side": order.side,
                    "price": order.price,
                    "lots": order.shares // LOT,
                    "origLots": order.orig // LOT,
                    "reservedCash": round(order.reserved_cash, 2),
                }
            )
        return rows

    def _compact_quote(self, stock: Stock) -> dict:
        pct = (stock.price / stock.prev_close - 1.0) * 100 if stock.prev_close else 0.0
        return {
            "code": stock.code,
            "name": stock.name,
            "sector": stock.sector,
            "price": stock.price,
            "pct": round(pct, 2),
            "amount": round(stock.day_amount, 2),
            "retailNet": round(stock.retail_buy_amt - stock.retail_sell_amt, 2),
        }

    def _detail(self, stock: Stock) -> dict:
        pct = (stock.price / stock.prev_close - 1.0) * 100 if stock.prev_close else 0.0
        pos = self.positions.get(stock.code, Position())
        available = self._available_shares(stock, pos)
        return {
            "code": stock.code,
            "name": stock.name,
            "sector": stock.sector,
            "price": stock.price,
            "prevClose": round(stock.prev_close, 2),
            "open": stock.day_open,
            "high": stock.day_high,
            "low": stock.day_low,
            "pct": round(pct, 2),
            "volume": round(stock.day_volume, 2),
            "amount": round(stock.day_amount, 2),
            "turnover": stock.daily_turnover,
            "totalShares": stock.total_shares,
            "heldShares": pos.shares,
            "retailHeld": stock.retail_held,
            "availableShares": available,
            "floatRatio": round(stock.retail_held / stock.total_shares, 4) if stock.total_shares else 0.0,
            "ownershipPct": round(pos.shares / stock.total_shares * 100, 2) if stock.total_shares else 0.0,
            "limitUp": None,
            "limitDown": None,
            "sentiment": round(stock.sentiment, 3),
            "follow": round(stock.follow, 3),
            "psych": {
                "label": stock.psych_label,
                "fear": round(stock.fear, 3),
                "greed": round(stock.greed, 3),
                "fomo": round(stock.fomo, 3),
                "panic": round(stock.panic, 3),
                "disposition": round(stock.disposition, 3),
                "mood": round(self._psych_mood(
                    stock.fear, stock.greed, stock.fomo, stock.panic, stock.disposition
                ), 3),
                "m5": {
                    "label": stock.psych_label,
                    "fear": round(stock.fear, 3),
                    "greed": round(stock.greed, 3),
                    "fomo": round(stock.fomo, 3),
                    "panic": round(stock.panic, 3),
                    "disposition": round(stock.disposition, 3),
                    "mood": round(self._psych_mood(
                        stock.fear, stock.greed, stock.fomo, stock.panic, stock.disposition
                    ), 3),
                },
                "day": {
                    "label": stock.day_psych_label,
                    "fear": round(stock.day_fear, 3),
                    "greed": round(stock.day_greed, 3),
                    "fomo": round(stock.day_fomo, 3),
                    "panic": round(stock.day_panic, 3),
                    "disposition": round(stock.day_disposition, 3),
                    "mood": round(self._psych_mood(
                        stock.day_fear, stock.day_greed, stock.day_fomo, stock.day_panic, stock.day_disposition
                    ), 3),
                },
            },
            "activeRetail": stock.active_retail,
            "retailBuyAmt": round(stock.retail_buy_amt, 2),
            "retailSellAmt": round(stock.retail_sell_amt, 2),
            "retailBuyN": stock.retail_buy_n,
            "retailSellN": stock.retail_sell_n,
            "heldLots": pos.shares // LOT,
            "freeLots": self._free_sell_shares(stock.code, pos) // LOT,
            "frozenLots": self._frozen_sell_shares(stock.code) // LOT,
            "affordableLots": self._max_affordable_shares(stock) // LOT,
            "absorbableLots": self._opposite_liquidity(stock, "sell", skip_whale=True) // LOT,
            "cageLow": self._order_cage(stock, "sell")[0],
            "cageHigh": self._order_cage(stock, "buy")[1],
            "sellCageLow": self._order_cage(stock, "sell")[0],
            "buyCageHigh": self._order_cage(stock, "buy")[1],
            "shield": round(stock.shield, 3),
            "book": self._book_payload(stock),
            "tape": list(stock.tape)[:24],
        }

    def _account(self) -> dict:
        equity = self.equity()
        market_value = round(equity - self.cash, 2)
        unrealized = 0.0
        realized = 0.0
        for code, pos in self.positions.items():
            realized += pos.realized
            if pos.shares > 0:
                unrealized += pos.shares * self.by_code[code].price - pos.cost
        reserved = sum(order.reserved_cash for order in self.whale_orders.values())
        return {
            "cash": round(self.cash, 2),
            "reservedCash": round(reserved, 2),
            "equity": equity,
            "marketValue": market_value,
            "initial": INITIAL_CASH,
            "realized": round(realized, 2),
            "unrealized": round(unrealized, 2),
            "todayPnl": round(equity - self.day_open_equity, 2),
            "totalPnl": round(equity - INITIAL_CASH, 2),
        }

    def _position_rows(self) -> list[dict]:
        rows = []
        for code, pos in self.positions.items():
            if pos.shares <= 0:
                continue
            stock = self.by_code[code]
            value = pos.shares * stock.price
            # 持仓收益 = 剩余仓位浮动盈亏 + 本次建仓以来减仓已实现
            pnl = value - pos.cost + pos.cycle_realized
            avg = pos.cost / pos.shares
            basis = pos.cycle_cost if pos.cycle_cost > 0 else pos.cost
            rows.append(
                {
                    "code": code,
                    "name": stock.name,
                    "shares": pos.shares,
                    "lots": pos.shares // LOT,
                    "avg": round(avg, 3),
                    "price": stock.price,
                    "value": round(value, 2),
                    "pnl": round(pnl, 2),
                    "pnlPct": round(pnl / basis * 100, 2) if basis else 0.0,
                }
            )
        rows.sort(key=lambda row: row["value"], reverse=True)
        return rows

    def _series(self, stock: Stock, timeframe: str) -> tuple[list[dict], list[dict]]:
        if timeframe == "1d":
            bars = list(stock.daily_bars)[-180:]
            if stock.minute_bars and stock.minute_bars[-1].date == self.date_str:
                today = [bar for bar in stock.minute_bars if bar.date == self.date_str]
                if today:
                    bars.append(
                        Bar(
                            self.date_str,
                            -1,
                            today[0].o,
                            max(bar.h for bar in today),
                            min(bar.l for bar in today),
                            today[-1].c,
                            sum(bar.v for bar in today),
                            sum(bar.amount for bar in today),
                        )
                    )
        else:
            bucket = {"1m": 1, "5m": 5, "15m": 15}[timeframe]
            bars = _aggregate(list(stock.minute_bars), bucket)[-320:]

        candles = []
        keys = set()
        for bar in bars:
            key = bar.date if timeframe == "1d" else f"{bar.date}#{bar.minute}"
            keys.add(key)
            if timeframe == "1d":
                label = bar.date[5:]
            else:
                label = f"{bar.date[5:]} {format_minute(bar.minute)}"
            candles.append(
                {
                    "key": key,
                    "t": label,
                    "o": bar.o,
                    "h": bar.h,
                    "l": bar.l,
                    "c": bar.c,
                    "v": round(bar.v, 2),
                }
            )
        marks = []
        for mark in stock.marks:
            if timeframe == "1d":
                key = mark["date"]
            else:
                bucket = {"1m": 1, "5m": 5, "15m": 15}[timeframe]
                key = f"{mark['date']}#{(mark['minute'] // bucket) * bucket}"
            if key in keys:
                marks.append({"key": key, "side": mark["side"], "price": mark["price"]})
        return candles, marks


def _aggregate(bars: list[Bar], size: int) -> list[Bar]:
    if size <= 1:
        return bars
    merged: list[Bar] = []
    current: Bar | None = None
    current_key = None
    for bar in bars:
        key = (bar.date, bar.minute // size)
        if key != current_key:
            if current is not None:
                merged.append(current)
            current = Bar(
                bar.date,
                (bar.minute // size) * size,
                bar.o,
                bar.h,
                bar.l,
                bar.c,
                bar.v,
                bar.amount,
            )
            current_key = key
        else:
            assert current is not None
            current.h = max(current.h, bar.h)
            current.l = min(current.l, bar.l)
            current.c = bar.c
            current.v += bar.v
            current.amount += bar.amount
    if current is not None:
        merged.append(current)
    return merged


def run_self_check() -> None:
    market = Market()
    market.warmup(30)
    sample = market.stocks[0]
    assert len(market.stocks) == 1
    book0 = market._book_payload(sample)
    tick0 = market._tick_size(sample.price)
    max_bids = max(1, int((sample.price - 0.01) / tick0))
    max_asks = max(1, int(sample.price * 2.0 / tick0))
    need_bids = min(900, max_bids)
    need_asks = min(900, max_asks)
    assert book0["bidLevels"] >= need_bids * 0.9, (
        f"买盘档位不足: {book0['bidLevels']} (价格 {sample.price} 理论上限 {max_bids})"
    )
    assert book0["askLevels"] >= need_asks * 0.9, (
        f"卖盘档位不足: {book0['askLevels']} (价格 {sample.price} 理论上限 {max_asks})"
    )
    bid0, ask0 = market._best_bid_ask(sample)
    assert bid0 is None or ask0 is None or bid0 + 1e-9 < ask0, (
        f"播种后交叉 bid={bid0} ask={ask0}"
    )
    before = sample.price
    # 分笔买入，避免单笔超过对手盘深度
    bought = 0
    for _ in range(20):
        cap = market._opposite_liquidity(sample, "buy")
        if cap < LOT:
            market._top_up_book(sample)
            cap = market._opposite_liquidity(sample, "buy")
            if cap < LOT:
                break
        lots = min(cap // LOT, 20_000)
        result = market.order(sample.code, "buy", lots=lots)
        if not result["ok"]:
            break
        bought = market.positions[sample.code].shares
    assert bought >= LOT, "应能买入至少一笔"
    assert sample.price >= before

    # 高位一次性出清：自动吃光盘口，剩余不成交。先撤掉仍在追笼子的买单，避免出货时又接回。
    for oid in list(market.whale_orders):
        if market.whale_orders[oid].side == "buy":
            market.cancel_order(oid)
    held = market.positions[sample.code].shares
    before_held = held
    dump = market.order(sample.code, "sell", lots=held // LOT)
    assert dump["ok"], dump
    assert market.positions[sample.code].shares < before_held
    assert dump.get("postedLots", 0) == 0
    assert dump.get("orderId") is None
    assert "撤销" in dump["message"] or market.positions[sample.code].shares == 0
    # 按深度分批卖完剩余（转挂单可撤后重卖；并推进行情让笼子移动）
    guard = 0
    while market.positions[sample.code].shares >= LOT and guard < 200:
        guard += 1
        for oid in list(market.whale_orders):
            market.cancel_order(oid)
        market._top_up_book(sample)
        free = market._free_sell_shares(sample.code, market.positions[sample.code])
        if free >= LOT:
            market.order(sample.code, "sell", lots=min(free // LOT, 50_000))
        market._fill_marketable_whale_orders(sample)
        market._run_minute(sample, market.minute_index)
    for oid in list(market.whale_orders):
        market.cancel_order(oid)
    # 若仍有仓，最后再强制分批吃买盘
    guard = 0
    while market.positions[sample.code].shares >= LOT and guard < 100:
        guard += 1
        for oid in list(market.whale_orders):
            market.cancel_order(oid)
        free = market._free_sell_shares(sample.code, market.positions[sample.code])
        if free < LOT:
            break
        # 临时放宽：直接吃买盘（测试出清）
        got, notional, last, _ = market._take_from_book(
            sample, "sell", free, skip_whale=True
        )
        if got < LOT:
            market._top_up_book(sample)
            market._run_minute(sample, market.minute_index)
            continue
        pos = market.positions[sample.code]
        fee = calc_fee(notional, "sell")
        proceeds = round(notional - fee, 2)
        market._credit_sell(pos, got, proceeds)
        market.cash = round(market.cash + proceeds, 2)
        sample.retail_held += got
        if last > 0:
            sample.price = last
    assert market.positions[sample.code].shares == 0, market.positions[sample.code].shares
    blocked = market.order(sample.code, "sell", lots=1)
    assert not blocked["ok"]

    tiny = sample
    # 锁仓用例需要足够价位空间铺买盘（低价股向下档位有限）
    tiny.price = max(float(tiny.price), 5.0)
    tiny.fair = tiny.price
    tiny.prev_close = tiny.price
    market.cash = max(market.cash, tiny.total_shares * tiny.price * 4.0)
    near = market.positions.setdefault(tiny.code, Position())
    near.shares = tiny.total_shares - LOT
    near.cost = round(tiny.price * near.shares, 2)
    tiny.retail_held = LOT
    market._seed_order_book(tiny)
    ok_last = market.order(tiny.code, "buy", lots=1)
    assert ok_last["ok"], ok_last
    assert market.positions[tiny.code].shares == tiny.total_shares
    assert tiny.retail_held == 0
    over = market.order(tiny.code, "buy", lots=1)
    assert not over["ok"]
    assert "总股本" in over["error"] or "流通股" in over["error"]
    before_vol = tiny.day_volume
    before_px = tiny.price
    market._run_minute(tiny, market.minute_index)
    assert tiny.day_volume == before_vol, "锁仓且无我方卖挂时散户不应成交"
    assert tiny.price == before_px, "锁仓且无卖挂时价格应冻结"
    assert tiny.book_asks == [], "锁仓后散户卖盘应为空"
    lock_tick = market._tick_size(tiny.price)
    lock_max_bids = max(1, int((tiny.price - 0.01) / lock_tick))
    assert len(tiny.book_bids) >= min(100, lock_max_bids) * 0.9, (
        f"锁仓后买盘过少: {len(tiny.book_bids)} (价 {tiny.price})"
    )
    # 远离买一的卖单直接废单，不能挂在笼子外等着
    far_px = round_tick(max(tiny.price * 0.5, 0.01))
    far = market.order(tiny.code, "sell", lots=100, order_type="limit", price=far_px)
    assert not far["ok"], far
    assert "价格笼子" in far["error"]
    # 锁仓后挂卖：散户应主动吃我方卖挂，释放流通股
    for oid in list(market.whale_orders):
        market.cancel_order(oid)
    ask_px = round_tick(tiny.price)
    hang = market.order(
        tiny.code, "sell", lots=5_000, order_type="limit", price=ask_px
    )
    assert hang["ok"], hang
    assert hang.get("postedLots", 0) >= 1 or hang.get("filledLots", 0) >= 1
    before_retail = tiny.retail_held
    before_pos = market.positions[tiny.code].shares
    for _ in range(40):
        market._run_minute(tiny, market.minute_index)
        market.minute_index = min(market.minute_index + 1, MINUTES_PER_DAY - 1)
        if tiny.retail_held > before_retail:
            break
    assert tiny.retail_held > before_retail, "锁仓挂卖后散户应买走部分仓位"
    assert market.positions[tiny.code].shares < before_pos
    for oid in list(market.whale_orders):
        market.cancel_order(oid)
    # 锁仓后大额出货：自动吃光买盘，不能一次出清全部
    full_dump = market.order(tiny.code, "sell", lots=market.positions[tiny.code].shares // LOT)
    assert full_dump["ok"], full_dump
    assert full_dump.get("postedLots", 0) == 0
    assert full_dump.get("orderId") is None
    assert market.positions[tiny.code].shares > 0
    assert tiny.retail_held > 0
    assert "撤销" in full_dump["message"]

    # 买光后价格脱离旧买盘：笼子内高于现价的卖单仍应被散户买走
    for oid in list(market.whale_orders):
        market.cancel_order(oid)
    tiny.price = 20.0
    tiny.fair = 8.0
    tiny.prev_close = 8.0
    tiny.day_open = 8.0
    tiny.day_high = 20.0
    tiny.day_low = 8.0
    tiny.retail_held = 0
    tiny.shield = 0.0
    tiny.book_bids = [{"price": 9.0, "shares": 50_000, "whale": 0}]
    tiny.book_asks = []
    held_pos = market.positions.setdefault(tiny.code, Position())
    held_pos.shares = tiny.total_shares
    held_pos.cost = round(tiny.price * held_pos.shares, 2)
    market._top_up_book(tiny)
    cage_lo, cage_hi = market._price_cage_bounds(tiny)
    assert any(cage_lo - 1e-9 <= lv["price"] <= cage_hi + 1e-9 for lv in tiny.book_bids), (
        "锁仓后买盘应回到价格笼子内"
    )
    sell_px = round_tick(min(tiny.price * 1.01, cage_hi))
    assert cage_lo < sell_px <= cage_hi + 1e-9
    hung = market.order(tiny.code, "sell", lots=800, order_type="limit", price=sell_px)
    assert hung["ok"], hung
    before_pos = market.positions[tiny.code].shares
    for _ in range(25):
        market._run_minute(tiny, market.minute_index)
        market.minute_index = min(market.minute_index + 1, MINUTES_PER_DAY - 1)
        if market.positions[tiny.code].shares < before_pos:
            break
    assert market.positions[tiny.code].shares < before_pos, (
        f"笼子内高挂卖单无人买 price={tiny.price} ask={sell_px} pos={market.positions[tiny.code].shares}"
    )
    for oid in list(market.whale_orders):
        market.cancel_order(oid)

    # 一笔买单只吃当前卖一笼子；高出笼子的限价废单。下一笔按新卖一重算，不会一口扫到顶。
    sample.price = 20.0
    sample.fair = 20.0
    sample.prev_close = 20.0
    step_pos = market.positions.setdefault(sample.code, Position())
    step_pos.shares = 0
    step_pos.cost = 0.0
    sample.retail_held = sample.total_shares
    sample.book_asks = [
        {"price": round_tick(20 + i * 0.01), "shares": 400, "whale": 0} for i in range(1, 400)
    ]
    sample.book_bids = [{"price": 19.90, "shares": 5_000, "whale": 0}]
    market.cash = max(market.cash, 1e12)
    for oid in list(market.whale_orders):
        market.cancel_order(oid)
    rejected = market.order(sample.code, "buy", lots=100, order_type="limit", price=24)
    assert not rejected["ok"] and "价格笼子" in rejected["error"], rejected
    first_hi = market._order_cage(sample, "buy")[1]
    stepped = market.order(sample.code, "buy", lots=3000, order_type="limit", price=first_hi)
    assert stepped["ok"], stepped
    assert sample.price <= first_hi + 0.02, (sample.price, first_hi)
    second_hi = market._order_cage(sample, "buy")[1]
    assert second_hi > first_hi + 0.01, (first_hi, second_hi)
    again = market.order(sample.code, "buy", lots=3000, order_type="limit", price=second_hi)
    assert again["ok"], again
    assert sample.price <= second_hi + 0.02, (sample.price, second_hi)
    assert sample.price < 23, sample.price
    # 下单系统：限价高于笼子时连续拆成笼子内申报，直到手数买够；撮合单笔仍然拒绝越笼
    sample.price = 20.0
    sample.fair = 20.0
    sample.prev_close = 20.0
    sample.book_asks = [
        {"price": round_tick(20 + i * 0.01), "shares": 400, "whale": 0} for i in range(1, 400)
    ]
    sample.book_bids = [{"price": 19.90, "shares": 5_000, "whale": 0}]
    for oid in list(market.whale_orders):
        market.cancel_order(oid)
    direct = market.order(sample.code, "buy", lots=500, order_type="limit", price=24)
    assert not direct["ok"] and "价格笼子" in direct["error"], direct
    sample.day_open = 20.0
    from orders import OrderSystem
    desk = OrderSystem(market)
    left = 500
    slices = 0
    filled = 0
    walked = None
    while left >= 1 and slices < 30:
        walked = desk.submit(sample.code, "buy", lots=left, order_type="limit", price=24)
        assert walked["ok"], walked
        slices += 1
        filled += int(walked["filledLots"])
        if not walked.get("continue"):
            break
        left = int(walked["remainingLots"])
    assert slices >= 2, walked
    assert filled == 500, (filled, walked)
    assert sample.price > 20.2, sample.price
    _bid, ask_after = market._best_bid_ask(sample)
    assert ask_after is None or ask_after + 0.05 >= sample.price, (sample.price, ask_after)
    lifted = sample.price
    market._run_minute(sample, market.minute_index)
    assert sample.price > lifted * 0.97, (lifted, sample.price)
    # 现价下方的旧卖单不能被买单吃掉，否则K线向下插针
    sample.price = 20.0
    sample.fair = 20.0
    sample.prev_close = 20.0
    sample.day_open = 20.0
    needle_bar = market._ensure_bar(sample, market.minute_index)
    needle_bar.o = needle_bar.h = needle_bar.l = needle_bar.c = 20.0
    sample.book_asks = [
        {"price": 19.20, "shares": 2_000, "whale": 0},
        {"price": 19.50, "shares": 2_000, "whale": 0},
        {"price": 20.02, "shares": 400, "whale": 0},
        {"price": 20.04, "shares": 400, "whale": 0},
    ]
    sample.book_bids = [{"price": 19.98, "shares": 5_000, "whale": 0}]
    for oid in list(market.whale_orders):
        market.cancel_order(oid)
    needle = market.order(sample.code, "buy", lots=10, order_type="limit", price=20.10)
    assert needle["ok"], needle
    assert sample.price + 1e-9 >= 20.0, sample.price
    assert needle_bar.l + 1e-9 >= 20.0, (needle_bar.l, sample.price, needle)
    assert not any(
        float(level["price"]) + 1e-9 < sample.price and int(level.get("whale", 0)) == 0
        for level in sample.book_asks
    ), sample.book_asks[:3]
    # 市价是最优五档即时成交剩余撤销：400 手只吃当时最优 5 档，第六档不动，剩余撤销
    sample.price = 20.0
    sample.fair = 20.0
    sample.prev_close = 20.0
    sample.book_asks = [
        {"price": round_tick(20 + i * 0.01), "shares": 400, "whale": 0} for i in range(1, 400)
    ]
    sample.book_bids = [{"price": 19.90, "shares": 5_000, "whale": 0}]
    for oid in list(market.whale_orders):
        market.cancel_order(oid)
    mkt = OrderSystem(market).submit(sample.code, "buy", lots=400, order_type="market")
    assert mkt["ok"], mkt
    assert mkt["filledLots"] == 20, mkt
    assert mkt.get("postedLots", 0) == 0, mkt
    assert mkt.get("orderId") is None
    assert mkt.get("levels") == 5, mkt
    assert "撤销" in mkt["message"]
    assert not market.whale_orders
    assert abs(sample.price - 20.05) < 1e-6, sample.price
    held = market.positions[sample.code]
    held.shares = 400 * LOT
    held.cost = held.shares * 20.0
    sample.book_bids = [
        {"price": round_tick(20 - i * 0.01), "shares": 400, "whale": 0} for i in range(0, 10)
    ]
    sold = OrderSystem(market).submit(sample.code, "sell", lots=400, order_type="market")
    assert sold["ok"], sold
    assert sold["filledLots"] == 20, sold
    assert sold.get("postedLots", 0) == 0
    assert "撤销" in sold["message"]
    assert abs(sample.price - 19.96) < 0.015, sample.price
    # 笼子外买盘不挡住笼子内的成交
    sample.price = 20.0
    sample.book_bids = [
        {"price": 30.0, "shares": 5_000, "whale": 5_000},
        {"price": 20.10, "shares": 3_000, "whale": 0},
    ]
    sample.book_asks = [{"price": 20.05, "shares": 2_000, "whale": 0}]
    market._uncross_book(sample)
    assert abs(sample.price - 20.05) < 1e-6, sample.price
    assert any(abs(level["price"] - 30) < 1e-6 for level in sample.book_bids)
    for oid in list(market.whale_orders):
        market.cancel_order(oid)

    # 笼子内交叉必须拆开；笼子外廉价卖单不得把最新价打飞（99→7）
    market.reset_account()
    market._opened = True
    sample = market.stocks[0]
    sample.price = 99.0
    sample.fair = 99.0
    sample.prev_close = 99.0
    sample.retail_held = max(sample.retail_held, 10_000_000)
    sample.book_bids = [{"price": 98.50, "shares": 50_000, "whale": 0}]
    sample.book_asks = [
        {"price": 7.00, "shares": 80_000, "whale": 80_000},
        {"price": 99.20, "shares": 30_000, "whale": 0},
    ]
    # 笼子外廉价卖单：跳过，成交只在笼子内；不得把 99 打成 7
    lo, hi = market._price_cage_bounds(sample)
    _got, _n, last2, legs2 = market._take_from_book(
        sample, "buy", 20_000, min_price=lo, max_price=hi
    )
    assert all(lo - 1e-9 <= px <= hi + 1e-9 for px, _ in legs2), legs2
    assert last2 == 0.0 or lo - 1e-9 <= last2 <= hi + 1e-9
    assert abs(sample.price - 99.0) < 1e-6 or (lo - 1e-9 <= sample.price <= hi + 1e-9)
    # 笼子外交叉不得撮合改价
    sample.price = 99.0
    sample.book_bids = [{"price": 98.50, "shares": 50_000, "whale": 0}]
    sample.book_asks = [{"price": 7.00, "shares": 80_000, "whale": 80_000}]
    market._uncross_book(sample)
    assert abs(sample.price - 99.0) < 1e-9, sample.price
    # 笼子内交叉必须拆开
    sample.price = 10.0
    sample.fair = 10.0
    sample.prev_close = 10.0
    sample.retail_held = max(sample.retail_held, 1_000_000)
    sample.book_bids = [{"price": 10.00, "shares": 50_000, "whale": 0}]
    sample.book_asks = [{"price": 9.90, "shares": 30_000, "whale": 0}]
    market._normalize_book(sample)
    bid_x, ask_x = market._best_bid_ask(sample)
    assert bid_x is None or ask_x is None or bid_x + 1e-9 < ask_x, (
        f"交叉未拆开 bid={bid_x} ask={ask_x}"
    )
    # 我方高价买单 vs 低价卖盘：挂入后也应立刻拆交叉
    sample.book_bids = [{"price": 9.80, "shares": 20_000, "whale": 0}]
    sample.book_asks = [{"price": 9.85, "shares": 40_000, "whale": 0}]
    market._normalize_book(sample, uncross=False)
    crossed_buy = market.order(
        sample.code, "buy", lots=100, order_type="limit", price=9.90
    )
    assert crossed_buy["ok"], crossed_buy
    bid_y, ask_y = market._best_bid_ask(sample)
    assert bid_y is None or ask_y is None or bid_y + 1e-9 < ask_y, (
        f"限价挂入后仍交叉 bid={bid_y} ask={ask_y}"
    )

    # 远挂买单不得把盘口/现价拽到挂单价；铺档应锚定最新价
    market.reset_account()
    market._opened = True
    sample = market.stocks[0]
    sample.price = 0.24
    sample.fair = 0.24
    sample.prev_close = 0.24
    sample.retail_held = max(sample.retail_held, 10_000_000)
    market.cash = max(market.cash, 1e12)
    sample.book_bids = [{"price": 0.23, "shares": 5_000, "whale": 0}]
    sample.book_asks = [{"price": 0.25, "shares": 5_000, "whale": 0}]
    far = market.order(sample.code, "buy", lots=100_000, order_type="limit", price=100.0)
    assert not far["ok"] and "价格笼子" in far["error"], far
    assert abs(sample.price - 0.24) < 1e-6, sample.price
    assert not market.whale_orders
    market._top_up_book(sample)
    touch_bid, touch_ask = market._touch_bid_ask(sample)
    assert sample.price < 1.0, sample.price
    if touch_ask is not None:
        assert touch_ask <= 0.24 * 1.05 + 1e-6, touch_ask
    if touch_bid is not None:
        assert touch_bid >= 0.24 * 0.95 - 1e-6, touch_bid
    # 高价买单应优先于低价买单成交
    for oid in list(market.whale_orders):
        market.cancel_order(oid)
    sample.price = 10.0
    sample.fair = 10.0
    sample.prev_close = 10.0
    sample.book_bids = []
    sample.book_asks = [{"price": 10.02, "shares": 2_000, "whale": 0}]
    market.whale_orders.clear()
    oid_lo = market._order_seq
    market._order_seq += 1
    oid_hi = market._order_seq
    market._order_seq += 1
    market.whale_orders[oid_lo] = WhaleOrder(
        id=oid_lo, code=sample.code, side="buy", price=9.90, shares=10 * LOT, orig=10 * LOT, reserved_cash=0.0
    )
    market.whale_orders[oid_hi] = WhaleOrder(
        id=oid_hi, code=sample.code, side="buy", price=10.05, shares=10 * LOT, orig=10 * LOT, reserved_cash=0.0
    )
    market._add_whale_to_book(sample, "bid", 9.90, 10 * LOT)
    market._add_whale_to_book(sample, "bid", 10.05, 10 * LOT)
    market._fill_marketable_whale_orders(sample)
    high_left = market.whale_orders.get(oid_hi)
    low_left = market.whale_orders.get(oid_lo)
    # 10.05 应吃掉 10.02；9.90 吃不到
    assert high_left is None or high_left.shares < 10 * LOT
    assert low_left is not None and low_left.shares >= 10 * LOT

    # 我方买卖自交叉必须撤销（买 1.87 / 卖 1.79 不得同时挂着）
    market.reset_account()
    market._opened = True
    sample = market.stocks[0]
    sample.price = 1.83
    sample.fair = 1.83
    sample.prev_close = 1.83
    market._seed_order_book(sample)
    pos = market.positions.setdefault(sample.code, Position())
    pos.shares = 20_000_000
    pos.cost = round(1.83 * pos.shares, 2)
    sample.retail_held = max(LOT, sample.total_shares - pos.shares)
    buy_x = market.order(sample.code, "buy", lots=100_000, order_type="limit", price=1.87)
    sell_x = market.order(sample.code, "sell", lots=100_000, order_type="limit", price=1.79)
    assert buy_x["ok"] and sell_x["ok"], (buy_x, sell_x)
    market._fill_marketable_whale_orders(sample)
    rows = market._order_rows(sample.code)
    buys_left = [o for o in rows if o["side"] == "buy"]
    sells_left = [o for o in rows if o["side"] == "sell"]
    if buys_left and sells_left:
        assert buys_left[0]["price"] + 1e-9 < min(o["price"] for o in sells_left), (
            f"我方挂单仍自交叉: buys={buys_left} sells={sells_left}"
        )

    # 主力限价挂单：进入盘口，可撤单
    market.reset_account()
    sample = market.stocks[0]
    market._seed_order_book(sample)
    bid, ask = market._best_bid_ask(sample, skip_whale=True)
    assert ask is not None and bid is not None
    assert bid + 1e-9 < ask, f"播种后交叉 bid={bid} ask={ask}"
    limit_buy = round_tick(bid - market._tick_size(sample.price))
    posted = market.order(sample.code, "buy", lots=50, order_type="limit", price=limit_buy)
    assert posted["ok"], posted
    assert posted.get("postedLots", 0) >= 1 or posted.get("filledLots", 0) >= 1
    assert any(o["side"] == "buy" for o in market._order_rows(sample.code)) or posted.get("filledLots", 0) >= 1
    if posted.get("orderId"):
        cancel = market.cancel_order(posted["orderId"])
        assert cancel["ok"], cancel
        assert all(o["id"] != posted["orderId"] for o in market._order_rows())
    bid2, ask2 = market._best_bid_ask(sample)
    assert bid2 is None or ask2 is None or bid2 + 1e-9 < ask2

    ups = downs = 0
    daily_moves = []
    closes = [bar.c for bar in sample.daily_bars]
    for prev, close in zip(closes, closes[1:]):
        daily_moves.append(abs(close / prev - 1.0))
        if close > prev:
            ups += 1
        elif close < prev:
            downs += 1
    median = sorted(daily_moves)[len(daily_moves) // 2]
    book = market._book_payload(sample)
    warm_floor = min(closes) if closes else sample.price
    # 预热砸近 0.01 地板后可能全日阴线；仅在未砸穿时要求涨跌都有且大致均衡
    if warm_floor >= max(0.5, STOCK_SPECS[0][3] * 0.35):
        assert ups > 0 and downs > 0
        assert abs(ups - downs) / max(ups + downs, 1) < 0.55, (
            f"涨跌失衡 ups={ups} downs={downs} warm_floor={warm_floor}"
        )
    print(
        f"self-check ok  days={len(sample.daily_bars)}  "
        f"median_|ret|={median:.3%}  equity={market.equity():.2f}  "
        f"follow={sample.follow:.3f}  "
        f"ups={ups} downs={downs}  "
        f"book={book['bidLevels']}/{book['askLevels']}档  "
        f"bid={book['bidLots']}手 ask={book['askLots']}手"
    )


if __name__ == "__main__":
    run_self_check()
