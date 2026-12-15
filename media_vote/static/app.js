// media-vote: progressive enhancement only. Every form works without this file.
"use strict";

document.addEventListener("submit", async (ev) => {
  const form = ev.target;
  if (!form.classList || !form.classList.contains("js-post")) return;
  ev.preventDefault();
  const button = form.querySelector("button");
  if (button) button.disabled = true;
  try {
    const res = await fetch(form.action, {
      method: "POST",
      body: new FormData(form),
      headers: { "X-Requested-With": "fetch", "Accept": "application/json" },
      credentials: "same-origin",
    });
    const card = form.closest(".card, li");
    if (res.ok) {
      const data = await res.json();
      if (card) {
        card.classList.add("done");
        const note = document.createElement("p");
        note.className = "note";
        note.textContent = data.message || "OK";
        card.appendChild(note);
        card.querySelectorAll("button").forEach((b) => (b.disabled = true));
      }
    } else {
      if (button) button.disabled = false;
      if (card) card.classList.add("failed");
      alert(res.status === 409 ? "This changed in the meantime. Reload the page." : "Error " + res.status);
    }
  } catch (e) {
    if (button) button.disabled = false;
    form.submit();
  }
});

// Quick Connect: poll until the code was approved in Jellyfin.
(function () {
  const box = document.getElementById("qc");
  if (!box) return;
  const url = box.dataset.status;
  const state = document.getElementById("qc-state");
  let tries = 0;
  const tick = async () => {
    tries += 1;
    try {
      const res = await fetch(url, { credentials: "same-origin", headers: { "Accept": "application/json" } });
      const data = await res.json();
      if (data.state === "ok") { window.location = data.next || "/"; return; }
      if (data.state === "expired") { if (state) state.textContent = "Expired. Reload."; return; }
    } catch (e) { /* keep polling */ }
    if (tries < 200) setTimeout(tick, 3000);
  };
  setTimeout(tick, 3000);
})();
