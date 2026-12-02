const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const { test } = require("node:test");
const { runInNewContext } = require("node:vm");
const ts = require("typescript");

const read = path => readFileSync(join(__dirname, "..", path), "utf8");

const element = tag => ({
    tag, events: {}, attributes: {}, style: {}, classes: new Set(), children: [],
    addEventListener(type, listener) { this.events[type] = listener; },
    setAttribute(name, value) { this.attributes[name] = value; },
    append(...children) { this.children.push(...children); },
    replaceChildren(...children) { this.children = children; },
    focus() {},
    get classList() { return { add: name => this.classes.add(name), remove: name => this.classes.delete(name) }; },
});

function runPanel(postMessage) {
    const elements = new Map();
    const form = element("form");
    const window = element("window");
    const byId = id => {
        if (!elements.has(id)) elements.set(id, element(id));
        return elements.get(id);
    };
    runInNewContext(read("media/panel.js"), {
        acquireVsCodeApi: () => ({ postMessage }),
        document: { getElementById: byId, querySelector: () => form,
            createElement: element, createElementNS: (_, tag) => element(tag) },
        window,
    });
    return { byId, form, receive: data => window.events.message({ data }) };
}

const descendants = node => [node, ...node.children.flatMap(descendants)];
const text = node => descendants(node).map(item => item.textContent ?? "").join(" ");
const withClass = (node, name) => descendants(node).filter(item => item.classes.has(name));
const node = (expression, source, line, children = [], extra = {}) => ({
    expression, source, line, step: line, filename: "demo.py", kind: "write", children,
    value: { value: { repr: "-1" } }, ...extra,
});
const literal = () => node("-1", "self.leapdays = -1", 10, [], { kind: "input", status: "literal" });
const cause = () => node("self.leapdays", "self.leapdays = -1", 10, [literal()], { literal_count: 1 });
const recordedTree = children => node("days", "days += self.leapdays", 30, children, {
    observed_step: 34, observed_frame: 3,
});

function show(tree, runs) {
    const messages = [];
    const panel = runPanel(message => messages.push(message));
    const { byId, form, receive } = panel;
    receive({ type: "position", id: messages.at(-1).id,
        body: { step: 34, frameId: 3, firstStep: 1, lastStep: 1020 } });
    byId("expression").value = "days";
    form.events.submit({ preventDefault() {} });
    receive({ type: "why", id: messages.at(-1).id, body: { tree: JSON.stringify(tree) } });
    assert.equal(messages.at(-1).type, "timeline");
    receive({ type: "timeline", id: messages.at(-1).id, body: { runs } });
    return { ...panel, messages };
}

test("the inspector expands dependencies and jumps from source locations", () => {
    const boundary = node("date", "def offset(date):", 39, [], {
        kind: "input", status: "recording_boundary", reason: "No direct recorded caller for this frame",
    });
    const { byId, messages } = show(recordedTree([cause(), boundary]), [[9, 500, "-1"]]);
    const tree = byId("tree");
    assert.equal(tree.children.length, 3);
    const [root, input] = tree.children;
    assert.deepEqual(Array.from(root.children, cell => text(cell).trim()), ["days", "-1", "demo.py:30"]);
    assert.ok(root.classes.has("selected"));
    assert.equal(byId("source").textContent, "days += self.leapdays");
    assert.equal(withClass(input, "source-link")[0].title, "demo.py:10 · Step 10");

    withClass(input, "expression-label")[0].events.click();
    assert.equal(byId("source").textContent, "self.leapdays = -1");
    assert.equal(messages.at(-1).type, "timeline");

    withClass(input, "disclosure")[0].events.click({ stopPropagation() {} });
    assert.equal(tree.children.length, 4);
    assert.equal(withClass(tree.children[1], "disclosure")[0].attributes["aria-expanded"], "true");
    withClass(tree.children[1], "source-link")[0].events.click();
    assert.equal(messages.at(-1).type, "goto");
    assert.equal(messages.at(-1).step, 10);
    assert.deepEqual({ ...messages.at(-1).location }, {
        filename: "demo.py", line: 10, note: "self.leapdays = -1 set here", rootCause: false,
    });

    withClass(tree.children[2], "expression-label")[0].events.click();
    withClass(tree.children[1], "disclosure")[0].events.click({ stopPropagation() {} });
    assert.equal(tree.children.length, 3);
    assert.ok(tree.children[1].classes.has("selected"));
    withClass(tree.children[2], "expression-label")[0].events.click();
    assert.equal(byId("source-note").textContent, "Called from outside recording");
    assert.doesNotMatch(text(tree), /root cause|top candidate/i);
});

