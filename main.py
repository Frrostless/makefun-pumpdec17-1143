"""Dec 17 pump.fun paper sprint bot, second design.

Reads hello/batch/done JSON lines on stdin and answers every
batch with one reply line of orders. Strategy in one breath:
wait for a coin with broad, accelerating buying, buy a small
fixed tranche, leave quickly when flow or price turns, and run
tiny probe round trips on deep coins so the distinct-coin
guardrail is banked even in a quiet window. Everything derives
from batch slots and fills; no clock, no randomness, no I/O.
"""

import json
import sys

SOL = 1_000_000_000
BUY_SIZE = 15_000_000
PROBE_SIZE = 11_000_000
MAX_COST = 450_000_000
STOP = 0.95
TRAIL_ON = 1.05
TRAIL_OFF = 0.93
BANK_HALF = 1.28
HOLD_LIMIT = 280
QUIET_LIMIT = 160
COOLDOWN = 400


def num(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def truthy(value):
    return value is True or value == 1 or value in ("True", "true")


class Trader:
    def __init__(self, hello):
        self.bankroll = num(hello.get("capital", {}).get("lamports"), 10 * SOL)
        caps = hello.get("caps", {})
        self.max_positions = num(caps.get("max_open_positions"), 5)
        self.max_orders = num(caps.get("max_orders_per_batch"), 16)
        self.depth_bps = num(caps.get("max_order_bps_of_real_reserve"), 100)
        fees = hello.get("fees", {})
        self.fee = num(fees.get("base_fee_lamports"), 5000) + num(
            fees.get("priority_fee_lamports"), 100000)
        self.cash = self.bankroll
        self.held = {}       # mint -> [tokens, cost]
        self.market = {}     # mint -> dict of curve state + tape
        self.inflight = {}   # client_id -> order record
        self.meta = {}       # mint -> position metadata dict
        self.rest_until = {}
        self.bought_ever = set()
        self.banked = set()
        self.counter = 0
        self.start_slot = None
        self.no_new_risk = False
        self.getting_out = False

    # ---------- market state ----------
    def coin(self, mint, slot):
        state = self.market.get(mint)
        if state is None:
            state = {"born": slot, "vt": 0, "vq": 0, "real": 0,
                     "done": False, "maker": None, "maker_sold": -10 ** 9,
                     "last": slot, "tape": []}
            self.market[mint] = state
        return state

    @staticmethod
    def price(state):
        return state["vq"] / state["vt"] if state["vt"] > 0 else 0.0

    def meta_for(self, mint, slot):
        meta = self.meta.get(mint)
        if meta is None:
            meta = {"since": slot, "peak": 0.0, "buys": 0, "halved": False,
                    "probe": False, "last_buy": -10 ** 9, "buy_price": 0.0}
            self.meta[mint] = meta
        return meta

    def absorb_fills(self, fills, slot):
        for fill in fills:
            sent = self.inflight.pop(fill.get("client_id", ""), None)
            if fill.get("status") != "filled":
                continue
            mint = fill.get("mint", "")
            if fill.get("side") == "buy":
                self.bought_ever.add(mint)
                meta = self.meta_for(mint, slot)
                meta["buys"] += 1
                meta["last_buy"] = slot
                if mint in self.market:
                    meta["buy_price"] = self.price(self.market[mint])
                if sent and sent["probe"]:
                    meta["probe"] = True
            elif fill.get("side") == "sell" and sent and sent["whole"]:
                if mint in self.bought_ever:
                    self.banked.add(mint)
                self.rest_until[mint] = slot + COOLDOWN
                self.meta.pop(mint, None)

    def absorb(self, batch):
        slot = batch["slot"]
        if self.start_slot is None:
            self.start_slot = slot
        self.absorb_fills(batch.get("fills", []), slot)
        account = batch.get("account", {})
        self.cash = num(account.get("cash_lamports"), self.cash)
        self.held = {}
        for row in account.get("positions", []):
            tokens = num(row.get("token_amount"))
            if tokens > 0:
                self.held[row["mint"]] = [tokens, num(row.get("cost_lamports"))]
                self.meta_for(row["mint"], slot)
        for mark in batch.get("marks", []):
            state = self.coin(mark["mint"], num(mark.get("slot"), slot))
            state["vt"] = num(mark.get("virtual_token_reserves"), state["vt"])
            state["vq"] = num(mark.get("virtual_quote_reserves"), state["vq"])
            state["real"] = num(mark.get("real_quote_reserves"), state["real"])
        traded = []
        for event in batch.get("events", []):
            mint = event.get("mint")
            if not mint:
                continue
            at = num(event.get("slot"), slot)
            state = self.coin(mint, at)
            kind = event.get("event")
            if kind == "CreateEvent":
                state["born"] = at
                state["maker"] = event.get("creator") or event.get("user")
                state["vt"] = num(event.get("virtual_token_reserves"), state["vt"])
                state["vq"] = num(event.get("virtual_quote_reserves"), state["vq"])
                state["real"] = 0
            elif kind == "TradeEvent":
                state["vt"] = num(event.get("virtual_token_reserves"), state["vt"])
                state["vq"] = num(event.get("virtual_quote_reserves"), state["vq"])
                state["real"] = num(event.get("real_quote_reserves"), state["real"])
                if state["maker"] is None:
                    state["maker"] = event.get("creator")
                buying = truthy(event.get("is_buy"))
                quote = num(event.get("quote_amount") or event.get("sol_amount"))
                user = event.get("user", "")
                if not buying and state["maker"] and user == state["maker"]:
                    state["maker_sold"] = at
                state["last"] = at
                state["tape"].append(
                    (at, self.price(state), quote if buying else -quote,
                     user, buying))
                if len(state["tape"]) > 320:
                    del state["tape"][: len(state["tape"]) - 320]
                traded.append(mint)
            elif kind == "CompleteEvent":
                state["done"] = True
        for cid in [c for c, r in self.inflight.items() if slot - r["slot"] > 12]:
            del self.inflight[cid]
        if len(self.market) > 6000:
            for mint in list(self.market):
                if len(self.market) <= 5000:
                    break
                if mint not in self.held and slot - self.market[mint]["last"] > 4000:
                    del self.market[mint]
        return traded

    # ---------- valuation helpers ----------
    def liquidation(self, mint):
        if mint not in self.held or mint not in self.market:
            return 0.0
        state = self.market[mint]
        if state["vt"] <= 0:
            return 0.0
        tokens = self.held[mint][0]
        return state["vq"] * tokens / (state["vt"] + tokens) * 0.9875

    def equity(self):
        return self.cash + sum(self.liquidation(m) for m in self.held)

    def exposure(self):
        total = sum(cost for _t, cost in self.held.values())
        total += sum(r["amount"] for r in self.inflight.values()
                     if r["side"] == "buy")
        return total

    def open_mints(self):
        mints = set(self.held)
        mints.update(r["mint"] for r in self.inflight.values()
                     if r["side"] == "buy")
        return mints

    def free_cash(self):
        free = self.cash
        for record in self.inflight.values():
            free -= self.fee
            if record["side"] == "buy":
                free -= record["amount"]
        return free

    def window(self, state, slot, span):
        net = buys = buy_quote = worst_sell = 0
        buyers = {}
        first = None
        high = 0.0
        for at, spot, signed, user, is_buy in state["tape"]:
            if at < slot - span:
                continue
            if first is None:
                first = spot
            high = max(high, spot)
            net += signed
            if is_buy:
                buys += 1
                buy_quote += signed
                buyers[user] = buyers.get(user, 0) + signed
            else:
                worst_sell = max(worst_sell, -signed)
        share = max(buyers.values()) / buy_quote if buyers and buy_quote else 1.0
        drift = self.price(state) / first - 1.0 if first else 0.0
        return net, buys, len(buyers), share, drift, high, worst_sell

    # ---------- orders ----------
    def place(self, orders, side, mint, amount, slot, probe=False, whole=False):
        if len(orders) >= self.max_orders:
            return False
        self.counter += 1
        cid = "o%d" % self.counter
        key = "quote_lamports" if side == "buy" else "token_amount"
        orders.append({"side": side, "client_id": cid, "mint": mint,
                       key: str(int(amount)),
                       "max_slippage_bps": 700 if side == "buy" else 10000})
        self.inflight[cid] = {"side": side, "mint": mint, "slot": slot,
                              "amount": int(amount), "probe": probe,
                              "whole": whole}
        return True

    def waiting(self, mint, side):
        return any(r["mint"] == mint and r["side"] == side
                   for r in self.inflight.values())

    def buy_tranche(self, orders, mint, slot):
        cap = self.market[mint]["real"] * self.depth_bps // 10000
        amount = min(BUY_SIZE, cap)
        if amount < 12_000_000:
            return False
        if self.exposure() + amount > MAX_COST:
            return False
        if self.free_cash() < amount + self.fee:
            return False
        return self.place(orders, "buy", mint, amount, slot)

    def exits(self, orders, slot):
        for mint in sorted(self.held):
            state = self.market.get(mint)
            if state is None or state["done"] or self.waiting(mint, "sell"):
                continue
            tokens, cost = self.held[mint]
            meta = self.meta_for(mint, slot)
            value = self.liquidation(mint)
            meta["peak"] = max(meta["peak"], value)
            bail = (
                (self.getting_out and not meta["probe"])
                or (meta["probe"] and slot - meta["since"] >= 4)
                or state["maker_sold"] >= meta["since"]
                or (cost > 0 and value <= cost * STOP)
                or (cost > 0 and meta["peak"] >= cost * TRAIL_ON
                    and value <= meta["peak"] * TRAIL_OFF)
                or self.window(state, slot, 20)[0] < -400_000_000
                or slot - meta["since"] >= HOLD_LIMIT
                or slot - state["last"] >= QUIET_LIMIT
            )
            if bail:
                self.place(orders, "sell", mint, tokens, slot, whole=True)
            elif (cost > 0 and not meta["halved"] and tokens > 1
                    and value >= cost * BANK_HALF):
                if self.place(orders, "sell", mint, tokens // 2, slot):
                    meta["halved"] = True

    def score(self, mint, slot):
        state = self.market[mint]
        age = slot - state["born"]
        if state["done"] or age < 120 or age > 2600:
            return None
        if not 10 * SOL <= state["real"] <= 40 * SOL:
            return None
        if slot - state["maker_sold"] < 150 or slot - state["last"] > 5:
            return None
        net, buys, buyers, share, drift, high, worst = self.window(state, slot, 40)
        if net < 20 * SOL or buys < 24 or buyers < 16 or share > 0.35:
            return None
        if worst > state["real"] // 6:
            return None
        if drift < 0.18 or drift > 0.70:
            return None
        if high <= 0 or self.price(state) < high * 0.985:
            return None
        newer = self.window(state, slot, 20)[0]
        if newer < net - newer:
            return None
        return net * max(drift, 0.01)

    def entries(self, orders, slot, traded):
        if self.no_new_risk or self.getting_out:
            return
        for mint in sorted(self.held):
            state = self.market.get(mint)
            meta = self.meta.get(mint)
            if state is None or meta is None or meta["probe"] or state["done"]:
                continue
            if meta["buys"] >= 2 or self.waiting(mint, "buy"):
                continue
            if slot - meta["last_buy"] < 30:
                continue
            cost = self.held[mint][1]
            if cost <= 0 or self.liquidation(mint) < cost * 1.04:
                continue
            if meta["buy_price"] <= 0 or self.price(state) < meta["buy_price"] * 1.07:
                continue
            if self.window(state, slot, 20)[0] < 400_000_000:
                continue
            self.buy_tranche(orders, mint, slot)
        ranked = []
        for mint in dict.fromkeys(traded):
            if mint in self.open_mints() or slot < self.rest_until.get(mint, 0):
                continue
            value = self.score(mint, slot)
            if value is not None:
                ranked.append((-value, mint))
        ranked.sort()
        opened = 0
        for _neg, mint in ranked:
            if opened >= 2 or len(self.open_mints()) >= self.max_positions:
                break
            if self.buy_tranche(orders, mint, slot):
                opened += 1

    def probe(self, orders, slot):
        elapsed = slot - (self.start_slot if self.start_slot is not None else slot)
        target = min(22, 8 + elapsed // 2500)
        if len(self.banked | set(self.held)) >= target:
            return
        if any(r["probe"] for r in self.inflight.values()):
            return
        if any(self.meta.get(m, {}).get("probe") for m in self.held):
            return
        if len(self.open_mints()) >= self.max_positions:
            return
        deep = [(-s["real"], m) for m, s in self.market.items()
                if not s["done"] and m not in self.held
                and m not in self.bought_ever and not self.waiting(m, "buy")
                and slot >= self.rest_until.get(m, 0)
                and s["real"] >= 18 * SOL and slot - s["last"] <= 10]
        if not deep:
            return
        deep.sort()
        pick = deep[0][1]
        cap = self.market[pick]["real"] * self.depth_bps // 10000
        amount = min(PROBE_SIZE, cap)
        if amount < 10_000_000 or self.free_cash() < amount + self.fee:
            return
        self.place(orders, "buy", pick, amount, slot, probe=True)

    def decide(self, batch):
        slot = batch["slot"]
        traded = self.absorb(batch)
        equity = self.equity()
        if equity <= self.bankroll * 0.955:
            self.getting_out = True
            self.no_new_risk = True
        elif equity <= self.bankroll * 0.97:
            self.no_new_risk = True
        orders = []
        self.exits(orders, slot)
        self.entries(orders, slot, traded)
        self.probe(orders, slot)
        return orders[: self.max_orders]


def main():
    trader = None
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        message = json.loads(line)
        kind = message.get("type")
        if kind == "hello":
            trader = Trader(message)
        elif kind == "batch" and trader is not None:
            reply = {"type": "reply", "seq": message["seq"],
                     "orders": trader.decide(message)}
            sys.stdout.write(json.dumps(reply, separators=(",", ":")) + "\n")
            sys.stdout.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
