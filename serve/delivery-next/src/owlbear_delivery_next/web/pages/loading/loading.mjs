// The one loading indicator of every page: in #page from the first paint until the page's first render replaces it,
// and in an All projects scope row while that scope is read. Each page imports this in its head, before PDS loads,
// so it shows before the shared project list is read.
import { html, render } from "/assets/lit-html/3.3.3/lit-html.js";

// It looks and is named the same wherever it shows. PDS reads its aria attribute as JSON with single quotes swapped
// for double ones, so the label holds no quote and no colon.
export function loading() {
  return html`<p-spinner size="md" aria="{ 'aria-label': 'Loading' }"></p-spinner>`;
}

// A page renders into #page with lit-html, so its first render replaces this one. Until the spinner has drawn or
// was replaced, #page's data-loading keeps the headline hidden (base.css), never showing it bare; a mutation
// observer clears it before the next frame, so both show in the same one.
const page = document.getElementById("page");
if (page) {
  render(loading(), page);
  const spinner = page.querySelector("p-spinner");
  const drawn = () => !spinner.isConnected || spinner.classList.contains("hydrated");
  page.toggleAttribute("data-loading", true);
  const watch = new MutationObserver(() => {
    if (!drawn()) return;
    page.removeAttribute("data-loading");
    watch.disconnect();
  });
  watch.observe(page, { childList: true });
  watch.observe(spinner, { attributes: true, attributeFilter: ["class"] });
}
