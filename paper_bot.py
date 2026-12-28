#!/usr/bin/env python3
"""Polymarket BTC 5-minute Up/Down PAPER bot (no real money, no keys, read-only APIs).

Purpose: test, with real order books and real fees, whether the strategies sold
by PolymTradeBot / GoodFallen-style bots make money at SMALL size with ZERO
rebate tier -- the conditions Reese would actually face.

Strategies run side by side on the same live windows:
  1. pair_taker   : buy equal Up+Down shares as taker only when
                    ask_up + ask_down + fees < 0.995 (locked pair < $1).
  2. mm_maker     : quote bids 2c below mid on both sides (50 sh/side cap),
                    re-quote every 60s; fill assumed when best ask <= our bid.
                    Maker fee = 0. Base PnL assumes ZERO maker rebate; an
                    estimated rebate (20% of counterparty taker fee) is
                    tracked separately, never added to base PnL.
  3. underdog     : tweet-claim test -- once per window, first side whose ask
                    is in [0.30, 0.40] after 30s, buy $20 as taker, hold.
  4. sharpe_small : small-capital copy of @sharpe-shooter (added 2026-12-13,
                    Reese: verify whether SMALL capital can do this too).
                    Fixed maker bids 49c both sides from window open, cap
                    40 sh/side (~$40/window max, ~$100 rolling bankroll).
                    Exit intra-window: sell matched pairs as taker when
                    bid_up+bid_down minus sell fees >= 1.01; leftovers
                    settle. Maker fee 0, rebate 0% base, est. tracked apart.

Fees (official docs, BTC 5m): taker fee/share = 0.05 * p * (1-p), maker 0.
Settlement: Gamma API closed + outcomePrices. Everything persisted to
state.json + ledger.jsonl so restarts do not double-enter a window.
"""
import json, math, os, time, urllib.request, urllib.error
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(HERE, "state.json")
LEDGER = os.path.join(HERE, "ledger.jsonl")
LOG = os.path.join(HERE, "paper.log")
GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"
FEE_RATE = 0.05
POLL_S = 2

def log(msg):
    line = f"{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')}Z {msg}"
    print(line, flush=True)
    with open(LOG, "a") as f:
        f.write(line + "\n")

