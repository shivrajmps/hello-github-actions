#!/usr/bin/env python3
"""Print a Nifty option trade ticket with rupee P&L per lot.

Index levels in, option P&L out. Premium change is approximated as
delta x index move, less theta for the time held. Gamma is ignored, so a
big move pays slightly more than shown and a loss slightly less.

Example:
  python3 nifty/option_ticket.py --side put --entry 25826 --stop 25900 \
      --target 25750 --target 25620 --delta 0.40 --theta-per-hour 5 \
      --hold-min 110 --lot 75 --premium 160
"""
import argparse

ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
ap.add_argument("--side", choices=["call", "put"], required=True)
ap.add_argument("--entry", type=float, required=True, help="index level at entry")
ap.add_argument("--stop", type=float, required=True, help="index level that exits the trade")
ap.add_argument("--target", type=float, action="append", required=True, help="index target(s), repeatable")
ap.add_argument("--delta", type=float, default=0.40, help="option delta, 0.40 for one strike out of the money")
ap.add_argument("--theta-per-hour", type=float, default=5.0, help="premium points lost per hour held")
ap.add_argument("--hold-min", type=int, default=90, help="expected minutes held")
ap.add_argument("--lot", type=int, default=75, help="Nifty lot size; check your broker")
ap.add_argument("--premium", type=float, default=160.0, help="premium paid per unit, for the max-loss line")
ap.add_argument("--p-target", type=float, default=None, help="probability of target first, 0-1, for expected P&L")
a = ap.parse_args()

sgn = -1 if a.side == "put" else 1
theta = a.theta_per_hour * a.hold_min / 60
def pnl(level):
    move = (level - a.entry) * sgn
    return move * a.delta - theta
rs = pnl(a.stop); rs_rs = rs * a.lot
print(f"{a.side.upper()} on Nifty | entry {a.entry:,.0f} | stop {a.stop:,.0f} | hold ~{a.hold_min} min | lot {a.lot} | delta {a.delta} | theta {theta:.0f} pts over the hold")
print(f"{'leg':12s}{'index':>9s}{'idx pts':>9s}{'prem pts':>10s}{'INR/lot':>12s}")
print(f"{'stop':12s}{a.stop:>9,.0f}{(a.stop-a.entry)*sgn:>9.0f}{rs:>10.0f}{rs_rs:>12,.0f}")
for i, t in enumerate(a.target, 1):
    p = pnl(t); print(f"{'target '+str(i):12s}{t:>9,.0f}{(t-a.entry)*sgn:>9.0f}{p:>10.0f}{p*a.lot:>12,.0f}")
print(f"{'time stop':12s}{a.entry:>9,.0f}{0:>9.0f}{-theta:>10.0f}{-theta*a.lot:>12,.0f}   (index unchanged at the flat time)")
print(f"max loss if the option goes to zero: {-a.premium*a.lot:,.0f} INR per lot")
if a.p_target is not None:
    t1 = pnl(a.target[0]); ev = a.p_target * t1 + (1 - a.p_target) * rs
    print(f"expected P&L with P(target first)={a.p_target:.2f}: {ev*a.lot:,.0f} INR per lot (reward:risk {t1/abs(rs):.2f})")
