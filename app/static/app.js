// Small progressive enhancements; the portal works without JS.
document.addEventListener("click", (e) => {
  const add = e.target.closest("[data-add-line]");
  if (add) {
    e.preventDefault();
    const tbody = document.getElementById(add.dataset.addLine);
    const row = tbody.querySelector("tr").cloneNode(true);
    row.querySelectorAll("input").forEach((i) => (i.value = ""));
    tbody.appendChild(row);
    recalc(tbody);
  }
  const del = e.target.closest("[data-del-line]");
  if (del) {
    e.preventDefault();
    const tbody = del.closest("tbody");
    if (tbody.rows.length > 1) del.closest("tr").remove();
    else del.closest("tr").querySelectorAll("input").forEach((i) => (i.value = ""));
    recalc(tbody);
  }
});

document.addEventListener("input", (e) => {
  const tbody = e.target.closest("tbody[data-quote]");
  if (tbody) recalc(tbody);
});

function recalc(tbody) {
  let total = 0;
  tbody.querySelectorAll("input[name=line_amount]").forEach((i) => (total += parseFloat(i.value) || 0));
  const out = document.getElementById(tbody.id + "-total");
  if (out) out.textContent = total.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

document.addEventListener("submit", (e) => {
  const msg = e.target.dataset.confirm;
  if (msg && !confirm(msg)) e.preventDefault();
});

// Dropdowns that save as soon as they change (kept out of inline handlers so the CSP can forbid inline script).
document.addEventListener("change", (e) => {
  if (e.target.matches("select[data-autosubmit]")) e.target.form.submit();
});

// Real-time staff SSE notifications & live patient message indicator
(function initStaffRealtime() {
  const bell = document.querySelector(".topbar .bell");
  if (!bell || typeof EventSource === "undefined") return;

  function bumpBadge(selector, parentEl, cls) {
    let el = document.querySelector(selector);
    if (el) {
      el.textContent = String((parseInt(el.textContent || "0", 10) || 0) + 1);
    } else if (parentEl) {
      el = document.createElement("span");
      el.className = cls;
      el.textContent = "1";
      parentEl.appendChild(el);
    }
  }

  function showLiveToast(text, href) {
    let box = document.getElementById("wcg-live-toast");
    if (!box) {
      box = document.createElement("div");
      box.id = "wcg-live-toast";
      box.style.cssText =
        "position:fixed;bottom:20px;right:20px;z-index:9999;max-width:360px;background:#0f2744;color:#fff;" +
        "padding:12px 16px;border-radius:10px;box-shadow:0 8px 24px rgba(15,39,68,0.25);font-size:13px;" +
        "display:flex;align-items:center;gap:12px;";
      document.body.appendChild(box);
    }
    box.textContent = "";
    const span = document.createElement("span");
    span.textContent = text;
    box.appendChild(span);
    if (href) {
      const a = document.createElement("a");
      a.href = href;
      a.textContent = "View";
      a.style.cssText = "color:#6ee7d8;font-weight:700;text-decoration:underline;white-space:nowrap;";
      box.appendChild(a);
    }
    clearTimeout(box._timer);
    box._timer = setTimeout(() => {
      if (box.parentNode) box.remove();
    }, 8000);
  }

  const es = new EventSource("/api/staff/events");
  es.onmessage = (e) => {
    let evt;
    try {
      evt = JSON.parse(e.data);
    } catch {
      return;
    }
    if (!evt || evt.type === "connected") return;

    if (evt.type === "staff_notification") {
      bumpBadge(".topbar .bell .dot", bell, "dot");
      const navNotif = document.querySelector('a.nav-item[href="/notifications"]');
      bumpBadge('a.nav-item[href="/notifications"] .badge', navNotif, "badge b-red");
      if (evt.text) showLiveToast(evt.text, evt.link || "/notifications");
    }

    if (evt.type === "message_created" && evt.direction === "in" && evt.case_pk) {
      const onThisCase = window.location.pathname === `/cases/${evt.case_pk}`;
      if (onThisCase) {
        const activeTag = document.activeElement ? document.activeElement.tagName : "";
        const isTyping = activeTag === "TEXTAREA" || activeTag === "INPUT";
        if (!isTyping) {
          window.location.reload();
        } else {
          showLiveToast(`New message from ${evt.sender_name || "patient"}`, `#comms`);
        }
      }
    }
  };
})();
