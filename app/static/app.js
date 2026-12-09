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
