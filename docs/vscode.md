# Rewind in VS Code

From the repository root, install Rewind and build the extension.

```sh
uv sync
cd extension
npm ci
npm run build
cd ..
code --extensionDevelopmentPath="$PWD/extension" .
```

In the Extension Development Host, use **Rewind: Open Trace** to select a SQLite trace. The adapter runs `uv run rewind dap` in the workspace. Set `rewindCommand` to the path of an installed Rewind executable if the workspace does not provide Rewind through uv. Keep the recorded source files at their original paths to see them in the editor.

Record the [Click demo](../examples/real/click/README.md) from the workspace root.

```sh
uv run rewind record --include examples/real/click/click examples/real/click/demo_click.py -o trace.db
```

Open `trace.db` from the command palette or save this as `.vscode/launch.json`
and select **Rewind: Replay Click** in Run and Debug.

```json
{
  "version": "0.2.0",
  "configurations": [
    {
      "name": "Rewind: Replay Click",
      "type": "rewind",
      "request": "launch",
      "trace": "${workspaceFolder}/trace.db"
    }
  ]
}
```

Replay starts at the first recorded step. Set line or conditional breakpoints and use **Step Back** or **Reverse Continue** to move backward. Forward execution reaching the end closes the session. Set a breakpoint at the last line you want to inspect before continuing.

Select a name or path in the editor, or a row in Variables, and choose
**Rewind: Why is this value?** from the context menu. The panel shows the
recorded source and a short chain. Select a card to jump to its line and mark
it in the editor. Expand **Show details** to see the input tree.

The timeline shows the selected value across the recorded invocation.
Hover or focus a change marker to see its step and value. Select a marker to
jump there. Dashed gaps show steps where the value is unavailable.

For Click, break on `return text.strip()` at line 1261 in
`examples/real/click/click/core.py`. Continue, then explain `text`. The card
shows the return in `_make_default_short_help` that trimmed the summary.
For an explanation at a recorded Python return step, enter
`return` in the same field.

The [Packaging](../examples/real/packaging/README.md) and
[python-dateutil](../examples/real/dateutil/README.md) demos use the same workflow.
