import { randomBytes } from "node:crypto";
import * as vscode from "vscode";

export function activate(context: vscode.ExtensionContext): void {
    const panels = new Map<string, vscode.WebviewPanel>();
    context.subscriptions.push(
        vscode.debug.registerDebugAdapterDescriptorFactory("rewind", {
            createDebugAdapterDescriptor(session) {
                const cwd = session.configuration.cwd ?? session.workspaceFolder?.uri.fsPath;
                const command = session.configuration.rewindCommand;
                return typeof command === "string"
                    ? new vscode.DebugAdapterExecutable(command, ["dap"], { cwd })
                    : new vscode.DebugAdapterExecutable("uv", ["run", "rewind", "dap"], { cwd });
            },
        }),
        vscode.commands.registerCommand("rewind.openTrace", async () => {
            const paths = await vscode.window.showOpenDialog({
                openLabel: "Open Trace",
                filters: { "SQLite traces": ["db", "sqlite", "sqlite3"] },
            });
            if (paths?.length) {
                const folder = vscode.workspace.getWorkspaceFolder(paths[0])
                    ?? vscode.workspace.workspaceFolders?.[0];
                await vscode.debug.startDebugging(folder, {
                    type: "rewind", request: "launch", name: "Rewind trace", trace: paths[0].fsPath,
                });
            }
        }),
        vscode.commands.registerCommand("rewind.showTimeline", () => {
            const session = vscode.debug.activeDebugSession;
            if (session?.type !== "rewind") {
                void vscode.window.showErrorMessage("Start a Rewind debug session to open its timeline.");
                return;
            }
            const existing = panels.get(session.id);
            if (existing) {
                existing.reveal(vscode.ViewColumn.Beside);
                return;
            }
            const media = vscode.Uri.joinPath(context.extensionUri, "media");
            const panel = vscode.window.createWebviewPanel(
                "rewind.timeline", "Rewind Timeline", vscode.ViewColumn.Beside,
                { enableScripts: true, localResourceRoots: [media], retainContextWhenHidden: true },
            );
            panels.set(session.id, panel);
            const messages = panel.webview.onDidReceiveMessage(async (message: PanelRequest) => {
                try {
                    const body: unknown = await request(session, message);
                    await panel.webview.postMessage({ type: message.type, id: message.id, body });
                } catch (error) {
                    await panel.webview.postMessage({
                        type: "error", id: message.id,
                        body: error instanceof Error ? error.message : String(error),
                    });
                }
            });
            panel.onDidDispose(() => {
                panels.delete(session.id);
                messages.dispose();
            });
            panel.webview.html = html(panel.webview.asWebviewUri(vscode.Uri.joinPath(media, "panel.js")));
        }),
        vscode.debug.onDidReceiveDebugSessionCustomEvent(({ session, event, body }) => {
            if (event === "rewind/position") {
                void panels.get(session.id)?.webview.postMessage({ type: "position", body });
            }
        }),
        vscode.debug.onDidTerminateDebugSession(session => {
            void panels.get(session.id)?.webview.postMessage({ type: "ended" });
        }),
    );
}

type PanelRequest =
    | { type: "position"; id: number }
    | { type: "timeline"; id: number; expression: string; frameId: number; startStep: number; endStep: number }
    | { type: "why"; id: number; expression: string }
    | { type: "goto"; id: number; step: number };

function request(session: vscode.DebugSession, message: PanelRequest): Thenable<unknown> {
    switch (message.type) {
        case "position":
            return session.customRequest("rewind/position");
        case "timeline": {
            const { expression, frameId, startStep, endStep } = message;
            return session.customRequest("rewind/timeline", { expression, frameId, startStep, endStep });
        }
        case "why": {
            const { expression } = message;
            // The adapter can advance before its position event reaches the panel.
            return session.customRequest("rewind/why", { expression, serialized: true });
        }
        case "goto":
            return session.customRequest("goto", { threadId: 1, targetId: message.step });
    }
}

function html(script: vscode.Uri): string {
    const nonce = randomBytes(16).toString("hex");
    return `<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy"
      content="default-src 'none'; script-src 'nonce-${nonce}'; style-src 'nonce-${nonce}'">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Rewind Timeline</title>
<style nonce="${nonce}">
:root { color-scheme: light dark; }
body {
    padding: 12px;
    background: var(--vscode-editor-background);
    color: var(--vscode-editor-foreground);
}
form, nav { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
input, button { font: inherit; padding: 4px 8px; border-radius: 2px; }
input {
    border: 1px solid var(--vscode-input-border, transparent);
    background: var(--vscode-input-background);
    color: var(--vscode-input-foreground);
}
button {
    border: 1px solid var(--vscode-button-border, transparent);
    background: var(--vscode-button-secondaryBackground);
    color: var(--vscode-button-secondaryForeground);
    cursor: pointer;
}
button:hover:enabled { background: var(--vscode-button-secondaryHoverBackground); }
button:disabled { color: var(--vscode-disabledForeground); cursor: default; }
input:focus-visible, button:focus-visible { outline: 1px solid var(--vscode-focusBorder); }
button[type="submit"] {
    background: var(--vscode-button-background);
    color: var(--vscode-button-foreground);
}
button[type="submit"]:hover:enabled { background: var(--vscode-button-hoverBackground); }
ol, ul { padding-inline-start: 20px; }
li { padding-block: 4px; overflow-wrap: anywhere; }
#runs li { border-block-end: 1px solid var(--vscode-widget-border, transparent); }
li > span { margin-inline-start: 8px; }
#tree, #tree ul { list-style: none; }
#tree { padding-inline-start: 0; }
.why-label { display: inline-block; padding: 4px 8px; }
.why-producer {
    border-inline-start: 3px solid var(--vscode-focusBorder);
    background: var(--vscode-editor-selectionBackground);
    font-weight: 600;
}
#tree button { margin-inline-start: 8px; }
#tree summary { cursor: pointer; }
.child-count { margin-inline-start: 8px; color: var(--vscode-descriptionForeground); }
details[open] > summary > .child-count { display: none; }
#position, .not-running, .not-running button { color: var(--vscode-descriptionForeground); }
</style>
</head>
<body>
<form>
    <label for="expression">Variable or path</label>
    <input id="expression" value="total" required>
    <button type="submit">Show timeline</button>
    <button type="button" id="explain">Why this value?</button>
</form>
<p id="position"></p>
<p id="status" role="status"></p>
<section id="timeline" hidden>
    <h2>Timeline</h2>
    <nav aria-label="Timeline pages">
        <button type="button" id="previous">Previous steps</button>
        <button type="button" id="next">Next steps</button>
        <label for="jump">Jump to step</label>
        <input type="number" id="jump" min="1">
        <button type="button" id="go">Go</button>
    </nav>
    <ol id="runs"></ol>
</section>
<section id="why" hidden>
    <h2>Why this value?</h2>
    <label><input id="full-tree" type="checkbox"> Show full tree</label>
    <ul id="tree"></ul>
</section>
<script nonce="${nonce}" src="${script}"></script>
</body>
</html>`;
}
