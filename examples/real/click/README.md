# Click truncates help at an abbreviation

The vendored `click/` package comes from
[pallets/click at 6d5bac5c712195cbfa9666ba0ecbf0573cdea356](https://github.com/pallets/click/tree/6d5bac5c712195cbfa9666ba0ecbf0573cdea356).
The [upstream fix](https://github.com/pallets/click/commit/f67c2bb6c2f055c1c7a57cd46c3697fc26a7742e)
adds an abbreviation case to `test_make_default_short_help`.
The upstream license is in [LICENSE.txt](LICENSE.txt).

From the rewind repository root, record just the library:

```sh
uv run rewind record --include examples/real/click/click examples/real/click/demo_click.py -o click.db
```

The help page shows `weigh  Weigh apples vs.`. The expected summary is
`Weigh apples vs. pears.`.

On the recorded Windows traces:

```sh
uv run rewind why click.db text --step 4803  # CPython 3.12
uv run rewind why click.db text --step 4694  # CPython 3.13
```

If the step differs, replay the trace, enter
`b examples/real/click/click/core.py:1261`, then enter `c` and `why text`.
In VS Code, break on the same line and explain `text`. The card points to the
early return at [utils.py:93](click/utils.py#L93). The preceding check
treats the period in `vs.` as a sentence boundary.
