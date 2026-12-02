def extended_price(units: int, price: int) -> int:
    """Calculate the price for a line item."""
    subtotal = (units - 1) * price
    return subtotal


def line_item(units: int, price: int) -> int:
    """Return the amount charged for a line item."""
    return extended_price(units, price)


def checkout(units: int, price: int) -> int:
    """Return the amount charged for the order."""
    return line_item(units, price)


if __name__ == "__main__":
    quantity = 5
    unit_price = 12
    total = checkout(quantity, unit_price)
    print(total)
