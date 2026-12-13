/* Сверка счетов — мини-приложение MAX. Без сборщиков: чистый JS. */
"use strict";

// Адрес бэкенда: ?api=https://адрес-бэкенда в URL (запоминается) или same-origin.
// GitHub Pages — статический хостинг, без ?api= запросы пойдут в никуда.
const qsApi = new URLSearchParams(location.search).get("api");
if (qsApi) localStorage.setItem("api_base", qsApi);
const onGitHubPages = location.hostname.endsWith(".github.io");
const API = qsApi || localStorage.getItem("api_base") || (onGitHubPages ? "" : location.origin);
const $ = (id) => document.getElementById(id);
let token = null;
let activeJobId = null;

/* ---------- MAX Bridge ---------- */
function inMax() { return typeof window.WebApp !== "undefined"; }

function initMax() {
  if (!inMax()) {
    document.querySelector(".sub").textContent += " · тестовый режим (вне MAX)";
    return;
  }
  try { window.WebApp.ready(); } catch (e) {}
  const vp = window.WebApp.getViewport ? window.WebApp.getViewport() : null;
  if (vp && vp.height) document.body.style.height = vp.height + "px";
  const theme = window.WebApp.getTheme ? window.WebApp.getTheme() : "light";
  document.documentElement.dataset.theme = theme;
  if (window.WebApp.on) {
    window.WebApp.on("themeChanged", (t) => { document.documentElement.dataset.theme = t; });
  }
}

async function auth() {
  const initData = inMax() ? (window.WebApp.initData || "") : "";
  const r = await fetch(API + "/api/auth", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ init_data: initData }),
  });
  if (!r.ok) throw new Error("Не удалось авторизоваться (" + r.status + ")");
  token = (await r.json()).token;
  sessionStorage.setItem("max_token", token);
}

/* ---------- UI helpers ---------- */
function show(id) {
  ["screen-upload", "screen-progress", "screen-report"].forEach(
    (s) => { $(s).hidden = s !== id; }
  );
}
let toastTimer;
function toast(msg) {
  const t = $("toast"); t.textContent = msg; t.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { t.hidden = true; }, 5000);
}
function rub(v) {
  return v == null ? "—" : v.toLocaleString("ru-RU", { minimumFractionDigits: 2 }) + " ₽";
}

/* ---------- Загрузка и сверка ---------- */
let pickedFile = null;
const fileInput = $("file");
const dropzoneText = $("dropzone-text");
const defaultDropzoneText = dropzoneText.textContent;
const fileInfo = $("file-info");

function setPickedFile(file) {
  pickedFile = file;
  dropzoneText.textContent = file ? file.name : defaultDropzoneText;
  fileInfo.hidden = !file;
  fileInfo.textContent = file ? Math.round(file.size / 1024) + " КБ" : "";
  $("btn-go").disabled = !file;
}

fileInput.addEventListener("change", () => {
  setPickedFile(fileInput.files[0] || null);
});

document.querySelectorAll("[data-new-invoice]").forEach((button) => {
  button.addEventListener("click", () => {
    fileInput.value = "";
    activeJobId = null;
    setPickedFile(null);
    show("screen-upload");
    window.scrollTo(0, 0);
  });
});

$("btn-go").addEventListener("click", async () => {
  if (!pickedFile) return;
  if (!API) {
    toast("Бэкенд не подключён: откройте приложение с ?api=https://адрес-бэкенда");
    return;
  }
  try {
    show("screen-progress");
    $("progress-text").textContent = "Авторизация…";
    if (!token) await auth();

    const fd = new FormData();
    fd.append("file", pickedFile);
    $("progress-text").textContent = "Загружаем счёт…";
    const r = await fetch(API + "/api/reconcile", {
      method: "POST",
      headers: { Authorization: "Bearer " + token },
      body: fd,
    });
    if (!r.ok) throw new Error("Сервер вернул ошибку " + r.status);
    const job = await r.json();

    /* Опрос статуса: сверка с сайтом занимает время */
    $("progress-text").textContent = "Сверяем позиции с сайтом…";
    let report = null;
    for (let i = 0; i < 240; i++) {
      await new Promise((res) => setTimeout(res, 5000));
      const s = await fetch(API + "/api/status/" + job.id, {
        headers: { Authorization: "Bearer " + token },
      });
      const st = await s.json();
      if (st.state === "done") { report = st.report; break; }
      if (st.state === "error") throw new Error(st.error || "Ошибка сверки");
      if (st.state === "running" && st.progress)
        $("progress-text").textContent = st.progress;
    }
    if (!report) throw new Error("Сверка не завершилась — попробуйте позже");
    activeJobId = job.id;
    render(report);
    show("screen-report");
  } catch (err) {
    toast(err.message);
    show("screen-upload");
  }
});

