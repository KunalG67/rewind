# rewind

`rewind` records Python execution so you can step backward and trace where values came from.

<!-- demo video/GIF here -->

## Install and quickstart

From the repository root, with uv and Python 3.12 or newer:

```sh
uv sync
uv run rewind record --include examples/real/click/click examples/real/click/demo_click.py -o trace.db
uv run rewind replay trace.db
```

The Click demo prints `Weigh apples vs.` in the group help instead of
`Weigh apples vs. pears.` Follow the [Click walkthrough](examples/real/click/README.md)
to trace the summary. The other demos cover a [lockfile filename](examples/real/packaging/README.md)
and a [leap-year calculation](examples/real/dateutil/README.md).

To open the trace in VS Code, build and launch the extension from the repository:

```sh
cd extension
npm ci
npm run build
cd ..
code --extensionDevelopmentPath="$PWD/extension" .
```

In the Extension Development Host, run **Rewind: Open Trace** and select
`trace.db`. Keep the source files at their recorded paths. See the
[VS Code setup](docs/vscode.md).

## Features

- Reverse stepping and conditional breakpoints on recorded execution.
- Queries for value history, last writers, and recorded calls.
- `why` data-flow tracing through assignments, mutations, and recorded calls.
- A VS Code extension with value timelines and an expandable explanation tree.

## Benchmarks

Measured on Windows with CPython 3.12.14 using
[history_queries.py](benchmarks/history_queries.py) and
[trace_size.py](benchmarks/trace_size.py). Plain runtimes are medians of seven
runs. Each query was timed once.

| Workload | Measurement | Result |
| --- | --- | --- |
| Queries on 1,000,017 steps | History / first match / calls / writer | 1.52 ms / 2.07 ms / 0.58 ms / 0.74 ms |
| 100,017-step loop | Deltas vs. full snapshots with `sys.monitoring` | 14,602,240 vs. 76,763,136 bytes (80.98% smaller) |
| 3,310-step loop | Deltas vs. full snapshots | 696,320 vs. 3,743,744 bytes (81.40% smaller) |
| 1,000,017-step loop | Plain / recorded | 0.01493 s / 24.15 s (1,617.92×) |
| 100,017-step loop | Plain / deltas / full snapshots / `sys.settrace` full snapshots | 0.00216 s / 2.03 s / 3.61 s / 5.31 s |
| Generated CSV | Plain / recorded / `--include csv_input.py` | 0.95046 s / 7.19 s (7.57×) / 1.28 s (1.35×) |
| 3,310-step loop | Mean reverse step / jump | 383.7 µs / 8,652.1 µs |

Run the benchmarks with:

```sh
uv run python benchmarks/history_queries.py
uv run python benchmarks/trace_size.py
```

## Limitations

- Supports single-threaded programs only.
- Tight loops can be slow to record. Put `--include PATH` before the script name
  to limit recording to the files you need.
- Shallow fingerprints can miss changes deep inside an opaque child object.
- Lists and dicts are kept alive during recording, which can increase memory use.
- Replay reads recorded state. There is no deterministic replay of external input yet.
