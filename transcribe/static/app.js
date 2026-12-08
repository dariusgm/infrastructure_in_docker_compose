// Upload form and the file list. The list is refreshed every few seconds, so the transcripts appear
// when the worker has finished them. Elements are updated in place, so a text box the user is
// reading keeps its selection.
(() => {
  const HEADERS = { "X-Requested-With": "transcribe-page" };
  const LABEL = { queued: "wartet", running: "wird verarbeitet", done: "fertig", failed: "Fehler" };
  const REFRESH_MS = 3000;

  const form = document.getElementById("upload");
  const send = document.getElementById("send");
  const message = document.getElementById("message");
  const list = document.getElementById("jobs");
  const empty = document.getElementById("empty");
  const items = new Map();

  function showMessage(text, isError) {
    message.textContent = text;
    message.className = isError ? "error" : "";
  }

  function build(job) {
    const item = document.createElement("article");
    item.className = "job";

    const head = document.createElement("div");
    head.className = "job-head";
    const name = document.createElement("span");
    name.className = "name";
    const status = document.createElement("span");
    status.className = "status";
    head.append(name, status);

    const text = document.createElement("textarea");
    text.readOnly = true;
    text.setAttribute("aria-label", "Text von " + job.name);

    item.append(head, text);
    item._refs = { name, status, text };
    return item;
  }

  function update(item, job) {
    const { name, status, text } = item._refs;
    name.textContent = job.name;
    status.textContent = LABEL[job.status] || job.status;
    status.className = "status " + job.status;
    if (job.status === "failed" && job.error) {
      status.title = job.error;
    }
    // Leave the box alone while the user is in it, so a selection is not lost.
    if (document.activeElement !== text && text.value !== job.text) {
      text.value = job.text;
    }
  }

  function render(jobs) {
    const seen = new Set();
    let previous = null;
    for (const job of jobs) {
      seen.add(job.id);
      let item = items.get(job.id);
      if (!item) {
        item = build(job);
        items.set(job.id, item);
      }
      update(item, job);
      // Move the element only when it is out of place.
      const expected = previous ? previous.nextSibling : list.firstChild;
      if (expected !== item) {
        list.insertBefore(item, expected);
      }
      previous = item;
    }
    for (const [id, item] of items) {
      if (!seen.has(id)) {
        item.remove();
        items.delete(id);
      }
    }
    empty.hidden = jobs.length > 0;
  }

  async function refresh() {
    try {
      const response = await fetch("/api/jobs", { cache: "no-store" });
      if (!response.ok) throw new Error("HTTP " + response.status);
      render(await response.json());
    } catch (error) {
      showMessage("Liste konnte nicht geladen werden: " + error.message, true);
    }
  }

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    send.disabled = true;
    showMessage("Wird hochgeladen …", false);
    try {
      const response = await fetch("/api/jobs", {
        method: "POST",
        headers: HEADERS,
        body: new FormData(form),
      });
      const body = await response.json().catch(() => ({}));
      if (!response.ok) {
        showMessage(body.error || ("Fehler beim Hochladen (HTTP " + response.status + ")."), true);
        return;
      }
      showMessage(body.added + " Datei(en) hochgeladen. Die Umwandlung läuft im Hintergrund.", false);
      form.reset();
      await refresh();
    } catch (error) {
      showMessage("Hochladen fehlgeschlagen: " + error.message, true);
    } finally {
      send.disabled = false;
    }
  });

  refresh();
  setInterval(refresh, REFRESH_MS);
})();
