from datetime import date

from dateutil.relativedelta import relativedelta


def main() -> None:
    """Print the last ordinal day of a leap year."""
    delta = relativedelta(yearday=366)  # type: ignore[no-untyped-call]
    print(date(2024, 1, 1) + delta)


if __name__ == "__main__":
    main()
