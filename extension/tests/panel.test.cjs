const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const { test } = require("node:test");
const { runInNewContext } = require("node:vm");
const ts = require("typescript");

const read = path => readFileSync(join(__dirname, "..", path), "utf8");

function element(tagName) {
    return {
        tagName,
        events: {},
        classes: new Set(),
        children: [],
        addEventListener(type, listener) { this.events[type] = listener; },
        append(...children) { this.children.push(...children); },
        replaceChildren(...children) { this.children = children; },
    };
}

function runPanel(postMessage, window) {
    const elements = new Map();
    const form = element();
    const byId = id => {
        if (!elements.has(id)) {
            elements.set(id, element());
        }
        return elements.get(id);
    };
    byId("expression").value = "total";
    runInNewContext(read("media/panel.js"), {
        acquireVsCodeApi: () => ({ postMessage }),
        document: {
            getElementById: byId, querySelector: () => form,
            createElement(tagName) {
                const node = element(tagName);
                node.classList = { add: name => node.classes.add(name) };
                return node;
            },
        },
        window,
    });
    return { byId, form };
}

test("why uses the edited input and the adapter's current stop", async () => {
    const commands = new Map();
    const requests = [];
    const window = element();
    let step = 11;
    let receive;
    let delivery;
    const vscode = {
        commands: { registerCommand: (name, handler) => commands.set(name, handler) },
        debug: {
            registerDebugAdapterDescriptorFactory() {},
            onDidReceiveDebugSessionCustomEvent() {},
            onDidTerminateDebugSession() {},
            activeDebugSession: {
                id: "test", type: "rewind",
                customRequest(command, args) {
                    requests.push([command, args]);
                    if (command === "rewind/position") {
                        return { step, frameId: 3, firstStep: 1, lastStep: 25 };
                    }
                    if (command === "rewind/timeline") {
                        return { runs: [[1, 6, null], [7, 19, "0"], [20, 25, null]] };
                    }
                    return { tree: JSON.stringify({ expression: args.expression, step, children: [] }) };
                },
            },
        },
        Uri: { joinPath: join },
        ViewColumn: { Beside: -2 },
        window: {
            createWebviewPanel: () => panel,
        },
    };
    const panel = {
        onDidDispose() {},
        webview: {
            asWebviewUri: path => path,
            onDidReceiveMessage(listener) { receive = listener; return { dispose() {} }; },
            postMessage(data) { window.events.message({ data }); },
        },
    };
    const exports = {};
    const { outputText } = ts.transpileModule(read("src/extension.ts"), {
        compilerOptions: { module: ts.ModuleKind.CommonJS },
    });
    runInNewContext(outputText, { exports, require: name => name === "vscode" ? vscode : require(name) });
    exports.activate({ extensionUri: "extension", subscriptions: [] });
    commands.get("rewind.showTimeline")();
    assert.match(panel.webview.html, /<button type="button" id="explain">/);

    const { byId, form } = runPanel(message => { delivery = receive(message); }, window);
    await delivery;
    form.events.submit({ preventDefault() {} });
    await delivery;
    const [unbound, bound, after] = byId("runs").children;
    assert.equal(unbound.children[0].textContent, "Steps 1–6");
    assert.equal(unbound.children[1].textContent, "not running");
    assert.ok(unbound.classes.has("not-running"));
    assert.equal(bound.children[1].textContent, "0");
    assert.ok(after.classes.has("not-running"));

    byId("expression").value = " units ";
    step = 17;
    byId("explain").events.click();
    await delivery;
    const [command, args] = requests.at(-1);
    assert.equal(command, "rewind/why");
    assert.deepEqual({ ...args }, { expression: "units", serialized: true });
    const [label, jump] = byId("tree").children[0].children;
    assert.equal(label.textContent, "units");
    assert.equal(jump.textContent, "Step 17");
});

test("invoice defaults to key steps with two levels open and a highlighted writer", () => {
    const window = element();
    let request;
    const { byId } = runPanel(message => { request = message; }, window);
    const node = (expression, kind, children = [], fields = {}) =>
        ({ expression, kind, children, step: 40, ...fields });
    const accounts = node("accounts", "write", [
        node("'studio'", "input", [], { status: "literal" }),
        ...["'annual', 3, 1200", "'monthly', 1, 500", "'monthly', 2, 250"].map(args =>
            node(`Item(${args})`, "call",
                args.split(", ").map(arg => node(arg, "input", [], { status: "literal" })),
                { status: "constructor", literal_count: 3 })
        ),
    ]);
    const values = node("accounts.values()", "input", [accounts]);
    const loop = node("items", "input", [values], { source: "for items in accounts.values():" });
    const tree = node("units", "write", [loop], { source: "units = item.quantity" });
    byId("expression").value = "units";
    byId("explain").events.click();
    const show = () => window.events.message({
        data: { type: "why", id: request.id, body: { tree: JSON.stringify(tree) } },
    });
    show();

    const [root] = byId("tree").children[0].children;
    assert.ok(root.open);
    assert.ok(root.children[0].children[0].classes.has("why-producer"));
    const [accountsBranch] = root.children[1].children[0].children;
    assert.equal(accountsBranch.open, false);
    assert.equal(accountsBranch.children.length, 1);
    const [accountsLabel, , count] = accountsBranch.children[0].children;
    assert.equal(accountsLabel.textContent, "accounts");
    assert.equal(count.textContent, "3 children");
    const countRows = element => Number(element.tagName === "li")
        + element.children.reduce((count, child) => count + countRows(child), 0);
    assert.equal(countRows(byId("tree")), 2);

    accountsBranch.open = true;
    accountsBranch.events.toggle();
    const annual = accountsBranch.children[1].children[0];
    assert.equal(annual.children[0].textContent, "Item('annual', 3, 1200) · 3 literals · constructor");
    assert.equal(annual.children.length, 2);

    byId("full-tree").checked = true;
    byId("full-tree").events.change();
    const [fullRoot] = byId("tree").children[0].children;
    const [loopBranch] = fullRoot.children[1].children[0].children;
    assert.match(loopBranch.children[0].children[0].textContent, /for items in accounts\.values\(\)/);
    loopBranch.open = true;
    loopBranch.events.toggle();
    const [valuesBranch] = loopBranch.children[1].children[0].children;
    assert.equal(valuesBranch.children[0].children[0].textContent, "accounts.values()");

    tree.source = "units = item.quantity - 1";
    show();
    const [changedRoot] = byId("tree").children[0].children;
    const [changedLabel] = changedRoot.children[0].children;
    assert.ok(changedLabel.classes.has("why-producer"));
    assert.match(changedLabel.textContent, /units = item\.quantity - 1/);
});
