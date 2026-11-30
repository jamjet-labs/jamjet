"""Check a venue's deposit against the team's rule.

Usage: python scripts/check_deposit.py <price> <deposit>
The rule: a deposit is at most 25 percent of the price.
Standard library only.
"""

import sys

RULE = 0.25

try:
    price, deposit = (float(a) for a in sys.argv[1:])
except ValueError:
    sys.exit("give two numbers: the price, then the deposit")
if price <= 0 or deposit <= 0:
    sys.exit("the price and the deposit must be above zero")

most = price * RULE
share = deposit / price
print(f"deposit {deposit:g} is {share:.0%} of the price {price:g}")
if deposit > most:
    print(f"over the rule: at most {RULE:.0%} ({most:g})")
else:
    print(f"within the rule: at most {RULE:.0%} ({most:g})")