/* ---------- Рендер отчёта ---------- */
function render(rep, codeDrafts = new Map()) {
  const h = $("header-card");
  h.innerHTML =
    "<h2>Счёт " + (rep.invoice.number || "—") + "</h2>" +
    "<p>Позиций: <b>" + rep.invoice.items + "</b> · сверка: " + rep.checked_at +
    "<br>" + rep.region + " · НДС: " + (rep.invoice.vat_note || "уточняется") + "</p>";

  const s = rep.summary;
  $("summary-card").innerHTML =
    "<h2>Сводка</h2>" +
    "<div class='badges'>" +
    "<span class='b-ok'>✅ совпало / дешевле: " + (s.ok) + "</span>" +
    "<span class='b-bad'>❌ дороже: " + (s.over) + "</span>" +
    "<span class='b-mid'>не найдено: " + s.not_found + "</span>" +
    (s.ambiguous > 0 ? "<span class='b-mid'>нужно уточнить: " + s.ambiguous + "</span>" : "") +
    (s.unverified > 0 ? "<span class='b-mid'>не подтверждено: " + s.unverified + "</span>" : "") +
    "</div>" +
    (s.overpay_total > 0 ? "<p class='bad'>Переплата по ❌: <b>" + rub(s.overpay_total) + "</b></p>" : "") +
    (s.under_total > 0 ? "<p class='good'>Счёт дешевле сайта на: <b>" + rub(s.under_total) + "</b></p>" : "");

  const tb = $("items-table").querySelector("tbody");
  tb.innerHTML = "";
  rep.items.forEach((it) => {
    const tr = document.createElement("tr");
    tr.dataset.url = it.url || "";
    const quantity = Number.isFinite(it.qty_invoice)
      ? it.qty_invoice.toLocaleString("ru-RU", { maximumFractionDigits: 20 }) +
        (it.unit_invoice ? " " + it.unit_invoice : "")
      : "—";
    let stockClass = "";
    if (it.stock && it.stock_sufficient === true) stockClass = "stock-enough";
    if (it.stock && it.stock_sufficient === false) stockClass = "stock-short";
    tr.innerHTML =
      "<td>" + it.no + "</td>" +
      "<td>" + (it.flag || "·") + "</td>" +
      "<td>" + esc(it.name_invoice) + "</td>" +
      "<td>" + esc(it.article || "—") + "</td>" +
      "<td class='invoice-qty'>" + esc(quantity) + "</td>" +
      "<td class='invoice-price'>" + rub(it.price_invoice) + "</td>" +
      "<td>" + rub(it.price_site) + "</td>" +
      "<td>" + esc(it.diff_text || "—") + "</td>" +
      "<td class='" + stockClass + "'>" + esc(it.stock || "—") + "</td>" +
      "<td>" + esc(it.status) + "</td>";
    if (it.url) tr.addEventListener("click", () => openLink(it.url));
    tb.appendChild(tr);
    if (!it.url && activeJobId) tb.appendChild(codeRetryRow(it, codeDrafts.get(String(it.no))));
  });

  const lc = $("links-card");
  const links = rep.items.map((it) => ({
    label: it.no + ") " + it.name_invoice,
    url: it.url,
    detail: it.url || (it.ambiguous_match ? "несколько вариантов, см. примечания" :
      it.match_incomplete ? "характеристики или единица продажи не подтверждены" :
      "позиция не найдена"),
  }));
  lc.innerHTML = "<div class='links-heading'><h2>Позиции со ссылками</h2>" +
    "<button type='button' class='btn-copy-links'>Скопировать</button></div>" +
    links.map((link) => "<p>" + esc(link.label) + " — " + (link.url
      ? "<a data-url='" + esc(link.url) + "'>карточка на сайте</a>"
      : "<i>" + esc(link.detail) + "</i>") + "</p>").join("");
  lc.querySelectorAll("a[data-url]").forEach((a) =>
    a.addEventListener("click", () => openLink(a.dataset.url)));
  lc.querySelector(".btn-copy-links").addEventListener("click", async () => {
    const text = links.map((link) => link.label + " — " + link.detail).join("\n");
    const copied = await copyText(text);
    toast(copied ? "Позиции и ссылки скопированы" : "Не удалось скопировать позиции");
  });

  $("notes-card").innerHTML = "<h2>Примечания</h2>" +
    rep.notes.map((n) => "<p>• " + esc(n) + "</p>").join("") +
    (rep.xlsx_url
      ? "<p>Полная таблица — в Excel-файле (кнопка ниже).</p>"
      : "");

  const bx = $("btn-xlsx");
  bx.hidden = !rep.xlsx_url;
  bx.onclick = null;
  if (rep.xlsx_url) {
    bx.onclick = () => {
      const url = (API || location.origin) + rep.xlsx_url;
      if (inMax() && window.WebApp.downloadFile)
        window.WebApp.downloadFile(url, "svodka_" + Date.now() + ".xlsx");
      else window.open(url, "_blank");
    };
  }
}

