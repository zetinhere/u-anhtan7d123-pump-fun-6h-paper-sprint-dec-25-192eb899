"""Velocity-gated reserve-band breakout for the pump.fun paper replay.

Deterministic, offline, no clock or randomness: every decision comes from
the hello/batch state the harness supplies.

Thesis: a fresh curve is only worth joining in a narrow reserve band --
deep enough that a meaningful ticket fits under the order cap and the
exit has liquidity, shallow enough that remaining upside dwarfs the
~2.5% round-trip curve fees. Inside that band we demand *accelerating*
flow: net buying in the last 15 slots must beat the prior 15, buyers
must be broad (many distinct wallets, no dominant whale), sellers must
be scarce, and the creator must not have sold. Stake scales with a
composite score (flow velocity, breadth, reserve depth) instead of a
flat ticket, so the best tapes get the most capital and marginal tapes
get a token amount. Exits are asymmetric: a wide take-profit, a tight
stop, a trailing stop that tightens as the peak grows, a flow-fade exit
when net tape turns hard negative, and a time stop that recycles slots
from trades that never got going. A pacing probe guarantees the
20-coin / 0.01 SOL round-trip guardrail even in a quiet window.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = 1_000_000_000

# --- entry band & flow gates ---
MIN_AGE = 25               # slots; let the create-block scrum settle first
MAX_AGE = 80               # slots; older curves have spent their move
MIN_RESERVE = 8.0          # SOL real reserves: liquidity + ticket room
MAX_RESERVE = 30.0         # SOL; beyond this upside no longer pays fees
RECENT = 15                # slots, acceleration comparison window
MIN_RECENT_NET = 3.0       # SOL net buying in the recent window
MIN_ACCEL = 0.0            # recent net must exceed prior-window net by this
MIN_BUY_SHARE = 0.88       # buy vol / total vol in recent window
MIN_BUYERS = 12            # distinct buyers in recent window
MAX_TOP_SHARE = 0.32       # largest buyer share of recent buy vol
MAX_CREATOR_BUY = 2.5      # SOL; creator is not the whole crowd

# --- sizing: score-scaled stake ---
BASE_STAKE = 0.35          # SOL at score 0 (gates are strict; size up)
MAX_STAKE = 0.65           # SOL ceiling per coin
BUY_SLIP = 700
SELL_SLIP = 4000

# --- exits on liquidation value / cost ---
TAKE_PROFIT = 1.18
STOP_LOSS = 0.95
TRAIL_ARM = 1.12
TIME_STOP = 40             # slots
TIME_STOP_MAX = 1.05
FADE_NET = -1.2            # SOL net in last 20 slots while not up
FADE_MIN_HOLD = 15
FADE_MAX = 1.03

# --- guardrail pacing (final window is 24h) ---
TARGET_COINS = 26
WINDOW_SLOTS = 403_000     # ~24h of slots
PROBE_SOL = 0.012
PROBE_RESERVE = 2.0
PROBE_HOLD = 4

tapes = {}          # mint -> deque[(slot, is_buy, sol, user)]
creators = {}
creator_sold = set()
creator_bought = {}
born = {}
entry_slot = {}
peak = {}
sell_pending = set()
buy_pending = set()
traded = set()
probes = set()
first_slot = [None]
entries_per_mint = {}


def window_stats(mint, now, lo, hi):
    """Stats for tape with now-hi <= slot < now-lo (lo<hi)."""
    net = buy = sell = 0.0
    per = {}
    for slot, is_buy, sol, user in tapes.get(mint, ()):
        if slot < now - hi or slot >= now - lo:
            continue
        if is_buy:
            buy += sol
            net += sol
            if user:
                per[user] = per.get(user, 0.0) + sol
        else:
            sell += sol
            net -= sol
    top = (max(per.values()) / buy) if buy > 0 and per else 1.0
    return net, buy, sell, len(per), top


def liq_ratio(state, mint):
    pos = state.positions.get(mint)
    curve = state.curves.get(mint)
    if pos is None or curve is None or pos.cost_lamports <= 0:
        return None
    vt, vq = curve.virtual_token_reserves, curve.virtual_quote_reserves
    if vt <= 0 or vq <= 0:
        return None
    gross = vq * pos.token_amount / (vt + pos.token_amount)
    return gross * 0.9875 / pos.cost_lamports


def record(batch):
    for e in batch["events"]:
        mint, kind = e["mint"], e["event"]
        if kind == "CreateEvent":
            born[mint] = e["slot"]
            creators[mint] = e.get("creator")
            tapes.setdefault(mint, deque(maxlen=600))
        elif kind == "TradeEvent":
            sol = int(e["quote_amount"]) / SOL
            is_buy = bool(e["is_buy"])
            user = e.get("user")
            tapes.setdefault(mint, deque(maxlen=600)).append(
                (e["slot"], is_buy, sol, user))
            if user and user == creators.get(mint):
                if is_buy:
                    creator_bought[mint] = creator_bought.get(mint, 0.0) + sol
                else:
                    creator_sold.add(mint)


def reconcile(state):
    held = set(state.positions)
    pending = {p.order["mint"] for p in state.pending.values()}
    for mint in list(entry_slot):
        if mint not in held and mint not in pending:
            entry_slot.pop(mint, None)
            peak.pop(mint, None)
            probes.discard(mint)
    for mint in list(sell_pending):
        if mint not in pending:
            sell_pending.discard(mint)
    for mint in list(buy_pending):
        if mint not in pending:
            buy_pending.discard(mint)
            if mint in held:
                traded.add(mint)
                entry_slot.setdefault(mint, state.slot)


def score_candidate(state, mint):
    """Composite entry score, or None if any gate fails."""
    curve = state.curves.get(mint)
    if curve is None or curve.complete:
        return None
    age = state.slot - born.get(mint, curve.created_slot or state.slot)
    if age < MIN_AGE or age > MAX_AGE:
        return None
    reserve = curve.real_quote_reserves / SOL
    if reserve < MIN_RESERVE or reserve > MAX_RESERVE:
        return None
    if mint in creator_sold:
        return None
    if creator_bought.get(mint, 0.0) > MAX_CREATOR_BUY:
        return None
    net, buy, sell, buyers, top = window_stats(mint, state.slot, -1, RECENT)
    if net < MIN_RECENT_NET or buyers < MIN_BUYERS or top > MAX_TOP_SHARE:
        return None
    total = buy + sell
    if total <= 0 or buy / total < MIN_BUY_SHARE:
        return None
    prior_net, *_ = window_stats(mint, state.slot, RECENT, 2 * RECENT)
    if net - prior_net < MIN_ACCEL:
        return None
    # Score: velocity dominates, breadth and depth add, whale share taxes.
    velocity = min(net / 4.0, 1.5)
    breadth = min(buyers / 18.0, 1.0)
    depth = min(reserve / 30.0, 1.0)
    return velocity + 0.6 * breadth + 0.4 * depth - 0.8 * top


def on_batch(state, batch):
    if first_slot[0] is None:
        first_slot[0] = state.slot
    record(batch)
    reconcile(state)
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    order_cap = caps["max_orders_per_batch"]
    orders = []

    def open_slots():
        buys = sum(1 for o in orders if o["side"] == "buy")
        return caps["max_open_positions"] - state.committed_position_count() - buys

    # ---- exits ----
    for mint in sorted(state.positions):
        if len(orders) >= order_cap or mint in sell_pending:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        ratio = liq_ratio(state, mint)
        if ratio is None:
            continue
        peak[mint] = max(peak.get(mint, ratio), ratio)
        held = state.slot - entry_slot.get(mint, state.slot)
        # Trail tightens as the peak grows: 12% at arm, ~6% on a double.
        trail_drop = max(0.06, 0.12 - 0.08 * max(0.0, peak[mint] - TRAIL_ARM))
        fade_net, *_ = window_stats(mint, state.slot, -1, 20)
        sell = False
        if mint in probes:
            sell = held >= PROBE_HOLD
        elif ratio >= TAKE_PROFIT or ratio <= STOP_LOSS:
            sell = True
        elif peak[mint] >= TRAIL_ARM and ratio <= peak[mint] * (1.0 - trail_drop):
            sell = True
        elif held >= TIME_STOP and ratio < TIME_STOP_MAX:
            sell = True
        elif held >= FADE_MIN_HOLD and fade_net < FADE_NET and ratio < FADE_MAX:
            sell = True
        if sell:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": state.positions[mint].token_amount,
                           "max_slippage_bps": SELL_SLIP})
            sell_pending.add(mint)
            free -= tx

    # ---- entries, best score first ----
    if open_slots() > 0:
        cands = []
        seen = set()
        for e in batch["events"]:
            mint = e["mint"]
            if mint in seen or mint in state.positions or mint in buy_pending:
                continue
            seen.add(mint)
            if entries_per_mint.get(mint, 0) >= 2:
                continue
            s = score_candidate(state, mint)
            if s is not None:
                cands.append((-s, mint))
        for neg_s, mint in sorted(cands):
            if len(orders) >= order_cap or open_slots() <= 0:
                break
            stake = BASE_STAKE + (MAX_STAKE - BASE_STAKE) * min(1.0, max(0.0, -neg_s / 2.0))
            amount = min(state.max_buy_lamports(mint), int(stake * SOL))
            if amount < int(0.03 * SOL) or free < amount + tx:
                continue
            orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                           "max_slippage_bps": BUY_SLIP})
            buy_pending.add(mint)
            entry_slot[mint] = state.slot
            entries_per_mint[mint] = entries_per_mint.get(mint, 0) + 1
            free -= amount + tx

    # ---- guardrail probe: keep coin pace ahead of the 20-coin bar ----
    elapsed = state.slot - first_slot[0]
    expected = TARGET_COINS * min(1.0, elapsed / WINDOW_SLOTS)
    done = len(traded) + len(state.positions)
    if (elapsed > 8000 and done < expected and len(orders) < order_cap
            and open_slots() > 2):
        best = None
        for mint, curve in state.curves.items():
            if curve.complete or mint in state.positions or mint in buy_pending:
                continue
            if mint in traded or curve.real_quote_reserves / SOL < PROBE_RESERVE:
                continue
            net, *_ = window_stats(mint, state.slot, -1, 30)
            cand = (net, mint)
            if best is None or cand > best:
                best = cand
        if best is not None:
            mint = best[1]
            amount = int(PROBE_SOL * SOL)
            if free >= amount + tx and state.max_buy_lamports(mint) >= amount:
                orders.append({"side": "buy", "mint": mint,
                               "quote_lamports": amount,
                               "max_slippage_bps": BUY_SLIP})
                buy_pending.add(mint)
                probes.add(mint)
                entry_slot[mint] = state.slot

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
