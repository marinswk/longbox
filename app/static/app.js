// Instant search dialog (Ctrl+K, "/", or the search field at the top).
const lbSearch = (() => {
  const box = document.getElementById("lb-search");
  const input = document.getElementById("lb-search-q");
  const results = () => [...box.querySelectorAll("#search-suggest a")];

  function open() {
    if (box.open) return;
    box.showModal();
    input.select();
    if (!results().length) htmx.trigger(input, "search");
  }
  function mark(link) {
    results().forEach((a) => a.toggleAttribute("data-on", a === link));
    if (link) link.scrollIntoView({ block: "nearest" });
  }
  document.addEventListener("keydown", (e) => {
    const typing = e.target.closest?.("input, textarea, select, [contenteditable]");
    if ((e.ctrlKey || e.metaKey) && !e.shiftKey && !e.altKey && e.key.toLowerCase() === "k") { e.preventDefault(); open(); }
    else if (e.key === "/" && !typing && !e.ctrlKey && !e.metaKey && !document.querySelector("dialog[open]")) { e.preventDefault(); open(); }
  });
  input.addEventListener("keydown", (e) => {
    const all = results(), at = all.findIndex((a) => a.hasAttribute("data-on"));
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      if (all.length) mark(all[(at + (e.key === "ArrowDown" ? 1 : at < 0 ? 0 : -1) + all.length) % all.length]);
    } else if (e.key === "Enter" && at >= 0) { e.preventDefault(); all[at].click(); }
  });
  // A click on the backdrop lands on the dialog itself.
  box.addEventListener("click", (e) => { if (e.target === box) box.close(); });
  return { open, close: () => box.close() };
})();
window.lbSearch = lbSearch;

// Filter sheet on the library and series lists.
function lbFiltersToggle(open) {
  const sheet = document.getElementById("lb-filters-aside");
  const back = document.getElementById("lb-filters-backdrop");
  if (!sheet || !back) return;
  const on = open === undefined ? !sheet.classList.contains("open") : !!open;
  sheet.classList.toggle("open", on);
  back.classList.toggle("open", on);
  document.body.style.overflow = on ? "hidden" : "";
  if (on) sheet.querySelector("summary, input")?.focus({ preventScroll: true });
  else document.getElementById("lb-filters-fab")?.focus({ preventScroll: true });
}
document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape") return;
  if (document.querySelector(".lb-filters-drawer.open")) lbFiltersToggle(false);
  document.querySelectorAll("details.menu[open]").forEach((d) => (d.open = false));
});
document.addEventListener("click", (e) => {
  document.querySelectorAll("details.menu[open]").forEach((d) => { if (!d.contains(e.target)) d.open = false; });
});
function lbFilterList(input) {
  const q = input.value.toLowerCase();
  input.parentElement.querySelectorAll("li").forEach((li) => { li.hidden = !li.dataset.name.includes(q); });
}

// Remember the list someone came from, so a comic page can lead back to it.
function lbRememberList() {
  const n = document.querySelector("[data-lb-list] [data-lb-count]")?.dataset.lbCount;
  if (n === undefined) return;
  const shown = document.getElementById("lb-show-count");
  if (shown) shown.textContent = n;
  const filtered = !!document.querySelector("[data-lb-list] .tags");
  const word = document.querySelector("[data-lb-list]").dataset.lbList.slice(1);
  sessionStorage.setItem("lbBack", JSON.stringify({
    url: location.pathname + location.search,
    text: filtered ? `Back to ${n} result${n === "1" ? "" : "s"}` : `Back to ${word}`,
  }));
}
lbRememberList();
// After the address is updated too, which happens once a swap has settled.
document.addEventListener("htmx:replacedInHistory", lbRememberList);
document.addEventListener("htmx:afterSettle", lbRememberList);
{
  const link = document.getElementById("lb-back");
  const last = JSON.parse(sessionStorage.getItem("lbBack") || "null");
  const from = document.referrer.startsWith(location.origin) ? document.referrer.slice(location.origin.length) : "";
  const onSeries = location.pathname.startsWith("/series/");
  let back = null;
  if (!onSeries && /^\/series\/\d+/.test(from)) back = { url: from, text: "Back to the series" };
  else if (last && last.url.startsWith("/series") === onSeries) back = last;
  if (link && back) {
    link.href = back.url;
    link.querySelector("span").textContent = back.text;
    link.addEventListener("click", (e) => {
      if (from !== back.url || e.ctrlKey || e.metaKey || e.shiftKey) return;
      e.preventDefault();
      history.back();   // keeps the scroll position
    });
  }
}

// Tabs on the series page. "#issue-checklist" in the address opens the second one.
{
  const tabs = [...document.querySelectorAll('[role="tab"]')];
  const pick = (tab, focus) => {
    tabs.forEach((t) => {
      t.setAttribute("aria-selected", t === tab);
      t.tabIndex = t === tab ? 0 : -1;
      document.getElementById(t.getAttribute("aria-controls")).hidden = t !== tab;
    });
    if (focus) tab.focus();
  };
  tabs.forEach((tab, i) => {
    tab.addEventListener("click", () => {
      pick(tab);
      history.replaceState(history.state, "", i ? "#issue-checklist" : location.pathname + location.search);
    });
    tab.addEventListener("keydown", (e) => {
      if (e.key === "ArrowRight" || e.key === "ArrowLeft") pick(tabs[(i + 1) % tabs.length], true);
    });
  });
  if (tabs.length && location.hash === "#issue-checklist") pick(tabs[1]);
}
