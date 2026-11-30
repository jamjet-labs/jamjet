"""Venue tools for the steer example.

Simulated: nothing is really booked or paid. pay_deposit adds a line
to payments.log each time it really runs.
"""

import json
from pathlib import Path

from jamjet import tool

PAYMENTS = Path(__file__).with_name("payments.log")


@tool
def find_venues(city: str) -> str:
    """Find event venues in a city."""
    if city.strip().lower() != "lisbon":
        return "[]"
    return json.dumps([{"venue": "Casa do Rio", "price": 2400}])


@tool
def pay_deposit(venue: str, amount: float) -> str:
    """Pay a venue deposit. In production this moves real money."""
    with PAYMENTS.open("a") as f:
        f.write(f"paid {amount} for {venue}\n")
    return f"Deposit of {amount} paid for {venue}."
