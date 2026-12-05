import json
import sys
from collections import deque

SCALE = 10 ** 12
MIN_ROUND_TRIP = 10_000_000
TARGET_ROUND_TRIPS = 20


def as_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def price_scaled(virtual_quote, virtual_token):
    if virtual_token <= 0:
        return 0
    return (virtual_quote * SCALE) // virtual_token


def change_bps(new, old):
    if old <= 0:
        return 0
    return ((new - old) * 10_000) // old


class MintState:
    __slots__ = (
        "creator",
        "created_slot",
        "first_price",
        "last_price",
        "last_slot",
        "real_quote",
        "complete",
        "trades",
        "last_creator_sell_slot",
    )

    def __init__(self, creator, created_slot, first_price):
        self.creator = creator
        self.created_slot = created_slot
        self.first_price = first_price
        self.last_price = first_price
        self.last_slot = created_slot
        self.real_quote = 0
        self.complete = False
        self.trades = deque()
        self.last_creator_sell_slot = -10 ** 9


class PositionMeta:
    __slots__ = ("entry_slot", "entry_price", "peak_price", "bought", "partial_taken")

    def __init__(self, entry_slot, entry_price, bought):
        self.entry_slot = entry_slot
        self.entry_price = entry_price
        self.peak_price = entry_price
        self.bought = bought
        self.partial_taken = False


