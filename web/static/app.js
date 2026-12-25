/* 意图调试台前端：只做输入、展示、反馈，不持有任何业务判断。 */

const SESSION_KEY = "openclaw.intent.session";
const $ = (selector) => document.querySelector(selector);

const els = {
  cwd: $("#cwd"),
  input: $("#input"),
  analyze: $("#analyze"),
  reset: $("#reset"),
  status: $("#status"),
  timing: $("#timing"),
  empty: $("#empty"),
  result: $("#result"),
  examples: $("#examples"),
  health: $("#health"),
  session: $("#session-label"),
  cwdHint: $("#cwd-hint"),
};

const state = {
  sessionId: sessionStorage.getItem(SESSION_KEY) || newSessionId(),
  busy: false,
  last: null,
};

sessionStorage.setItem(SESSION_KEY, state.sessionId);

// ---------------------------------------------------------------------------
// 小工具
// ---------------------------------------------------------------------------

function newSessionId() {
  if (window.crypto && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return `s-${Math.random().toString(36).slice(2)}-${Date.now().toString(36)}`;
}

function h(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props || {})) {
    if (key === "class") {
      node.className = value;
    } else if (key === "text") {
      node.textContent = value;
    } else if (key.startsWith("on") && typeof value === "function") {
      node.addEventListener(key.slice(2).toLowerCase(), value);
    } else if (value === true) {
      node.setAttribute(key, "");
    } else if (value !== false && value != null) {
      node.setAttribute(key, value);
    }
  }
  for (const child of children.flat(Infinity)) {
    if (child == null || child === false) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

function setStatus(text, bad = false) {
  els.status.textContent = text || "";
  els.status.className = bad ? "status bad" : "status";
}

function describeError(data, status) {
  if (!data || data.detail == null) return `HTTP ${status}`;
  if (typeof data.detail === "string") return data.detail;
  return JSON.stringify(data.detail);
}

function labelSession() {
  els.session.textContent = `session ${state.sessionId.slice(0, 8)}`;
}

// ---------------------------------------------------------------------------
// 示例
// ---------------------------------------------------------------------------

const EXAMPLES = [
  {
    label: "裸代码",
    title: "只贴代码，先解释行为，发现问题再指出",
    text: "```python\nprint(1 / 0)\n```",
  },
  {
    label: "代码 + 修复",
    title: "有代码、有动作 —— 应该开 Goal",
    text: "这段代码报错了，帮我修一下：\n```python\nprint(1 / 0)\n```",
  },
  {
    label: "代码 + 解释",
    title: "解释类请求永远不进 Goal",
    text: "解释一下这段代码：\n```python\nfor i in range(3):\n    print(i)\n```",
  },
  {
    label: "路径 + 修复",
    title: "对象是路径，工作区从路径推导",
    text: "修一下 pkg/mod.py 里的除零错误",
  },
  {
    label: "缺对象",
    title: "有动作词但没有可定位对象 —— 应该追问（多轮的第一步）",
    text: "再优化一下",
  },
  {
    label: "多轮补目标",
    title: "先点「缺对象」并分析，再点这个 —— 动作会从上一轮借回来",
    text: "pkg/mod.py",
  },
  {
    label: "纯提问",
    title: "没有问号的中文提问，也应该判成 explain",
    text: "这个报错是什么意思：TypeError: NoneType is not callable",
  },
  {
    label: "否定句",
    title: "已知误判样本：关键词命中「改」，但语义是否定",
    text: "其他文件不用改，只改 README",
  },
];

for (const example of EXAMPLES) {
  els.examples.append(
    h("button", {
      class: "example",
      type: "button",
      title: example.title,
      text: example.label,
      onclick: () => {
        els.input.value = example.text;
        els.input.focus();
        setStatus("");
      },
    }),
  );
}

// ---------------------------------------------------------------------------
// 渲染
// ---------------------------------------------------------------------------

function chip(label, value, kind = "") {
  return h(
    "span",
    { class: `chip ${kind}`.trim() },
    h("span", { text: label }),
    h("b", { text: String(value) }),
  );
}

function specSection(spec) {
  const locating = spec.plan?.tasks?.some(task => task.workflow === "discovery");
  const writes = (spec.write_scope || []).join(", ");
  const rows = [
    ["动作", spec.action],
    ["工作区", spec.workspace_root],
    ["范围", (spec.scope || []).length ? spec.scope.join(", ") : "（未指定）"],
    ["写入范围", locating
      ? (writes ? `${writes}；待定位步骤将单独登记文件` : "初始只读，定位后登记具体文件")
      : writes],
    ["验收", `${spec.acceptance_label} (${spec.acceptance})`],
    ["来源", spec.source],
    ["目标", spec.objective],
  ];

  return h(
    "div",
    { class: "section" },
    h("div", { class: "section-title", text: "GoalSpec（决策层）" }),
    h(
      "div",
      { class: "spec-grid" },
      ...rows.flatMap(([key, value]) => [
        h("div", { class: "spec-key", text: key }),
        h("div", { class: "spec-val", text: value }),
      ]),
    ),
    h("pre", { class: "proposal", text: spec.proposal }),
  );
}

function feedbackSection(data) {
  const note = h("span", { class: "feedback-note" });
  const buttons = [];
  const spec = data.decision.spec;

  async function send(action, editedText = "") {
    buttons.forEach((button) => (button.disabled = true));
    try {
      const response = await fetch("/api/feedback", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          session_id: state.sessionId,
          decision_id: data.decision_id,
          action,
          edited_text: editedText,
        }),
      });
      const body = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(describeError(body, response.status));
      note.className = "feedback-note ok";
      note.textContent = {
        accept: "已记录：判对了",
        decline: "已记录：判错了",
        edit: "已记录：目标已修正",
      }[action];
    } catch (error) {
      note.className = "feedback-note bad";
      note.textContent = `记录失败：${error.message}`;
      buttons.forEach((button) => (button.disabled = false));
    }
  }

  const accept = h("button", {
    type: "button",
    class: "good",
    text: "判对了",
    onclick: () => send("accept"),
  });
  const decline = h("button", {
    type: "button",
    class: "bad",
    text: "判错了",
    onclick: () => send("decline"),
  });
  const edit = h("button", {
    type: "button",
    text: "修正目标",
    onclick: () => {
      const value = window.prompt("把目标改成什么？", spec.objective);
      if (value == null || !value.trim() || value.trim() === spec.objective) return;
      send("edit", value.trim());
    },
  });
  buttons.push(accept, decline, edit);

  return h(
    "div",
    { class: "section" },
    h("div", { class: "section-title", text: "人工反馈（写入决策日志）" }),
    h("div", { class: "feedback" }, ...buttons, note),
  );
}

