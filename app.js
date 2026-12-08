"use strict";

const ui = Object.fromEntries(
  ["source", "duplex", "fine", "contrast", "auto", "continuation", "scan", "status",
    "instruction", "count", "empty", "pages", "cancel-pass", "send", "photo",
    "restore", "connection", "scanner-note", "preview", "preview-title", "preview-image", "rotate"]
    .map(id => [id, document.getElementById(id)])
);
const sourceButtons = [...document.querySelectorAll("button[data-mode]")];
let state;
let waiting = false;
let rendered = "";
let error = "";
let previousFrontCount = 0;
let openPage = null;

function sourceInstructions(glassPending, fronts) {
  if (glassPending) return "Feeder pages are saved. Check the receipt on the glass, then retry.";
  if (!fronts.length) return "";
  if (state.duplex_source === "ADF") return "Reload the backs face up, with the first sheet first.";
  return "Turn the sheet over on the glass, then scan the back.";
}

function pageUrl(page, prefix) {
  return prefix + page + "?r=" + (state.page_revisions?.[page] || 0);
}

function previewPage(page, label) {
  openPage = page;
  ui["preview-title"].textContent = label;
  ui["preview-image"].src = pageUrl(page, "detail/");
  ui["preview-image"].alt = label;
  ui.preview.showModal();
  render();
}

function drawPages(pages, fronts, canRemove) {
  const key = JSON.stringify([pages, fronts, canRemove, state.page_revisions]);
  if (key === rendered) return;
  rendered = key;
  ui.pages.replaceChildren();
  [...pages, ...fronts].forEach((page, index) => {
    const li = document.createElement("li");
    const label = index < pages.length ? "Page " + (index + 1) : "Front " + (index - pages.length + 1);
    const zoom = document.createElement("button");
    zoom.type = "button";
    zoom.className = "zoom";
    zoom.setAttribute("aria-label", "Preview " + label);
    zoom.addEventListener("click", () => previewPage(page, label));
    const image = document.createElement("img");
    image.src = pageUrl(page, "page/");
    image.alt = "";
    image.loading = "lazy";
    zoom.append(image);
    const meta = document.createElement("div");
    meta.className = "page-meta";
    meta.append(label);
    if (index < pages.length) {
      const remove = document.createElement("button");
      remove.type = "button";
      remove.textContent = "Remove";
      remove.disabled = !canRemove;
      remove.setAttribute("aria-label", "Remove " + label);
      remove.addEventListener("click", () => request("remove", {page}));
      meta.append(remove);
    }
    li.append(zoom, meta);
    ui.pages.append(li);
  });
}

function render() {
  if (!state) return;
  const {pages, fronts, queue} = state;
  const busy = state.busy || waiting;
  const glassPending = Boolean(state.glass_pending);
  const count = pages.length + fronts.length;
  const editable = !busy && !queue && !fronts.length;
  const locked = !editable || glassPending;

  if (previousFrontCount && !fronts.length) ui.duplex.checked = false;
  previousFrontCount = fronts.length;

  ui.connection.dataset.state = busy ? "working" : "ready";
  ui.connection.lastChild.nodeValue = busy ? " Working" : " Console ready";
  ui["scanner-note"].hidden = state.scanner_configured;
  ui.rotate.hidden = false;
  ui.rotate.disabled = busy || !!queue || !openPage;
  if (openPage && ui.preview.open) {
    if (pages.includes(openPage) || fronts.includes(openPage)) {
      const updated = pageUrl(openPage, "detail/");
      if (ui["preview-image"].getAttribute("src") !== updated) ui["preview-image"].src = updated;
    } else {
      ui.preview.close();
    }
  }
  ui.contrast.disabled = ui.fine.disabled = ui.duplex.disabled = ui.auto.disabled = locked;
  const continuing = glassPending || !!fronts.length;
  ui.source.hidden = continuing;
  ui.continuation.hidden = !continuing;
  for (const button of sourceButtons) {
    button.disabled = busy || !!queue || !state.scanner_configured;
  }
  ui.scan.disabled = busy || !!queue;
  ui.send.disabled = busy || continuing || !pages.length;
  ui.send.textContent = queue ? "Retry send" : state.paperless_output ? "Send to Paperless" : "Save PDF";
  ui.photo.disabled = locked;
  ui.restore.hidden = !state.removed;
  ui.restore.disabled = !editable;
  ui["cancel-pass"].hidden = !glassPending && !fronts.length;
  ui["cancel-pass"].disabled = busy || !!queue;
  ui["cancel-pass"].textContent = glassPending ? "Skip glass pass" : "Discard front pass";

  ui.instruction.textContent = sourceInstructions(glassPending, fronts);
  ui.instruction.hidden = !continuing;
  ui.scan.textContent = busy ? "Working…" : glassPending ? "Retry glass" : "Scan backs";
  ui.count.textContent = count + (count === 1 ? " page" : " pages");
  ui.empty.hidden = count > 0;
  ui.pages.hidden = count === 0;
  ui.status.dataset.error = String(Boolean(error));
  ui.status.textContent = error || state.message || "";
  drawPages(pages, fronts, editable);
}

