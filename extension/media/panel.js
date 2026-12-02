const vscode = acquireVsCodeApi();
const element = id => document.getElementById(id);
const expressionInput = element("expression");
const status = element("status");
const pageSize = 500;
let position;
let page;
let sequence = 0;
let pending = 0;
let moved = false;
let explanation;

function request(type, fields = {}) {
    pending = ++sequence;
    status.textContent = "";
    vscode.postMessage({ type, id: pending, ...fields });
}

function showPosition(current) {
    position = current;
    element("position").textContent = `Step ${current.step} of ${current.lastStep} · Frame ${current.frameId}`;
    element("jump").value = current.step;
    element("jump").min = current.firstStep;
    element("jump").max = current.lastStep;
}

function showPage(start) {
    const startStep = Math.max(position.firstStep, start);
    page.startStep = startStep;
    page.endStep = Math.min(startStep + pageSize - 1, position.lastStep);
    request("timeline", page);
}

function jumpButton(label, step) {
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = label;
    button.addEventListener("click", () => request("goto", { step }));
    return button;
}

function showTimeline({ runs }) {
    element("timeline").hidden = false;
    element("previous").disabled = page.startStep <= position.firstStep;
    element("next").disabled = page.endStep >= position.lastStep;
    element("runs").replaceChildren(...runs.map(([first, last, value]) => {
        const row = document.createElement("li");
        const label = first === last ? `Step ${first}` : `Steps ${first}–${last}`;
        const text = document.createElement("span");
        text.textContent = value ?? "not running";
        if (value === null) {
            row.classList.add("not-running");
        }
        row.append(jumpButton(label, first), text);
        return row;
    }));
}

function whyChildren(node, full) {
    if (node.literal_count) {
        return [];
    }
    if (full) {
        return node.children;
    }
    const children = [];
    const pending = [...node.children].reverse();
    while (pending.length) {
        const child = pending.pop();
        if (child.kind === "write" || child.kind === "call") {
            children.push(child);
        } else {
            for (let index = child.children.length - 1; index >= 0; index--) {
                pending.push(child.children[index]);
            }
        }
    }
    return children;
}

function whyNode(node, full, producer, depth) {
    const row = document.createElement("li");
    const label = document.createElement("span");
    label.classList.add("why-label");
    if (node === producer) {
        label.classList.add("why-producer");
    }
    const value = node.value?.value;
    const object = node.value?.objects?.[value?.object_id];
    const repr = value?.repr ?? (object?.type === "dict" ? "{…}" : object?.type === "list" ? "[…]" :
        value?.object_id !== undefined ? `#${value.object_id}` : null);
    const binding = repr === null ? node.expression : `${node.expression} = ${repr}`;
    const count = node.literal_count;
    const literals = count ? `${count} ${count === 1 ? "literal" : "literals"}` : null;
    label.textContent = [binding, literals, node.source, node.status, node.reason].filter(Boolean).join(" · ");
    const jump = jumpButton(`Step ${node.step}`, node.step);
    const children = whyChildren(node, full);
    if (!children.length) {
        row.append(label, jump);
        return row;
    }
    const details = document.createElement("details");
    const summary = document.createElement("summary");
    const childCount = document.createElement("span");
    childCount.classList.add("child-count");
    childCount.textContent = `${children.length} ${children.length === 1 ? "child" : "children"}`;
    summary.append(label, jump, childCount);
    details.append(summary);
    const list = document.createElement("ul");
    let rendered = false;
    const expand = () => {
        if (details.open && !rendered) {
            rendered = true;
            list.replaceChildren(...children.map(child => whyNode(child, full, producer, depth + 1)));
            details.append(list);
        }
    };
    details.addEventListener("toggle", expand);
    details.open = depth === 0;
    expand();
    row.append(details);
    return row;
}

function showWhy() {
    const full = element("full-tree").checked;
    const pending = [explanation];
    let producer;
    for (const node of pending) {
        if (node.kind === "write") {
            producer = node;
            break;
        }
        pending.push(...whyChildren(node, false));
    }
    element("tree").replaceChildren(whyNode(explanation, full, producer, 0));
    element("why").hidden = false;
}

document.querySelector("form").addEventListener("submit", event => {
    event.preventDefault();
    const expression = expressionInput.value.trim();
    if (!position || !expression) {
        return;
    }
    page = { expression, frameId: position.frameId };
    showPage(position.firstStep + Math.floor((position.step - position.firstStep) / pageSize) * pageSize);
});
element("explain").addEventListener("click", () => {
    const expression = expressionInput.value.trim();
    if (!expression) {
        status.textContent = "Enter a variable or path.";
        expressionInput.focus();
        return;
    }
    request("why", { expression });
});
element("full-tree").addEventListener("change", showWhy);
element("previous").addEventListener("click", () => showPage(page.startStep - pageSize));
element("next").addEventListener("click", () => showPage(page.endStep + 1));
element("go").addEventListener("click", () => {
    if (element("jump").checkValidity() && Number.isInteger(element("jump").valueAsNumber)) {
        request("goto", { step: element("jump").valueAsNumber });
    }
});

window.addEventListener("message", ({ data: { type, id, body } }) => {
    if (type === "ended") {
        status.textContent = "The Rewind session has ended.";
        for (const button of document.querySelectorAll("button")) {
            button.disabled = true;
        }
    } else if (type === "position" && id === undefined) {
        moved = true;
        showPosition(body);
    } else if (id === pending) {
        if (type === "position" && !moved) {
            showPosition(body);
        } else if (type === "timeline") {
            showTimeline(body);
        } else if (type === "why") {
            explanation = JSON.parse(body.tree);
            showWhy();
        } else if (type === "error") {
            status.textContent = body;
        }
    }
});

request("position");
