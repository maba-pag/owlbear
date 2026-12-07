# Search: Combobox option list

A search field filters a list of selectable options inside a popover. Focus stays in the field: the arrow keys move a highlight through the matches, and Enter or a click writes the highlighted option into the field. Searching for a dealer by city is used here as an integration example, and the pattern applies to any searchable option list.

- **Type:** Pattern
- **Components:** [`p-button`](../../../components/p-button/p-button.md), [`p-heading`](../../../components/p-heading/p-heading.md), [`p-icon`](../../../components/p-icon/p-icon.md), [`p-input-search`](../../../components/p-input-search/p-input-search.md), [`p-popover`](../../../components/p-popover/p-popover.md), [`p-text`](../../../components/p-text/p-text.md)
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
          Type a city. The arrow keys move through the matches, and Enter writes the highlighted choice into the field.
        </p-text>
        <p-popover
          id="dealer-search-popover"
          class="[--p-popover-px:var(--spacing-static-sm)] [--p-popover-py:var(--spacing-static-sm)]"
          arrow="false"
        >
          <form id="dealer-search-form" slot="button" class="w-full" aria-label="Find a dealer">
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
            >
              <p-popover
                id="dealer-search-popover-button"
                slot="end"
                description="Select a city from the list to search first."
                class="[--p-popover-w:fit-content]"
              >
                <p-button
                  id="dealer-search-submit"
                  slot="button"
                  type="submit"
                  variant="secondary"
                  form="dealer-search-form"
                  icon="arrow-right"
                  hide-label="true"
                  compact
                  disabled
                  aria="{ 'aria-description': 'Select a city from the list to search first.' }"
                >
                  Search
                </p-button>
              </p-popover>
            </p-input-search>
          </form>
          <p
            id="dealer-search-empty"
            class="m-0 min-h-[var(--leading-normal)] px-[12px] py-static-sm text-start text-sm text-contrast-medium"
            hidden
          >
            No results found
          </p>
          <div id="dealer-search-results" role="listbox" aria-label="City" class="grid gap-static-sm">
            <div
              id="dealer-search-result-berlin"
              role="option"
              aria-selected="false"
              class="flex w-full min-h-[var(--leading-normal)] cursor-pointer gap-static-sm rounded-sm px-[12px] py-static-sm text-start text-sm font-normal leading-normal break-words text-contrast-high transition-colors hover:bg-frosted hover:text-primary active:bg-frosted active:text-primary"
            >
              Berlin
              <p-icon name="check" color="primary" class="ms-auto shrink-0" hidden></p-icon>
            </div>
            <div
              id="dealer-search-result-berlin-brandenburg"
              role="option"
              aria-selected="false"
              class="flex w-full min-h-[var(--leading-normal)] cursor-pointer gap-static-sm rounded-sm px-[12px] py-static-sm text-start text-sm font-normal leading-normal break-words text-contrast-high transition-colors hover:bg-frosted hover:text-primary active:bg-frosted active:text-primary"
            >
              Berlin Brandenburg
              <p-icon name="check" color="primary" class="ms-auto shrink-0" hidden></p-icon>
            </div>
            <div
              id="dealer-search-result-bochum"
              role="option"
              aria-selected="false"
              class="flex w-full min-h-[var(--leading-normal)] cursor-pointer gap-static-sm rounded-sm px-[12px] py-static-sm text-start text-sm font-normal leading-normal break-words text-contrast-high transition-colors hover:bg-frosted hover:text-primary active:bg-frosted active:text-primary"
            >
              Bochum
              <p-icon name="check" color="primary" class="ms-auto shrink-0" hidden></p-icon>
            </div>
            <div
              id="dealer-search-result-bonn"
              role="option"
              aria-selected="false"
              class="flex w-full min-h-[var(--leading-normal)] cursor-pointer gap-static-sm rounded-sm px-[12px] py-static-sm text-start text-sm font-normal leading-normal break-words text-contrast-high transition-colors hover:bg-frosted hover:text-primary active:bg-frosted active:text-primary"
            >
              Bonn
              <p-icon name="check" color="primary" class="ms-auto shrink-0" hidden></p-icon>
            </div>
            <div
              id="dealer-search-result-dortmund"
              role="option"
              aria-selected="false"
              class="flex w-full min-h-[var(--leading-normal)] cursor-pointer gap-static-sm rounded-sm px-[12px] py-static-sm text-start text-sm font-normal leading-normal break-words text-contrast-high transition-colors hover:bg-frosted hover:text-primary active:bg-frosted active:text-primary"
            >
              Dortmund
              <p-icon name="check" color="primary" class="ms-auto shrink-0" hidden></p-icon>
            </div>
            <div
              id="dealer-search-result-dresden"
              role="option"
              aria-selected="false"
              class="flex w-full min-h-[var(--leading-normal)] cursor-pointer gap-static-sm rounded-sm px-[12px] py-static-sm text-start text-sm font-normal leading-normal break-words text-contrast-high transition-colors hover:bg-frosted hover:text-primary active:bg-frosted active:text-primary"
            >
              Dresden
              <p-icon name="check" color="primary" class="ms-auto shrink-0" hidden></p-icon>
            </div>
            <div
              id="dealer-search-result-duisburg"
              role="option"
              aria-selected="false"
              class="flex w-full min-h-[var(--leading-normal)] cursor-pointer gap-static-sm rounded-sm px-[12px] py-static-sm text-start text-sm font-normal leading-normal break-words text-contrast-high transition-colors hover:bg-frosted hover:text-primary active:bg-frosted active:text-primary"
            >
              Duisburg
              <p-icon name="check" color="primary" class="ms-auto shrink-0" hidden></p-icon>
            </div>
            <div
              id="dealer-search-result-essen"
              role="option"
              aria-selected="false"
              class="flex w-full min-h-[var(--leading-normal)] cursor-pointer gap-static-sm rounded-sm px-[12px] py-static-sm text-start text-sm font-normal leading-normal break-words text-contrast-high transition-colors hover:bg-frosted hover:text-primary active:bg-frosted active:text-primary"
            >
              Essen
              <p-icon name="check" color="primary" class="ms-auto shrink-0" hidden></p-icon>
            </div>
            <div
              id="dealer-search-result-frankfurt"
              role="option"
              aria-selected="false"
              class="flex w-full min-h-[var(--leading-normal)] cursor-pointer gap-static-sm rounded-sm px-[12px] py-static-sm text-start text-sm font-normal leading-normal break-words text-contrast-high transition-colors hover:bg-frosted hover:text-primary active:bg-frosted active:text-primary"
            >
              Frankfurt
              <p-icon name="check" color="primary" class="ms-auto shrink-0" hidden></p-icon>
            </div>
            <div
              id="dealer-search-result-frankfurt-airport"
              role="option"
              aria-selected="false"
              class="flex w-full min-h-[var(--leading-normal)] cursor-pointer gap-static-sm rounded-sm px-[12px] py-static-sm text-start text-sm font-normal leading-normal break-words text-contrast-high transition-colors hover:bg-frosted hover:text-primary active:bg-frosted active:text-primary"
            >
              Frankfurt Airport
              <p-icon name="check" color="primary" class="ms-auto shrink-0" hidden></p-icon>
            </div>
            <div
              id="dealer-search-result-hamburg"
              role="option"
              aria-selected="false"
              class="flex w-full min-h-[var(--leading-normal)] cursor-pointer gap-static-sm rounded-sm px-[12px] py-static-sm text-start text-sm font-normal leading-normal break-words text-contrast-high transition-colors hover:bg-frosted hover:text-primary active:bg-frosted active:text-primary"
            >
              Hamburg
              <p-icon name="check" color="primary" class="ms-auto shrink-0" hidden></p-icon>
            </div>
            <div
              id="dealer-search-result-hamburg-airport"
              role="option"
              aria-selected="false"
              class="flex w-full min-h-[var(--leading-normal)] cursor-pointer gap-static-sm rounded-sm px-[12px] py-static-sm text-start text-sm font-normal leading-normal break-words text-contrast-high transition-colors hover:bg-frosted hover:text-primary active:bg-frosted active:text-primary"
            >
              Hamburg Airport
              <p-icon name="check" color="primary" class="ms-auto shrink-0" hidden></p-icon>
            </div>
            <div
              id="dealer-search-result-köln"
              role="option"
              aria-selected="false"
              class="flex w-full min-h-[var(--leading-normal)] cursor-pointer gap-static-sm rounded-sm px-[12px] py-static-sm text-start text-sm font-normal leading-normal break-words text-contrast-high transition-colors hover:bg-frosted hover:text-primary active:bg-frosted active:text-primary"
            >
              Köln
              <p-icon name="check" color="primary" class="ms-auto shrink-0" hidden></p-icon>
            </div>
            <div
              id="dealer-search-result-leipzig"
              role="option"
              aria-selected="false"
              class="flex w-full min-h-[var(--leading-normal)] cursor-pointer gap-static-sm rounded-sm px-[12px] py-static-sm text-start text-sm font-normal leading-normal break-words text-contrast-high transition-colors hover:bg-frosted hover:text-primary active:bg-frosted active:text-primary"
            >
              Leipzig
              <p-icon name="check" color="primary" class="ms-auto shrink-0" hidden></p-icon>
            </div>
            <div
              id="dealer-search-result-munich"
              role="option"
              aria-selected="false"
              class="flex w-full min-h-[var(--leading-normal)] cursor-pointer gap-static-sm rounded-sm px-[12px] py-static-sm text-start text-sm font-normal leading-normal break-words text-contrast-high transition-colors hover:bg-frosted hover:text-primary active:bg-frosted active:text-primary"
            >
              Munich
              <p-icon name="check" color="primary" class="ms-auto shrink-0" hidden></p-icon>
            </div>
            <div
              id="dealer-search-result-münster"
              role="option"
              aria-selected="false"
              class="flex w-full min-h-[var(--leading-normal)] cursor-pointer gap-static-sm rounded-sm px-[12px] py-static-sm text-start text-sm font-normal leading-normal break-words text-contrast-high transition-colors hover:bg-frosted hover:text-primary active:bg-frosted active:text-primary"
            >
              Münster
              <p-icon name="check" color="primary" class="ms-auto shrink-0" hidden></p-icon>
            </div>
            <div
              id="dealer-search-result-stuttgart"
              role="option"
              aria-selected="false"
              class="flex w-full min-h-[var(--leading-normal)] cursor-pointer gap-static-sm rounded-sm px-[12px] py-static-sm text-start text-sm font-normal leading-normal break-words text-contrast-high transition-colors hover:bg-frosted hover:text-primary active:bg-frosted active:text-primary"
            >
              Stuttgart
              <p-icon name="check" color="primary" class="ms-auto shrink-0" hidden></p-icon>
            </div>
            <div
              id="dealer-search-result-stuttgart-airport"
              role="option"
              aria-selected="false"
              class="flex w-full min-h-[var(--leading-normal)] cursor-pointer gap-static-sm rounded-sm px-[12px] py-static-sm text-start text-sm font-normal leading-normal break-words text-contrast-high transition-colors hover:bg-frosted hover:text-primary active:bg-frosted active:text-primary"
            >
              Stuttgart Airport
              <p-icon name="check" color="primary" class="ms-auto shrink-0" hidden></p-icon>
            </div>
            <div
              id="dealer-search-result-wuppertal"
              role="option"
              aria-selected="false"
              class="flex w-full min-h-[var(--leading-normal)] cursor-pointer gap-static-sm rounded-sm px-[12px] py-static-sm text-start text-sm font-normal leading-normal break-words text-contrast-high transition-colors hover:bg-frosted hover:text-primary active:bg-frosted active:text-primary"
            >
              Wuppertal
              <p-icon name="check" color="primary" class="ms-auto shrink-0" hidden></p-icon>
            </div>
          </div>
        </p-popover>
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

