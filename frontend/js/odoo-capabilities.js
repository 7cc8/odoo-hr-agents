(() => {
  const panel = document.querySelector("#capabilities-panel");
  if (!panel) return;
  const refresh = panel.querySelector("#capabilities-refresh");
  const state = panel.querySelector("#capabilities-status");
  const records = panel.querySelector("#capabilities-list");
  const form = panel.querySelector("#capabilities-proposal-form");
  const proposalState = panel.querySelector("#capabilities-proposal-status");
  const evidence = panel.querySelector("#capabilities-evidence");
  const evidenceText = panel.querySelector("#capabilities-evidence-text");
  const labels = {
    available: "متاح للقراءة", permission_denied: "مقيد بالصلاحية",
    schema_drift: "تغيّر المخطط أو إصدار الخريطة؛ يلزم إعادة التحقق",
    schema_incompatible: "المخطط غير متوافق", introspection_restricted: "يتعذر إثبات الحقول",
    access_probe_unsupported: "فحص الصلاحية غير مدعوم", missing_model: "النموذج غير متاح",
    service_unavailable: "خدمة Odoo غير متاحة", authentication_failed: "تعذرت مصادقة Odoo",
    pending_review: "مقترح ينتظر المراجعة", unknown: "تعذر إثبات القدرة",
  };
  let generation = 0;
  let scopeGeneration = 0;
  const company = () => document.querySelector("#companySelector")?.value || "";
  const label = (key) => labels[key] || "القدرة غير متاحة";

  function render(item) {
    const row = document.createElement("li");
    const details = document.createElement("details");
    const header = document.createElement("summary");
    const names = {"hr.job": "الوظائف", "hr.end.service.benefit": "مكافآت نهاية الخدمة"};
    const model = document.createElement(names[item.model] ? "span" : "code");
    if (!names[item.model]) model.dir = "ltr";
    model.textContent = names[item.model] || item.model;
    const status = document.createElement("span");
    status.className = "capability-state";
    status.dataset.state = item.status;
    status.textContent = label(item.status);
    header.append(model, status);
    const description = document.createElement("p");
    description.className = "capability-detail";
    const kind = item.kind === "verified_custom" ? "خريطة مثبتة" : "ربط معروف";
    description.textContent = item.version ? kind + " · الإصدار " + item.version + " · " : kind + " · ";
    const fields = document.createElement("code");
    fields.dir = "ltr";
    fields.textContent = item.model + " / " + item.fields.join(", ");
    description.append(fields);
    details.append(header, description);
    row.append(details);
    return row;
  }

  async function inspect() {
    const scope = company();
    const current = ++generation;
    records.replaceChildren();
    records.hidden = true;
    if (!scope) {
      state.textContent = "اختر المنشأة قبل فحص القدرات.";
      return;
    }
    state.textContent = "جارٍ فحص القدرات…";
    refresh.disabled = true;
    try {
      const result = await apiFetch("/api/capabilities?" + new URLSearchParams({company_id: scope}));
      if (current !== generation || company() !== scope) return;
      if (!result.ok) {
        state.textContent = result.status === 401 || result.status === 403 ? "الفحص مقيد بالصلاحية." : "تعذّر فحص الاتصال.";
        return;
      }
      const data = await result.json();
      if (current !== generation || company() !== scope) return;
      if (data.status !== "available") {
        state.textContent = label(data.status);
        return;
      }
      records.replaceChildren(...data.items.map(render));
      records.hidden = !data.items.length;
      state.textContent = data.items.length ? "المنشأة " + scope : "لا توجد قدرات للعرض في هذه المنشأة.";
    } catch (_) {
      if (current === generation) state.textContent = "تعذّر فحص الاتصال.";
    } finally {
      if (current === generation) refresh.disabled = false;
    }
  }

  function clearScope() {
    generation++;
    scopeGeneration++;
    refresh.disabled = false;
    records.replaceChildren();
    records.hidden = true;
    evidence.hidden = true;
    evidenceText.textContent = "";
    proposalState.textContent = "";
    state.textContent = "افحص القدرات للمنشأة المختارة.";
  }
  refresh.addEventListener("click", inspect);
  document.querySelector("#companySelector")?.addEventListener("change", clearScope);
  document.addEventListener("odoo-capability-scope-change", clearScope);

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const scope = company();
    const current = scopeGeneration;
    evidence.hidden = true;
    evidenceText.textContent = "";
    if (!scope) {
      proposalState.textContent = "اختر المنشأة قبل فحص الخريطة.";
      return;
    }
    const params = new URLSearchParams(new FormData(form));
    params.set("company_id", scope);
    const submit = form.querySelector("button");
    submit.disabled = true;
    proposalState.textContent = "جارٍ التحقق من المخطط…";
    try {
      const res = await apiFetch("/api/capabilities/proposal?" + params, {method: "POST"});
      const draft = res.ok ? await res.json() : null;
      if (company() !== scope || current !== scopeGeneration) return;
      proposalState.textContent = draft ? label(draft.status) : "تعذّر التحقق من المقترح.";
      if (draft?.status === "pending_review") {
        evidence.open = false;
        evidenceText.textContent = JSON.stringify(draft, null, 2);
        evidence.hidden = false;
      }
    } catch (_) {
      if (company() === scope && current === scopeGeneration) proposalState.textContent = "تعذّر التحقق من المقترح.";
    } finally {
      submit.disabled = false;
    }
  });

  panel.addEventListener("keydown", (event) => {
    const detail = event.target.closest("details[open]");
    if (event.key === "Escape" && detail) {
      detail.open = false;
      detail.querySelector("summary").focus();
      event.preventDefault();
    }
  });
  panel.addEventListener("toggle", (event) => {
    const detail = event.target;
    const reduced = matchMedia("(prefers-reduced-motion: reduce)").matches ||
      document.body.classList.contains("reduce-motion-forced");
    if (!detail.open || reduced || typeof muelle !== "function") return;
    const content = detail.querySelector(":scope > .capability-detail");
    if (content) content.animate([{transform: "translateY(-3px)", opacity: 0.65}, {transform: "none", opacity: 1}], muelle(240, 31));
  }, true);
})();
