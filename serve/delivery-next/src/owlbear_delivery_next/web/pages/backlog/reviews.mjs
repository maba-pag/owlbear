import { html, nothing } from "/assets/lit-html/3.3.3/lit-html.js";

// The untriaged entries the Suppression review filed, folded below Open. Nothing when none passes the filters.
export function reviews(entries, listed) {
  if (!entries.length) return nothing;
  return html`<details id="suppression-reviews" class="later">
    <summary id="reviews-title">Suppression reviews (${entries.length})</summary>
    ${listed}
  </details>`;
}
