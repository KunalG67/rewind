import csv
import io
import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from csv_input import PRODUCTS, REGIONS, generate_csv

_REFERENCE = re.compile(r"^ORD-(\d{5})$")
_LABEL = re.compile(r"[a-z]+")


@dataclass
class Order:
    """Represent one parsed CSV record."""

    reference: int
    region: str
    product: str
    units: int
    cents: int
    status: str
    labels: tuple[str, ...]

    @property
    def total(self) -> int:
        """Return the order total in cents."""
        return self.units * self.cents


@dataclass
class Region:
    """Accumulate statistics for orders in a region."""

    orders: int = 0
    gross: int = 0
    refunded: int = 0
    products: dict[str, int] = field(default_factory=dict)
    labels: Counter[str] = field(default_factory=Counter)

    def add(self, order: Order) -> None:
        """Incorporate one order into the regional summary."""
        self.orders += 1
        self.products[order.product] = self.products.get(order.product, 0) + order.units
        self.labels.update(order.labels)
        if order.status == "refund":
            self.refunded += order.total
        elif order.status == "paid":
            self.gross += order.total


def parse_order(row: dict[str, str]) -> Order:
    """Validate and parse one input row."""
    reference = _REFERENCE.fullmatch(row["ref"])
    if reference is None:
        raise ValueError(f"Invalid reference {row['ref']!r}")
    if (region := row["region"].strip().lower()) not in REGIONS:
        raise ValueError(f"Invalid region {region!r}")
    return Order(
        int(reference[1]),
        region,
        row["product"],
        int(row["units"]),
        int(row["price"]),
        row["status"],
        tuple(_LABEL.findall(row["labels"])),
    )


def chunk_totals(orders: list[Order], start: int, end: int) -> tuple[int, int]:
    """Reduce the orders in a range using a recursive split."""
    if end - start <= 5:
        paid = refunded = 0
        for index in range(start, end):
            order = orders[index]
            if order.status == "refund":
                refunded += order.total
            elif order.status == "paid":
                paid += order.total
        return paid, refunded
    middle = (start + end) // 2
    left = chunk_totals(orders, start, middle)
    right = chunk_totals(orders, middle, end)
    return left[0] + right[0], left[1] + right[1]


def family_totals(orders: list[Order]) -> dict[str, int]:
    """Group paid revenue by product family."""
    families = {code: family for code, family, _ in PRODUCTS}
    totals: dict[str, int] = defaultdict(int)
    for order in orders:
        if order.status == "paid":
            totals[families[order.product]] += order.total
    return dict(totals)


def make_report(source: str) -> dict[str, object]:
    """Summarize the CSV export by region and product family."""
    regions: dict[str, Region] = defaultdict(Region)
    orders: list[Order] = []
    duplicate_refs: set[int] = set()
    references: set[int] = set()
    with io.StringIO(source) as stream:
        for row in csv.DictReader(stream):
            order = parse_order(row)
            if order.reference in references:
                duplicate_refs.add(order.reference)
                continue
            references.add(order.reference)
            regions[order.region].add(order)
            orders.append(order)

    rows: list[dict[str, object]] = []
    for name, region in sorted(regions.items()):
        top_product = max(region.products, key=lambda code: region.products[code])
        rows.append(
            {
                "region": name,
                "orders": region.orders,
                "net": region.gross - region.refunded,
                "top_product": top_product,
                "labels": region.labels.most_common(3),
            }
        )
    paid, refunded = chunk_totals(orders, 0, len(orders))
    assert sum(region.gross for region in regions.values()) == paid
    assert sum(region.refunded for region in regions.values()) == refunded
    return {
        "regions": rows,
        "families": family_totals(orders),
        "duplicates": sorted(duplicate_refs),
        "paid": paid,
        "refunded": refunded,
    }


def check_batch() -> None:
    """Generate a CSV, construct its report, and check the JSON round trip."""
    source = generate_csv(36)
    report = make_report(source)
    payload = json.dumps(report, sort_keys=True)
    decoded = json.loads(payload)
    assert decoded["paid"] == report["paid"]
    assert len(decoded["regions"]) == len(REGIONS)


def main() -> None:
    """Process a series of generated CSV exports."""
    for _ in range(12):
        check_batch()


if __name__ == "__main__":
    main()