// Shows matching dealer choices in the popover and writes the highlighted one into the field.
Promise.all([customElements.whenDefined('p-popover'), customElements.whenDefined('p-input-search')])
  .then(() => document.getElementById('dealer-search').componentOnReady())
  .then(() => {
    const popover = document.getElementById('dealer-search-popover');
    const submitPopover = document.getElementById('dealer-search-popover-button');
    const submitButton = document.getElementById('dealer-search-submit');
    const form = document.getElementById('dealer-search-form');
    const search = document.getElementById('dealer-search');
    const list = document.getElementById('dealer-search-results');
    const empty = document.getElementById('dealer-search-empty');
    const status = document.getElementById('dealer-search-status');
    if (!popover || !submitPopover || !submitButton || !form || !search || !list || !empty || !status) {
      throw new Error('Dealer search markup is incomplete');
    }

    const activeClasses = [
      'bg-frosted',
      'text-primary',
      'forced-colors:outline',
      'forced-colors:outline-2',
      'forced-colors:-outline-offset-2',
      'forced-colors:outline-[Highlight]',
    ];
    let activeIndex = -1;
    let selectedOption = null;
    let dismissed = false;
    // Tracked separately from popover.open: when a query has 0 matches the popover stays open for the empty
    // message while the controlled listbox is hidden, so aria-expanded must be false.
    let expanded = false;

    const options = () => Array.from(list.querySelectorAll('[role="option"]'));

    const visibleOptions = () => options().filter((option) => !option.hidden);

    const setSelected = (next) => {
      selectedOption = next;
      const hasSelection = selectedOption !== null;
      submitButton.disabled = !hasSelection;
      submitButton.aria = hasSelection ? {} : { 'aria-description': 'Select a city from the list to search first.' };
      if (hasSelection) {
        submitPopover.open = false;
      }
      for (const option of options()) {
        const isSelected = option === selectedOption;
        option.setAttribute('aria-selected', isSelected ? 'true' : 'false');
        option.querySelector('p-icon').hidden = !isSelected;
        option.classList.toggle('text-primary', isSelected || option.classList.contains('bg-frosted'));
      }
    };

    const setActive = (index) => {
      const items = visibleOptions();
      activeIndex = index;
      const active = index >= 0 ? items[index] : null;
      for (const option of options()) {
        option.classList.remove(...activeClasses);
        if (option === selectedOption) {
          option.classList.add('text-primary');
        }
      }
      if (active) {
        active.classList.add(...activeClasses);
        active.scrollIntoView({ block: 'nearest' });
      }
      search.aria = {
        role: 'combobox',
        'aria-autocomplete': 'list',
        'aria-haspopup': 'listbox',
        'aria-expanded': expanded,
        'aria-controls': list,
        'aria-activedescendant': active,
      };
    };

    const setOpen = (open, nextExpanded = open) => {
      popover.open = open;
      expanded = nextExpanded;
      if (!open) {
        status.textContent = '';
      }
      setActive(-1);
    };

    const choose = (option) => {
      setSelected(option);
      search.value = option.textContent.trim();
      dismissed = true;
      setOpen(false);
    };

    const queryOf = () =>
      String(search.value ?? '')
        .trim()
        .toLowerCase();

    const renderResults = () => {
      const query = queryOf();
      if (selectedOption && selectedOption.textContent.trim().toLowerCase() !== query) {
        setSelected(null);
      }
      let visible = 0;
      for (const option of options()) {
        const match = query.length > 0 && option.textContent.toLowerCase().includes(query);
        option.hidden = !match;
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
      setOpen(query.length > 0, visible > 0);
    };

    new ResizeObserver(() => {
      const width = Math.round(search.getBoundingClientRect().width) + 'px';
      popover.style.setProperty('--p-popover-w', width);
      popover.style.setProperty('--p-popover-max-w', width);
    }).observe(search);

    setOpen(false);
    submitPopover.open = false;

    let isSubmitHovered = false;
    let isSubmitFocused = false;
    const syncSubmitPopover = () => {
      submitPopover.open = submitButton.disabled && (isSubmitHovered || isSubmitFocused);
    };

    for (const target of [submitPopover, submitButton]) {
      target.addEventListener('mouseenter', () => {
        isSubmitHovered = true;
        syncSubmitPopover();
      });

      target.addEventListener('mouseleave', (event) => {
        if (submitPopover.contains(event.relatedTarget)) {
          return;
        }
        isSubmitHovered = false;
        syncSubmitPopover();
      });
    }

    submitButton.addEventListener('focusin', () => {
      isSubmitFocused = true;
      syncSubmitPopover();
    });

    submitButton.addEventListener('focusout', () => {
      isSubmitFocused = false;
      syncSubmitPopover();
    });

    submitPopover.addEventListener('dismiss', () => {
      submitPopover.open = false;
    });

    form.addEventListener('submit', (event) => {
      event.preventDefault();
      const items = visibleOptions();
      if (popover.open && activeIndex >= 0 && items[activeIndex]) {
        choose(items[activeIndex]);
        return;
      }
      dismissed = true;
      setOpen(false);
    });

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
      const option = event.target.closest('[role="option"]');
      if (!option || option.hidden) {
        return;
      }
      choose(option);
    });

    search.addEventListener('keydown', (event) => {
      if (event.isComposing || event.keyCode === 229 || event.target !== search) {
        return;
      }
      if (event.key === 'Escape' && popover.open) {
        // The popover closes on Escape; without this the native search field would also clear the query.
        event.preventDefault();
        return;
      }
      if (event.key === 'Enter') {
        const items = visibleOptions();
        if (popover.open && activeIndex >= 0 && items[activeIndex]) {
          event.preventDefault();
          choose(items[activeIndex]);
        }
        return;
      }
      if (event.key === 'ArrowDown') {
        if (!popover.open && queryOf()) {
          dismissed = false;
          renderResults();
        }
        const items = visibleOptions();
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
