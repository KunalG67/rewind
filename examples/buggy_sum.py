def sum_through(limit: int) -> int:
    """Sum the positive integers up to and including limit."""
    total = 0
    for number in range(1, limit):
        total += number
    return total


if __name__ == "__main__":
    print(sum_through(5))
