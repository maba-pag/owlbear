# Search: Combobox link list

A search field filters a list of navigation links inside a popover. Focus stays in the field: the arrow keys move a highlight through the matches, and Enter or a click opens the highlighted page. Searching for a dealer page by city is used here as an integration example, and the pattern applies whenever search results link to dedicated pages.

- **Type:** Pattern
- **Components:** [`p-heading`](../../../components/p-heading/p-heading.md), [`p-input-search`](../../../components/p-input-search/p-input-search.md), [`p-link-pure`](../../../components/p-link-pure/p-link-pure.md), [`p-popover`](../../../components/p-popover/p-popover.md), [`p-text`](../../../components/p-text/p-text.md)
- **Color schemes:** light and dark – see Conventions
- **Conventions and stylesheet:** shared by all examples, see [examples.md](../../../examples.md)

## Markup

```html
<html lang="en">
  <body class="bg-canvas">
    <main id="main" class="grid-template gap-y-fluid-md py-fluid-lg">
      <div class="col-extended justify-self-center w-full max-w-sm grid gap-static-md">
        <p-heading tag="h1" size="lg">Find a dealer</p-heading>
        <p-text>
          Type a city. The arrow keys move through the matches, and Enter opens the highlighted dealer page.
        </p-text>
        <p-popover
          id="dealer-search-popover"
          arrow="false"
          class="[--p-popover-px:var(--spacing-static-sm)] [--p-popover-py:var(--spacing-static-sm)]"
        >
          <p-input-search
            id="dealer-search"
            name="dealer"
            label="City"
            description="Type a city name to find a dealer nearby."
            hide-label="true"
            placeholder="e.g. Stuttgart"
            auto-complete="off"
            clear
            indicator
            slot="button"
          ></p-input-search>
          <div id="dealer-search-dialog" role="dialog" aria-label="Dealer suggestions">
            <p
              id="dealer-search-empty"
              class="m-0 min-h-[var(--leading-normal)] px-[12px] py-static-sm text-start text-sm text-contrast-medium"
              hidden
            >
              No results found
            </p>
            <ul
              id="dealer-search-results"
              class="m-0 grid list-none gap-static-sm p-0 [--p-link-pure-px:12px] [--p-link-pure-py:var(--spacing-static-sm)] [--p-link-pure-hover-inset-x:0] [--p-link-pure-hover-inset-y:0]"
            >
              <li>
                <p-link-pure icon="arrow-right" align-label="start" stretch>
                  <a href="#dealer-berlin">Berlin</a>
                </p-link-pure>
              </li>
              <li>
                <p-link-pure icon="arrow-right" align-label="start" stretch>
                  <a href="#dealer-berlin-brandenburg">Berlin Brandenburg</a>
                </p-link-pure>
              </li>
              <li>
                <p-link-pure icon="arrow-right" align-label="start" stretch>
                  <a href="#dealer-bochum">Bochum</a>
                </p-link-pure>
              </li>
              <li>
                <p-link-pure icon="arrow-right" align-label="start" stretch>
                  <a href="#dealer-bonn">Bonn</a>
                </p-link-pure>
              </li>
              <li>
                <p-link-pure icon="arrow-right" align-label="start" stretch>
                  <a href="#dealer-dortmund">Dortmund</a>
                </p-link-pure>
              </li>
              <li>
                <p-link-pure icon="arrow-right" align-label="start" stretch>
                  <a href="#dealer-dresden">Dresden</a>
                </p-link-pure>
              </li>
              <li>
                <p-link-pure icon="arrow-right" align-label="start" stretch>
                  <a href="#dealer-duisburg">Duisburg</a>
                </p-link-pure>
              </li>
              <li>
                <p-link-pure icon="arrow-right" align-label="start" stretch>
                  <a href="#dealer-essen">Essen</a>
                </p-link-pure>
              </li>
              <li>
                <p-link-pure icon="arrow-right" align-label="start" stretch>
                  <a href="#dealer-frankfurt">Frankfurt</a>
                </p-link-pure>
              </li>
              <li>
                <p-link-pure icon="arrow-right" align-label="start" stretch>
                  <a href="#dealer-frankfurt-airport">Frankfurt Airport</a>
                </p-link-pure>
              </li>
              <li>
                <p-link-pure icon="arrow-right" align-label="start" stretch>
                  <a href="#dealer-hamburg">Hamburg</a>
                </p-link-pure>
              </li>
              <li>
                <p-link-pure icon="arrow-right" align-label="start" stretch>
                  <a href="#dealer-hamburg-airport">Hamburg Airport</a>
                </p-link-pure>
              </li>
              <li>
                <p-link-pure icon="arrow-right" align-label="start" stretch>
                  <a href="#dealer-köln">Köln</a>
                </p-link-pure>
              </li>
              <li>
                <p-link-pure icon="arrow-right" align-label="start" stretch>
                  <a href="#dealer-leipzig">Leipzig</a>
                </p-link-pure>
              </li>
              <li>
                <p-link-pure icon="arrow-right" align-label="start" stretch>
                  <a href="#dealer-munich">Munich</a>
                </p-link-pure>
              </li>
              <li>
                <p-link-pure icon="arrow-right" align-label="start" stretch>
                  <a href="#dealer-münster">Münster</a>
                </p-link-pure>
              </li>
              <li>
                <p-link-pure icon="arrow-right" align-label="start" stretch>
                  <a href="#dealer-stuttgart">Stuttgart</a>
                </p-link-pure>
              </li>
              <li>
                <p-link-pure icon="arrow-right" align-label="start" stretch>
                  <a href="#dealer-stuttgart-airport">Stuttgart Airport</a>
                </p-link-pure>
              </li>
              <li>
                <p-link-pure icon="arrow-right" align-label="start" stretch>
                  <a href="#dealer-wuppertal">Wuppertal</a>
                </p-link-pure>
              </li>
            </ul>
          </div>
        </p-popover>
        <section id="dealer-berlin" class="hidden target:block"><p-text>Porsche Center Berlin</p-text></section>
        <section id="dealer-berlin-brandenburg" class="hidden target:block">
          <p-text>Porsche Center Berlin Brandenburg</p-text>
        </section>
        <section id="dealer-bochum" class="hidden target:block"><p-text>Porsche Center Bochum</p-text></section>
        <section id="dealer-bonn" class="hidden target:block"><p-text>Porsche Center Bonn</p-text></section>
        <section id="dealer-dortmund" class="hidden target:block"><p-text>Porsche Center Dortmund</p-text></section>
        <section id="dealer-dresden" class="hidden target:block"><p-text>Porsche Center Dresden</p-text></section>
        <section id="dealer-duisburg" class="hidden target:block"><p-text>Porsche Center Duisburg</p-text></section>
        <section id="dealer-essen" class="hidden target:block"><p-text>Porsche Center Essen</p-text></section>
        <section id="dealer-frankfurt" class="hidden target:block"><p-text>Porsche Center Frankfurt</p-text></section>
        <section id="dealer-frankfurt-airport" class="hidden target:block">
          <p-text>Porsche Center Frankfurt Airport</p-text>
        </section>
        <section id="dealer-hamburg" class="hidden target:block"><p-text>Porsche Center Hamburg</p-text></section>
        <section id="dealer-hamburg-airport" class="hidden target:block">
          <p-text>Porsche Center Hamburg Airport</p-text>
        </section>
        <section id="dealer-köln" class="hidden target:block"><p-text>Porsche Center Köln</p-text></section>
        <section id="dealer-leipzig" class="hidden target:block"><p-text>Porsche Center Leipzig</p-text></section>
        <section id="dealer-munich" class="hidden target:block"><p-text>Porsche Center Munich</p-text></section>
        <section id="dealer-münster" class="hidden target:block"><p-text>Porsche Center Münster</p-text></section>
        <section id="dealer-stuttgart" class="hidden target:block"><p-text>Porsche Center Stuttgart</p-text></section>
        <section id="dealer-stuttgart-airport" class="hidden target:block">
          <p-text>Porsche Center Stuttgart Airport</p-text>
        </section>
        <section id="dealer-wuppertal" class="hidden target:block"><p-text>Porsche Center Wuppertal</p-text></section>
        <p id="dealer-search-status" class="sr-only" role="status"></p>
      </div>
    </main>
    <script type="module" src="main.js"></script>
  </body>
</html>
```

