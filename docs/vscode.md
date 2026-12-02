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

Save this as `.vscode/launch.json` to make **Rewind: Record invoice** the first launch configuration. Select **Rewind: Replay invoice** to open an existing trace. If VS Code remembers a previous selection, choose **Rewind: Record invoice** in Run and Debug.

```json
{
  "version": "0.2.0",
  "configurations": [
    {
      "name": "Rewind: Record invoice",
      "type": "rewind",
      "request": "launch",
      "program": "${workspaceFolder}/examples/demo/invoice.py",
      "args": []
    },
    {
      "name": "Rewind: Replay invoice",
      "type": "rewind",
      "request": "launch",
      "trace": "${workspaceFolder}/invoice.db"
    }
  ]
}
```

Replay starts at the first recorded step. Set line or conditional breakpoints and use **Step Back** or **Reverse Continue** to move backward. Forward execution reaching the end closes the session. Set a breakpoint at the last line you want to inspect before continuing.

Run **Rewind: Show Timeline** and enter a local or path such as `item.quantity`. Choose **Show timeline** to load value ranges for the invocation at the current stop. Unbound steps are grouped as **not running**. Click a range to jump to its first step, or enter a specific step. **Why this value?** explains the input at the current debug step. Click a node’s step to jump there.

See the [invoice demo](../examples/demo/README.md) for a walkthrough.
