import { randomBytes } from "node:crypto";
import * as vscode from "vscode";

export function activate(context: vscode.ExtensionContext): void {
    const panels = new Map<string, Panel>();
    let selected: {
        sessionId: string; step: number; arrived?: boolean;
        editor?: vscode.TextEditor; range?: vscode.Range; note?: string; rootCause?: boolean;
    } | undefined;
    let decoration: vscode.TextEditorDecorationType | undefined;

    function clearSelection() {
        decoration?.dispose();
        decoration = undefined;
        selected = undefined;
    }

    function decorate() {
        decoration?.dispose();
        if (!selected?.editor || !selected.range || !selected.note) {
            return;
        }
        const kind = vscode.window.activeColorTheme.kind;
        // Gutter icons are separate images and cannot read the webview's theme variables.
        const warning = kind === vscode.ColorThemeKind.Light ? "#bf8803"
            : kind === vscode.ColorThemeKind.HighContrastLight ? "#895503"
            : kind === vscode.ColorThemeKind.HighContrast ? "#ffd370" : "#cca700";
        const focus = kind === vscode.ColorThemeKind.HighContrast ? "#f38518" : "#007fd4";
        const shape = selected.rootCause ? "M8 0 16 8 8 16 0 8Z" : "M2 2 14 8 2 14Z";
        const color = selected.rootCause ? warning : focus;
        const icon = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16"><path fill="${color}" d="${shape}"/></svg>`;
        decoration = vscode.window.createTextEditorDecorationType({
            gutterIconPath: vscode.Uri.parse(`data:image/svg+xml;base64,${Buffer.from(icon).toString("base64")}`),
            gutterIconSize: "contain",
            after: {
                color: new vscode.ThemeColor(selected.rootCause ? "editorWarning.foreground" : "focusBorder"),
                margin: "0 0 0 1.5em",
            },
        });
        selected.editor.setDecorations(decoration, [{
            range: selected.range,
            renderOptions: { after: { contentText: selected.note } },
        }]);
    }

    async function jump(session: vscode.DebugSession, message: Extract<PanelRequest, { type: "goto" }>) {
        clearSelection();
        const { step, location } = message;
        const selection: NonNullable<typeof selected> = { sessionId: session.id, step };
        if (location) {
            selected = selection;
        }
        try {
            await session.customRequest("goto", { threadId: 1, targetId: step });
            if (!location || selected !== selection) {
                return;
            }
            selection.arrived = true;
            const document = await vscode.workspace.openTextDocument(vscode.Uri.file(location.filename));
            if (selected !== selection) {
                return;
            }
            const range = document.lineAt(location.line - 1).range;
            const editor = await vscode.window.showTextDocument(document, {
                viewColumn: vscode.window.visibleTextEditors.find(item => item.document === document)?.viewColumn
                    ?? vscode.ViewColumn.One,
                preserveFocus: true,
                selection: range,
            });
            if (selected === selection) {
                Object.assign(selection, { editor, range, note: location.note, rootCause: location.rootCause });
                decorate();
            }
        } catch (error) {
            if (selected === selection) {
                clearSelection();
            }
            throw error;
        }
    }

    function openPanel(selection?: ValueSelection) {
        const session = vscode.debug.activeDebugSession;
        if (session?.type !== "rewind") {
            void vscode.window.showErrorMessage("Start a Rewind debug session first.");
            return;
        }
        const existing = panels.get(session.id);
        if (existing) {
            existing.view.reveal(vscode.ViewColumn.Beside);
            if (selection) {
                if (existing.ready) {
                    void existing.view.webview.postMessage({ type: "selection", body: selection });
                } else {
                    existing.selection = selection;
                }
            }
            return;
        }
        const media = vscode.Uri.joinPath(context.extensionUri, "media");
        const view = vscode.window.createWebviewPanel(
            "rewind.timeline", "Rewind: Why this value?", vscode.ViewColumn.Beside,
            { enableScripts: true, localResourceRoots: [media], retainContextWhenHidden: true },
        );
        const panel: Panel = { view, selection, ready: false };
        panels.set(session.id, panel);
        const messages = view.webview.onDidReceiveMessage(async (message: PanelRequest) => {
            try {
                let body: unknown;
                switch (message.type) {
                    case "position":
                        body = await session.customRequest("rewind/position");
                        break;
                    case "timeline": {
                        const { expression, frameId, startStep, endStep } = message;
                        body = await session.customRequest("rewind/timeline", { expression, frameId, startStep, endStep });
                        break;
                    }
                    case "why": {
                        clearSelection();
                        const { expression, variablesReference } = message;
                        body = await session.customRequest("rewind/why", {
                            expression, ...(variablesReference ? { variablesReference } : {}), serialized: true,
                        });
                        break;
                    }
                    case "goto":
                        await jump(session, message);
                        break;
                }
                await view.webview.postMessage({ type: message.type, id: message.id, body });
                if (message.type === "position") {
                    panel.ready = true;
                    if (panel.selection) {
                        void view.webview.postMessage({ type: "selection", body: panel.selection });
                        panel.selection = undefined;
                    }
                }
            } catch (error) {
                await view.webview.postMessage({
                    type: "error", id: message.id,
                    body: error instanceof Error ? error.message : String(error),
                });
            }
        });
        view.onDidDispose(() => {
            panels.delete(session.id);
            messages.dispose();
            if (selected?.sessionId === session.id) {
                clearSelection();
            }
        });
        view.webview.html = html(view.webview.asWebviewUri(vscode.Uri.joinPath(media, "panel.js")));
    }

    context.subscriptions.push(
        { dispose: clearSelection },
        vscode.window.onDidChangeActiveColorTheme(decorate),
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
        vscode.commands.registerCommand("rewind.showTimeline", () => openPanel()),
        vscode.commands.registerCommand("rewind.whyValue", (context?: VariableContext) => {
            if (context?.variable) {
                const expression = context.variable.evaluateName;
                if (expression) {
                    openPanel({ expression, variablesReference: context.container?.variablesReference });
                }
                return;
            }
            const editor = vscode.window.activeTextEditor;
            const range = editor?.selection.isEmpty
                ? editor.document.getWordRangeAtPosition(editor.selection.active) : editor?.selection;
            const expression = range && editor?.document.getText(range).trim();
            if (expression) {
                openPanel({ expression });
            } else {
                void vscode.window.showInformationMessage("Select a variable or path in the editor.");
            }
        }),
        vscode.debug.onDidReceiveDebugSessionCustomEvent(({ session, event, body }) => {
            if (event === "rewind/position") {
                if (selected?.sessionId === session.id) {
                    if (selected.step === body.step) {
                        selected.arrived = true;
                    } else if (selected.arrived) {
                        clearSelection();
                    }
                }
                void panels.get(session.id)?.view.webview.postMessage({ type: "position", body });
            }
        }),
        vscode.debug.onDidTerminateDebugSession(session => {
            if (selected?.sessionId === session.id) {
                clearSelection();
            }
            void panels.get(session.id)?.view.webview.postMessage({ type: "ended" });
        }),
    );
}