def get_json(url, timeout=15):
    req = urllib.request.Request(url, headers={"User-Agent": "paper-bot/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)

def fee_per_share(p):
    return FEE_RATE * p * (1 - p)

# --- spot feed for spot_lead (2026-12-21, Reese approved) ---
# Settlement is Chainlink BTC/USD vs price-to-beat at window open; Coinbase
# BTC-USD spot tracks it closely. Window open from Coinbase 1m candle open.
_spot_cache = {"ts": 0, "price": None}
def spot_price():
    now = time.time()
    if _spot_cache["price"] and now - _spot_cache["ts"] < 2:
        return _spot_cache["price"]
    try:
        d = get_json("https://api.exchange.coinbase.com/products/BTC-USD/ticker", timeout=8)
        _spot_cache.update(ts=now, price=float(d["price"]))
    except Exception:
        try:  # Coinbase 403s some cloud IPs (GitHub Actions); Binance vision fallback
            d = get_json("https://data-api.binance.vision/api/v3/ticker/price?symbol=BTCUSDT", timeout=8)
            _spot_cache.update(ts=now, price=float(d["price"]))
        except Exception:
            pass
    return _spot_cache["price"]

def window_open_spot(ts):
    s = datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    e = datetime.fromtimestamp(ts + 60, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        d = get_json("https://api.exchange.coinbase.com/products/BTC-USD/candles"
                     f"?granularity=60&start={s}&end={e}", timeout=8)
        for c in d:  # [time, low, high, open, close, volume]
            if int(c[0]) == ts:
                return float(c[3])
    except Exception:
        pass
    try:  # Binance vision fallback (Coinbase 403 on some cloud IPs)
        d = get_json("https://data-api.binance.vision/api/v3/klines?symbol=BTCUSDT"
                     f"&interval=1m&startTime={ts*1000}&endTime={(ts+60)*1000}", timeout=8)
        for c in d:  # [openTime, open, high, low, close, ...]
            if int(c[0]) == ts * 1000:
                return float(c[1])
    except Exception:
        pass
    return None

SIGMA_PER_SQRT_S = 0.50 / math.sqrt(365 * 86400)  # ~50% annual vol
def prob_up(spot, open_spot, remain_s):
    if remain_s <= 0:
        return 1.0 if spot >= open_spot else 0.0
    z = math.log(spot / open_spot) / (SIGMA_PER_SQRT_S * math.sqrt(remain_s))
    return 0.5 * (1 + math.erf(z / math.sqrt(2)))

def load_state():
    if os.path.exists(STATE):
        try:
            return json.load(open(STATE))
        except Exception:
            pass
    return {"windows": {}, "settled": []}

def save_state(st):
    tmp = STATE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f)
    os.replace(tmp, STATE)

def fetch_market(ts):
    """Return market dict for btc-updown-5m-{ts} or None."""
    try:
        d = get_json(f"{GAMMA}/events?slug=btc-updown-5m-{ts}")
    except Exception as e:
        # throttle failure logging to once per 5 min (proxy blocks can last hours)
        last = getattr(fetch_market, "_last_fail_log", 0)
        if time.time() - last > 300:
            fetch_market._last_fail_log = time.time()
            log(f"gamma fetch fail ts={ts}: {type(e).__name__} {e} (further failures throttled 5m)")
        return None
    if not d:
        return None
    m = d[0]["markets"][0]
    return m

def book(token_id):
    """Best bid/ask + depth at best ask. Returns dict or None."""
    try:
        b = get_json(f"{CLOB}/book?token_id={token_id}", timeout=10)
    except Exception:
        return None
    bids = [(float(x["price"]), float(x["size"])) for x in b.get("bids", [])]
    asks = [(float(x["price"]), float(x["size"])) for x in b.get("asks", [])]
    if not bids or not asks:
        return None
    best_bid = max(bids)
    best_ask = min(asks)
    return {"bid": best_bid[0], "bid_sz": best_bid[1],
            "ask": best_ask[0], "ask_sz": best_ask[1]}

def new_window(ts, m):
    toks = json.loads(m["clobTokenIds"])
    return {
        "ts": ts, "slug": m["slug"], "question": m.get("question", ""),
        "tokens": {"up": toks[0], "down": toks[1]},
        "pair_taker": {"shares_up": 0.0, "shares_down": 0.0, "cost": 0.0, "fees": 0.0, "fills": 0},
        "mm_maker": {"shares_up": 0.0, "shares_down": 0.0, "cost": 0.0, "fees": 0.0,
                     "est_rebate": 0.0, "fills": 0, "quote_up": None, "quote_down": None,
                     "quote_ts": 0},
        "underdog": {"done": False, "side": None, "shares": 0.0, "cost": 0.0, "fees": 0.0},
        # underdog_lo (2026-12-29 Reese): only 30-34c band, $2.5 -- band split showed cheapest entries best
        "underdog_lo": {"done": False, "side": None, "shares": 0.0, "cost": 0.0, "fees": 0.0},
        # late99 (2026-12-27): pmclone study of 3530 wallets - only durable
        # edge was resting bid 0.99 on leading side in last ~30s (+0.84%/$).
        "late99": {"done": False, "side": None, "shares": 0.0, "cost": 0.0,
                   "fees": 0.0, "placed": False},
        # underdog_real (2026-12-27, delay 3s->1s 2026-12-29): underdog with 1s execution delay and
        # depth-limited fill at the then-current ask (near-real-money).
        "underdog_real": {"done": False, "side": None, "shares": 0.0, "cost": 0.0,
                          "fees": 0.0, "pending": None, "signal_ask": None},
        # underdog_hi (2026-12-21): ledger split showed 36-40c entries +$420/130
        # windows vs 30-33c -$294/61; test only the high band, same $20 entry.
        "underdog_hi": {"done": False, "side": None, "shares": 0.0, "cost": 0.0, "fees": 0.0},
        # underdog_tp (2026-12-21): same 30-40c entry, but sell all if bid
        # reaches 60c intra-window instead of holding to settlement.
        "underdog_tp": {"done": False, "side": None, "shares": 0.0, "cost": 0.0,
                        "fees": 0.0, "proceeds": 0.0, "exited": False},
        # spot_lead (2026-12-21): model prob from Coinbase spot vs window open;
        # buy $20 once when model prob beats ask+fee by >=7c (book lagging spot).
        "spot_lead": {"done": False, "side": None, "shares": 0.0, "cost": 0.0,
                      "fees": 0.0, "open_spot": None, "entry_spot": None,
                      "entry_prob": None, "entry_ask": None},
        "sharpe_small": {"shares_up": 0.0, "shares_down": 0.0, "cost": 0.0, "fees": 0.0,
                         "proceeds": 0.0, "est_rebate": 0.0, "fills": 0, "exits": 0},
        # pair_real: near-real-money pair_taker (added 2026-12-15, Reese asked
        # for a test as close to real money as possible). Signal seen on one
        # poll executes >=3s later against the THEN-current book, leg by leg
        # (Up first, then Down), depth-limited, cap 50 pairs (~$50 capital).
        # If completing the pair would cost > $1.005 total, the Down leg is
        # skipped and the Up leg sits naked (directional) until a later poll
        # allows completion under $1.00, or it settles naked.
        "pair_real": {"shares_up": 0.0, "shares_down": 0.0, "cost": 0.0, "fees": 0.0,
                      "fills": 0, "pending": None, "leg_fails": 0, "naked_qty": 0.0},
        "sharpe_v2": {"shares_up": 0.0, "shares_down": 0.0, "cost": 0.0, "fees": 0.0,
                      "proceeds": 0.0, "est_rebate": 0.0, "fills": 0, "exits": 0, "hedges": 0},
        "mm_v2": {"shares_up": 0.0, "shares_down": 0.0, "cost": 0.0, "fees": 0.0,
                  "est_rebate": 0.0, "fills": 0, "quote_up": None, "quote_down": None, "quote_ts": 0},
        "pair_real2": {"shares_up": 0.0, "shares_down": 0.0, "cost": 0.0, "fees": 0.0,
                       "fills": 0, "pending": None, "leg_fails": 0, "naked_qty": 0.0},
        "sharpe_v3": {"shares_up": 0.0, "shares_down": 0.0, "cost": 0.0, "fees": 0.0,
                      "proceeds": 0.0, "est_rebate": 0.0, "fills": 0, "exits": 0, "hedges": 0},
        "mm_v3": {"shares_up": 0.0, "shares_down": 0.0, "cost": 0.0, "fees": 0.0,
                  "est_rebate": 0.0, "fills": 0, "quote_up": None, "quote_down": None, "quote_ts": 0},
        "diag": {"polls": 0, "min_pair_cost_incl_fees": None, "polls_pair_below_1": 0,
                 "min_ask_sum": None},
        "settled": False, "outcome": None,
    }

def trade_window(w, now):
    ts = w["ts"]
    elapsed = now - ts
    if elapsed < 5 or elapsed > 295:
        return
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=2) as ex:
        fu = ex.submit(book, w["tokens"]["up"])
        fd = ex.submit(book, w["tokens"]["down"])
        bu, bd = fu.result(), fd.result()
    if not bu or not bd:
        return
    diag = w["diag"]
    diag["polls"] += 1
    ask_sum = bu["ask"] + bd["ask"]
    pair_cost = ask_sum + fee_per_share(bu["ask"]) + fee_per_share(bd["ask"])
    diag["min_ask_sum"] = ask_sum if diag["min_ask_sum"] is None else min(diag["min_ask_sum"], ask_sum)
    diag["min_pair_cost_incl_fees"] = pair_cost if diag["min_pair_cost_incl_fees"] is None else min(diag["min_pair_cost_incl_fees"], pair_cost)
    if pair_cost < 1.0:
        diag["polls_pair_below_1"] += 1

    # 1) pair_taker: locked pair, cap 100 pairs/window
    pt = w["pair_taker"]
    if 10 <= elapsed <= 270 and pair_cost < 0.995 and pt["shares_up"] < 100:
        qty = min(bu["ask_sz"], bd["ask_sz"], 100 - pt["shares_up"], 25.0)
        if qty >= 5:
            pt["shares_up"] += qty; pt["shares_down"] += qty
            pt["cost"] += qty * ask_sum
            pt["fees"] += qty * (fee_per_share(bu["ask"]) + fee_per_share(bd["ask"]))
            pt["fills"] += 1
            log(f"[{w['slug']}] pair_taker buy {qty:.1f} pairs @ {bu['ask']:.3f}+{bd['ask']:.3f} pair_cost={pair_cost:.4f}")

    # 1b) pair_real: delayed, leg-by-leg, depth-limited pair execution
    pr = w.setdefault("pair_real", {"shares_up": 0.0, "shares_down": 0.0, "cost": 0.0,
                                    "fees": 0.0, "fills": 0, "pending": None,
                                    "leg_fails": 0, "naked_qty": 0.0})
    naked = pr["shares_up"] - pr["shares_down"]
    if naked > 0 and elapsed <= 285:
        # try to complete a naked Up leg if total pair cost back under $1
        qty = min(naked, bd["ask_sz"])
        if qty >= 1 and bd["ask"] + fee_per_share(bd["ask"]) < 0.52:
            pr["shares_down"] += qty
            pr["cost"] += qty * bd["ask"]
            pr["fees"] += qty * fee_per_share(bd["ask"])
            log(f"[{w['slug']}] pair_real complete naked {qty:.1f} down @ {bd['ask']:.3f}")
    pend = pr["pending"]
    if pend and now >= pend["exec_ts"] and elapsed <= 285:
        pr["pending"] = None
        qty = min(pend["qty"], bu["ask_sz"], 50 - pr["shares_up"])
        if qty >= 5:
            up_cost = bu["ask"] + fee_per_share(bu["ask"])
            down_cost = bd["ask"] + fee_per_share(bd["ask"])
            pr["shares_up"] += qty
            pr["cost"] += qty * bu["ask"]
            pr["fees"] += qty * fee_per_share(bu["ask"])
            dq = min(qty, bd["ask_sz"])
            if up_cost + down_cost <= 1.005 and dq >= 5:
                pr["shares_down"] += dq
                pr["cost"] += dq * bd["ask"]
                pr["fees"] += dq * fee_per_share(bd["ask"])
                pr["fills"] += 1
                log(f"[{w['slug']}] pair_real buy {dq:.1f} pairs @ {bu['ask']:.3f}+{bd['ask']:.3f} "
                    f"(signal {pend['signal_cost']:.4f}, exec {up_cost+down_cost:.4f})")
            else:
                pr["leg_fails"] += 1
                pr["naked_qty"] += qty - pr["shares_down"] if qty > pr["shares_down"] else 0
                log(f"[{w['slug']}] pair_real LEG FAIL: up {qty:.1f} @ {bu['ask']:.3f} filled, "
                    f"down completion would cost {up_cost+down_cost:.4f} -> naked")
    elif (not pend and 10 <= elapsed <= 270 and pair_cost < 0.995
          and pr["shares_up"] < 50 and naked <= 0):
        qty = min(bu["ask_sz"], bd["ask_sz"], 50 - pr["shares_up"], 25.0)
        if qty >= 5:
            pr["pending"] = {"qty": qty, "exec_ts": now + 3, "signal_cost": pair_cost}

    if False:  # disabled 2026-12-25 Reese: judged negative past 100 windows
        # 2) mm_maker: bids 2c below mid, requote 60s, cap 50/side
        mm = w["mm_maker"]
        if 15 <= elapsed <= 270:
            if now - mm["quote_ts"] >= 60:
                mid_u = (bu["bid"] + bu["ask"]) / 2
                mid_d = (bd["bid"] + bd["ask"]) / 2
                mm["quote_up"] = round(mid_u - 0.02, 3) if (mm["shares_up"] < 50 and 0.07 <= mid_u <= 0.93 and elapsed <= 240) else None
                mm["quote_down"] = round(mid_d - 0.02, 3) if (mm["shares_down"] < 50 and 0.07 <= mid_d <= 0.93 and elapsed <= 240) else None
                mm["quote_ts"] = now
            for side, bk in (("up", bu), ("down", bd)):
                q = mm[f"quote_{side}"]
                held = mm[f"shares_{side}"]
                if q is not None and held < 50 and bk["ask"] <= q:
                    qty = min(50 - held, bk["ask_sz"], 25.0)
                    if qty >= 1:
                        mm[f"shares_{side}"] += qty
                        mm["cost"] += qty * q
                        mm["est_rebate"] += qty * fee_per_share(q) * 0.2
                        mm["fills"] += 1
                        log(f"[{w['slug']}] mm_maker fill {side} {qty:.1f} @ {q:.3f} (ask {bk['ask']:.3f})")
                        if mm[f"shares_{side}"] >= 50:
                            mm[f"quote_{side}"] = None

    # 3) underdog: tweet claim, $2.5 once per window (was $20, Reese 2026-12-29)
    ud = w["underdog"]
    if not ud["done"] and elapsed >= 30:
        for side, bk in (("up", bu), ("down", bd)):
            if 0.30 <= bk["ask"] <= 0.40:
                qty = 2.5 / bk["ask"]
                ud.update(done=True, side=side, shares=qty,
                          cost=2.5, fees=qty * fee_per_share(bk["ask"]))
                log(f"[{w['slug']}] underdog buy {side} {qty:.1f} @ {bk['ask']:.3f} ($20)")
                break
        if elapsed > 270:
            ud["done"] = True  # window passed with no 30-40c side; record as no-trade


    # 3d) late99: last 30s, resting bid 0.99 on leading side (bid>=0.98),
    # fill assumed when a later poll shows ask<=0.99; maker, no fee, $20 cap.
    l9 = w.setdefault("late99", {"done": False, "side": None, "shares": 0.0,
                                 "cost": 0.0, "fees": 0.0, "placed": False})
    if not l9["done"] and elapsed >= 270:
        if not l9["placed"]:
            for side, bk in (("up", bu), ("down", bd)):
                if bk["bid"] >= 0.98:
                    l9.update(placed=True, side=side)
                    break
        elif l9["side"]:
            bk = bu if l9["side"] == "up" else bd
            if bk["ask"] <= 0.99:
                qty = 20.0 / 0.99
                l9.update(done=True, shares=qty, cost=20.0, fees=0.0)
                log(f"[{w['slug']}] late99 fill {l9['side']} {qty:.1f} @ 0.99 ($20)")
        if elapsed > 293 and not l9["done"]:
            l9["done"] = True  # unfilled resting bid; record as no-trade


    # 3f) underdog_lo (2026-12-29): only 30-34c band, $2.5 once per window
    ul = w.setdefault("underdog_lo", {"done": False, "side": None, "shares": 0.0,
                                      "cost": 0.0, "fees": 0.0})
    if not ul["done"] and elapsed >= 30:
        for side, bk in (("up", bu), ("down", bd)):
            if 0.30 <= bk["ask"] <= 0.34:
                qty = 2.5 / bk["ask"]
                ul.update(done=True, side=side, shares=qty,
                          cost=2.5, fees=qty * fee_per_share(bk["ask"]))
                log(f"[{w['slug']}] underdog_lo buy {side} {qty:.1f} @ {bk['ask']:.3f} ($2.5)")
                break
        if elapsed > 270:
            ul["done"] = True

    # 3e) underdog_real: signal like underdog, execute >=3s later at live ask,
    # depth-limited (partial fill if ask_sz small), $20 cap, real fees.
    ur = w.setdefault("underdog_real", {"done": False, "side": None, "shares": 0.0,
                                        "cost": 0.0, "fees": 0.0, "pending": None,
                                        "signal_ask": None})
    if not ur["done"]:
        if ur["pending"] is None and elapsed >= 30:
            for side, bk in (("up", bu), ("down", bd)):
                if 0.30 <= bk["ask"] <= 0.40:
                    ur.update(pending=now + 1, side=side, signal_ask=bk["ask"])
                    break
            if elapsed > 270:
                ur["done"] = True
        elif ur["pending"] is not None and now >= ur["pending"]:
            bk = bu if ur["side"] == "up" else bd
            qty = min(2.5 / bk["ask"], bk["ask_sz"])
            ur.update(done=True, shares=qty, cost=qty * bk["ask"],
                      fees=qty * fee_per_share(bk["ask"]))
            log(f"[{w['slug']}] underdog_real buy {ur['side']} {qty:.1f} @ {bk['ask']:.3f} (signal {ur['signal_ask']:.3f})")

    if False:  # disabled 2026-12-26 Reese: underdog_hi judged negative (258w -$25 vs control +$172)
        # 3b) underdog_hi: only 36-40c band, $20 once per window
        uh = w.setdefault("underdog_hi", {"done": False, "side": None, "shares": 0.0,
                                          "cost": 0.0, "fees": 0.0})
        if not uh["done"] and elapsed >= 30:
            for side, bk in (("up", bu), ("down", bd)):
                if 0.36 <= bk["ask"] <= 0.40:
                    qty = 20.0 / bk["ask"]
                    uh.update(done=True, side=side, shares=qty,
                              cost=20.0, fees=qty * fee_per_share(bk["ask"]))
                    log(f"[{w['slug']}] underdog_hi buy {side} {qty:.1f} @ {bk['ask']:.3f} ($20)")
                    break
            if elapsed > 270:
                uh["done"] = True

    if False:  # disabled 2026-12-25 Reese: judged negative past 100 windows
        # 3c) underdog_tp: 30-40c entry, take profit selling all at bid >= 60c
        ut = w.setdefault("underdog_tp", {"done": False, "side": None, "shares": 0.0,
                                          "cost": 0.0, "fees": 0.0, "proceeds": 0.0,
                                          "exited": False})
        if not ut["done"] and elapsed >= 30:
            for side, bk in (("up", bu), ("down", bd)):
                if 0.30 <= bk["ask"] <= 0.40:
                    qty = 20.0 / bk["ask"]
                    ut.update(done=True, side=side, shares=qty,
                              cost=20.0, fees=qty * fee_per_share(bk["ask"]))
                    log(f"[{w['slug']}] underdog_tp buy {side} {qty:.1f} @ {bk['ask']:.3f} ($20)")
                    break
            if elapsed > 270:
                ut["done"] = True
        elif ut["done"] and ut["side"] and not ut["exited"] and elapsed <= 290:
            bk = bu if ut["side"] == "up" else bd
            if bk["bid"] >= 0.60:
                qty = min(ut["shares"], bk["bid_sz"]) if bk.get("bid_sz") else ut["shares"]
                if qty >= ut["shares"] * 0.99:
                    ut["proceeds"] = ut["shares"] * bk["bid"]
                    ut["fees"] += ut["shares"] * fee_per_share(bk["bid"])
                    ut["exited"] = True
                    log(f"[{w['slug']}] underdog_tp sell {ut['shares']:.1f} @ {bk['bid']:.3f} (take profit)")

        # 3d) spot_lead: buy side whose model prob (spot vs window open) beats
        # ask+fee by >= 7c; $20 once per window, elapsed 30..270
        sl = w.setdefault("spot_lead", {"done": False, "side": None, "shares": 0.0,
                                        "cost": 0.0, "fees": 0.0, "open_spot": None,
                                        "entry_spot": None, "entry_prob": None,
                                        "entry_ask": None})
        if not sl["done"] and 30 <= elapsed <= 270:
            if sl["open_spot"] is None:
                sl["open_spot"] = window_open_spot(ts)
            spot = spot_price() if sl["open_spot"] else None
            if spot:
                pu = prob_up(spot, sl["open_spot"], 300 - elapsed)
                for side, bk, p in (("up", bu, pu), ("down", bd, 1 - pu)):
                    edge = p - bk["ask"] - fee_per_share(bk["ask"])
                    if edge >= 0.07 and 0.05 <= bk["ask"] <= 0.95:
                        qty = 20.0 / bk["ask"]
                        sl.update(done=True, side=side, shares=qty, cost=20.0,
                                  fees=qty * fee_per_share(bk["ask"]),
                                  entry_spot=spot, entry_prob=round(p, 4),
                                  entry_ask=bk["ask"])
                        log(f"[{w['slug']}] spot_lead buy {side} {qty:.1f} @ {bk['ask']:.3f} "
                            f"prob={p:.3f} edge={edge:.3f} spot={spot:.2f} open={sl['open_spot']:.2f}")
                        break
            if elapsed > 265:
                sl["done"] = True

    if False:  # disabled 2026-12-25 Reese: judged negative past 100 windows
        # 4) sharpe_small: fixed 49c maker bids both sides, cap 40/side,
        #    sell matched pairs intra-window when pair bid net of fees >= 1.01
        ss = w.setdefault("sharpe_small", {"shares_up": 0.0, "shares_down": 0.0, "cost": 0.0,
                                           "fees": 0.0, "proceeds": 0.0, "est_rebate": 0.0,
                                           "fills": 0, "exits": 0})
        if elapsed <= 270:
            for side, bk in (("up", bu), ("down", bd)):
                held = ss[f"shares_{side}"]
                if held < 40 and bk["ask"] <= 0.49:
                    qty = min(40 - held, bk["ask_sz"], 20.0)
                    if qty >= 1:
                        ss[f"shares_{side}"] += qty
                        ss["cost"] += qty * 0.49
                        ss["est_rebate"] += qty * fee_per_share(0.49) * 0.2
                        ss["fills"] += 1
                        log(f"[{w['slug']}] sharpe_small fill {side} {qty:.1f} @ 0.490 (ask {bk['ask']:.3f})")
        pairs = min(ss["shares_up"], ss["shares_down"])
        if pairs >= 10 and elapsed <= 285:
            sell_net = (bu["bid"] + bd["bid"]
                        - fee_per_share(bu["bid"]) - fee_per_share(bd["bid"]))
            if sell_net >= 1.01:
                qty = min(pairs, bu["bid_sz"], bd["bid_sz"])
                if qty >= 5:
                    ss["shares_up"] -= qty; ss["shares_down"] -= qty
                    ss["proceeds"] += qty * (bu["bid"] + bd["bid"])
                    ss["fees"] += qty * (fee_per_share(bu["bid"]) + fee_per_share(bd["bid"]))
                    ss["exits"] += 1
                    log(f"[{w['slug']}] sharpe_small EXIT {qty:.1f} pairs @ bid {bu['bid']:.3f}+{bd['bid']:.3f} net/pair {sell_net:.4f}")

        # 5) sharpe_v2 (2026-12-16): sharpe_small + inventory control.
        #    Ledger evidence: balanced windows +$51.83, one-sided -$1,436.52.
        #    Stop quoting the heavy side at imbalance>=20; after 150s hedge a
        #    naked leg by taking the other side if ask<=0.55.
        sv = w.setdefault("sharpe_v2", {"shares_up": 0.0, "shares_down": 0.0, "cost": 0.0,
                                        "fees": 0.0, "proceeds": 0.0, "est_rebate": 0.0,
                                        "fills": 0, "exits": 0, "hedges": 0})
        if elapsed <= 270:
            imb = sv["shares_up"] - sv["shares_down"]
            for side, bk in (("up", bu), ("down", bd)):
                held = sv[f"shares_{side}"]
                heavy = (side == "up" and imb >= 20) or (side == "down" and imb <= -20)
                if not heavy and held < 40 and bk["ask"] <= 0.49:
                    qty = min(40 - held, bk["ask_sz"], 20.0)
                    if qty >= 1:
                        sv[f"shares_{side}"] += qty
                        sv["cost"] += qty * 0.49
                        sv["est_rebate"] += qty * fee_per_share(0.49) * 0.2
                        sv["fills"] += 1
            imb = sv["shares_up"] - sv["shares_down"]
            if elapsed >= 150 and abs(imb) >= 20:
                side, bk = ("down", bd) if imb > 0 else ("up", bu)
                if bk["ask"] <= 0.55:
                    qty = min(abs(imb), bk["ask_sz"])
                    if qty >= 5:
                        sv[f"shares_{side}"] += qty
                        sv["cost"] += qty * bk["ask"]
                        sv["fees"] += qty * fee_per_share(bk["ask"])
                        sv["hedges"] += 1
                        log(f"[{w['slug']}] sharpe_v2 HEDGE {side} {qty:.1f} @ {bk['ask']:.3f}")
        pairs = min(sv["shares_up"], sv["shares_down"])
        if pairs >= 10 and elapsed <= 285:
            sell_net = (bu["bid"] + bd["bid"] - fee_per_share(bu["bid"]) - fee_per_share(bd["bid"]))
            if sell_net >= 1.01:
                qty = min(pairs, bu["bid_sz"], bd["bid_sz"])
                if qty >= 5:
                    sv["shares_up"] -= qty; sv["shares_down"] -= qty
                    sv["proceeds"] += qty * (bu["bid"] + bd["bid"])
                    sv["fees"] += qty * (fee_per_share(bu["bid"]) + fee_per_share(bd["bid"]))
                    sv["exits"] += 1

        # 6) mm_v2 (2026-12-16): wider quotes (4c below mid), mid band 0.25-0.75,
        #    stop heavy side at imbalance>=25. mm_maker balanced windows still
        #    lost (-$320) -> 2c spread too tight vs adverse selection.
        mv = w.setdefault("mm_v2", {"shares_up": 0.0, "shares_down": 0.0, "cost": 0.0,
                                    "fees": 0.0, "est_rebate": 0.0, "fills": 0,
                                    "quote_up": None, "quote_down": None, "quote_ts": 0})
        if 15 <= elapsed <= 270:
            if now - mv["quote_ts"] >= 60:
                imb = mv["shares_up"] - mv["shares_down"]
                for side, bk in (("up", bu), ("down", bd)):
                    mid = (bk["bid"] + bk["ask"]) / 2
                    heavy = (side == "up" and imb >= 25) or (side == "down" and imb <= -25)
                    mv[f"quote_{side}"] = (round(mid - 0.04, 3)
                        if (not heavy and mv[f"shares_{side}"] < 50 and 0.25 <= mid <= 0.75 and elapsed <= 240)
                        else None)
                mv["quote_ts"] = now
            for side, bk in (("up", bu), ("down", bd)):
                q = mv[f"quote_{side}"]; held = mv[f"shares_{side}"]
                if q is not None and held < 50 and bk["ask"] <= q:
                    qty = min(50 - held, bk["ask_sz"], 25.0)
                    if qty >= 1:
                        mv[f"shares_{side}"] += qty
                        mv["cost"] += qty * q
                        mv["est_rebate"] += qty * fee_per_share(q) * 0.2
                        mv["fills"] += 1
                        if mv[f"shares_{side}"] >= 50:
                            mv[f"quote_{side}"] = None

    # 7) pair_real2 (2026-12-16): deeper signal (<0.985) + complete second
    #    leg up to 1.02 total (cap loss 2c/pair instead of naked variance).
    #    pair_real: 10 leg fails in 9 windows, -$28.40.
    p2 = w.setdefault("pair_real2", {"shares_up": 0.0, "shares_down": 0.0, "cost": 0.0,
                                    "fees": 0.0, "fills": 0, "pending": None,
                                    "leg_fails": 0, "naked_qty": 0.0})
    naked2 = p2["shares_up"] - p2["shares_down"]
    if naked2 > 0 and elapsed <= 285:
        qty = min(naked2, bd["ask_sz"])
        if qty >= 1 and bd["ask"] + fee_per_share(bd["ask"]) < 0.52:
            p2["shares_down"] += qty; p2["cost"] += qty * bd["ask"]
            p2["fees"] += qty * fee_per_share(bd["ask"])
    pend2 = p2["pending"]
    if pend2 and now >= pend2["exec_ts"] and elapsed <= 285:
        p2["pending"] = None
        qty = min(pend2["qty"], bu["ask_sz"], 50 - p2["shares_up"])
        if qty >= 5:
            up_cost = bu["ask"] + fee_per_share(bu["ask"])
            down_cost = bd["ask"] + fee_per_share(bd["ask"])
            p2["shares_up"] += qty; p2["cost"] += qty * bu["ask"]
            p2["fees"] += qty * fee_per_share(bu["ask"])
            dq = min(qty, bd["ask_sz"])
            if up_cost + down_cost <= 1.02 and dq >= 5:
                p2["shares_down"] += dq; p2["cost"] += dq * bd["ask"]
                p2["fees"] += dq * fee_per_share(bd["ask"]); p2["fills"] += 1
                log(f"[{w['slug']}] pair_real2 buy {dq:.1f} pairs exec {up_cost+down_cost:.4f}")
            else:
                p2["leg_fails"] += 1
                log(f"[{w['slug']}] pair_real2 LEG FAIL exec {up_cost+down_cost:.4f} -> naked")
    elif (not pend2 and 10 <= elapsed <= 270 and pair_cost < 0.985
          and p2["shares_up"] < 50 and naked2 <= 0):
        qty = min(bu["ask_sz"], bd["ask_sz"], 50 - p2["shares_up"], 25.0)
        if qty >= 5:
            p2["pending"] = {"qty": qty, "exec_ts": now + 3, "signal_cost": pair_cost}

    if False:  # disabled 2026-12-25 Reese: judged negative past 100 windows
        # 8) sharpe_v3 (2026-12-18): only trade balanced-likely windows.
        #    Evidence: balanced windows profit (sharpe_small +$55/77, mm_v2
        #    +$19.75/8), one-sided windows are the entire loss. So: quote 49c
        #    only in first 120s and only while both mids in [0.40,0.60],
        #    imbalance stop at 10, hedge naked>=10 after 120s if ask<=0.53,
        #    cap 30/side.
        s3 = w.setdefault("sharpe_v3", {"shares_up": 0.0, "shares_down": 0.0, "cost": 0.0,
                                        "fees": 0.0, "proceeds": 0.0, "est_rebate": 0.0,
                                        "fills": 0, "exits": 0, "hedges": 0})
        mid_u3 = (bu["bid"] + bu["ask"]) / 2
        mid_d3 = (bd["bid"] + bd["ask"]) / 2
        if elapsed <= 120 and 0.40 <= mid_u3 <= 0.60 and 0.40 <= mid_d3 <= 0.60:
            imb = s3["shares_up"] - s3["shares_down"]
            for side, bk in (("up", bu), ("down", bd)):
                held = s3[f"shares_{side}"]
                heavy = (side == "up" and imb >= 10) or (side == "down" and imb <= -10)
                if not heavy and held < 30 and bk["ask"] <= 0.49:
                    qty = min(30 - held, bk["ask_sz"], 15.0)
                    if qty >= 1:
                        s3[f"shares_{side}"] += qty
                        s3["cost"] += qty * 0.49
                        s3["est_rebate"] += qty * fee_per_share(0.49) * 0.2
                        s3["fills"] += 1
        imb = s3["shares_up"] - s3["shares_down"]
        if elapsed >= 120 and abs(imb) >= 10 and elapsed <= 270:
            side, bk = ("down", bd) if imb > 0 else ("up", bu)
            if bk["ask"] <= 0.53:
                qty = min(abs(imb), bk["ask_sz"])
                if qty >= 5:
                    s3[f"shares_{side}"] += qty
                    s3["cost"] += qty * bk["ask"]
                    s3["fees"] += qty * fee_per_share(bk["ask"])
                    s3["hedges"] += 1
                    log(f"[{w['slug']}] sharpe_v3 HEDGE {side} {qty:.1f} @ {bk['ask']:.3f}")
        pairs = min(s3["shares_up"], s3["shares_down"])
        if pairs >= 10 and elapsed <= 285:
            sell_net = (bu["bid"] + bd["bid"] - fee_per_share(bu["bid"]) - fee_per_share(bd["bid"]))
            if sell_net >= 1.01:
                qty = min(pairs, bu["bid_sz"], bd["bid_sz"])
                if qty >= 5:
                    s3["shares_up"] -= qty; s3["shares_down"] -= qty
                    s3["proceeds"] += qty * (bu["bid"] + bd["bid"])
                    s3["fees"] += qty * (fee_per_share(bu["bid"]) + fee_per_share(bd["bid"]))
                    s3["exits"] += 1

        # 9) mm_v3 (2026-12-18): mid-3c, band 0.35-0.65, imbalance stop 15,
        #    requote 30s, cap 30/side.
        m3 = w.setdefault("mm_v3", {"shares_up": 0.0, "shares_down": 0.0, "cost": 0.0,
                                    "fees": 0.0, "est_rebate": 0.0, "fills": 0,
                                    "quote_up": None, "quote_down": None, "quote_ts": 0})
        if 15 <= elapsed <= 240:
            if now - m3["quote_ts"] >= 30:
                imb = m3["shares_up"] - m3["shares_down"]
                for side, bk in (("up", bu), ("down", bd)):
                    mid = (bk["bid"] + bk["ask"]) / 2
                    heavy = (side == "up" and imb >= 15) or (side == "down" and imb <= -15)
                    m3[f"quote_{side}"] = (round(mid - 0.03, 3)
                        if (not heavy and m3[f"shares_{side}"] < 30 and 0.35 <= mid <= 0.65)
                        else None)
                m3["quote_ts"] = now
            for side, bk in (("up", bu), ("down", bd)):
                q = m3[f"quote_{side}"]; held = m3[f"shares_{side}"]
                if q is not None and held < 30 and bk["ask"] <= q:
                    qty = min(30 - held, bk["ask_sz"], 15.0)
                    if qty >= 1:
                        m3[f"shares_{side}"] += qty
                        m3["cost"] += qty * q
                        m3["est_rebate"] += qty * fee_per_share(q) * 0.2
                        m3["fills"] += 1
                        if m3[f"shares_{side}"] >= 30:
                            m3[f"quote_{side}"] = None

def settle_window(w):
    m = fetch_market(w["ts"])
    if not m or not m.get("closed"):
        return False
    try:
        prices = [float(x) for x in json.loads(m["outcomePrices"])]
    except Exception:
        return False
    if max(prices) < 0.99:
        return False
    outcome = "up" if prices[0] > prices[1] else "down"
    w["settled"] = True
    w["outcome"] = outcome
    rec = {"slug": w["slug"], "ts": w["ts"], "outcome": outcome, "diag": w["diag"]}
    for strat in ("pair_taker", "mm_maker", "pair_real"):
        s = w.get(strat) or {"shares_up": 0.0, "shares_down": 0.0, "cost": 0.0,
                             "fees": 0.0, "fills": 0, "est_rebate": 0.0, "leg_fails": 0}
        payout = s["shares_up"] if outcome == "up" else s["shares_down"]
        rec[strat] = {**{k: s[k] for k in ("shares_up", "shares_down", "cost", "fees", "fills")},
                      "payout": payout, "pnl": payout - s["cost"] - s["fees"]}
        if strat == "mm_maker":
            rec[strat]["est_rebate"] = s["est_rebate"]
            rec[strat]["pnl_with_est_rebate"] = rec[strat]["pnl"] + s["est_rebate"]
        if strat == "pair_real":
            rec[strat]["leg_fails"] = s.get("leg_fails", 0)
            rec[strat]["naked_at_settle"] = abs(s["shares_up"] - s["shares_down"])
    ud = w["underdog"]
    payout = ud["shares"] if (ud["side"] == outcome) else 0.0
    rec["underdog"] = {**ud, "payout": payout, "pnl": payout - ud["cost"] - ud["fees"]}
    for strat in ("underdog_hi", "underdog_tp", "spot_lead", "late99", "underdog_real", "underdog_lo"):
        s = w.get(strat) or {"done": True, "side": None, "shares": 0.0, "cost": 0.0,
                             "fees": 0.0, "proceeds": 0.0, "exited": False}
        payout = 0.0 if s.get("exited") else (s["shares"] if s["side"] == outcome else 0.0)
        rec[strat] = {**s, "payout": payout,
                      "pnl": s.get("proceeds", 0.0) + payout - s["cost"] - s["fees"]}
    ss = w.get("sharpe_small") or {"shares_up": 0.0, "shares_down": 0.0, "cost": 0.0,
                                   "fees": 0.0, "proceeds": 0.0, "est_rebate": 0.0,
                                   "fills": 0, "exits": 0}
    payout = ss["shares_up"] if outcome == "up" else ss["shares_down"]
    rec["sharpe_small"] = {**ss, "payout": payout,
                           "pnl": ss["proceeds"] + payout - ss["cost"] - ss["fees"],
                           "pnl_with_est_rebate": ss["proceeds"] + payout - ss["cost"]
                           - ss["fees"] + ss["est_rebate"]}
    for strat in ("sharpe_v2", "mm_v2", "pair_real2", "sharpe_v3", "mm_v3"):
        s = w.get(strat) or {"shares_up": 0.0, "shares_down": 0.0, "cost": 0.0,
                             "fees": 0.0, "proceeds": 0.0, "est_rebate": 0.0,
                             "fills": 0, "exits": 0, "hedges": 0, "leg_fails": 0}
        payout = s["shares_up"] if outcome == "up" else s["shares_down"]
        rec[strat] = {"shares_up": s["shares_up"], "shares_down": s["shares_down"],
                      "cost": s["cost"], "fees": s["fees"], "fills": s.get("fills", 0),
                      "proceeds": s.get("proceeds", 0.0), "exits": s.get("exits", 0),
                      "hedges": s.get("hedges", 0), "leg_fails": s.get("leg_fails", 0),
                      "est_rebate": s.get("est_rebate", 0.0), "payout": payout,
                      "pnl": s.get("proceeds", 0.0) + payout - s["cost"] - s["fees"]}
    with open(LEDGER, "a") as f:
        f.write(json.dumps(rec) + "\n")
    log(f"[{w['slug']}] SETTLED {outcome} | pair_taker pnl {rec['pair_taker']['pnl']:+.2f} "
        f"| mm_maker pnl {rec['mm_maker']['pnl']:+.2f} (est rebate +{w['mm_maker']['est_rebate']:.2f}) "
        f"| underdog pnl {rec['underdog']['pnl']:+.2f} "
        f"| sharpe_small pnl {rec['sharpe_small']['pnl']:+.2f} (exits {rec['sharpe_small']['exits']}) "
        f"| diag min_pair_cost={w['diag']['min_pair_cost_incl_fees']}")
    return True

def main():
    st = load_state()
    log("paper bot start (read-only, no keys, no real orders)")
    last_settle_check = 0
    while True:
        try:
            now = int(time.time())
            cur = now - now % 300
            # ensure current + next window known (next for smooth rollover)
            for ts in (cur,):
                key = str(ts)
                if key not in st["windows"]:
                    m = fetch_market(ts)
                    if m:
                        st["windows"][key] = new_window(ts, m)
                        log(f"window open {m['slug']} {m.get('question','')}")
            w = st["windows"].get(str(cur))
            if w and not w["settled"]:
                trade_window(w, now)
            # settle past windows every 30s
            if now - last_settle_check >= 30:
                last_settle_check = now
                for key in list(st["windows"].keys()):
                    ww = st["windows"][key]
                    if not ww["settled"] and now > ww["ts"] + 300:
                        if settle_window(ww):
                            st["settled"].append(key)
                    # prune settled windows older than 2 days from state
                    if ww["settled"] and now > ww["ts"] + 172800:
                        del st["windows"][key]
            save_state(st)
        except Exception as e:
            log(f"loop error: {type(e).__name__} {e}")
        time.sleep(POLL_S)

if __name__ == "__main__":
    main()
