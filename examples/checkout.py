"""A checkout service with a real-world bug.

Bob buys one mouse and should pay $25.99, but he is charged $23.40: he got a
discount he was never offered. Nothing in Bob's checkout looks wrong.

Record it and ask backstep where Bob's price came from:

    backstep run examples/checkout.py
"""

DEFAULT_COUPON = {"code": "CABLE10", "applies_to": ["cable"], "percent": 10}


class LineItem:
    def __init__(self, sku, unit_cents, qty=1):
        self.sku = sku
        self.unit_cents = unit_cents
        self.qty = qty


def discounted(cents, percent):
    return cents - cents * percent // 100


def checkout(customer, items, coupon=DEFAULT_COUPON):
    # bulk orders also get the mouse discounted
    if len(items) >= 3:
        coupon["applies_to"].append("mouse")
    total = 0
    for item in items:
        price = item.unit_cents
        if item.sku in coupon["applies_to"]:
            price = discounted(price, coupon["percent"])
        total += price * item.qty
    print(f"{customer:>6}: {len(items)} items, ${total / 100:.2f}")
    return total


alice = checkout("alice", [LineItem("keyboard", 4999), LineItem("cable", 999, 2), LineItem("mouse", 2599)])
bob = checkout("bob", [LineItem("mouse", 2599)])
assert bob == 2599, f"bob was charged {bob} cents"
