// Shows a "Loading…" row in a table body while its data is fetched, so lists
// never look empty during a slow request. The row is removed as soon as the
// page renders its rows (they replace the tbody's children) or when the
// returned done() is called.
window.showTableLoading = function showTableLoading(tbody, message = "Loading…") {
  if (!tbody) return () => {};
  const table = tbody.closest("table");
  const columns = Math.max(
    1,
    table?.querySelector("thead tr")?.children.length || 1,
  );
  const row = document.createElement("tr");
  row.className = "table-loading-row";
  const cell = document.createElement("td");
  cell.colSpan = columns;
  const spinner = document.createElement("span");
  spinner.className = "loading-spinner";
  spinner.setAttribute("aria-hidden", "true");
  const label = document.createElement("span");
  label.textContent = message;
  cell.append(spinner, label);
  row.append(cell);
  tbody.replaceChildren(row);
  table?.setAttribute("aria-busy", "true");
  return function done() {
    table?.removeAttribute("aria-busy");
    if (row.isConnected) row.remove();
  };
};
