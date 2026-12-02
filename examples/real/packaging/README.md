# Packaging misreads a lockfile filename

The vendored `packaging/` package comes from
[pypa/packaging at 2aada00b158feb36109d77dc91d62baa91f7d400](https://github.com/pypa/packaging/tree/2aada00b158feb36109d77dc91d62baa91f7d400).
The [upstream fix](https://github.com/pypa/packaging/commit/fa52d7237a74effdadd4ad2627d4ca413234cac2)
adds `test_pylock_mixed_path_separators`. See the upstream [LICENSE](LICENSE)
and its [Apache](LICENSE.APACHE) and [BSD](LICENSE.BSD) texts.

From the rewind repository root, record the library and use the step for your
Python version from the recorded Windows traces:

```sh
uv run rewind record --include examples/real/packaging/packaging examples/real/packaging/demo_packaging.py -o packaging.db
uv run rewind why packaging.db filename --step 2161  # CPython 3.12
uv run rewind why packaging.db filename --step 2136  # CPython 3.13
```

The lockfile entry is rejected because its filename is read as
`files\example-1.0.tar.gz`. The expected result is a valid lockfile entry
with the filename `example-1.0.tar.gz`.

If the step differs, replay the trace, enter
`b examples/real/packaging/packaging/pylock.py:431`, then enter `c` and
`why filename`. In VS Code, break on the same line and explain `filename`.
The card points to the split on `/` at [pylock.py:262](packaging/pylock.py#L262)
that leaves the backslash and directory in the filename.
