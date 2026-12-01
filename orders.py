"""下单系统。

用户意图在这里拆成一笔笔合法申报，再交给撮合。
撮合里的市价是最优五档即时成交剩余撤销，一笔只吃当时五档。
限价高出或低于价格笼子时，每次只申报当前这一笼。页面刷新盘口后再继续下一笔。
"""

from __future__ import annotations

from engine import LOT, Market, round_tick


class OrderSystem:
    def __init__(self, market: Market) -> None:
        self.market = market

    def submit(
        self,
        code: str,
        side: str,
        lots: int | None = None,
        amount: float | None = None,
        order_type: str = "market",
        price: float | None = None,
    ) -> dict:
        with self.market.lock:
            kind = str(order_type or "market").lower()
            if kind == "limit":
                return self._submit_limit(code, side, price, lots, amount)
            return self.market._order(code, side, lots, amount)

    def _submit_limit(
        self,
        code: str,
        side: str,
        price: float | None,
        lots: int | None,
        amount: float | None,
    ) -> dict:
        if side not in ("buy", "sell"):
            return {"ok": False, "error": "方向只能是买入或卖出"}
        stock = self.market.by_code.get(code)
        if stock is None:
            return {"ok": False, "error": "没有这只股票"}
        if not self.market._opened:
            return {"ok": False, "error": "当前不在交易时段"}
        if price is None:
            return {"ok": False, "error": "限价单需要申报价格"}
        try:
            limit_px = round_tick(float(price))
        except (TypeError, ValueError):
            return {"ok": False, "error": "申报价格无效"}
        if limit_px <= 0:
            return {"ok": False, "error": "申报价格无效"}
        if lots is None and amount is None:
            return {"ok": False, "error": "请输入手数或金额"}
        if side == "buy":
            self.market._discard_retail_asks_below(stock, stock.price)

        _px, outside, _lo, _hi = self._child_price(stock, side, limit_px)
        if not outside:
            return self.market._place_limit(code, side, limit_px, lots, amount)
        return self._step(stock, code, side, limit_px, lots, amount)

    def _step(
        self,
        stock,
        code: str,
        side: str,
        limit_px: float,
        lots: int | None,
        amount: float | None,
    ) -> dict:
        target = int(lots) * LOT if lots is not None else None
        budget = float(amount) if amount is not None and lots is None else None
        if target is not None and target < LOT:
            return {"ok": False, "error": "至少挂 1 手"}
        if budget is not None and budget <= 0:
            return {"ok": False, "error": "金额需要大于 0"}
        if side == "buy":
            self.market._discard_retail_asks_below(stock, stock.price)

        child_px, still_outside, _lo, _hi = self._child_price(stock, side, limit_px)
        if target is not None:
            remain = target
        else:
            unit = child_px * (1.001 if side == "buy" else 1.0)
            remain = int(budget / unit / LOT) * LOT
        if side == "buy":
            afford = int(self.market.cash / max(child_px * 1.001, 0.01) / LOT) * LOT
            remain = min(remain, afford)
        if remain < LOT:
            if side == "buy" and target is not None and afford < LOT:
                return {"ok": False, "error": "可用资金不足 1 手"}
            return {"ok": False, "error": "剩余不足 1 手"}

        cash0 = self.market.cash
        result = self.market._place_limit(code, side, child_px, lots=remain // LOT, amount=None)
        if not result.get("ok"):
            return result
        got = int(result.get("filledLots") or 0) * LOT
        rest_id = result.get("orderId")
        rest = int(result.get("postedLots") or 0) * LOT
        # 这一笔已经吃完当前笼子。用户限价还在笼子外，撤掉停在边界的余量，下一笔再按新对手价申报。
        if still_outside and got >= LOT and rest_id and rest >= LOT:
            self.market._cancel_order(int(rest_id))
            rest_id = None
            rest = 0
        if side == "buy":
            spent = max(0.0, cash0 - self.market.cash)
        else:
            spent = max(0.0, self.market.cash - cash0)

        if target is not None:
            left = max(0, target - got)
            carry_lots = left // LOT
            carry_amount = None
        else:
            carry_lots = None
            carry_amount = round(max(0.0, budget - spent), 2)
        more = still_outside and got >= LOT and rest < LOT
        if target is not None:
            more = more and carry_lots >= 1
        elif carry_amount is not None:
            more = more and carry_amount > child_px * LOT

        if got < LOT and rest < LOT:
            return {"ok": False, "error": "未能成交也未能挂上"}

        verb = "买入" if side == "buy" else "卖出"
        parts = []
        if got >= LOT:
            parts.append(f"本笔成交 {got // LOT} 手")
        if rest_id is not None and rest >= LOT:
            order = self.market.whale_orders.get(rest_id)
            px = order.price if order is not None else limit_px
            parts.append(f"剩余 {rest // LOT} 手挂在 {px:.2f}")
        elif more:
            parts.append("继续按新盘口拆单")
        message = f"限价{verb} {stock.name}：" + "，".join(parts) + f"，最新价 {stock.price:.2f}"
        return {
            "ok": True,
            "message": message,
            "partial": rest_id is not None and rest >= LOT,
            "filledLots": got // LOT,
            "postedLots": rest // LOT if rest_id is not None else 0,
            "orderId": rest_id,
            "continue": more,
            "remainingLots": carry_lots,
            "remainingAmount": carry_amount,
            "type": "limit",
        }

    def _child_price(self, stock, side: str, limit_px: float) -> tuple[float, bool, float, float]:
        cage_lo, cage_hi = self.market._order_cage(stock, side)
        if side == "buy":
            return round_tick(min(limit_px, cage_hi)), limit_px > cage_hi + 1e-9, cage_lo, cage_hi
        return round_tick(max(limit_px, cage_lo)), limit_px < cage_lo - 1e-9, cage_lo, cage_hi
