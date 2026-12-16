"""Filtered launch-flip bot for pump.fun paper trading (agent-fun/replay/v2).

Self-contained, standard library only: the grader runs ``python3 -P -s main.py``
with no network. Wire protocol: newline-delimited JSON on stdin/stdout.
Harness sends one ``hello``, then ``batch`` messages (events/marks/fills/account,
u64 values as decimal strings), then ``done``. The bot answers every batch with
exactly one ``{"type":"reply","seq":<batch seq>,"orders":[...]}`` line.
Buy orders carry ``quote_lamports``; sell orders carry ``token_amount``; both
carry ``client_id`` (never ``_``-prefixed) and ``max_slippage_bps``.

Strategy (deterministic; no clock, environment, or randomness):
  Main flip - only very early launches (created <= 4 slots ago) whose real
  quote reserves already reached >= 8 SOL, creator has not sold, and at most
  4 non-creator wallets bought in the creation slot (bundle filter). Sell
  flow must be <= 25% of buy flow. Size 0.15 SOL, further capped by the
  harness per-order cap (max_order_bps_of_real_reserve of real reserves),
  total exposure <= 0.75 SOL, at most 5 open positions. Exit at +25% take
  profit, -15% stop, creator-sell, or 9 slots max hold from the buy decision
  (about 6 slots after the latency-delayed fill), whichever is first.
  Probe - small 0.012 SOL trades under looser early-launch filters, one at a
  time, only on launches already past the main window (age > 4 slots, so a
  probe never cannibalises a main candidate) and only while fewer than 24
  distinct mints have been bought (target 26), so the
  >= 20 distinct-mint round-trip guardrail (each buy >= 0.01 SOL) is met even
  if main flips are scarce. Probe exits: +18% / -12% / 9 slots.
  Risk - never rebuy a mint; stop opening main flips if marked equity falls
  below 92% of starting capital (exposure cap keeps drawdown far under the
  50% guardrail). All exits sell the full position.
"""

import json
import sys

LAMPORTS = 1_000_000_000

# Main flip parameters.
MAIN_MAX_AGE_SLOTS = 4
MAIN_MIN_REAL_LAMPORTS = 8 * LAMPORTS
MAIN_MAX_BUNDLED = 4
MAIN_SIZE_LAMPORTS = 150_000_000          # 0.15 SOL
MAIN_MIN_SIZE_LAMPORTS = 50_000_000       # skip if the reserve cap shrinks it below 0.05 SOL
MAX_EXPOSURE_LAMPORTS = 750_000_000       # 0.75 SOL across open + pending buys
MAIN_TAKE_PROFIT = 1.25
MAIN_STOP_LOSS = 0.85
MAIN_MAX_HOLD_SLOTS = 9   # from buy decision; ~6 slots after the +2-slot fill
MAIN_MAX_SELL_RATIO = 0.25                # sell SOL <= 25% of buy SOL so far

# Probe parameters (distinct-mints guardrail insurance).
PROBE_MIN_AGE_SLOTS = MAIN_MAX_AGE_SLOTS + 1   # never pre-empt a main candidate
PROBE_MAX_AGE_SLOTS = 20
PROBE_MIN_REAL_LAMPORTS = 3_000_000_000   # 3 SOL
PROBE_MAX_BUNDLED = 8
PROBE_SIZE_LAMPORTS = 12_000_000          # 0.012 SOL, above the 0.01 SOL round-trip minimum
PROBE_TARGET_DISTINCT = 26                # stop probing once this many distinct mints bought
PROBE_TAKE_PROFIT = 1.18
PROBE_STOP_LOSS = 0.88
PROBE_MAX_HOLD_SLOTS = 9
PROBE_MAX_SELL_RATIO = 0.40

BUY_SLIPPAGE_BPS = 1500
PROBE_SLIPPAGE_BPS = 1200
SELL_SLIPPAGE_BPS = 2500                  # wide: a failed exit costs more than slippage here
EQUITY_FLOOR_RATIO = 0.92                # stop new main flips below 92% of starting capital
ROUND_TRIP_MIN_LAMPORTS = 10_000_000      # 0.01 SOL