function codeRetryRow({ no: itemNo, name_invoice: name }, draft) {
  const row = document.createElement("tr");
  row.className = "code-retry-row";
  row.innerHTML =
    "<td colspan='10'><form class='code-retry-form'>" +
    "<label>Код Виража</label>" +
    "<input type='text' name='code' inputmode='numeric' pattern='[0-9]{1,20}' " +
    "maxlength='20' autocomplete='off' placeholder='Например, 94688' required>" +
    "<button class='btn-copy-links' type='submit'>Повторить поиск</button>" +
    "<button class='btn-copy-links btn-site-search' type='button'>Искать на сайте</button>" +
    "<span class='code-retry-message' role='status'></span>" +
    "</form></td>";
  const form = row.querySelector("form");
  const input = form.elements.code;
  input.id = "virage-code-" + itemNo;
  form.querySelector("label").htmlFor = input.id;
  form.dataset.itemNo = itemNo;
  input.value = draft || "";
  const search = form.querySelector(".btn-site-search");
  const term = (name || "").trim();
  search.hidden = !term;
  search.addEventListener("click", () => {
    openLink("https://www.virage24.ru/search?term=" + encodeURIComponent(term));
  });
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    retryByCode(itemNo, form);
  });
  return row;
}

async function retryByCode(itemNo, form) {
  const jobId = activeJobId;
  const message = form.querySelector(".code-retry-message");
  const submit = form.querySelector("button[type=submit]");
  const buttons = $("items-table").querySelectorAll(".code-retry-form button[type=submit]");
  if (!jobId || submit.disabled) return;
  buttons.forEach((button) => { button.disabled = true; });
  message.textContent = "Ищем по коду и сверяем цену…";
  try {
    const response = await fetch(API + "/api/reconcile/" + jobId + "/items/" + itemNo + "/retry", {
      method: "POST",
      headers: { Authorization: "Bearer " + token, "Content-Type": "application/json" },
      body: JSON.stringify({ code: form.elements.code.value.trim() }),
    });
    const data = await response.json();
    if (!response.ok) {
      throw new Error(typeof data.detail === "string" ? data.detail : "Не удалось повторить поиск");
    }
    if (activeJobId !== jobId) return;

    const updated = data.items.find((item) => item.no === itemNo);
    const forms = $("items-table").querySelectorAll(".code-retry-form");
    const drafts = new Map(Array.from(forms, (entry) => [entry.dataset.itemNo, entry.elements.code.value]));
    const scrollPosition = window.scrollY;
    render(data, drafts);
    window.scrollTo(0, scrollPosition);
    toast(priceCheckMessage(updated));
  } catch (error) {
    if (activeJobId === jobId) message.textContent = error.message || "Не удалось повторить поиск";
  } finally {
    buttons.forEach((button) => { button.disabled = false; });
  }
}

function priceCheckMessage(item) {
  if (!item || !Number.isFinite(item.diff) || !Number.isFinite(item.price_invoice) ||
      !Number.isFinite(item.price_site) || item.price_site <= 0) {
    return "Цены не удалось сверить. Проверьте позицию в отчёте.";
  }
  const prefix = "Позиция " + item.no + ". ";
  if (item.diff === 0) return prefix + "Цены совпадают — " + rub(item.price_site) + ".";
  const result = item.diff > 0 ? "В счёте дороже на " : "В счёте дешевле на ";
  return prefix + result + rub(Math.abs(item.diff)) + " за единицу. " +
    "В счёте " + rub(item.price_invoice) + ", на сайте " + rub(item.price_site) + ".";
}

async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    // В некоторых WebView Clipboard API недоступен.
    const textarea = document.createElement("textarea");
    textarea.value = text;
    textarea.readOnly = true;
    textarea.style.cssText = "position:fixed;top:0;left:0;opacity:0";
    document.body.appendChild(textarea);
    textarea.select();
    try {
      return document.execCommand("copy");
    } catch {
      return false;
    } finally {
      textarea.remove();
    }
  }
}

function esc(s) {
  return String(s == null ? "" : s)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}

function openLink(url) {
  if (!url) return;
  // Скрипт MAX создаёт WebApp даже в обычной вкладке без связи с мессенджером.
  const bridge = window.WebApp;
  if (bridge?.openLink && (window.self !== window.top || window.WebViewHandler || bridge.initData || bridge.platform)) {
    bridge.openLink(url);
  } else {
    window.open(url, "_blank", "noopener,noreferrer");
  }
}

$("btn-close").addEventListener("click", () => {
  if (inMax() && window.WebApp.close) window.WebApp.close();
  else toast("Закрытие работает только внутри MAX");
});

initMax();
