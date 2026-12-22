// media-vote: progressive enhancement only. Every form works without this file.
"use strict";

async function postForm(form) {
  const res = await fetch(form.action, {
    method: "POST",
    body: new FormData(form),
    headers: { "X-Requested-With": "fetch", "Accept": "application/json" },
    credentials: "same-origin",
  });
  return res;
}

document.addEventListener("submit", async (ev) => {
  const form = ev.target;
  if (!form.classList || !form.classList.contains("js-post")) return;
  if (form.closest(".deck-on")) return; // the deck handles its own cards
  ev.preventDefault();
  const button = form.querySelector("button");
  if (button) button.disabled = true;
  try {
    const res = await postForm(form);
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

// The swipe deck on the home page: one card at a time. Right = the card's data-dir="right"
// action (👍 / keep it), left = "left" (👎 / it can go), up = "up" (skip; on a request card a
// client-side "later" that moves the card to the back). Buttons and arrow keys do the same.
(function () {
  const deck = document.querySelector(".deck");
  if (!deck || !window.PointerEvent) return;
  const count = document.querySelector(".deck-count");
  const end = document.querySelector(".deck-end");
  const pager = document.querySelector(".pager");
  const TH = 90; // px to count as a swipe
  deck.classList.add("deck-on");
  if (pager) pager.hidden = true;

  const live = () => Array.from(deck.querySelectorAll(":scope > .swipe:not(.gone)"));
  const top = () => live()[0];

  // stamps: the text of the card's own buttons, shown while dragging
  deck.querySelectorAll(":scope > .swipe").forEach((card) => {
    ["left", "up", "right"].forEach((dir) => {
      const ctl = card.querySelector(`[data-dir="${dir}"]`);
      if (!ctl) return;
      const s = document.createElement("span");
      s.className = "stamp " + dir;
      s.textContent = (ctl.querySelector("button") || ctl).textContent.trim();
      card.appendChild(s);
    });
  });

  function layout() {
    const cards = live();
    cards.forEach((c, i) => {
      c.classList.toggle("top", i === 0);
      c.classList.toggle("next", i === 1);
      c.style.zIndex = String(cards.length - i);
      c.setAttribute("aria-hidden", i === 0 ? "false" : "true");
      c.querySelectorAll("button").forEach((b) => (b.tabIndex = i === 0 ? 0 : -1));
    });
    if (count) count.textContent = cards.length ? count.dataset.tpl.replace("{n}", String(cards.length)) : "";
    if (end) end.hidden = cards.length > 0;
    deck.hidden = cards.length === 0;
  }

  function stamps(card, dx, dy) {
    const set = (dir, v) => { const s = card.querySelector(".stamp." + dir); if (s) s.style.opacity = String(Math.max(0, Math.min(1, v))); };
    set("right", dx / TH);
    set("left", -dx / TH);
    set("up", Math.abs(dx) < TH ? -dy / TH : 0);
  }

  function place(card, dx, dy, animate) {
    card.style.transition = animate ? "transform .25s ease-out" : "none";
    card.style.transform = `translate(${dx}px, ${dy}px) rotate(${dx / 18}deg)`;
    stamps(card, dx, dy);
  }

  function reset(card) {
    place(card, 0, 0, true);
    setTimeout(() => { card.style.transform = ""; card.style.transition = ""; }, 260);
  }

  // back to the resting place without animating (it is behind other cards or off-screen)
  function settle(card) {
    card.style.transition = "none";
    card.style.transform = "";
    requestAnimationFrame(() => requestAnimationFrame(() => { card.style.transition = ""; }));
  }

  function flyOut(card, dir) {
    const w = window.innerWidth, h = window.innerHeight;
    const to = { right: [w * 1.2, 40], left: [-w * 1.2, 40], up: [0, -h * 1.1] }[dir];
    place(card, to[0], to[1], true);
    return new Promise((r) => setTimeout(r, 260));
  }

  async function act(card, dir) {
    if (!card || card.dataset.busy) return;
    const ctl = card.querySelector(`[data-dir="${dir}"]`);
    if (!ctl) { reset(card); return; }
    card.dataset.busy = "1";
    await flyOut(card, dir);
    if (ctl.tagName !== "FORM") {
      // "later": back of the deck, asked again on the next visit
      settle(card);
      stamps(card, 0, 0);
      deck.appendChild(card);
      delete card.dataset.busy;
      layout();
      return;
    }
    card.classList.add("gone");
    layout();
    try {
      const res = await postForm(ctl);
      if (!res.ok) throw new Error(res.status === 409 ? "This changed in the meantime. Reload the page." : "Error " + res.status);
    } catch (e) {
      // put it back on top and say so
      card.classList.remove("gone");
      card.classList.add("failed");
      deck.insertBefore(card, deck.firstChild);
      settle(card);
      stamps(card, 0, 0);
      layout();
      alert(e.message || "Network error. Try again.");
    } finally {
      delete card.dataset.busy;
    }
  }

  // buttons inside the deck
  deck.addEventListener("submit", (ev) => {
    const form = ev.target;
    if (!form.dataset.dir) return;
    ev.preventDefault();
    act(form.closest(".swipe"), form.dataset.dir);
  });
  deck.addEventListener("click", (ev) => {
    const b = ev.target.closest("button[type=button][data-dir]");
    if (b) act(b.closest(".swipe"), b.dataset.dir);
  });

  // dragging the top card
  let drag = null;
  deck.addEventListener("pointerdown", (ev) => {
    const card = ev.target.closest(".swipe.top");
    if (!card || card.dataset.busy || ev.target.closest("button, a, input")) return;
    drag = { card, id: ev.pointerId, x: ev.clientX, y: ev.clientY, dx: 0, dy: 0 };
    card.setPointerCapture(ev.pointerId);
  });
  deck.addEventListener("pointermove", (ev) => {
    if (!drag || ev.pointerId !== drag.id) return;
    drag.dx = ev.clientX - drag.x;
    drag.dy = Math.min(0, ev.clientY - drag.y);
    place(drag.card, drag.dx, drag.dy, false);
  });
  const release = (ev) => {
    if (!drag || ev.pointerId !== drag.id) return;
    const { card, dx, dy } = drag;
    drag = null;
    if (dx > TH) act(card, "right");
    else if (dx < -TH) act(card, "left");
    else if (dy < -TH) act(card, "up");
    else reset(card);
  };
  deck.addEventListener("pointerup", release);
  deck.addEventListener("pointercancel", (ev) => { if (drag && ev.pointerId === drag.id) { const c = drag.card; drag = null; reset(c); } });

  document.addEventListener("keydown", (ev) => {
    if (ev.target.closest && ev.target.closest("input, textarea, select")) return;
    const dir = { ArrowRight: "right", ArrowLeft: "left", ArrowUp: "up" }[ev.key];
    if (dir && top()) { ev.preventDefault(); act(top(), dir); }
  });

  layout();
})();