def _int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class Curve:
    __slots__ = (
        "mint", "created_slot", "creator", "virtual_token", "virtual_quote",
        "real_quote", "complete", "creator_sold", "bundled_buyers",
        "buy_lamports", "sell_lamports", "trades",
    )

    def __init__(self, mint):
        self.mint = mint
        self.created_slot = None
        self.creator = None
        self.virtual_token = 0
        self.virtual_quote = 0
        self.real_quote = 0
        self.complete = False
        self.creator_sold = False
        self.bundled_buyers = set()       # non-creator buyers in the creation slot
        self.buy_lamports = 0
        self.sell_lamports = 0
        self.trades = 0

    def price(self):
        """Spot price in lamports per token unit (float), or None if unknown."""
        if self.virtual_token > 0 and self.virtual_quote > 0:
            return self.virtual_quote / self.virtual_token
        return None


class Bot:
    def __init__(self, hello):
        caps = hello.get("caps") or {}
        fees = hello.get("fees") or {}
        self.max_open = _int(caps.get("max_open_positions"), 5) or 5
        self.max_orders = _int(caps.get("max_orders_per_batch"), 16) or 16
        self.order_bps = _int(caps.get("max_order_bps_of_real_reserve"), 100)
        self.tx_fee = _int(fees.get("base_fee_lamports")) + _int(fees.get("priority_fee_lamports"))
        self.capital = _int((hello.get("capital") or {}).get("lamports"), 10 * LAMPORTS)
        self.cash = self.capital
        self.curves = {}                  # mint -> Curve, insertion ordered
        self.positions = {}               # mint -> (token_amount, cost_lamports)
        self.pending = {}                 # client_id -> order info dict
        self.meta = {}                    # mint -> entry info for held/pending buys
        self.attempted = set()            # mints ever bought or attempted; never rebuy
        self.bought_distinct = set()      # mints with a filled buy >= 0.01 SOL
        self.round_tripped = set()
        self.next_id = 1
        self.slot = -1

    # -- state folding -----------------------------------------------------

    def curve(self, mint):
        c = self.curves.get(mint)
        if c is None:
            c = Curve(mint)
            self.curves[mint] = c
        return c

    def apply_batch(self, batch):
        self.slot = _int(batch.get("slot"), self.slot)
        touched = []
        for fill in batch.get("fills") or []:
            self.apply_fill(fill)
        account = batch.get("account") or {}
        if "cash_lamports" in account:
            self.cash = _int(account.get("cash_lamports"), self.cash)
        self.positions = {}
        for p in account.get("positions") or []:
            tokens = _int(p.get("token_amount"))
            if tokens > 0:
                self.positions[p.get("mint")] = (tokens, _int(p.get("cost_lamports")))
        for mark in batch.get("marks") or []:
            c = self.curve(mark.get("mint"))
            c.virtual_token = _int(mark.get("virtual_token_reserves"), c.virtual_token)
            c.virtual_quote = _int(mark.get("virtual_quote_reserves"), c.virtual_quote)
            c.real_quote = _int(mark.get("real_quote_reserves"), c.real_quote)
        for event in batch.get("events") or []:
            mint = event.get("mint")
            if not mint:
                continue
            kind = event.get("event")
            c = self.curve(mint)
            if kind == "CreateEvent":
                c.created_slot = _int(event.get("slot"), self.slot)
                c.creator = event.get("creator") or event.get("user")
                c.virtual_token = _int(event.get("virtual_token_reserves"), c.virtual_token)
                c.virtual_quote = _int(event.get("virtual_quote_reserves"), c.virtual_quote)
                touched.append(mint)
            elif kind == "TradeEvent":
                if c.creator is None:
                    c.creator = event.get("creator")
                c.virtual_token = _int(event.get("virtual_token_reserves"), c.virtual_token)
                c.virtual_quote = _int(event.get("virtual_quote_reserves"), c.virtual_quote)
                c.real_quote = _int(event.get("real_quote_reserves"), c.real_quote)
                amount = _int(event.get("quote_amount") or event.get("sol_amount"))
                user = event.get("user")
                if event.get("is_buy"):
                    c.buy_lamports += amount
                    if (c.created_slot is not None and _int(event.get("slot"), -1) == c.created_slot
                            and user and user != c.creator):
                        c.bundled_buyers.add(user)
                else:
                    c.sell_lamports += amount
                    if user and c.creator and user == c.creator:
                        c.creator_sold = True
                c.trades += 1
                touched.append(mint)
            elif kind == "CompleteEvent":
                c.complete = True
        if len(self.curves) > 6000:
            self.prune()
        return touched

    def apply_fill(self, fill):
        info = self.pending.pop(fill.get("client_id"), None)
        mint = fill.get("mint")
        if fill.get("status") != "filled":
            if fill.get("side") == "buy" and mint not in self.positions:
                self.meta.pop(mint, None)
            if fill.get("reason") == "token_complete":
                self.meta.pop(mint, None)
                if mint in self.curves:
                    self.curves[mint].complete = True
            return
        if fill.get("side") == "buy":
            if _int(fill.get("quote_lamports")) >= ROUND_TRIP_MIN_LAMPORTS:
                self.bought_distinct.add(mint)
            meta = self.meta.get(mint)
            if meta is not None:
                meta["filled"] = True
                meta["entry_tokens"] = _int(fill.get("token_amount"))
                meta["entry_cost"] = _int(fill.get("quote_lamports"))
        elif fill.get("side") == "sell":
            if mint in self.bought_distinct:
                self.round_tripped.add(mint)
            self.meta.pop(mint, None)

    def prune(self):
        keep = set(self.positions) | {i["mint"] for i in self.pending.values()}
        stale = [m for m, c in self.curves.items()
                 if m not in keep and c.created_slot is not None
                 and c.created_slot < self.slot - 300]
        for mint in stale:
            del self.curves[mint]

    # -- accounting helpers --------------------------------------------------

    def pending_buy_mints(self):
        return {i["mint"] for i in self.pending.values() if i["side"] == "buy"}

    def committed_count(self):
        return len(set(self.positions) | self.pending_buy_mints())

    def exposure(self):
        total = sum(cost for _, cost in self.positions.values())
        total += sum(i["amount"] for i in self.pending.values() if i["side"] == "buy")
        return total

    def free_cash(self):
        free = self.cash
        for info in self.pending.values():
            free -= self.tx_fee
            if info["side"] == "buy":
                free -= info["amount"]
        return free

    def equity(self):
        total = self.cash
        for mint, (tokens, cost) in self.positions.items():
            curve = self.curves.get(mint)
            price = curve.price() if curve else None
            total += int(tokens * price * 0.98) if price else cost
        return total

    def order_cap(self, curve):
        if curve.complete or self.order_bps <= 0:
            return 0
        return curve.real_quote * self.order_bps // 10_000

    def new_order(self, side, mint, amount, slippage, kind):
        client_id = "o%d" % self.next_id
        self.next_id += 1
        self.pending[client_id] = {
            "side": side, "mint": mint, "amount": amount,
            "decided_slot": self.slot, "kind": kind,
        }
        key = "quote_lamports" if side == "buy" else "token_amount"
        return {"side": side, "client_id": client_id, "mint": mint,
                key: str(amount), "max_slippage_bps": slippage}

    # -- decisions -----------------------------------------------------------

    def exits(self, orders):
        pending_sells = {i["mint"] for i in self.pending.values() if i["side"] == "sell"}
        for mint in sorted(self.positions):
            if len(orders) >= self.max_orders or mint in pending_sells:
                continue
            tokens, cost = self.positions[mint]
            curve = self.curves.get(mint)
            if curve is not None and curve.complete:
                continue  # harness closes completed curves itself
            meta = self.meta.get(mint)
            if meta is None:
                meta = {"kind": "main", "decided_slot": self.slot, "filled": True,
                        "entry_tokens": tokens, "entry_cost": cost}
                self.meta[mint] = meta
            kind = meta.get("kind", "main")
            take = MAIN_TAKE_PROFIT if kind == "main" else PROBE_TAKE_PROFIT
            stop = MAIN_STOP_LOSS if kind == "main" else PROBE_STOP_LOSS
            max_hold = MAIN_MAX_HOLD_SLOTS if kind == "main" else PROBE_MAX_HOLD_SLOTS
            held = self.slot - _int(meta.get("decided_slot"), self.slot)
            ratio = None
            price = curve.price() if curve else None
            entry_tokens = _int(meta.get("entry_tokens")) or tokens
            entry_cost = _int(meta.get("entry_cost")) or cost
            if price and entry_tokens > 0 and entry_cost > 0:
                ratio = price / (entry_cost / entry_tokens)
            creator_dumped = bool(curve and curve.creator_sold)
            # Time-decay take-profit: late in the hold window, bank a smaller
            # gain rather than risk giving it back before the forced exit.
            if held >= max_hold - 3:
                take = min(take, 1.10 if kind == "main" else 1.08)
            if (creator_dumped or held >= max_hold
                    or (ratio is not None and (ratio >= take or ratio <= stop))):
                orders.append(self.new_order("sell", mint, tokens, SELL_SLIPPAGE_BPS, kind))

    def candidate_ok(self, curve, max_age, min_real, max_bundled, max_sell_ratio,
                     min_age=0):
        if curve is None or curve.complete or curve.created_slot is None:
            return False
        age = self.slot - curve.created_slot
        if age < min_age or age > max_age:
            return False
        if curve.real_quote < min_real or curve.creator_sold:
            return False
        if len(curve.bundled_buyers) > max_bundled:
            return False
        if curve.trades < 3 or curve.buy_lamports <= 0:
            return False
        if curve.sell_lamports > max_sell_ratio * curve.buy_lamports:
            return False
        return True

    def try_buy(self, orders, mint, kind):
        curve = self.curves.get(mint)
        cap = self.order_cap(curve)
        if kind == "main":
            amount = min(MAIN_SIZE_LAMPORTS, cap)
            if amount < MAIN_MIN_SIZE_LAMPORTS:
                return False
            slippage = BUY_SLIPPAGE_BPS
        else:
            amount = min(PROBE_SIZE_LAMPORTS, cap)
            if amount < ROUND_TRIP_MIN_LAMPORTS:
                return False
            slippage = PROBE_SLIPPAGE_BPS
        room = MAX_EXPOSURE_LAMPORTS - self.exposure()
        if amount > room:
            amount = room
            floor = MAIN_MIN_SIZE_LAMPORTS if kind == "main" else ROUND_TRIP_MIN_LAMPORTS
            if amount < floor:
                return False
        if self.committed_count() >= self.max_open:
            return False
        if self.free_cash() < amount + self.tx_fee:
            return False
        if len(orders) >= self.max_orders:
            return False
        self.attempted.add(mint)
        self.meta[mint] = {"kind": kind, "decided_slot": self.slot, "filled": False,
                           "entry_tokens": 0, "entry_cost": amount}
        orders.append(self.new_order("buy", mint, amount, slippage, kind))
        return True

    def entries(self, orders, touched):
        # Deterministic candidate order: strongest real reserves first, mint tiebreak.
        seen = list(dict.fromkeys(touched))
        candidates = [m for m in seen if m not in self.attempted
                      and m not in self.positions and m not in self.pending_buy_mints()]
        candidates.sort(key=lambda m: (-self.curves[m].real_quote, m))

        if self.equity() >= self.capital * EQUITY_FLOOR_RATIO:
            for mint in candidates:
                if self.committed_count() >= self.max_open or len(orders) >= self.max_orders:
                    break
                if self.candidate_ok(self.curves[mint], MAIN_MAX_AGE_SLOTS,
                                     MAIN_MIN_REAL_LAMPORTS, MAIN_MAX_BUNDLED,
                                     MAIN_MAX_SELL_RATIO):
                    self.try_buy(orders, mint, "main")

        # Probe only as guardrail insurance: one at a time, leave a slot for main flips.
        distinct = len(self.bought_distinct | self.pending_buy_mints())
        probe_open = any(m.get("kind") == "probe" for m in self.meta.values())
        if distinct < PROBE_TARGET_DISTINCT and not probe_open \
                and self.committed_count() < self.max_open - 1 \
                and len(orders) < self.max_orders:
            for mint in candidates:
                if mint in self.attempted:
                    continue
                if self.candidate_ok(self.curves[mint], PROBE_MAX_AGE_SLOTS,
                                     PROBE_MIN_REAL_LAMPORTS, PROBE_MAX_BUNDLED,
                                     PROBE_MAX_SELL_RATIO, min_age=PROBE_MIN_AGE_SLOTS):
                    if self.try_buy(orders, mint, "probe"):
                        break

    def on_batch(self, batch):
        touched = self.apply_batch(batch)
        orders = []
        self.exits(orders)
        self.entries(orders, touched)
        return orders[: self.max_orders]


def main():
    bot = None
    out = sys.stdout
    for raw in sys.stdin.buffer:
        line = raw.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type") if isinstance(msg, dict) else None
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            if bot is None:
                bot = Bot({})
            try:
                orders = bot.on_batch(msg)
            except Exception:
                # Harness expects exactly one reply per batch; a malformed
                # batch must not kill the bot for all subsequent batches.
                orders = []
            out.write(json.dumps({"type": "reply", "seq": msg.get("seq", 0),
                                  "orders": orders}, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