type ValueSelection = { expression: string; variablesReference?: number };
type VariableContext = { variable?: { evaluateName?: string }; container?: { variablesReference?: number } };
type Panel = { view: vscode.WebviewPanel; ready: boolean; selection?: ValueSelection };
type PanelRequest =
    | { type: "position"; id: number }
    | { type: "timeline"; id: number; expression: string; frameId: number; startStep: number; endStep: number }
    | ({ type: "why"; id: number } & ValueSelection)
    | { type: "goto"; id: number; step: number; location?: {
        filename: string; line: number; note: string; rootCause: boolean;
    } };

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
:root {
    color-scheme: light dark;
    --surface: var(--vscode-sideBar-background, var(--vscode-editor-background, #1e1e1e));
    --ink: var(--vscode-sideBar-foreground, var(--vscode-editor-foreground, #d4d4d4));
    --muted: var(--vscode-descriptionForeground, #a6a6a6);
    --divider: var(--vscode-contrastBorder, var(--vscode-panel-border, #808080));
    --focus: var(--vscode-focusBorder, #007fd4);
    --input: var(--vscode-input-background, #3c3c3c);
    --input-ink: var(--vscode-input-foreground, #cccccc);
    --input-border: var(--vscode-input-border, #808080);
    --control: var(--vscode-button-secondaryBackground, #3a3d41);
    --control-ink: var(--vscode-button-secondaryForeground, #ffffff);
    --hover: var(--vscode-list-hoverBackground, #2a2d2e);
    --hover-ink: var(--vscode-list-hoverForeground, var(--ink));
    --selected: var(--vscode-list-activeSelectionBackground, #094771);
    --selected-ink: var(--vscode-list-activeSelectionForeground, #ffffff);
    --link: var(--vscode-textLink-foreground, #3794ff);
    --gap: color-mix(in srgb, var(--surface) 90%, var(--ink));
    --segment: color-mix(in srgb, var(--surface) 76%, var(--muted));
    --alternate: color-mix(in srgb, var(--surface) 62%, var(--muted));
}
body {
    margin: 0;
    background: var(--surface);
    color: var(--ink);
    font: var(--vscode-font-size, 13px)/1.4 var(--vscode-font-family, sans-serif);
}
code { font: inherit; font-family: var(--vscode-editor-font-family, monospace); }
form, nav, .toolbar {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 4px 8px;
}
.toolbar, #position, #status { padding: 4px 8px; }
form { flex: 1; min-width: 0; }
#expression { flex: 1 1 88px; min-width: 0; }
input, button { font: inherit; color: inherit; }
button { background: none; border: 0; padding: 2px 6px; cursor: pointer; }
button:disabled { cursor: default; opacity: .65; }
input:not([type="checkbox"]) {
    box-sizing: border-box;
    min-height: 24px;
    padding: 2px 4px;
    background: var(--input);
    color: var(--input-ink);
    border: 1px solid var(--input-border);
    border-radius: 2px;
}
input[type="checkbox"] { margin: 0 4px 0 0; vertical-align: middle; }
.control {
    min-height: 24px;
    border-radius: 2px;
    border-inline-start: 1px solid var(--vscode-contrastBorder, transparent);
    background: var(--control);
    color: var(--control-ink);
}
:focus-visible { outline: 1px solid var(--focus); outline-offset: -1px; }
p { margin: 0; }
#position, #status, #source-note, #timeline-value { color: var(--muted); }
#status:empty { display: none; }
table {
    width: 100%;
    table-layout: fixed;
    border-collapse: collapse;
    text-align: start;
}
.tree-scroll { max-height: min(54vh, 360px); overflow: auto; }
.expression-column { width: 42%; }
.value-column { width: 25%; }
th, td {
    height: 24px;
    box-sizing: border-box;
    text-align: start;
    padding: 0 8px;
}
th {
    position: sticky;
    top: 0;
    z-index: 1;
    background: var(--surface);
    color: var(--muted);
    font-weight: normal;
    border-block: 1px solid var(--divider);
    text-wrap: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
}
td > span, .source-link, .expression-label {
    display: block;
    max-width: 100%;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
}
tr:hover { background: var(--hover); color: var(--hover-ink); }
tr.selected { background: var(--selected); color: var(--selected-ink); }
.expression-cell { display: flex; align-items: center; overflow: hidden; }
.expression-label {
    min-width: 0;
    height: 24px;
    padding: 0 4px;
    text-align: start;
}
.disclosure, .disclosure-space { width: 14px; flex: 0 0 14px; }
.disclosure { height: 24px; padding: 0; }
.disclosure::before {
    content: "";
    display: block;
    margin: auto;
    width: 5px;
    height: 5px;
    border-block-start: 1px solid currentColor;
    border-inline-end: 1px solid currentColor;
    transform: rotate(45deg);
}
.disclosure[aria-expanded="true"]::before { transform: rotate(135deg); }
.source-link {
    padding: 0;
    height: 24px;
    text-align: start;
    color: var(--link);
}
tr.selected .source-link, tr.selected .unavailable { color: inherit; }
.source-link:hover { text-decoration: underline; }
.unavailable { color: var(--muted); }
#source-inspector, #timeline {
    padding: 4px 8px;
    border-block-start: 1px solid var(--divider);
}
#source-inspector h2, #timeline h2 {
    margin: 0;
    font: inherit;
    color: var(--muted);
}
#source {
    display: block;
    margin-block: 2px;
    white-space: pre-wrap;
    overflow-wrap: anywhere;
}
#source-note { overflow-wrap: anywhere; }
.timeline-heading { display: flex; justify-content: space-between; align-items: center; gap: 8px; }
#plot {
    position: relative;
    height: 32px;
    margin: 2px 8px;
    border-block-end: 1px solid var(--divider);
}
#plot svg, #plot button { position: absolute; }
#plot svg { inset: 0; width: 100%; height: 100%; pointer-events: none; }
#plot path { fill: none; stroke: var(--ink); stroke-width: 1; vector-effect: non-scaling-stroke; }
.segment, .gap { top: 40%; height: 25%; padding: 0; }
.segment { background: var(--segment); }
.segment.alternate { background: var(--alternate); }
.gap { background: var(--gap); }
.marker { width: 14px; height: 14px; padding: 0; transform: translate(-50%, -50%); }
.marker::before {
    content: "";
    position: absolute;
    inset: 5px;
    border-radius: 50%;
    background: var(--ink);
}
.marker:hover, .marker:focus-visible { z-index: 2; }
.timeline-values { display: flex; justify-content: space-between; gap: 8px; color: var(--muted); }
.timeline-values code { max-width: 48%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
#timeline-value { overflow-wrap: anywhere; }
#jump { width: 64px; }
nav { margin-block-start: 4px; }
</style>
</head>
<body>
<div class="toolbar">
    <form aria-label="Explain a value">
        <input id="expression" aria-label="Variable or path" placeholder="Variable or path" required>
        <button type="submit" id="explain" class="control">Why this value?</button>
        <button type="button" id="show-timeline" class="control">Show timeline</button>
    </form>
</div>
<p id="position"></p>
<p id="status" role="status"></p>
<section id="why" hidden aria-label="Value explanation">
    <div class="tree-scroll">
        <table aria-label="Recorded dependencies">
            <colgroup><col class="expression-column"><col class="value-column"><col></colgroup>
            <thead><tr><th scope="col">Expression</th><th scope="col">Recorded value</th><th scope="col">Source</th></tr></thead>
            <tbody id="tree"></tbody>
        </table>
    </div>
    <section id="source-inspector" aria-labelledby="source-heading">
        <h2 id="source-heading">Selected source</h2>
        <code id="source" aria-live="polite"></code>
        <p id="source-note" hidden></p>
    </section>
</section>
<section id="timeline" hidden>
    <div class="timeline-heading">
        <h2>Value over time</h2>
        <label><input type="checkbox" id="full-recording">Full recording</label>
    </div>
    <div id="plot" role="group"></div>
    <div class="timeline-values">
        <code id="timeline-start"></code>
        <code id="timeline-end"></code>
    </div>
    <p id="timeline-value"></p>
    <nav aria-label="Timeline pages">
        <button type="button" id="previous" class="control">Previous steps</button>
        <button type="button" id="next" class="control">Next steps</button>
        <label for="jump">Step</label>
        <input type="number" id="jump" min="1">
        <button type="button" id="go" class="control">Go</button>
    </nav>
</section>
<script nonce="${nonce}" src="${script}"></script>
</body>
</html>`;
}
