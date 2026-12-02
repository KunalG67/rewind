# python-dateutil shifts the last day of a leap year

The vendored `dateutil/` package comes from
[dateutil/dateutil at 5391455e7c7839e300b63649041806fb5219432e](https://github.com/dateutil/dateutil/tree/5391455e7c7839e300b63649041806fb5219432e).
The [upstream fix](https://github.com/dateutil/dateutil/commit/d23ff760f8448b51579016d96f39590018445724)
adds `test_yearday_is_ordinal_day`. The upstream license is in [LICENSE](LICENSE).

From the rewind repository root, record the library and explain the offset
and return at these steps from the recorded Windows traces:

```sh
uv run rewind record --include examples/real/dateutil/dateutil examples/real/dateutil/demo_dateutil.py -o dateutil.db
uv run rewind why dateutil.db days --step 228
uv run rewind why dateutil.db return --step 239
```

Ordinal day 366 of 2024 prints `2024-12-30`. The expected date is `2024-12-31`.

To find the offset without relying on step IDs, replay the trace, enter
`b examples/real/dateutil/dateutil/relativedelta.py:385`, then enter `c` and
`why days`. In VS Code, break on the same line and explain `days`. The card
points to where the constructor sets `self.leapdays = -1` at
[relativedelta.py:212](dateutil/relativedelta.py#L212). Day 366 is already clamped
to December 31, so applying that offset moves the date back one day.
