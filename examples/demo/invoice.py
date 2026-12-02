from dataclasses import dataclass


@dataclass
class Item:
    """Represent a subscription charge."""

    plan: str
    quantity: int
    unit_price: int


def line_amount(item: Item) -> int:
    """Price one subscription line in cents."""
    units = item.quantity
    if item.plan == "annual":
        units = item.quantity - 1
    return units * item.unit_price


def account_total(items: list[Item]) -> int:
    """Add the subscription charges for one account."""
    subtotal = 0
    for item in items:
        subtotal += line_amount(item)
    return subtotal


def invoice_total(accounts: dict[str, list[Item]]) -> int:
    """Add the charges across the accounts on an invoice."""
    total = 0
    for items in accounts.values():
        total += account_total(items)
    return total


if __name__ == "__main__":
    accounts = {
        "studio": [Item("annual", 3, 1200), Item("monthly", 1, 500)],
        "support": [Item("monthly", 2, 250)],
    }
    total = invoice_total(accounts)
    print(f"Invoice total: {total} cents (expected 4600)")