async function refresh() {
  const response = await fetch("state", {cache: "no-store"});
  if (!response.ok) throw new Error("The scan console is unreachable.");
  state = await response.json();
  render();
}

function offline() {
  ui.connection.dataset.state = "offline";
  ui.connection.lastChild.nodeValue = " Disconnected";
  sourceButtons.forEach(button => { button.disabled = true; });
  ui.scan.disabled = ui.send.disabled = ui.photo.disabled = true;
  ui.status.textContent = "Can’t reach the scan console. Check that the server is running.";
}

async function request(action, body, contentType = "application/json") {
  if (waiting || !state || state.busy) return;
  error = "";
  waiting = true;
  render();
  try {
    const response = await fetch(action, {
      method: "POST",
      headers: {"Content-Type": contentType, "X-Text-Contrast": ui.contrast.checked ? "1" : "0"},
      body: contentType === "application/json" ? JSON.stringify(body) : body,
    });
    if (!response.ok) {
      const detail = await response.text();
      if (detail && response.headers.get("Content-Type") === "application/json") {
        throw new Error(JSON.parse(detail).error || "The action failed.");
      }
      throw new Error("The scan console rejected this request.");
    }
  } catch (failure) {
    error = failure.message;
  } finally {
    waiting = false;
  }
  try {
    await refresh();
  } catch (_) {
    offline();
  }
}

function scan(mode) {
  const bundle = mode === "bundle" || mode === "bundle-short";
  const short = mode === "short";
  request("scan", {
    source: bundle ? "ADF" : short ? "Flatbed" : mode,
    duplex: !short && ui.duplex.checked,
    short_receipts: short || mode === "bundle-short",
    dpi: ui.fine.checked ? 600 : 300,
    contrast: ui.contrast.checked,
    bundle,
    auto_send: bundle && ui.auto.checked,
  });
}

sourceButtons.forEach(button => button.addEventListener("click", () => scan(button.dataset.mode)));
ui.scan.addEventListener("click", () => scan(state?.duplex_source || "Flatbed"));
ui.send.addEventListener("click", () => request("send", {}));
ui.restore.addEventListener("click", () => request("restore", {}));
ui["cancel-pass"].addEventListener("click", () => request("undo", {}));
ui.photo.addEventListener("change", () => {
  const file = ui.photo.files[0];
  if (!file) return;
  const type = file.type || (/\.heif?c?$/i.test(file.name) ? "image/heic" : "application/octet-stream");
  ui.photo.value = "";
  request("photo", file, type);
});
ui.rotate.addEventListener("click", () => {
  if (openPage) request("rotate", {page: openPage});
});
ui.preview.addEventListener("close", () => {
  openPage = null;
  ui["preview-image"].removeAttribute("src");
});
const poll = async () => {
  try {
    await refresh();
  } catch (_) {
    offline();
  } finally {
    setTimeout(poll, 1200);
  }
};
poll();
