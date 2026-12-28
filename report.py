#!/usr/bin/env python3
"""Summarize paper-bot ledger: per-strategy PnL after real fees, zero rebate base."""
import json, os, sys
HERE = os.path.dirname(os.path.abspath(__file__))
LEDGER = os.path.join(HERE, "ledger.jsonl")
STATE = os.path.join(HERE, "state.json")

rows = []
if os.path.exists(LEDGER):
    for line in open(LEDGER):
        line = line.strip()
        if line:
            rows.append(json.loads(line))

LABELS = {
    "pair_taker": "锁对·乐观版", "pair_real": "锁对·仿真钱版", "pair_real2": "锁对·仿真钱深折价版",
    "mm_maker": "双边挂单·旧版", "mm_v2": "双边挂单·宽价版",
    "underdog": "冷门边对照", "underdog_hi": "冷门边·只打36-40版", "underdog_tp": "冷门边·止盈版",
    "late99": "尾盘99¢挂单版", "underdog_real": "冷门边·仿真钱版", "underdog_lo": "冷门边·低价版", "spot_lead": "现货领先版",
    "sharpe_small": "小资金双边挂单·旧版",
    "sharpe_v2": "小资金双边挂单·库存控制版", "sharpe_v3": "小资金双边挂单·只打平衡窗版", "mm_v3": "双边挂单·平衡窗版",
}
def agg(strat):
    have = [r for r in rows if strat in r]
    traded = [r for r in have if r[strat].get("cost", 0) > 0]
    pnl = sum(r[strat]["pnl"] for r in have)
    cost = sum(r[strat]["cost"] for r in have)
    fees = sum(r[strat]["fees"] for r in have)
    wins = sum(1 for r in traded if r[strat]["pnl"] > 0)
    return traded, pnl, cost, fees, wins

print(f"已结算窗口: {len(rows)}")
for strat in ("pair_taker", "pair_real", "pair_real2", "mm_maker", "mm_v2", "underdog", "underdog_hi", "underdog_tp", "spot_lead", "sharpe_small", "sharpe_v2", "sharpe_v3", "mm_v3", "late99", "underdog_real", "underdog_lo"):
    traded, pnl, cost, fees, wins = agg(strat)
    extra = ""
    if strat in ("mm_maker", "sharpe_small", "mm_v2", "sharpe_v2", "sharpe_v3", "mm_v3", "late99", "underdog_real"):
        reb = sum(r[strat].get("est_rebate", 0) for r in rows if strat in r)
        extra = f" | 估算挂单返佣 +${reb:.2f} (未计入净盈亏；含返佣 ${pnl+reb:+.2f})"
    roi = f" | 盈亏/成本 {pnl/cost*100:+.2f}%" if cost else ""
    print(f"{LABELS.get(strat, strat)}（{strat}）: 交易窗口 {len(traded)}, 胜 {wins}, 成本 ${cost:.2f}, "
          f"手续费 ${fees:.2f}, 净盈亏 ${pnl:+.2f}{roi}{extra}")

if rows:
    below = sum(1 for r in rows if (r["diag"].get("min_pair_cost_incl_fees") or 9) < 1.0)
    mins = [r["diag"]["min_pair_cost_incl_fees"] for r in rows if r["diag"].get("min_pair_cost_incl_fees")]
    print(f"诊断：pair 成本含费曾低于 $1 的窗口： {below}/{len(rows)}; "
          f"最低 pair 成本中位数： {sorted(mins)[len(mins)//2]:.4f}" if mins else "diag: no data")

if os.path.exists(STATE):
    st = json.load(open(STATE))
    open_w = [w for w in st["windows"].values() if not w["settled"]]
    print(f"状态中未结算窗口： {len(open_w)}")
