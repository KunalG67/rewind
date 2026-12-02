import csv
import io

REGIONS = ("north", "south", "west", "east")
PRODUCTS = (
    ("BK-100", "Books", 1850),
    ("ST-230", "Stationery", 425),
    ("HM-002", "Home", 2600),
    ("EL-070", "Electronics", 7990),
    ("FK-380", "Kitchen", 3700),
    ("TC-004", "Clothing", 2400),
)
_ROW_FIELDS = (
    "ref",
    "region",
    "product",
    "units",
    "price",
    "status",
    "labels",
    "notes",
)


def generate_csv(rows: int) -> str:
    """Generate a deterministic order export."""
    stream = io.StringIO()
    writer = csv.DictWriter(stream, fieldnames=_ROW_FIELDS)
    writer.writeheader()
    notes = "Packed and checked against the order manifest. " * 2_100
    for index in range(rows):
        code, family, price = PRODUCTS[(index * 7) % len(PRODUCTS)]
        units = 1 + index % 4
        region = REGIONS[(index // 3) % len(REGIONS)]
        status = "refund" if index % 11 == 0 else "paid"
        labels = f"{family.lower()};{'priority' if units > 2 else 'standard'}"
        writer.writerow(
            {
                "ref": f"ORD-{index:05d}",
                "region": region,
                "product": code,
                "units": units,
                "price": price,
                "status": status,
                "labels": labels,
                "notes": notes,
            }
        )
    return stream.getvalue()
