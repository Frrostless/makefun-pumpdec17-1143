"""Small-tranche momentum bot for a 6-hour pump.fun paper sprint.

Protocol: agent-fun/replay/v2. One hello line, then one batch per
slot (events, marks, fills, account snapshot); each batch gets
exactly one reply line with that slot's orders, and a done line
ends the run. Decisions use the slot in the batch, never a clock.

Lessons carried from earlier sprints: scaling momentum up turned
a small loss into a big one, top finishers kept drawdown in
single digits, and marginal entries mostly donate fees. So this
bot trades rarely and small: 0.015 SOL tranches, at most two per
coin, 0.45 SOL total cost exposure against the 10 SOL bankroll,
new risk halted at -3% equity, everything flattened at -4.5%, a
-5% stop per position, and entry filters demanding broad,
accelerating inflow while refusing vertical moves. Tiny 0.011
SOL probes on deep active coins bank the 20-distinct-mints
round-trip guardrail early, apart from the momentum book.

Pure function of the tape: no clock, no randomness, no network,
no files. Same hello and batch lines, byte-identical orders.
"""

import json
import sys

LAMPORT = 1_000_000_000

TRANCHE = 15_000_000            # 0.015 SOL per momentum buy
MIN_TRANCHE = 12_000_000        # skip if depth cap shrinks below 0.012
PROBE = 11_000_000              # 0.011 SOL guardrail probe (bar 0.01)
MAX_TRANCHES = 2                # at most 0.03 SOL on any one coin
EXPOSURE_CAP = 450_000_000      # 0.45 SOL of cost at risk, hard ceiling

BUY_SLIPPAGE_BPS = 700
EXIT_SLIPPAGE_BPS = 10_000      # exits must fill

STOP_AT = 0.95                  # liquidation value -5% vs cost: out
TRAIL_ARM = 1.05                # trailing stop arms after +5%
TRAIL_KEEP = 0.93               # then exits 7% below peak value
HALF_TAKE = 1.28                # bank half the position once at +28%
MAX_HOLD = 280                  # slots; stalled momentum is dead money
QUIET_LIMIT = 160               # slots without a trade: leave
REENTRY_WAIT = 400              # cooldown slots after a full exit
PROBE_HOLD = 4                  # slots before a probe is sold back

HALT_AT = 0.97                  # equity -3%: no new momentum risk
FLATTEN_AT = 0.955              # equity -4.5%: sell all but probes