function decisionSection(data) {
  const decision = data.decision;

  if (decision.kind === "goal") {
    return h(
      "div",
      { class: "section" },
      h("div", { class: "section-title", text: "决定：开 Goal" }),
      specSection(decision.spec),
      feedbackSection(data),
    );
  }

  if (decision.kind === "clarify") {
    return h(
      "div",
      { class: "section" },
      h("div", { class: "section-title", text: "决定：先追问" }),
      h("div", { class: "callout", text: decision.question }),
    );
  }

  return h(
    "div",
    { class: "section" },
    h("div", { class: "section-title", text: "决定：普通对话" }),
    h("div", { class: "callout chat", text: decision.hint || "不注入强约束，直接进入普通对话。" }),
  );
}

function pendingSection(pending) {
  if (!pending) return null;
  return h(
    "div",
    { class: "pending" },
    h("span", { text: "待澄清" }),
    h("b", { text: pending.kind }),
    h("span", { class: "mono", text: `原文：${pending.original_text}` }),
  );
}

function render(data) {
  state.last = data;
  els.empty.hidden = true;
  els.result.hidden = false;
  els.result.replaceChildren();

  const decision = data.decision;
  const head = h(
    "div",
    { class: "result-head" },
    h("span", { class: `badge ${decision.kind}`, text: decision.kind.toUpperCase() }),
    h("span", { class: "reason", text: `reason=${decision.reason || "—"}` }),
    chip("operation", decision.operation_label || decision.operation || "—"),
    chip("risk", `${decision.risk_tier || "—"} ${decision.risk_label || ""}`.trim()),
    decision.requires_confirmation ? chip("confirm", "required", "warn") : "",
    chip("policy", decision.policy_version || "—"),
    chip("cwd", data.cwd),
    chip("判定来源", data.interpretation?.source || "—"),
  );

  els.result.append(head);

  if (!data.cwd_exists) {
    els.result.append(
      h("div", {
        class: "warn",
        text: "工作目录不存在。判定仍会给出，但验收方式与工作区推导可能退化。",
      }),
    );
  }

  els.result.append(decisionSection(data));
  if (data.interpretation) {
    const { reading, reason } = data.interpretation;
    const section = h("div", { class: "section" }, h("div", { class: "section-title", text: "结构化解析" }));
    if (reading) {
      section.append(chip("交付", reading.deliveries.map(d => d.value).join(", ") || "用户未指定"));
      const operands = items => items.map(o => o.file ? o.file + " · " + o.value : o.value).join(", ") || "未指定";
      for (const action of reading.actions) {
        section.append(h("div", { class: "chips" }, chip("动作", action.kind.value),
          chip("目标", operands(action.targets)), chip("参照", operands(action.references))));
      }
    } else {
      section.append(h("div", { class: "muted", text: reason }));
    }
    els.result.append(section);
  }

  const pending = pendingSection(data.pending);
  if (pending) els.result.append(pending);

  els.result.append(
    h(
      "details",
      { class: "raw" },
      h("summary", { text: "原始响应 JSON" }),
      h("pre", { text: JSON.stringify(data, null, 2) }),
    ),
  );

  els.timing.textContent = `${data.elapsed_ms.toFixed(2)} ms`;
  els.cwdHint.className = "field-hint";
  els.cwdHint.textContent = "";
}

