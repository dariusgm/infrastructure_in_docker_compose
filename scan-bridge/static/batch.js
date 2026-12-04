// Scan page: scan controls, the batch of pages, drag and drop between and within documents.
// Plain JavaScript, no build step. Every page value is put into the DOM as text, never as HTML.
(() => {
  "use strict";

  const HEADERS = {"Content-Type": "application/json", "X-Requested-With": "scan-page"};
  const NEW_DOCUMENT = "new";
  let dragging = null;       // id of the page being dragged
  let lastJson = "";         // last rendered batch, to skip needless redraws
  let timer = null;

  const $ = (selector) => document.querySelector(selector);

  function el(tag, props = {}, ...children) {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(props)) {
      if (key === "text") node.textContent = value;
      else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
      else if (typeof value === "boolean") node[key] = value;
      else node.setAttribute(key, value);
    }
    for (const child of children) if (child) node.append(child);
    return node;
  }

  async function api(method, url, body) {
    const response = await fetch(url, {
      method,
      headers: method === "GET" ? {} : HEADERS,
      body: body === undefined ? undefined : JSON.stringify(body),
      cache: "no-store",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
    return data;
  }

  function setMessage(text) {
    $("#message").textContent = text || "";
  }

  // Run an action on the server, show its message, and refresh the page.
  async function act(method, url, body) {
    try {
      const data = await api(method, url, body);
      if (data.message) setMessage(data.message);
    } catch (error) {
      setMessage(error.message);
    }
    await refresh();
  }

  function move(pageId, documentId, beforeId) {
    return act("POST", `/api/page/${pageId}/move`, {document: documentId, before: beforeId});
  }

  function confirmThen(question, action) {
    if (window.confirm(question)) action();
  }

  // --- status and polling -----------------------------------------------------------------------

  function showStatus(state) {
    $("#scanner").textContent = `Scanner: ${state.scanner}`;
    if (state.busy) setMessage(state.message || "Scanning...");
    else setMessage(state.message);
    const busy = state.busy || state.pending;
    $("#scan-button").disabled = busy;
    $("#pending").hidden = !state.pending;
    $("#scan-form").hidden = state.pending;
  }

  // One refresh loop only: every refresh cancels the next scheduled one before it schedules its own.
  function schedule(ms) {
    clearTimeout(timer);
    timer = setTimeout(refresh, ms);
  }

  async function refresh() {
    try {
      const state = await api("GET", "/api/state");
      showStatus(state);
      const json = JSON.stringify(state.documents);
      // Do not redraw while a page is dragged: the drop would land on a different card.
      if (json !== lastJson && dragging === null) {
        lastJson = json;
        renderDocuments(state.documents);
      }
      schedule(state.busy || state.pending ? 2000 : 5000);
    } catch (error) {
      setMessage(`Connection problem: ${error.message}`);
      schedule(5000);
    }
  }

  // --- batch rendering --------------------------------------------------------------------------

  function renderDocuments(documents) {
    const box = $("#documents");
    box.replaceChildren();
    if (documents.length === 0) {
      box.append(el("p", {class: "hint", text: "The batch is empty."}));
    }
    for (const doc of documents) box.append(renderDocument(doc, documents));
    box.append(newDocumentZone());
  }

  function renderDocument(doc, documents) {
    const included = doc.pages.filter((page) => page.include).length;
    const title = el("input", {type: "text", class: "title", maxlength: "120", value: doc.title,
      "aria-label": "Document title"});
    title.addEventListener("change", () => {
      if (title.value.trim() !== doc.title) act("POST", `/api/document/${doc.id}/title`, {title: title.value});
    });
    const send = el("button", {type: "button", class: "send", disabled: included === 0,
      text: `Send to Paperless (${included} page${included === 1 ? "" : "s"})`,
      onclick: () => act("POST", `/api/document/${doc.id}/send`)});
    const discard = el("button", {type: "button", text: "Discard document",
      onclick: () => confirmThen("Discard this document and all its pages?",
        () => act("POST", `/api/document/${doc.id}/delete`))});
    const head = el("div", {class: "doc-head"}, title, send, discard);

    const pages = el("div", {class: "pages", "data-document": doc.id});
    // Dropping on the empty part of a document adds the page at the end.
    pages.addEventListener("dragover", (event) => {
      if (dragging !== null) event.preventDefault();
    });
    pages.addEventListener("drop", (event) => {
      event.preventDefault();
      if (dragging !== null) move(dragging, doc.id, null);
    });
    doc.pages.forEach((page, index) => pages.append(renderPage(page, doc, index, documents)));
    return el("section", {class: "doc"}, head, pages);
  }

  function renderPage(page, doc, index, documents) {
    const last = doc.pages.length - 1;
    const card = el("div", {class: `page${page.include ? "" : " excluded"}`, draggable: true, "data-page": page.id});
    card.addEventListener("dragstart", (event) => {
      dragging = page.id;
      event.dataTransfer.effectAllowed = "move";
      event.dataTransfer.setData("text/plain", page.id);
      card.classList.add("dragging");
    });
    card.addEventListener("dragend", () => {
      dragging = null;
      card.classList.remove("dragging");
      document.querySelectorAll(".drop-before").forEach((node) => node.classList.remove("drop-before"));
      lastJson = "";   // redraw with the server state now that the drag is over
      refresh();
    });
    card.addEventListener("dragover", (event) => {
      if (dragging !== null && dragging !== page.id) {
        event.preventDefault();
        card.classList.add("drop-before");
      }
    });
    card.addEventListener("dragleave", () => card.classList.remove("drop-before"));
    card.addEventListener("drop", (event) => {
      event.preventDefault();
      event.stopPropagation();
      card.classList.remove("drop-before");
      if (dragging !== null && dragging !== page.id) move(dragging, doc.id, page.id);
    });

    const img = el("img", {src: `/api/page/${page.id}/thumb`, alt: `Page ${index + 1}`, loading: "lazy",
      draggable: false});
    const number = el("span", {class: "number", text: `${index + 1}`});
    const badges = [];
    if (page.blank) badges.push(el("span", {class: "badge", text: "blank"}));
    if (page.colour) badges.push(el("span", {class: "badge", text: "colour"}));

    const include = el("input", {type: "checkbox", checked: page.include, "aria-label": "Include in document"});
    include.addEventListener("change", () => act("POST", `/api/page/${page.id}/update`, {include: include.checked}));
    const crop = el("input", {type: "checkbox", checked: page.crop, disabled: !page.cropable,
      "aria-label": "Crop to content"});
    crop.addEventListener("change", () => act("POST", `/api/page/${page.id}/update`, {crop: crop.checked}));
    const toggles = el("div", {class: "toggles"},
      el("label", {}, include, " include"),
      el("label", {}, crop, " crop"));

    const targets = el("select", {"aria-label": "Move page to document"},
      el("option", {value: "", text: "Move to…", disabled: true, selected: true}),
      ...documents.filter((other) => other.id !== doc.id).map((other) => el("option", {value: other.id, text: other.title})),
      el("option", {value: NEW_DOCUMENT, text: "New document"}));
    targets.addEventListener("change", () => move(page.id, targets.value, null));

    const buttons = el("div", {class: "buttons"},
      el("button", {type: "button", title: "Move left", "aria-label": "Move left", disabled: index === 0,
        text: "◀", onclick: () => move(page.id, doc.id, doc.pages[index - 1].id)}),
      el("button", {type: "button", title: "Move right", "aria-label": "Move right", disabled: index === last,
        text: "▶", onclick: () => move(page.id, doc.id, index + 2 <= last ? doc.pages[index + 2].id : null)}),
      el("button", {type: "button", title: "Remove page", "aria-label": "Remove page", text: "✕",
        onclick: () => confirmThen("Remove this page from the batch?", () => act("POST", `/api/page/${page.id}/discard`))}));

    card.append(number, img, el("div", {class: "badges"}, ...badges), toggles, targets, buttons);
    return card;
  }

  function newDocumentZone() {
    const zone = el("div", {class: "new-document", text: "New document (drop a page here to split it off)"});
    zone.addEventListener("dragover", (event) => {
      if (dragging !== null) {
        event.preventDefault();
        zone.classList.add("active");
      }
    });
    zone.addEventListener("dragleave", () => zone.classList.remove("active"));
    zone.addEventListener("drop", (event) => {
      event.preventDefault();
      zone.classList.remove("active");
      if (dragging !== null) move(dragging, NEW_DOCUMENT, null);
    });
    return zone;
  }

  // --- wiring -----------------------------------------------------------------------------------

  $("#scan-form").addEventListener("submit", (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    act("POST", "/api/scan", {
      source: form.source.value,
      sides: form.sides.value,
      color: form.color.value,
      layout: form.layout.value,
      append: form.append.checked,
    });
  });
  // "Add to the last document" only applies to one document for the scan.
  const syncAppend = () => {
    const form = $("#scan-form");
    form.append.disabled = form.layout.value !== "document";
    if (form.append.disabled) form.append.checked = false;
  };
  document.querySelectorAll('input[name="layout"]').forEach((radio) => radio.addEventListener("change", syncAppend));
  syncAppend();
  $("#continue-button").addEventListener("click", () => act("POST", "/api/scan/continue"));
  $("#cancel-button").addEventListener("click", () => act("POST", "/api/scan/cancel"));
  $("#new-document").addEventListener("click", () => act("POST", "/api/document"));

  refresh();
})();