def as_int(value, fallback=0):
    """Protocol numbers arrive as ints or decimal strings."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def as_bool(value):
    return value is True or value == 1 or value in ("True", "true")


class Curve:
    """Latest known state of one bonding curve plus a trade tape."""

    __slots__ = ("mint", "born", "v_tokens", "v_quote", "real_quote",
                 "complete", "creator", "creator_sold_at", "last_trade",
                 "tape")

    def __init__(self, mint, slot):
        self.mint = mint
        self.born = slot
        self.v_tokens = 0
        self.v_quote = 0
        self.real_quote = 0
        self.complete = False
        self.creator = None
        self.creator_sold_at = -10 ** 9
        self.last_trade = slot
        self.tape = []  # (slot, spot, signed quote, user, is_buy)

    def spot(self):
        if self.v_tokens <= 0:
            return 0.0
        return self.v_quote / self.v_tokens

    def note_trade(self, slot, signed_quote, user, is_buy):
        self.tape.append((slot, self.spot(), signed_quote, user, is_buy))
        if len(self.tape) > 320:
            del self.tape[: len(self.tape) - 320]


class Note:
    """Per-position bookkeeping the account snapshot lacks."""

    __slots__ = ("entered", "peak", "tranches", "half_banked", "probe",
                 "last_buy_at", "last_buy_spot")

    def __init__(self, slot):
        self.entered = slot
        self.peak = 0.0
        self.tranches = 0
        self.half_banked = False
        self.probe = False
        self.last_buy_at = -10 ** 9
        self.last_buy_spot = 0.0


class Bot:
    """Fold each batch into local state, then answer with orders."""

    def __init__(self, hello):
        capital = hello.get("capital", {})
        self.capital = as_int(capital.get("lamports"), 10 * LAMPORT)
        caps = hello.get("caps", {})
        self.position_cap = as_int(caps.get("max_open_positions"), 5)
        self.order_cap = as_int(caps.get("max_orders_per_batch"), 16)
        self.depth_bps = as_int(caps.get("max_order_bps_of_real_reserve"), 100)
        fees = hello.get("fees", {})
        self.tx_fee = (as_int(fees.get("base_fee_lamports"), 5000)
                       + as_int(fees.get("priority_fee_lamports"), 100000))
        self.cash = self.capital
        self.holdings = {}        # mint -> (token_amount, cost)
        self.curves = {}          # mint -> Curve
        self.pending = {}         # client_id -> order awaiting fill
        self.notes = {}           # mint -> Note
        self.cooldown = {}        # mint -> earliest rebuy slot
        self.ever_bought = set()
        self.round_tripped = set()
        self.serial = 0
        self.first_slot = None
        self.halted = False
        self.flattening = False

    def curve(self, mint, slot):
        found = self.curves.get(mint)
        if found is None:
            found = Curve(mint, slot)
            self.curves[mint] = found
        return found

    def note(self, mint, slot):
        found = self.notes.get(mint)
        if found is None:
            found = Note(slot)
            self.notes[mint] = found
        return found

    def fold_fills(self, fills, slot):
        for fill in fills:
            client_id = fill.get("client_id", "")
            mint = fill.get("mint", "")
            sent = self.pending.pop(client_id, None)
            if fill.get("status") != "filled":
                continue
            if fill.get("side") == "buy":
                self.ever_bought.add(mint)
                note = self.note(mint, slot)
                note.tranches += 1
                note.last_buy_at = slot
                curve = self.curves.get(mint)
                if curve is not None:
                    note.last_buy_spot = curve.spot()
                if sent is not None and sent["probe"]:
                    note.probe = True
            elif fill.get("side") == "sell":
                whole = bool(sent is not None and sent["whole"])
                if whole and mint in self.ever_bought:
                    self.round_tripped.add(mint)
                    self.cooldown[mint] = slot + REENTRY_WAIT
                    self.notes.pop(mint, None)

    def fold_batch(self, batch):
        slot = batch["slot"]
        if self.first_slot is None:
            self.first_slot = slot
        self.fold_fills(batch.get("fills", []), slot)
        account = batch.get("account", {})
        self.cash = as_int(account.get("cash_lamports"), self.cash)
        self.holdings = {}
        for row in account.get("positions", []):
            tokens = as_int(row.get("token_amount"))
            if tokens > 0:
                self.holdings[row["mint"]] = (
                    tokens, as_int(row.get("cost_lamports")))
                self.note(row["mint"], slot)
        for mark in batch.get("marks", []):
            curve = self.curve(mark["mint"], as_int(mark.get("slot"), slot))
            curve.v_tokens = as_int(
                mark.get("virtual_token_reserves"), curve.v_tokens)
            curve.v_quote = as_int(
                mark.get("virtual_quote_reserves"), curve.v_quote)
            curve.real_quote = as_int(
                mark.get("real_quote_reserves"), curve.real_quote)
        traded = []
        for event in batch.get("events", []):
            mint = event.get("mint")
            if not mint:
                continue
            at = as_int(event.get("slot"), slot)
            curve = self.curve(mint, at)
            kind = event.get("event")
            if kind == "CreateEvent":
                curve.born = at
                curve.creator = event.get("creator") or event.get("user")
                curve.v_tokens = as_int(
                    event.get("virtual_token_reserves"), curve.v_tokens)
                curve.v_quote = as_int(
                    event.get("virtual_quote_reserves"), curve.v_quote)
                curve.real_quote = 0
            elif kind == "TradeEvent":
                curve.v_tokens = as_int(
                    event.get("virtual_token_reserves"), curve.v_tokens)
                curve.v_quote = as_int(
                    event.get("virtual_quote_reserves"), curve.v_quote)
                curve.real_quote = as_int(
                    event.get("real_quote_reserves"), curve.real_quote)
                if curve.creator is None:
                    curve.creator = event.get("creator")
                buying = as_bool(event.get("is_buy"))
                quote = as_int(event.get("quote_amount")
                               or event.get("sol_amount"))
                user = event.get("user", "")
                if not buying and curve.creator and user == curve.creator:
                    curve.creator_sold_at = at
                curve.last_trade = at
                curve.note_trade(at, quote if buying else -quote, user, buying)
                traded.append(mint)
            elif kind == "CompleteEvent":
                curve.complete = True
        stale = [cid for cid, rec in self.pending.items()
                 if slot - rec["slot"] > 12]
        for cid in stale:
            del self.pending[cid]
        if len(self.curves) > 6000:
            for mint in list(self.curves):
                if len(self.curves) <= 5000:
                    break
                curve = self.curves[mint]
                if mint not in self.holdings and slot - curve.last_trade > 4000:
                    del self.curves[mint]
        return traded

    def exit_value(self, mint):
        """Rough net proceeds of selling the whole holding."""
        held = self.holdings.get(mint)
        curve = self.curves.get(mint)
        if held is None or curve is None or curve.v_tokens <= 0:
            return 0.0
        tokens = held[0]
        gross = curve.v_quote * tokens / (curve.v_tokens + tokens)
        return gross * 0.9875  # protocol + creator fees

    def equity(self):
        return self.cash + sum(self.exit_value(m) for m in self.holdings)

    def committed_cost(self):
        total = sum(cost for _t, cost in self.holdings.values())
        total += sum(rec["amount"] for rec in self.pending.values()
                     if rec["side"] == "buy")
        return total

    def committed_mints(self):
        mints = set(self.holdings)
        for rec in self.pending.values():
            if rec["side"] == "buy":
                mints.add(rec["mint"])
        return mints

    def spendable(self):
        free = self.cash
        for rec in self.pending.values():
            free -= self.tx_fee
            if rec["side"] == "buy":
                free -= rec["amount"]
        return free

    def flow(self, curve, slot, span):
        """Tape summary over the last span slots: net inflow, buy
        count, distinct buyers, top buyer share, drift, high,
        biggest sell."""
        net = 0
        buys = 0
        buy_quote = 0
        per_buyer = {}
        first_spot = None
        high = 0.0
        worst_sell = 0
        for at, price, signed, user, is_buy in curve.tape:
            if at < slot - span:
                continue
            if first_spot is None:
                first_spot = price
            if price > high:
                high = price
            net += signed
            if is_buy:
                buys += 1
                buy_quote += signed
                per_buyer[user] = per_buyer.get(user, 0) + signed
            elif -signed > worst_sell:
                worst_sell = -signed
        top_share = 1.0
        if per_buyer and buy_quote:
            top_share = max(per_buyer.values()) / buy_quote
        drift = (curve.spot() / first_spot - 1.0) if first_spot else 0.0
        return {"net": net, "buys": buys, "buyers": len(per_buyer),
                "top_share": top_share, "drift": drift, "high": high,
                "worst_sell": worst_sell}

    def send(self, orders, side, mint, amount, slot, probe=False, whole=False):
        if len(orders) >= self.order_cap:
            return False
        self.serial += 1
        client_id = "o%d" % self.serial
        field = "quote_lamports" if side == "buy" else "token_amount"
        bps = BUY_SLIPPAGE_BPS if side == "buy" else EXIT_SLIPPAGE_BPS
        orders.append({"side": side, "client_id": client_id, "mint": mint,
                       field: str(int(amount)), "max_slippage_bps": bps})
        self.pending[client_id] = {"side": side, "mint": mint, "slot": slot,
                                   "amount": int(amount), "probe": probe,
                                   "whole": whole}
        return True

    def awaiting(self, mint, side):
        for rec in self.pending.values():
            if rec["mint"] == mint and rec["side"] == side:
                return True
        return False

    def depth_cap(self, curve):
        return curve.real_quote * self.depth_bps // 10_000

    def try_tranche(self, orders, mint, slot):
        amount = min(TRANCHE, self.depth_cap(self.curves[mint]))
        if amount < MIN_TRANCHE:
            return False
        if self.committed_cost() + amount > EXPOSURE_CAP:
            return False
        if self.spendable() < amount + self.tx_fee:
            return False
        return self.send(orders, "buy", mint, amount, slot)

    def plan_exits(self, orders, slot):
        """Exits first: protecting the bankroll outranks entries."""
        for mint in sorted(self.holdings):
            curve = self.curves.get(mint)
            if curve is None or curve.complete or self.awaiting(mint, "sell"):
                continue
            tokens, cost = self.holdings[mint]
            note = self.note(mint, slot)
            value = self.exit_value(mint)
            if value > note.peak:
                note.peak = value
            leave = (
                (self.flattening and not note.probe)
                or (note.probe and slot - note.entered >= PROBE_HOLD)
                or curve.creator_sold_at >= note.entered
                or (cost > 0 and value <= cost * STOP_AT)
                or (cost > 0 and note.peak >= cost * TRAIL_ARM
                    and value <= note.peak * TRAIL_KEEP)
                or self.flow(curve, slot, 20)["net"] < -400_000_000
                or slot - note.entered >= MAX_HOLD
                or slot - curve.last_trade >= QUIET_LIMIT
            )
            if leave:
                self.send(orders, "sell", mint, tokens, slot, whole=True)
            elif (cost > 0 and not note.half_banked and tokens > 1
                    and value >= cost * HALF_TAKE):
                if self.send(orders, "sell", mint, tokens // 2, slot):
                    note.half_banked = True

    def momentum_score(self, mint, slot):
        """Score a coin, or None when any filter rejects it.

        Age window past the sniper scrum, a real-reserve depth
        band, creator not recently exiting, broad net inflow over
        40 slots with no dominant buyer and no outsized sell,
        drift up but not vertical, price at the window high, and
        inflow accelerating into the newer half. Bars are stricter
        than last sprint's: its loss was fees on marginal entries,
        so marginal entries are what gets filtered out.
        """
        curve = self.curves[mint]
        age = slot - curve.born
        if curve.complete or age < 120 or age > 2600:
            return None
        if curve.real_quote < 10 * LAMPORT or curve.real_quote > 40 * LAMPORT:
            return None
        if slot - curve.creator_sold_at < 150:
            return None
        if slot - curve.last_trade > 5:
            return None
        recent = self.flow(curve, slot, 40)
        if recent["net"] < 20_000_000_000:
            return None
        if recent["buys"] < 24 or recent["buyers"] < 16:
            return None
        if recent["top_share"] > 0.35:
            return None
        if recent["worst_sell"] > curve.real_quote // 6:
            return None
        if recent["drift"] < 0.18 or recent["drift"] > 0.70:
            return None
        if recent["high"] <= 0 or curve.spot() < recent["high"] * 0.985:
            return None
        newer = self.flow(curve, slot, 20)["net"]
        if newer < recent["net"] - newer:
            return None
        return recent["net"] * max(recent["drift"], 0.01)

    def plan_entries(self, orders, slot, traded):
        if self.halted or self.flattening:
            return
        for mint in sorted(self.holdings):
            curve = self.curves.get(mint)
            note = self.notes.get(mint)
            if curve is None or note is None or note.probe or curve.complete:
                continue
            if note.tranches >= MAX_TRANCHES or self.awaiting(mint, "buy"):
                continue
            if slot - note.last_buy_at < 30:
                continue
            _tokens, cost = self.holdings[mint]
            if cost <= 0 or self.exit_value(mint) < cost * 1.04:
                continue
            if note.last_buy_spot <= 0 or curve.spot() < note.last_buy_spot * 1.07:
                continue
            if self.flow(curve, slot, 20)["net"] < 400_000_000:
                continue
            self.try_tranche(orders, mint, slot)
        held = self.committed_mints()
        ranked = []
        for mint in dict.fromkeys(traded):
            if mint in held or mint in self.holdings:
                continue
            if slot < self.cooldown.get(mint, 0):
                continue
            score = self.momentum_score(mint, slot)
            if score is not None:
                ranked.append((-score, mint))
        ranked.sort()
        opened = 0
        for _neg, mint in ranked:
            if opened >= 2 or len(self.committed_mints()) >= self.position_cap:
                break
            if self.try_tranche(orders, mint, slot):
                opened += 1

    def plan_probe(self, orders, slot):
        """Bank distinct-coin round trips ahead of pace, tiny."""
        elapsed = slot - (self.first_slot if self.first_slot is not None else slot)
        target = min(22, 8 + elapsed // 2500)
        banked = len(self.round_tripped | set(self.holdings))
        if banked >= target:
            return
        for rec in self.pending.values():
            if rec["probe"]:
                return
        for mint in self.holdings:
            note = self.notes.get(mint)
            if note is not None and note.probe:
                return
        if len(self.committed_mints()) >= self.position_cap:
            return
        candidates = []
        for mint, curve in self.curves.items():
            if curve.complete or mint in self.holdings:
                continue
            if mint in self.ever_bought or self.awaiting(mint, "buy"):
                continue
            if slot < self.cooldown.get(mint, 0):
                continue
            if curve.real_quote < 18 * LAMPORT:
                continue
            if slot - curve.last_trade > 10:
                continue
            candidates.append((-curve.real_quote, mint))
        if not candidates:
            return
        candidates.sort()
        pick = candidates[0][1]
        amount = min(PROBE, self.depth_cap(self.curves[pick]))
        if amount < 10_000_000 or self.spendable() < amount + self.tx_fee:
            return
        self.send(orders, "buy", pick, amount, slot, probe=True)

    def decide(self, batch):
        slot = batch["slot"]
        traded = self.fold_batch(batch)
        equity = self.equity()
        if equity <= self.capital * FLATTEN_AT:
            self.flattening = True
            self.halted = True
        elif equity <= self.capital * HALT_AT:
            self.halted = True
        orders = []
        self.plan_exits(orders, slot)
        self.plan_entries(orders, slot, traded)
        self.plan_probe(orders, slot)
        return orders[: self.order_cap]


def main():
    bot = None
    out = sys.stdout
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        message = json.loads(line)
        kind = message.get("type")
        if kind == "hello":
            bot = Bot(message)
        elif kind == "batch" and bot is not None:
            orders = bot.decide(message)
            reply = {"type": "reply", "seq": message["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