test("the timeline trims inactive ends and can display the full recording by page", () => {
    const { byId, messages } = show(recordedTree([cause()]), [
        [1, 6, null], [7, 30, "0"], [31, 33, null], [34, 50, "-1"], [51, 500, null],
    ]);
    const plot = byId("plot");
    assert.match(plot.children[0].children[0].attributes.d, /^M.*M/);
    assert.equal(withClass(plot, "gap").length, 1);
    assert.equal(byId("timeline-value").textContent, "Steps 7–50");
    assert.equal(byId("timeline-start").textContent, "0");
    assert.equal(byId("timeline-end").textContent, "-1");
    const [first, second] = withClass(plot, "marker");
    assert.equal(first.style.left, "0%");
    second.events.click();
    assert.equal(messages.at(-1).step, 34);

    byId("full-recording").checked = true;
    byId("full-recording").events.change();
    assert.equal(withClass(plot, "gap").length, 3);
    assert.equal(byId("timeline-value").textContent, "Steps 1–500");
    const [gap] = withClass(plot, "gap");
    gap.events.pointerenter();
    assert.match(byId("timeline-value").textContent, /Steps 1–6 · not running/);
    byId("next").events.click();
    assert.equal(messages.at(-1).startStep, 501);
});

test("categorical values remain clickable and an inactive page has no change markers", () => {
    const { byId, messages, receive } = show(recordedTree([]), [[1, 20, "'open'"], [21, 500, "'closed'"]]);
    const plot = byId("plot");
    assert.equal(plot.children[0].children.length, 0);
    const segments = withClass(plot, "segment");
    assert.equal(segments.length, 2);
    segments[1].events.click();
    assert.equal(messages.at(-1).step, 21);
    assert.match(segments[1].attributes["aria-label"], /'closed'/);
    assert.equal(byId("timeline-start").textContent, "'open'");
    assert.equal(byId("timeline-end").textContent, "'closed'");

    byId("next").events.click();
    receive({ type: "timeline", id: messages.at(-1).id, body: { runs: [[501, 1000, null]] } });
    assert.equal(withClass(plot, "marker").length, 0);
    assert.equal(byId("timeline-value").textContent, "No value in this range");
});

test("the context command uses the selected variable and clears the previous decoration", async () => {
    const commands = new Map();
    const requests = [];
    let message;
    let onPosition;
    let disposed = false;
    const editor = { selection: { isEmpty: false }, document: { getText: () => "days", lineAt: () => ({ range: {} }) },
        setDecorations(_, notes) { assert.match(notes[0].renderOptions.after.contentText, /set here/); } };
    const vscode = {
        commands: { registerCommand: (name, handler) => commands.set(name, handler) },
        debug: {
            registerDebugAdapterDescriptorFactory() {},
            onDidReceiveDebugSessionCustomEvent(handler) { onPosition = handler; },
            onDidTerminateDebugSession() {},
            activeDebugSession: {
                id: "debug", type: "rewind",
                customRequest(command, args) {
                    requests.push([command, args]);
                    if (command === "rewind/position") return { step: 34, frameId: 3 };
                },
            },
        },
        Uri: { joinPath: join, file: String, parse: String },
        ViewColumn: { Beside: -2, One: 1 },
        ColorThemeKind: { Light: 1, Dark: 2, HighContrast: 3, HighContrastLight: 4 },
        ThemeColor: class {},
        workspace: { openTextDocument: () => editor.document },
        window: {
            activeTextEditor: editor, visibleTextEditors: [editor], activeColorTheme: { kind: 2 },
            createWebviewPanel: () => panel,
            onDidChangeActiveColorTheme() {},
            showTextDocument: () => editor,
            createTextEditorDecorationType: () => ({ dispose() { disposed = true; } }),
        },
    };
    const posted = [];
    const panel = {
        reveal() {}, onDidDispose() {},
        webview: {
            asWebviewUri: path => path,
            onDidReceiveMessage(listener) { message = listener; return { dispose() {} }; },
            postMessage(data) { posted.push(data); },
        },
    };
    const exports = {};
    const { outputText } = ts.transpileModule(read("src/extension.ts"), {
        compilerOptions: { module: ts.ModuleKind.CommonJS },
    });
    runInNewContext(outputText, { exports, Buffer, require: name => name === "vscode" ? vscode : require(name) });
    exports.activate({ extensionUri: "extension", subscriptions: [] });
    const why = commands.get("rewind.whyValue");
    why({ variable: { evaluateName: "result[0]" }, container: { variablesReference: 27 } });
    assert.match(panel.webview.html, /<th scope="col">Recorded value<\/th>/);
    assert.match(panel.webview.html, /<tbody id="tree"><\/tbody>/);
    assert.match(panel.webview.html, /<input type="checkbox" id="full-recording">/);
    assert.doesNotMatch(panel.webview.html, /Causal chain|Root cause|Show details/);
    await message({ type: "position", id: 1 });
    assert.deepEqual({ ...posted.at(-1).body }, { expression: "result[0]", variablesReference: 27 });
    await message({ type: "why", id: 2, ...posted.at(-1).body });
    assert.equal(requests.at(-1)[0], "rewind/why");
    assert.deepEqual({ ...requests.at(-1)[1] }, { expression: "result[0]", variablesReference: 27, serialized: true });
    why();
    assert.equal(posted.at(-1).body.expression, "days");
    await message({ type: "goto", step: 10, id: 3, location: { filename: "demo.py", line: 10, note: "days = -1 set here" } });
    assert.equal(requests.at(-1)[0], "goto");
    onPosition({ session: vscode.debug.activeDebugSession, event: "rewind/position", body: { step: 10 } });
    assert.equal(disposed, false);
    onPosition({ session: vscode.debug.activeDebugSession, event: "rewind/position", body: { step: 11 } });
    assert.equal(disposed, true);
});
