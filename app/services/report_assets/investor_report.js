/* Progressive enhancement only. All report content is readable without JavaScript. */
(function () {
  "use strict";
  var query = document.getElementById("stock-query");
  var filter = document.getElementById("stock-filter");
  var counter = document.getElementById("shown-count");
  if (query && filter) document.documentElement.classList.add("report-interactive");
  function update() {
    if (!query || !filter) return;
    var term = query.value.trim().toLocaleLowerCase();
    var choice = filter.value;
    var count = 0;
    document.querySelectorAll("[data-stock-row]").forEach(function (row) {
      var matches = (row.dataset.search || "").includes(term);
      var flags = (row.dataset.flags || "").split(" ");
      matches = matches && (choice === "all" || flags.includes(choice));
      row.hidden = !matches;
      if (matches && row.dataset.stockRow === "desktop") count += 1;
    });
    if (counter) counter.textContent = count + "종목 표시";
  }
  if (query) query.addEventListener("input", update);
  if (filter) filter.addEventListener("change", update);
  function reveal() {
    var id;
    try { id = decodeURIComponent(window.location.hash.slice(1)); }
    catch (_) { return; }
    var target = document.getElementById(id);
    if (target && target.tagName === "DETAILS") target.open = true;
  }
  document.addEventListener("click", function (event) {
    var anchor = event.target.closest("a[data-stock-link]");
    if (!anchor) return;
    var target = document.getElementById(anchor.getAttribute("href").slice(1));
    if (target && target.tagName === "DETAILS") target.open = true;
  });
  window.addEventListener("hashchange", reveal);
  update();
  reveal();
}());
