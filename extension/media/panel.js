const vscode = acquireVsCodeApi();
const element = id => document.getElementById(id);
const expressionInput = element("expression");
const status = element("status");
const pageSize = 500;
const svgNS = "http://www.w3.org/2000/svg";
const pending = new Map();
let position;
let page;
let runs;
let sequence = 0;
let explanation;
let selected;
const expanded = new Set();
let ended = false;

function request(type, fields = {}) {
    if (ended) {
        return;
    }
    const id = ++sequence;
    pending.set(type, id);
    vscode.postMessage({ type, id, ...fields });
}

function make(tag, text, style) {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    if (style) node.classList.add(style);
    return node;
}

function showPosition(current) {
    position = current;
    element("position").textContent = `Step ${current.step} of ${current.lastStep}`;
    element("jump").value = current.step;
    element("jump").min = current.firstStep;
    element("jump").max = current.lastStep;
}

function showPage(start) {
    page.startStep = Math.max(position.firstStep, start);
    page.endStep = Math.min(page.startStep + pageSize - 1, position.lastStep);
    request("timeline", page);
}

function startTimeline(expression, step, frameId) {
    runs = undefined;
    element("timeline").hidden = true;
    page = { expression, frameId };
    showPage(position.firstStep + Math.floor((step - position.firstStep) / pageSize) * pageSize);
}

function jump(step, node) {
    if (ended) return;
    status.textContent = "";
    const location = node?.filename && node.line > 0 ? {
        filename: node.filename, line: node.line, note: `${binding(node)} ${action(node)}`.slice(0, 100),
        rootCause: false,
    } : undefined;
    request("goto", { step, location });
}

function button(label, style, onClick) {
    const control = make("button", label, style);
    control.type = "button";
    control.disabled = ended;
    control.addEventListener("click", onClick);
    return control;
}

function valueText(node) {
    const raw = node.value?.value;
    const object = node.value?.objects?.[raw?.object_id];
    return raw?.repr ?? (object ? `${object.type} (${object.items.length} items)`
        : raw?.object_id !== undefined ? `Object ${raw.object_id}` : undefined);
}

function binding(node) {
    const value = valueText(node);
    return value === undefined ? node.expression : `${node.expression} = ${value}`;
}

