"""Flow-rider: a deterministic paper-trading bot for make.fun's pumpfun-replay/v2 harness.

Strategy (original, written for this entry):
  * Momentum entries only. A coin becomes buyable when, inside a short recent
    window, many distinct buyers are pushing net SOL into its bonding curve,
    buy volume dominates sell volume, and the price is rising but has not
    already multiplied beyond recognition. One dominant buyer (a single wallet
    providing most of the inflow) disqualifies the coin: that flow can vanish
    in one sell.
  * Small, capped stakes. Each buy is at most STAKE_LAMPORTS and never more
    than the harness size cap (1% of the curve's real SOL reserve), so a
    single rug costs a fraction of the 10 SOL paper bankroll.
  * Fast, mechanical exits: a hard stop-loss (-8%), a trailing stop once the trade
    is meaningfully green, a maximum holding time, a staleness exit when the
    tape goes quiet, and a fade exit when recent net flow turns sharply
    negative before the trade has paid.
  * Guardrail pacing. The competition's minimum bar is a >=0.01 SOL round
    trip on at least 20 coins. If completed round trips fall behind the pace
    a 6-hour window requires, the bot places tiny probe round trips (0.011 SOL,
    sold after a short hold) on otherwise-active coins until it is back on
    pace. Probes never displace a momentum position.

Determinism: no clock, no environment, no randomness; candidates are ranked
by an explicit score with the mint address as tie-break. Paper money only:
the bot only ever answers replay batches with orders; it holds no keys and
makes no network calls.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry filters -----------------------------------------------------------
WINDOW = 200               # slots of tape examined for momentum (~80 s)
MIN_AGE = 100 # slots since create before a coin may be bought
MAX_AGE = 1000 # slots since create after which first buys stop
MIN_REAL = 6 * SOL         # real SOL reserve floor (also gives a usable cap)
MAX_REAL = 25 * SOL        # above this the easy multiple is usually gone
MIN_BUYS = 6               # buy trades inside WINDOW
MIN_BUYERS = 4             # distinct buyers inside WINDOW
MIN_NET_FLOW = 80 * SOL // 100   # net SOL inflow inside WINDOW (0.8 SOL)
MIN_BUY_SHARE = 0.65       # buy volume / total volume inside WINDOW
MAX_BUYER_SHARE = 0.55     # one wallet may not provide more than this inflow
MIN_PRICE_UP = 0.50        # price rise across WINDOW
MAX_RUNUP = 1.3            # price may be at most this multiple of its first print
STAKE = 30 * SOL // 100    # 0.30 SOL target stake per momentum trade
MIN_BUY = 8 * SOL // 100   # smallest momentum buy worth its fees (0.08 SOL)
BUY_SLIPPAGE_BPS = 1500
SELL_SLIPPAGE_BPS = 3000
MAX_ENTRIES_PER_MINT = 2
ADD_TARGET = 150 * SOL // 100  # total committed per momentum coin incl. adds
ADD_STEP = 1.04                # add only while price holds above entry by this
ADD_GAP = 50               # slots between adds on one coin
COOLDOWN = 300             # slots before re-entering a coin we exited

# --- exits -------------------------------------------------------------------
STOP_LOSS = 0.92           # sell at -8% from entry price
TRAIL_ARM = 1.08           # trailing stop arms at +8%
TRAIL_GIVEBACK = 0.96      # ...and sells 4% below the peak print
MAX_HOLD = 250             # slots (~100 s) maximum holding time
STALE_SLOTS = 200          # no trades for this long -> leave
FADE_WINDOW = 50           # slots examined for a flow fade
FADE_NET = -1 * SOL        # net outflow worse than this (pre-profit) -> leave

# --- guardrail probes --------------------------------------------------------
WINDOW_SLOTS = 54_000      # a 6-hour window at ~0.4 s per slot
ROUND_TRIP_TARGET = 24     # aim a little above the 20-coin minimum bar
PROBE_STAKE = 11 * SOL // 1000  # 0.011 SOL, above the 0.01 SOL round-trip bar
PROBE_HOLD = 10            # slots before a probe is sold
MAX_PROBES_OPEN = 2


class Tape:
    """Recent trade flow for one mint."""

    __slots__ = ("created", "first_price", "trades", "prints", "last_trade")

    def __init__(self, slot, price):
        self.created = slot
        self.first_price = price
        self.trades = []   # (slot, is_buy, sol_lamports, user)
        self.prints = []   # (slot, price)
        self.last_trade = slot


class FlowRider:
    def __init__(self):
        self.tapes = {}
        self.held = {}          # mint -> dict(entry_price, entry_slot, peak, probe, buy_quote)
        self.pending_buy = {}   # mint -> probe flag
        self.pending_sell = set()
        self.entries = {}       # mint -> momentum entries taken
        self.cooldown_until = {}
        self.round_trips = set()  # mints with a completed >=0.01 SOL round trip
        self.first_slot = None

    # -- tape maintenance -----------------------------------------------------
    def _tape(self, mint, slot, price):
        tape = self.tapes.get(mint)
        if tape is None:
            tape = Tape(slot, price)
            self.tapes[mint] = tape
        return tape

    @staticmethod
    def _price(curve):
        if curve is None or curve.virtual_token_reserves <= 0:
            return 0.0
        return curve.virtual_quote_reserves / curve.virtual_token_reserves

    def _ingest(self, state, batch):
        slot = batch["slot"]
        for e in batch["events"]:
            mint = e["mint"]
            curve = state.curves.get(mint)
            price = self._price(curve)
            if e["event"] == "CreateEvent":
                self._tape(mint, e["slot"], price)
            elif e["event"] == "TradeEvent":
                tape = self._tape(mint, e["slot"], price)
                tape.trades.append(
                    (e["slot"], bool(e["is_buy"]), int(e["sol_amount"]), e["user"])
                )
                tape.prints.append((e["slot"], price))
                tape.last_trade = e["slot"]
                # Keep only what the filters can still look at.
                cutoff = slot - max(WINDOW, FADE_WINDOW) - 5
                while tape.trades and tape.trades[0][0] < cutoff:
                    tape.trades.pop(0)
                while len(tape.prints) > 1 and tape.prints[0][0] < cutoff:
                    tape.prints.pop(0)

    def _ingest_fills(self, batch):
        for f in batch["fills"]:
            mint = f["mint"]
            if f["side"] == "buy":
                probe = self.pending_buy.pop(mint, False)
                if f["status"] == "filled" and int(f["token_amount"]) > 0:
                    if mint in self.held and not probe:
                        held = self.held[mint]
                        total_quote = held["buy_quote"] + int(f["quote_lamports"])
                        total_tokens = held["tokens"] + int(f["token_amount"])
                        held["entry_price"] = total_quote / total_tokens
                        held["buy_quote"] = total_quote
                        held["tokens"] = total_tokens
                        held["last_add"] = f["slot"]
                    else:
                        self.held[mint] = {
                            "entry_price": int(f["quote_lamports"]) / int(f["token_amount"]),
                            "entry_slot": f["slot"],
                            "peak": 0.0,
                            "probe": probe,
                            "buy_quote": int(f["quote_lamports"]),
                            "tokens": int(f["token_amount"]),
                            "last_add": f["slot"],
                        }
                else:
                    self.cooldown_until[mint] = batch["slot"] + 50
            else:
                self.pending_sell.discard(mint)
                if f["status"] == "filled":
                    held = self.held.pop(mint, None)
                    if held is not None and held["buy_quote"] >= SOL // 100:
                        self.round_trips.add(mint)
                    self.cooldown_until[mint] = batch["slot"] + COOLDOWN

    # -- flow statistics ------------------------------------------------------
    @staticmethod
    def _flow(tape, slot, window):
        buys = sells = 0
        buy_vol = sell_vol = 0
        buyers = {}
        for t_slot, is_buy, amount, user in tape.trades:
            if t_slot <= slot - window:
                continue
            if is_buy:
                buys += 1
                buy_vol += amount
                buyers[user] = buyers.get(user, 0) + amount
            else:
                sells += 1
                sell_vol += amount
        return buys, sells, buy_vol, sell_vol, buyers

    # -- decisions ------------------------------------------------------------
    def on_batch(self, state, batch):
        slot = batch["slot"]
        if self.first_slot is None:
            self.first_slot = slot
        self._ingest_fills(batch)
        self._ingest(state, batch)

        caps = state.hello["caps"]
        tx = state.tx_fee_lamports()
        free = state.free_cash_lamports()
        orders = []

        # Exits first: freeing a position slot matters more than a new entry.
        for mint in sorted(self.held):
            if mint in self.pending_sell or len(orders) >= caps["max_orders_per_batch"]:
                continue
            position = state.positions.get(mint)
            curve = state.curves.get(mint)
            if position is None or curve is None or curve.complete:
                continue
            held = self.held[mint]
            price = self._price(curve)
            if price > held["peak"]:
                held["peak"] = price
            tape = self.tapes.get(mint)
            age_held = slot - held["entry_slot"]
            leave = False
            if held["probe"]:
                leave = age_held >= PROBE_HOLD
            elif price > 0 and held["entry_price"] > 0:
                ratio = price / held["entry_price"]
                if ratio <= STOP_LOSS:
                    leave = True
                elif held["peak"] >= held["entry_price"] * TRAIL_ARM and price <= held["peak"] * TRAIL_GIVEBACK:
                    leave = True
                elif age_held >= MAX_HOLD:
                    leave = True
                elif tape is not None and slot - tape.last_trade >= STALE_SLOTS and age_held >= STALE_SLOTS:
                    leave = True
                elif tape is not None and ratio < 1.05:
                    _, _, buy_vol, sell_vol, _ = self._flow(tape, slot, FADE_WINDOW)
                    if buy_vol - sell_vol <= FADE_NET:
                        leave = True
            if leave and free >= tx:
                orders.append({
                    "side": "sell",
                    "mint": mint,
                    "token_amount": position.token_amount,
                    "max_slippage_bps": SELL_SLIPPAGE_BPS,
                })
                self.pending_sell.add(mint)
                free -= tx

        # Pyramiding: add to a momentum position that is working, up to
        # ADD_TARGET total committed, while recent flow stays positive.
        for mint in sorted(self.held):
            if len(orders) >= caps["max_orders_per_batch"]:
                break
            held = self.held[mint]
            if held["probe"] or mint in self.pending_buy or mint in self.pending_sell:
                continue
            if held["buy_quote"] >= ADD_TARGET or slot - held["last_add"] < ADD_GAP:
                continue
            curve = state.curves.get(mint)
            tape = self.tapes.get(mint)
            if curve is None or tape is None or curve.complete:
                continue
            price = self._price(curve)
            if price < held["entry_price"] * ADD_STEP:
                continue
            _b, _s, buy_vol, sell_vol, _buyers = self._flow(tape, slot, WINDOW)
            if buy_vol <= sell_vol:
                continue
            amount = min(STAKE, state.max_buy_lamports(mint), ADD_TARGET - held["buy_quote"])
            if amount < MIN_BUY or free < amount + tx:
                continue
            orders.append({
                "side": "buy",
                "mint": mint,
                "quote_lamports": amount,
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            })
            self.pending_buy[mint] = False
            free -= amount + tx

        # Entries: score every mint that traded in this batch.
        committed = state.committed_position_count() + len(
            [m for m in self.pending_buy if m not in state.positions]
        )
        # committed_position_count already includes pending buys the shim knows;
        # our own pending set only adds mints decided in this same reply below.
        committed = state.committed_position_count()
        slots_free = caps["max_open_positions"] - committed
        if slots_free <= 0 or len(orders) >= caps["max_orders_per_batch"]:
            return orders

        seen = []
        seen_set = set()
        for e in batch["events"]:
            if e["event"] == "TradeEvent" and e["mint"] not in seen_set:
                seen_set.add(e["mint"])
                seen.append(e["mint"])

        candidates = []
        for mint in seen:
            if mint in self.held or mint in self.pending_buy or mint in state.positions:
                continue
            if slot < self.cooldown_until.get(mint, -1):
                continue
            if self.entries.get(mint, 0) >= MAX_ENTRIES_PER_MINT:
                continue
            curve = state.curves.get(mint)
            tape = self.tapes.get(mint)
            if curve is None or tape is None or curve.complete:
                continue
            age = slot - tape.created
            if age < MIN_AGE or age > MAX_AGE:
                continue
            real = curve.real_quote_reserves
            if real < MIN_REAL or real > MAX_REAL:
                continue
            buys, sells, buy_vol, sell_vol, buyers = self._flow(tape, slot, WINDOW)
            net = buy_vol - sell_vol
            if buys < MIN_BUYS or len(buyers) < MIN_BUYERS or net < MIN_NET_FLOW:
                continue
            total = buy_vol + sell_vol
            if total <= 0 or buy_vol / total < MIN_BUY_SHARE:
                continue
            if buyers and max(buyers.values()) / buy_vol > MAX_BUYER_SHARE:
                continue
            price = self._price(curve)
            if price <= 0 or tape.first_price <= 0 or price / tape.first_price > MAX_RUNUP:
                continue
            old_price = tape.prints[0][1] if tape.prints else price
            if old_price <= 0 or price / old_price - 1.0 < MIN_PRICE_UP:
                continue
            cap = state.max_buy_lamports(mint)
            amount = min(STAKE, cap)
            if amount < MIN_BUY:
                continue
            score = net / SOL + 0.1 * len(buyers) + (price / old_price - 1.0)
            candidates.append((-score, mint, amount))

        candidates.sort()
        for _neg_score, mint, amount in candidates:
            if slots_free <= 0 or len(orders) >= caps["max_orders_per_batch"]:
                break
            if free < amount + tx:
                continue
            orders.append({
                "side": "buy",
                "mint": mint,
                "quote_lamports": amount,
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            })
            self.pending_buy[mint] = False
            self.entries[mint] = self.entries.get(mint, 0) + 1
            free -= amount + tx
            slots_free -= 1

        # Guardrail probes, only when behind pace and a slot is spare.
        elapsed = slot - self.first_slot
        done_or_open = len(self.round_trips) + len(
            [m for m in self.held if m not in self.round_trips]
        ) + len([m for m in self.pending_buy if m not in self.round_trips])
        behind = elapsed > 6000 and done_or_open < ROUND_TRIP_TARGET * elapsed / WINDOW_SLOTS
        probes_open = sum(1 for h in self.held.values() if h["probe"]) + sum(
            1 for p in self.pending_buy.values() if p
        )
        if behind and slots_free > 0 and probes_open < MAX_PROBES_OPEN:
            for mint in seen:
                if slots_free <= 0 or probes_open >= MAX_PROBES_OPEN:
                    break
                if len(orders) >= caps["max_orders_per_batch"]:
                    break
                if mint in self.held or mint in self.pending_buy or mint in state.positions:
                    continue
                if mint in self.round_trips or slot < self.cooldown_until.get(mint, -1):
                    continue
                curve = state.curves.get(mint)
                tape = self.tapes.get(mint)
                if curve is None or tape is None or curve.complete:
                    continue
                if curve.real_quote_reserves < 2 * SOL or curve.real_quote_reserves > MAX_REAL:
                    continue
                buys, _s, buy_vol, sell_vol, _b = self._flow(tape, slot, WINDOW)
                if buys < 3 or buy_vol <= sell_vol:
                    continue
                amount = min(PROBE_STAKE, state.max_buy_lamports(mint))
                if amount < SOL // 100 or free < amount + tx:
                    continue
                orders.append({
                    "side": "buy",
                    "mint": mint,
                    "quote_lamports": amount,
                    "max_slippage_bps": BUY_SLIPPAGE_BPS,
                })
                self.pending_buy[mint] = True
                free -= amount + tx
                slots_free -= 1
                probes_open += 1

        return orders


def main():
    bot = FlowRider()
    makefun_bot.run(bot.on_batch)


if __name__ == "__main__":
    main()