class Bot:
    def __init__(self):
        self.max_positions = 5
        self.max_orders = 16
        self.order_bps = 100
        self.start_cash = 10_000_000_000
        self.cash = self.start_cash
        self.peak_equity = self.start_cash
        self.mints = {}
        self.positions = {}
        self.meta = {}
        self.pending = {}
        self.pending_mints = set()
        self.completed_mints = set()
        self.round_trips = 0
        self.last_exit_slot = {}
        self.entry_counts = {}
        self.order_counter = 0

    def on_hello(self, msg):
        caps = msg.get("caps") or {}
        self.max_positions = as_int(caps.get("max_open_positions"), 5) or 5
        self.max_orders = as_int(caps.get("max_orders_per_batch"), 16) or 16
        self.order_bps = as_int(caps.get("max_order_bps_of_real_reserve"), 100)
        capital = msg.get("capital") or {}
        self.start_cash = as_int(capital.get("lamports"), self.start_cash) or self.start_cash
        self.cash = self.start_cash
        self.peak_equity = self.start_cash

    def state_for(self, mint, slot, creator="", first_price=0):
        state = self.mints.get(mint)
        if state is None:
            state = MintState(creator, slot, first_price)
            self.mints[mint] = state
        elif creator and not state.creator:
            state.creator = creator
        return state

    def process_fills(self, fills, slot):
        for fill in fills:
            client_id = fill.get("client_id", "")
            mint = fill.get("mint", "")
            self.pending.pop(client_id, None)
            if mint:
                self.pending_mints.discard(mint)
            if fill.get("status") != "filled" or not mint:
                continue
            quote = as_int(fill.get("quote_lamports"))
            tokens = as_int(fill.get("token_amount"))
            if fill.get("side") == "buy" and tokens > 0:
                fill_price = (quote * SCALE) // tokens
                meta = self.meta.get(mint)
                if meta is None:
                    self.meta[mint] = PositionMeta(slot, fill_price, quote)
                else:
                    held = self.positions.get(mint, {}).get("token_amount", 0)
                    old_tokens = max(0, held - tokens)
                    if old_tokens > 0 and meta.entry_price > 0:
                        meta.entry_price = (
                            meta.entry_price * old_tokens + fill_price * tokens
                        ) // (old_tokens + tokens)
                    else:
                        meta.entry_price = fill_price
                        meta.entry_slot = slot
                    meta.bought += quote
                    meta.peak_price = max(meta.peak_price, fill_price)

    def process_events(self, events, slot):
        touched = []
        for event in events:
            kind = event.get("event")
            mint = event.get("mint", "")
            if not mint:
                continue
            if kind == "CreateEvent":
                price = price_scaled(
                    as_int(event.get("virtual_sol_reserves")),
                    as_int(event.get("virtual_token_reserves")),
                )
                state = self.state_for(mint, slot, event.get("creator", ""), price)
                state.created_slot = slot
                state.first_price = price
                state.last_price = price
                state.last_slot = slot
                state.real_quote = 0
                touched.append(mint)
            elif kind == "TradeEvent":
                price = price_scaled(
                    as_int(event.get("virtual_sol_reserves")),
                    as_int(event.get("virtual_token_reserves")),
                )
                state = self.state_for(mint, slot, event.get("creator", ""), price)
                if state.first_price <= 0:
                    state.first_price = price
                state.last_price = price
                state.last_slot = slot
                state.real_quote = as_int(event.get("real_sol_reserves"))
                is_buy = bool(event.get("is_buy"))
                sol_amount = as_int(event.get("sol_amount"))
                user = event.get("user", "")
                state.trades.append(
                    (slot, price, sol_amount if is_buy else 0, 0 if is_buy else sol_amount, user, is_buy)
                )
                while state.trades and state.trades[0][0] < slot - 3000:
                    state.trades.popleft()
                while len(state.trades) > 500:
                    state.trades.popleft()
                if not is_buy and state.creator and user == state.creator:
                    state.last_creator_sell_slot = slot
                touched.append(mint)
            elif kind == "CompleteEvent":
                state = self.state_for(mint, slot)
                state.complete = True
                touched.append(mint)
        return touched

    def window_stats(self, state, slot, width):
        buy_sol = 0
        sell_sol = 0
        buy_count = 0
        buyers = {}
        first_price = 0
        peak_price = 0
        count = 0
        for trade_slot, price, bought, sold, user, is_buy in state.trades:
            if trade_slot < slot - width:
                continue
            count += 1
            if first_price <= 0:
                first_price = price
            peak_price = max(peak_price, price)
            buy_sol += bought
            sell_sol += sold
            if is_buy:
                buy_count += 1
                buyers[user] = buyers.get(user, 0) + bought
        max_buyer = max(buyers.values()) if buyers else 0
        return {
            "count": count,
            "buy_sol": buy_sol,
            "sell_sol": sell_sol,
            "buy_count": buy_count,
            "buyers": len(buyers),
            "max_buyer": max_buyer,
            "first_price": first_price,
            "peak_price": peak_price,
        }

    def current_price(self, mint, marks):
        mark = marks.get(mint)
        if mark:
            price = price_scaled(
                as_int(mark.get("virtual_quote_reserves")),
                as_int(mark.get("virtual_token_reserves")),
            )
            if price > 0:
                return price
        state = self.mints.get(mint)
        return state.last_price if state else 0

    def make_order(self, side, mint, amount, slippage):
        self.order_counter += 1
        order = {
            "side": side,
            "client_id": "o%d" % self.order_counter,
            "mint": mint,
            "max_slippage_bps": slippage,
        }
        if side == "buy":
            order["quote_lamports"] = str(amount)
        else:
            order["token_amount"] = str(amount)
        self.pending[order["client_id"]] = order
        self.pending_mints.add(mint)
        return order

    def exit_orders(self, slot, marks):
        orders = []
        for mint in sorted(self.positions):
            if len(orders) >= self.max_orders:
                break
            if mint in self.pending_mints:
                continue
            position = self.positions[mint]
            tokens = position["token_amount"]
            if tokens <= 0:
                continue
            meta = self.meta.get(mint)
            if meta is None:
                meta = PositionMeta(slot, self.current_price(mint, marks), position["cost"])
                self.meta[mint] = meta
            price = self.current_price(mint, marks)
            if price <= 0 or meta.entry_price <= 0:
                continue
            meta.peak_price = max(meta.peak_price, price)
            pnl_bps = change_bps(price, meta.entry_price)
            age = slot - meta.entry_slot
            state = self.mints.get(mint)
            stats = self.window_stats(state, slot, 120) if state else None
            creator_sold = bool(state and state.last_creator_sell_slot >= meta.entry_slot)
            faded = bool(stats and stats["sell_sol"] > stats["buy_sol"] * 2 and pnl_bps < 600)
            should_sell = False
            if pnl_bps <= -800:
                should_sell = True
            elif meta.peak_price >= meta.entry_price * 110 // 100 and price <= meta.peak_price * 94 // 100:
                should_sell = True
            elif creator_sold:
                should_sell = True
            elif faded:
                should_sell = True
            elif age > 700 and pnl_bps < 400:
                should_sell = True
            elif age > 2200:
                should_sell = True
            if should_sell:
                orders.append(self.make_order("sell", mint, tokens, 800))
            elif pnl_bps >= 1600 and not meta.partial_taken and tokens > 1:
                meta.partial_taken = True
                orders.append(self.make_order("sell", mint, tokens // 2, 600))
        return orders

    def candidate_score(self, mint, slot):
        state = self.mints.get(mint)
        if state is None or state.complete:
            return None
        age = slot - state.created_slot
        if age < 15 or age > 2500:
            return None
        if state.real_quote < 1_200_000_000 or state.real_quote > 30_000_000_000:
            return None
        if state.last_slot != slot or state.last_price <= 0 or state.first_price <= 0:
            return None
        if slot - state.last_creator_sell_slot < 400:
            return None
        if self.entry_counts.get(mint, 0) >= 2:
            return None
        if slot - self.last_exit_slot.get(mint, -10 ** 9) < 400:
            return None
        long_bps = change_bps(state.last_price, state.first_price)
        if long_bps < 1800 or long_bps > 30000:
            return None
        stats = self.window_stats(state, slot, 180)
        if stats["count"] < 8 or stats["buy_count"] < 5 or stats["buyers"] < 4:
            return None
        if stats["buy_sol"] < 250_000_000:
            return None
        if stats["buy_sol"] < stats["sell_sol"] * 2 + 50_000_000:
            return None
        if stats["max_buyer"] > stats["buy_sol"] * 60 // 100:
            return None
        window_bps = change_bps(state.last_price, stats["first_price"])
        if window_bps < 600:
            return None
        peak = stats["peak_price"]
        if peak <= 0 or state.last_price > peak * 985 // 1000:
            return None
        if state.last_price < peak * 90 // 100:
            return None
        flow_bps = (stats["buy_sol"] * 10_000) // max(1, stats["buy_sol"] + stats["sell_sol"])
        score = min(window_bps, 5000) + min(long_bps, 10000) // 2 + flow_bps // 2
        score += min(stats["buyers"], 20) * 25
        return score

    def entry_orders(self, slot, touched, existing_orders):
        orders = []
        open_count = len(self.positions) + sum(
            1 for order in self.pending.values() if order["side"] == "buy"
        )
        if open_count >= self.max_positions:
            return orders
        equity = self.cash
        for mint, position in self.positions.items():
            state = self.mints.get(mint)
            if state:
                equity += position["token_amount"] * state.last_price // SCALE
        self.peak_equity = max(self.peak_equity, equity)
        # Drawdown guardrail is 50%: as peak-to-trough drawdown grows,
        # shrink new risk so a losing streak cannot breach it. Once the
        # 20 round trips are done, stop opening entirely past 25%
        # drawdown; before that, only minimum-size completion trades
        # are allowed past 35% drawdown.
        drawdown_bps = (
            (self.peak_equity - equity) * 10_000 // self.peak_equity
            if self.peak_equity > 0
            else 0
        )
        if drawdown_bps >= 2500 and self.round_trips >= TARGET_ROUND_TRIPS:
            return orders
        if equity < self.start_cash * 94 // 100 and self.round_trips >= TARGET_ROUND_TRIPS:
            return orders
        candidates = []
        seen = set()
        for mint in touched:
            if mint in seen or mint in self.positions or mint in self.pending_mints:
                continue
            seen.add(mint)
            score = self.candidate_score(mint, slot)
            if score is not None:
                candidates.append((-score, mint))
        candidates.sort()
        reserved = sum(
            as_int(order.get("quote_lamports"))
            for order in self.pending.values()
            if order["side"] == "buy"
        )
        for _neg_score, mint in candidates:
            if open_count >= self.max_positions:
                break
            if len(existing_orders) + len(orders) >= self.max_orders:
                break
            state = self.mints[mint]
            cap = state.real_quote * max(0, self.order_bps - 10) // 10_000
            if cap < 12_000_000:
                continue
            base = 60_000_000 if self.round_trips < TARGET_ROUND_TRIPS else 120_000_000
            if -_neg_score >= 9000:
                base += 60_000_000
            if equity < self.start_cash * 97 // 100:
                base //= 2
            if drawdown_bps >= 1500:
                base //= 2
            if drawdown_bps >= 3500:
                # Deep drawdown: only a minimum-size trade to finish
                # the round-trip count, never a full-size position.
                base = 12_000_000
            amount = min(base, cap)
            if amount < 12_000_000:
                continue
            if self.cash - reserved < amount + 200_000:
                continue
            orders.append(self.make_order("buy", mint, amount, 400))
            reserved += amount + 200_000
            open_count += 1
            self.entry_counts[mint] = self.entry_counts.get(mint, 0) + 1
        return orders

    def on_batch(self, msg):
        slot = as_int(msg.get("slot"))
        account = msg.get("account") or {}
        self.cash = as_int(account.get("cash_lamports"), self.cash)
        old_positions = set(self.positions)
        self.positions = {}
        for position in account.get("positions") or []:
            mint = position.get("mint", "")
            tokens = as_int(position.get("token_amount"))
            if mint and tokens > 0:
                self.positions[mint] = {
                    "token_amount": tokens,
                    "cost": as_int(position.get("cost_lamports")),
                }
        for mint in sorted(old_positions - set(self.positions)):
            meta = self.meta.pop(mint, None)
            self.last_exit_slot[mint] = slot
            if meta and meta.bought >= MIN_ROUND_TRIP:
                self.round_trips += 1
                self.completed_mints.add(mint)
        self.process_fills(msg.get("fills") or [], slot)
        touched = self.process_events(msg.get("events") or [], slot)
        marks = {}
        for mark in msg.get("marks") or []:
            mint = mark.get("mint", "")
            if mint:
                marks[mint] = mark
        orders = self.exit_orders(slot, marks)
        orders.extend(self.entry_orders(slot, touched, orders))
        return {"type": "reply", "seq": as_int(msg.get("seq")), "orders": orders[: self.max_orders]}


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "hello":
            bot.on_hello(msg)
        elif kind == "batch":
            reply = bot.on_batch(msg)
            out.write(json.dumps(reply, separators=(",", ":"), sort_keys=False) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
