/* SHAM School: клиентские помощники. Все проверки прав выполняет сервер (API /api/v1). */
(function () {
  "use strict";
  const TZ = "Asia/Almaty";
  const csrf = () => (document.querySelector('meta[name="csrf"]') || {}).content || "";

  function uuid() {
    if (crypto.randomUUID) return crypto.randomUUID();
    return "k" + Date.now() + Math.random().toString(16).slice(2);
  }

  class ApiError extends Error {
    constructor(status, body) {
      const e = (body && body.error) || {};
      super(e.message || ("Ошибка " + status));
      this.status = status; this.code = e.code; this.body = body; this.fields = e.fields;
    }
  }

  async function api(method, path, body, opts) {
    opts = opts || {};
    const headers = { "X-CSRF-Token": csrf(), "Accept": "application/json" };
    let payload;
    if (body instanceof FormData) payload = body;
    else if (body !== undefined && body !== null) { headers["Content-Type"] = "application/json"; payload = JSON.stringify(body); }
    if (method !== "GET") headers["Idempotency-Key"] = opts.key || uuid();
    const r = await fetch("/api/v1" + path, { method, headers, body: payload, credentials: "same-origin" });
    let data = null;
    const text = await r.text();
    try { data = text ? JSON.parse(text) : null; } catch (_) { data = text; }
    if (r.status === 401 && data && data.error && data.error.code === "reauth_required" && !opts.noReauth) {
      const ok = await reauth();
      if (ok) return api(method, path, body, Object.assign({}, opts, { noReauth: true }));
    }
    if (r.status === 401 && (!data || !data.error || ["unauthorized", "mfa_required"].includes(data.error.code))) {
      location.href = "/login?next=" + encodeURIComponent(location.pathname + location.search);
    }
    if (!r.ok) throw new ApiError(r.status, data);
    return data;
  }

  function reauth() {
    return new Promise((resolve) => {
      const box = el("div", { class: "card reauth", role: "dialog", "aria-label": "Подтверждение входа" },
        el("p", {}, "Для этого действия подтвердите вход паролем."),
        el("label", {}, "Пароль ", el("input", { type: "password", id: "reauth-pw", autocomplete: "current-password" })),
        el("button", { type: "button", onclick: async () => {
          try { await api("POST", "/auth/reauth", { password: document.getElementById("reauth-pw").value }, { noReauth: true });
            box.remove(); resolve(true);
          } catch (e) { flash(e.message, "err"); }
        } }, "Подтвердить"),
        el("button", { type: "button", class: "secondary", onclick: () => { box.remove(); resolve(false); } }, "Отмена"));
      document.getElementById("content").prepend(box);
      document.getElementById("reauth-pw").focus();
    });
  }

  function el(tag, attrs) {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (v === null || v === undefined || v === false) continue;
      if (k.startsWith("on") && typeof v === "function") n.addEventListener(k.slice(2), v);
      else if (k === "html") n.innerHTML = v;
      else n.setAttribute(k, v === true ? "" : v);
    }
    for (let i = 2; i < arguments.length; i++) add(n, arguments[i]);
    return n;
  }
  function add(n, c) {
    if (c === null || c === undefined || c === false) return;
    if (Array.isArray(c)) { c.forEach((x) => add(n, x)); return; }
    n.appendChild(c instanceof Node ? c : document.createTextNode(String(c)));
  }

  function fmt(v, withTime) {
    if (!v) return "—";
    if (/^\d{4}-\d{2}-\d{2}$/.test(v)) { const [y, m, d] = v.split("-"); return `${d}.${m}.${y}`; }
    const d = new Date(v);
    if (isNaN(d)) return String(v);
    const o = { timeZone: TZ, day: "2-digit", month: "2-digit", year: "numeric" };
    if (withTime !== false) { o.hour = "2-digit"; o.minute = "2-digit"; }
    return d.toLocaleString("ru-RU", o);
  }
  function time(v) {
    if (!v) return "—";
    return new Date(v).toLocaleTimeString("ru-RU", { timeZone: TZ, hour: "2-digit", minute: "2-digit" });
  }
  // Значение datetime-local (время Алматы) → ISO с поясом +05:00
  function localToIso(v) { return v ? (v.length === 16 ? v + ":00" : v) + "+05:00" : null; }
  function isoToLocal(v) {
    if (!v) return "";
    const d = new Date(new Date(v).getTime() + 5 * 3600 * 1000);
    return d.toISOString().slice(0, 16);
  }

  const STATUS = {
    draft: "черновик", submitted: "подана", homeroom_approved: "согласована классным", published: "действует",
    rejected: "отклонена", cancelled: "отменена", expired: "истекла", used: "использована", approved: "утверждена",
    pending: "на проверке", open: "открыт", acknowledged: "принят", closed: "закрыт", scheduled: "по расписанию",
    review: "на согласовании", in_review: "на согласовании", departed: "в пути", returned: "вернулись", done: "выполнено", in_progress: "в работе",
    new: "новая", active: "активен", blocked: "заблокирован", sent: "отправлено", confirmed: "подтверждено",
    present: "присутствует", absent: "отсутствует", late: "опоздал", excused: "уважительная", reconcile: "сверить",
    inside: "на территории", ok: "в норме", error: "ошибка", waiting: "ожидает решения", checked_in: "на территории",
    checked_out: "ушёл", interest: "интерес", registered: "зарегистрирован", preparation: "подготовка",
    external_submission: "подано организатору", result: "результат", withdrawn: "отозвана", declined: "отказ",
    superseded: "заменена", planned: "запланировано", held: "проведено", archived: "в архиве", verified: "подтверждена",
    unverified: "не подтверждена", completed: "завершено", failed: "ошибка", dead: "не доставлено",
  };
  function status(s) {
    const kind = { published: "ok", approved: "ok", done: "ok", confirmed: "ok", present: "ok", inside: "ok", ok: "ok",
      rejected: "err", error: "err", open: "warn", reconcile: "warn", absent: "err", waiting: "warn", cancelled: "muted",
      expired: "muted", closed: "muted" }[s] || "";
    return el("span", { class: "badge " + kind }, STATUS[s] || s || "—");
  }

  function flash(msg, kind) {
    const box = el("div", { class: "flash " + (kind || "ok"), role: kind === "err" ? "alert" : "status" }, msg);
    const main = document.getElementById("content");
    main.querySelectorAll(".flash.dyn").forEach((x) => x.remove());
    box.classList.add("dyn");
    main.prepend(box);
    if (kind !== "err") setTimeout(() => box.remove(), 6000);
  }

  function table(rows, cols, empty) {
    if (!rows || !rows.length) return el("p", { class: "muted" }, empty || "Записей нет");
    return el("div", { class: "table-wrap" }, el("table", {},
      el("thead", {}, el("tr", {}, cols.map((c) => el("th", { scope: "col" }, c[0])))),
      el("tbody", {}, rows.map((r) => el("tr", {}, cols.map((c) => {
        let v; try { v = c[1](r); } catch (_) { v = "—"; }
        return el("td", {}, v === null || v === undefined || v === "" ? "—" : v);
      }))))));
  }

  function dl(pairs) {
    return el("dl", { class: "kv" }, pairs.filter((p) => p).map(([k, v]) => [el("dt", {}, k), el("dd", {}, v === null || v === undefined || v === "" ? "—" : v)]));
  }

  // Сериализация формы: data-type="int|bool|dt|list|json", пустые поля пропускаются
  function formData(form) {
    const out = {};
    for (const f of form.elements) {
      if (!f.name || f.disabled || f.type === "submit" || f.name === "csrf") continue;
      if ((f.type === "checkbox" || f.type === "radio") && !f.checked) { if (f.dataset.type === "bool" && f.type === "checkbox") out[f.name] = false; continue; }
      let v = f.value;
      const t = f.dataset.type;
      if (f.multiple) { v = Array.from(f.selectedOptions).map((o) => o.value); out[f.name] = v; continue; }
      if (v === "" && t !== "bool") continue;
      if (t === "int") v = parseInt(v, 10);
      else if (t === "bool") v = f.type === "checkbox" ? true : v === "true";
      else if (t === "dt") v = localToIso(v);
      else if (t === "list") v = v.split(/[,\n]/).map((x) => x.trim()).filter(Boolean);
      else if (t === "json") { try { v = JSON.parse(v); } catch (_) { throw new Error("Поле «" + f.name + "»: неверный JSON"); } }
      if (f.dataset.list) { (out[f.name] = out[f.name] || []).push(v); } else out[f.name] = v;
    }
    return out;
  }

  // Отправка формы через API: <form data-api="POST /path" data-then="reload|<url>">
  function bindForms(root) {
    (root || document).querySelectorAll("form[data-api]").forEach((form) => {
      if (form.dataset.bound) return; form.dataset.bound = "1";
      form.addEventListener("submit", async (ev) => {
        ev.preventDefault();
        const [method, path] = form.dataset.api.split(" ");
        const btn = form.querySelector("button[type=submit],button:not([type])");
        if (btn) btn.disabled = true;
        try {
          let body;
          if (form.enctype === "multipart/form-data") { body = new FormData(form); body.delete("csrf"); }
          else body = formData(form);
          if (form.dataset.wrap) body = { [form.dataset.wrap]: body };
          const res = await api(method, path, body);
          const then = form.dataset.then;
          if (form._after) { await form._after(res, body); }
          if (then === "reload") { location.href = withMsg(location.pathname + location.search, form.dataset.msg || "Сохранено"); }
          else if (then) { location.href = withMsg(then.replace("{id}", res && res.id), form.dataset.msg || "Сохранено"); }
          else flash(form.dataset.msg || "Сохранено");
        } catch (e) { flash(e.message + fieldText(e), "err"); }
        finally { if (btn) btn.disabled = false; }
      });
    });
  }
  function fieldText(e) { return e.fields ? " (" + Object.keys(e.fields).join(", ") + ")" : ""; }
  function withMsg(url, msg) {
    const u = new URL(url, location.origin);
    u.searchParams.delete("err"); u.searchParams.set("msg", msg);
    return u.pathname + u.search;
  }

  // Кнопка-команда: action("POST", "/path", body, "Готово") → перезагрузка с сообщением
  function action(label, method, path, body, msg, cls, confirmText) {
    return el("button", { type: "button", class: cls || "", onclick: async (ev) => {
      if (confirmText && !confirmInline(ev.target, confirmText)) return;
      ev.target.disabled = true;
      try {
        const b = typeof body === "function" ? await body() : body;
        if (b === false) { ev.target.disabled = false; return; }
        await api(method, path, b);
        location.href = withMsg(location.pathname + location.search, msg || "Готово");
      } catch (e) { flash(e.message + fieldText(e), "err"); ev.target.disabled = false; }
    } }, label);
  }
  // Подтверждение без модальных окон браузера: первый щелчок меняет надпись, второй — выполняет
  function confirmInline(btn, text) {
    if (btn.dataset.armed) return true;
    btn.dataset.armed = "1"; btn.dataset.orig = btn.textContent; btn.textContent = text + " — нажмите ещё раз";
    setTimeout(() => { if (btn.isConnected) { delete btn.dataset.armed; btn.textContent = btn.dataset.orig; } }, 5000);
    return false;
  }

  async function load(target, fn) {
    const box = typeof target === "string" ? document.getElementById(target) : target;
    box.replaceChildren(el("p", { class: "muted" }, "Загрузка…"));
    try { const node = await fn(); box.replaceChildren(node); bindForms(box); }
    catch (e) { box.replaceChildren(el("div", { class: "flash err", role: "alert" }, e.message)); }
  }

  function link(href, text) { return el("a", { href }, text); }
  function qs(name) { return new URLSearchParams(location.search).get(name); }

  window.S = { api, el, fmt, time, status, flash, table, dl, formData, bindForms, action, load, link, qs,
    localToIso, isoToLocal, STATUS, confirmInline };
  document.addEventListener("DOMContentLoaded", () => bindForms());
})();