## Script

```js
// DO NOT USE IN PRODUCTION!
// EXAMPLE CODE FOR DEMONSTRATION PURPOSE ONLY.

// Shows matching dealer links in the popover. Enter and a click follow the highlighted link.
Promise.all([customElements.whenDefined('p-popover'), customElements.whenDefined('p-input-search')])
  .then(() => document.getElementById('dealer-search').componentOnReady())
  .then(() => {
    const popover = document.getElementById('dealer-search-popover');
    const search = document.getElementById('dealer-search');
    const dialog = document.getElementById('dealer-search-dialog');
    const list = document.getElementById('dealer-search-results');
    const empty = document.getElementById('dealer-search-empty');
    const status = document.getElementById('dealer-search-status');
    if (!popover || !search || !dialog || !list || !empty || !status) {
      throw new Error('Dealer link search markup is incomplete');
    }

    let activeIndex = -1;
    let dismissed = false;

    const links = () => Array.from(list.querySelectorAll('a'));

    const visibleLinks = () => links().filter((link) => !link.closest('li').hidden);

    const setActive = (index) => {
      const items = visibleLinks();
      activeIndex = index;
      const active = index >= 0 ? items[index] : null;
      for (const link of links()) {
        link.closest('p-link-pure').active = link === active;
      }
      if (active) {
        active.scrollIntoView({ block: 'nearest' });
      }
      search.aria = {
        role: 'combobox',
        'aria-autocomplete': 'list',
        'aria-haspopup': 'dialog',
        'aria-expanded': popover.open,
        'aria-controls': dialog,
        'aria-activedescendant': active,
      };
    };

    const setOpen = (open) => {
      popover.open = open;
      if (!open) {
        status.textContent = '';
      }
      setActive(-1);
    };

    const follow = (link) => {
      dismissed = true;
      setOpen(false);
      link.click();
    };

    const queryOf = () =>
      String(search.value ?? '')
        .trim()
        .toLowerCase();

    const renderResults = () => {
      const query = queryOf();
      let visible = 0;
      for (const link of links()) {
        const match = query.length > 0 && link.textContent.toLowerCase().includes(query);
        link.closest('li').hidden = !match;
        if (match) {
          visible += 1;
        }
      }
      list.hidden = visible === 0;
      empty.hidden = !query || visible > 0;
      status.textContent = !query
        ? ''
        : visible === 0
          ? 'No results found'
          : visible === 1
            ? '1 result available'
            : visible + ' results available';
      setOpen(query.length > 0);
    };

    const markCurrent = () => {
      for (const link of links()) {
        if (link.hash && link.hash === location.hash) {
          link.setAttribute('aria-current', 'page');
        } else {
          link.removeAttribute('aria-current');
        }
      }
    };

    new ResizeObserver(() => {
      const width = Math.round(search.getBoundingClientRect().width) + 'px';
      popover.style.setProperty('--p-popover-w', width);
      popover.style.setProperty('--p-popover-max-w', width);
    }).observe(search);

    setOpen(false);
    markCurrent();

    search.addEventListener('input', () => {
      dismissed = false;
      renderResults();
    });

    search.addEventListener('focusin', (event) => {
      if (dismissed || search.contains(event.relatedTarget)) {
        return;
      }
      renderResults();
    });

    popover.addEventListener('dismiss', (event) => {
      setOpen(false);
      if (event.detail && event.detail.reason === 'escape') {
        dismissed = true;
      }
    });

    list.addEventListener('mousedown', (event) => {
      event.preventDefault();
    });

    list.addEventListener('click', (event) => {
      const link = event.target.closest('a');
      if (!link || link.closest('li').hidden) {
        return;
      }
      dismissed = true;
      setOpen(false);
    });

    window.addEventListener('hashchange', markCurrent);

    search.addEventListener('keydown', (event) => {
      if (event.isComposing || event.keyCode === 229) {
        return;
      }
      if (event.key === 'Escape' && popover.open) {
        // The popover closes on Escape; without this the native search field would also clear the query.
        event.preventDefault();
        return;
      }
      if (event.key === 'Enter') {
        const items = visibleLinks();
        const highlighted = popover.open && activeIndex >= 0 ? items[activeIndex] : null;
        const exact = highlighted || items.find((link) => link.textContent.trim().toLowerCase() === queryOf());
        if (!exact) {
          return;
        }
        event.preventDefault();
        follow(exact);
        return;
      }
      if (event.key === 'ArrowDown') {
        if (!popover.open && queryOf()) {
          dismissed = false;
          renderResults();
        }
        const items = visibleLinks();
        if (!popover.open || !items.length) {
          return;
        }
        event.preventDefault();
        setActive(Math.min(activeIndex + 1, items.length - 1));
        return;
      }
      if (event.key === 'ArrowUp' && popover.open && activeIndex >= 0) {
        event.preventDefault();
        setActive(activeIndex - 1);
      }
    });
  });
```