function action(node) {
    if (node.kind === "call") return node.status === "constructor" ? "set here" : "computed here";
    if (node.kind === "write") return node.literal_count || /^(?:self\.|\w+\[)/.test(node.expression)
        ? "set here" : "computed here";
    return node.status === "recording_boundary" || /^(?:async )?def /.test(node.source ?? "")
        ? "passed in as argument" : "copied from";
}

function plainStatus(node) {
    switch (node.status) {
        case "recording_boundary": return "Called from outside recording";
        case "program_start": return "Present before recording";
        case "depth_limit": return "Depth limit reached";
        case "cycle": return "Input shown elsewhere";
        case "constructor": return "Constructor";
        case "literal": return "Literal";
        case "built-in": return "Built-in call";
        case "unresolved": return "Input not traced";
        default: return "";
    }
}

function select(node) {
    selected?.row.classList.remove("selected");
    selected?.label.setAttribute("aria-pressed", "false");
    selected = node;
    node.row.classList.add("selected");
    node.label.setAttribute("aria-pressed", "true");
    element("source").textContent = node.data.source ?? "Source unavailable";
    const detail = node.data.status === "unresolved" && node.data.reason
        ? node.data.reason
        : plainStatus(node.data) || (node.data.context_only ? "Calculation context" : "");
    element("source-note").textContent = detail;
    element("source-note").hidden = !detail;
}

function renderTree(focusNode) {
    const rows = [];
    const pending = [{ node: explanation, depth: 0 }];
    let disclosure;
    let selectedEntry;
    let firstEntry;
    let toggledEntry;
    while (pending.length) {
        const { node, depth } = pending.pop();
        const row = make("tr");
        const expression = make("td");
        const cell = make("div", undefined, "expression-cell");
        cell.style.paddingInlineStart = `min(${depth * 12}px, 45%)`;
        const label = button(node.expression, "expression-label", () => select(entry));
        label.title = node.expression;
        label.setAttribute("aria-pressed", "false");
        const entry = { data: node, row, label };
        if (node.children.length) {
            const open = expanded.has(node);
            const toggle = button(undefined, "disclosure", event => {
                event.stopPropagation();
                if (open) expanded.delete(node);
                else expanded.add(node);
                renderTree(node);
            });
            toggle.setAttribute("aria-expanded", String(open));
            toggle.setAttribute("aria-label", `${open ? "Collapse" : "Expand"} ${node.expression}`);
            cell.append(toggle);
            if (node === focusNode) disclosure = toggle;
            if (open) {
                for (let index = node.children.length - 1; index >= 0; index--) {
                    pending.push({ node: node.children[index], depth: depth + 1 });
                }
            }
        } else {
            cell.append(make("span", undefined, "disclosure-space"));
        }
        cell.append(label);
        expression.append(cell);

        const recorded = valueText(node);
        const value = make("td", undefined, "recorded");
        value.append(make("span", recorded ?? "—"));
        if (recorded !== undefined) value.title = recorded;
        const source = make("td");
        if (node.filename && node.line > 0) {
            const filename = node.filename.split(/[\\/]/).at(-1);
            const location = button(`${filename}:${node.line}`, "source-link", () => {
                select(entry);
                jump(node.step, node);
            });
            location.title = `${node.filename}:${node.line} · Step ${node.step}`;
            source.append(location);
        } else {
            source.append(make("span", "—", "unavailable"));
        }
        row.append(expression, value, source);
        row.addEventListener("click", event => {
            if (!event.target.closest("button")) select(entry);
        });
        rows.push(row);
        if (depth === 0) firstEntry = entry;
        if (node === focusNode) toggledEntry = entry;
        if (node === selected?.data) selectedEntry = entry;
    }
    element("tree").replaceChildren(...rows);
    select(selectedEntry ?? toggledEntry ?? firstEntry);
    disclosure?.focus();
}

function showWhy(tree) {
    explanation = tree;
    selected = undefined;
    expanded.clear();
    expanded.add(tree);
    renderTree();
    element("why").hidden = false;
    const step = tree.observed_step ?? position.step;
    const frame = tree.observed_frame ?? position.frameId;
    if (tree.expression !== "return") startTimeline(tree.expression, step, frame);
    else {
        runs = undefined;
        pending.delete("timeline");
        element("timeline").hidden = true;
    }
}

function numericValue(value) {
    return /^[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[-+]?\d+)?$/i.test(value) ? Number(value) : NaN;
}

function timelineLabel(first, last, value) {
    return `${first === last ? `Step ${first}` : `Steps ${first}–${last}`} · ${value ?? "not running"}`;
}

function showTimeline() {
    if (!runs || !page) return;
    const firstActive = runs.find(([, , value]) => value !== null);
    const lastActive = runs.findLast(([, , value]) => value !== null);
    const full = element("full-recording").checked;
    const startStep = full ? page.startStep : firstActive?.[0] ?? page.startStep;
    const endStep = full ? page.endStep : lastActive?.[1] ?? page.endStep;
    const visibleRuns = runs.filter(([first, last]) => first <= endStep && last >= startStep);
    const count = endStep - startStep + 1;
    const percent = step => 100 * (step - startStep) / count;
    const values = runs.filter(run => run[2] !== null).map(run => numericValue(run[2]));
    const numeric = values.length && values.every(Number.isFinite);
    const scale = Math.max(1, ...values.map(Math.abs));
    const min = Math.min(...values) / scale;
    const max = Math.max(...values) / scale;
    const y = value => max === min ? 24 : 41 - 34 * (value / scale - min) / (max - min);
    const graph = document.createElementNS(svgNS, "svg");
    graph.setAttribute("viewBox", "0 0 100 48");
    graph.setAttribute("preserveAspectRatio", "none");
    graph.setAttribute("aria-hidden", "true");
    const plot = element("plot");
    plot.replaceChildren(graph);
    const markers = [];
    let path = "";
    let prior;
    visibleRuns.forEach(([first, last, value], index) => {
        const begin = percent(first);
        const end = percent(last + 1);
        const label = timelineLabel(first, last, value);
        if (!numeric || value === null) {
            const segment = button(undefined, value === null ? "gap" : "segment", () => jump(first));
            segment.style.left = `${begin}%`;
            segment.style.width = `${end - begin}%`;
            if (value !== null && index % 2) segment.classList.add("alternate");
            segment.title = label;
            segment.setAttribute("aria-label", label);
            segment.addEventListener("focus", () => { element("timeline-value").textContent = label; });
            segment.addEventListener("pointerenter", () => { element("timeline-value").textContent = label; });
            plot.append(segment);
        }
        if (numeric && value !== null) {
            const height = y(numericValue(value));
            path += prior == null ? `M${begin},${height}H${end}` : `V${height}H${end}`;
            prior = height;
        } else {
            prior = undefined;
        }
        if (value !== null) markers.push({ step: first, label: `Value change · ${label}`,
            y: numeric ? y(numericValue(value)) : 24 });
    });
    if (path) {
        const series = document.createElementNS(svgNS, "path");
        series.setAttribute("d", path);
        graph.append(series);
    }
    for (const { step, label, y } of markers) {
        if (step < startStep || step > endStep) continue;
        const marker = button(undefined, "marker", () => jump(step));
        marker.style.left = `${percent(step)}%`;
        marker.style.top = `${y / 48 * 100}%`;
        marker.title = label;
        marker.setAttribute("aria-label", label);
        marker.addEventListener("focus", () => { element("timeline-value").textContent = label; });
        marker.addEventListener("pointerenter", () => { element("timeline-value").textContent = label; });
        plot.append(marker);
    }
    const first = visibleRuns[0];
    const last = visibleRuns.at(-1);
    for (const [id, run] of [["timeline-start", first], ["timeline-end", last]]) {
        const label = element(id);
        label.textContent = run ? run[2] ?? "Not running" : "";
        label.title = run ? timelineLabel(...run) : "";
    }
    element("timeline-value").textContent = firstActive ? `Steps ${startStep}–${endStep}` : "No value in this range";
    plot.setAttribute("aria-label", `${page.expression} over time`);
    element("timeline").hidden = false;
    element("previous").disabled = ended || page.startStep <= position.firstStep;
    element("next").disabled = ended || page.endStep >= position.lastStep;
}

function explain(selection = {}) {
    const expression = selection.expression ?? expressionInput.value.trim();
    if (!expression) {
        status.textContent = "Enter a variable or path.";
        expressionInput.focus();
        return;
    }
    status.textContent = "Tracing recorded inputs…";
    request("why", { expression, variablesReference: selection.variablesReference });
}

document.querySelector("form").addEventListener("submit", event => {
    event.preventDefault();
    explain();
});
element("show-timeline").addEventListener("click", () => {
    const expression = expressionInput.value.trim();
    if (position && expression) startTimeline(expression, position.step, position.frameId);
});
element("full-recording").addEventListener("change", showTimeline);
element("previous").addEventListener("click", () => showPage(page.startStep - pageSize));
element("next").addEventListener("click", () => showPage(page.endStep + 1));
element("go").addEventListener("click", () => {
    if (element("jump").checkValidity() && Number.isInteger(element("jump").valueAsNumber)) jump(element("jump").valueAsNumber);
});

window.addEventListener("message", ({ data: { type, id, body } }) => {
    if (type === "ended") {
        ended = true;
        pending.clear();
        status.textContent = "The Rewind session has ended.";
        for (const button of document.querySelectorAll("button")) button.disabled = true;
    } else if (!ended && type === "selection") {
        expressionInput.value = body.expression;
        explain(body);
    } else if (!ended && type === "position" && id === undefined) {
        showPosition(body);
        pending.delete("position");
    } else if (!ended && id !== undefined && [...pending.values()].includes(id)) {
        if (type === "position") showPosition(body);
        else if (type === "timeline") {
            runs = body.runs;
            showTimeline();
        } else if (type === "why") {
            status.textContent = "";
            showWhy(typeof body.tree === "string" ? JSON.parse(body.tree) : body.tree);
        } else if (type === "error") {
            status.textContent = body;
        }
    }
});

request("position");
