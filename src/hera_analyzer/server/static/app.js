/* The little the pages need besides htmx and the table sorting. */
(() => {
  // the keyboard support of sortable tables is set up on page load: do it for the tables htmx swaps in too
  document.addEventListener("htmx:load", (event) => {
    const element = event.detail.elt;
    const tables = [...element.querySelectorAll("table.sortable")];
    if (element.matches("table.sortable")) tables.push(element);
    enhanceSortableAccessibility(tables);
  });

  document.addEventListener("DOMContentLoaded", () => {
    // behind a reverse proxy the server may not know the address the browser uses
    for (const area of document.querySelectorAll("textarea[data-base-url]")) {
      area.value = area.value.replaceAll(area.dataset.baseUrl, location.origin);
    }
  });

  document.addEventListener("click", async (event) => {
    const button = event.target.closest("button[data-copy]");
    if (!button) return;
    const area = document.getElementById(button.dataset.copy);
    const label = button.textContent;
    let copied;
    try {
      await navigator.clipboard.writeText(area.value);
      copied = true;
    } catch {
      // browsers offer the clipboard only over HTTPS or on this machine: use the older way
      area.select();
      copied = document.execCommand("copy");
    }
    button.textContent = copied ? "Copied" : "Press Ctrl+C to copy";
    setTimeout(() => { button.textContent = label; }, 2000);
  });
})();
