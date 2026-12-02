# Design notes

## Why `sys.monitoring` over `sys.settrace`

The recorder uses Python 3.12's `sys.monitoring` API to register events by tool ID.
It enables line and return events on in-scope code objects. The benchmark uses
`sys.settrace` with full snapshots as a comparison.

## What `DISABLE` does

Returning `sys.monitoring.DISABLE` suppresses future callbacks at that event
location. The recorder returns it for out-of-scope `PY_START` events. Its
`RAISE` callback checks the source path because that event cannot be disabled this way.

## Delta storage and checkpoints

SQLite stores changes to frame bindings, stack membership, and tracked objects.
Checkpoints store the reconstructed stack, frames, and objects. State queries
start at the closest checkpoint at or before the target and apply later deltas.

## Rebinding versus mutation

Frame locals store object IDs for tracked values. Rebinding can change a local
to point to a different ID, while an in-place mutation changes the object stored
under the same ID. Aliases see changes to the shared object.

## Handling `id()` reuse

The tracker reuses a trace ID only if the existing reference still points to
the same live object. It uses weak references where supported and retains
strong references to built-in lists and dicts for the duration of recording.

## The checkpoint interval tradeoff

The default is one checkpoint every 1,000 recorded steps, configurable with
`--checkpoint-interval`. A shorter interval writes more checkpoints and reduces
the number of deltas needed to reach an uncached position.

## Navigation caching

The navigator keeps reconstructed states for up to 64 steps, evicting the
least recently inserted or refreshed entry. On a backward cache miss, it rebuilds
from a checkpoint or cached anchor and fills a 32-step reverse window.

## The `why` algorithm

The walker starts at a value's write origin and reads the source AST to find its
inputs. Recorded call sites connect parameters and return values across frames.
Previously visited dependencies become references to the earlier node.

## The DAP adapter

The adapter reads Debug Adapter Protocol messages on standard input and writes
responses and events to standard output. It uses the same trace navigator as the
CLI and exposes custom requests for history, timelines, and value explanations.

## Known limitations

The recorder supports single-threaded programs. Tight loops can be slow to record,
and retained containers can increase memory use. Shallow fingerprints can miss
opaque child changes, and replay reads snapshots without re-executing external input.