// ---------------------------------------------------------------------------
// 交互
// ---------------------------------------------------------------------------

async function analyze() {
  if (state.busy) return;
  const text = els.input.value;
  if (!text.trim()) {
    setStatus("先输入一句话或一段代码", true);
    return;
  }

  state.busy = true;
  els.analyze.disabled = true;
  els.analyze.textContent = "分析中…";
  setStatus("");

  try {
    const response = await fetch("/api/analyze", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        session_id: state.sessionId,
        text,
        cwd: els.cwd.value,
      }),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(describeError(data, response.status));

    if (data.session_id && data.session_id !== state.sessionId) {
      state.sessionId = data.session_id;
      sessionStorage.setItem(SESSION_KEY, state.sessionId);
      labelSession();
    }

    render(data);
    if (!data.cwd_exists) {
      els.cwdHint.className = "field-hint bad";
      els.cwdHint.textContent = "这个目录不存在，已按字面路径判定。";
    }
  } catch (error) {
    setStatus(`分析失败：${error.message}`, true);
  } finally {
    state.busy = false;
    els.analyze.disabled = false;
    els.analyze.textContent = "分析";
  }
}

async function resetSession() {
  if (state.busy) return;
  try {
    const response = await fetch("/api/reset", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ session_id: state.sessionId }),
    });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    state.last = null;
    els.result.hidden = true;
    els.result.replaceChildren();
    els.empty.hidden = false;
    els.timing.textContent = "";
    els.cwdHint.textContent = "";
    setStatus("会话已清空（待澄清状态已丢弃）");
  } catch (error) {
    setStatus(`清空失败：${error.message}`, true);
  }
}

async function checkHealth() {
  try {
    const response = await fetch("/api/health");
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const body = await response.json();
    els.health.textContent = `服务正常 · ${body.sessions} 会话`;
    els.health.className = "pill ok";
  } catch {
    els.health.textContent = "服务未连接";
    els.health.className = "pill bad";
  }
}

els.analyze.addEventListener("click", analyze);
els.reset.addEventListener("click", resetSession);
els.input.addEventListener("keydown", (event) => {
  if ((event.ctrlKey || event.metaKey) && event.key === "Enter") {
    event.preventDefault();
    analyze();
  }
});

labelSession();
checkHealth();
