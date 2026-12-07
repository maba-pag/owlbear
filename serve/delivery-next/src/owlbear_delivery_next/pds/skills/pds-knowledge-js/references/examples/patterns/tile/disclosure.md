# Tile: Disclosure

A disclosure tile presents a subject with a mood image and reveals further details on demand, e.g. a feature within a model page of porsche.com. The image covers the whole tile, and a dark gradient at the bottom ensures the legibility of the heading, which is the accordion summary itself. The tile opens nothing – what it has to say stays in it, which is why it is no link, and the image dims while the details are read.

- **Type:** Pattern
- **Components:** [`p-accordion`](../../../components/p-accordion/p-accordion.md), [`p-heading`](../../../components/p-heading/p-heading.md), [`p-text`](../../../components/p-text/p-text.md)
- **Color schemes:** light and dark – see Conventions
- **Conventions and stylesheet:** shared by all examples, see [examples.md](../../../examples.md)

## Markup

```html
<html lang="en">
  <body class="bg-canvas grid content-center min-h-dvh">
    <main id="main" class="grid-template py-fluid-lg">
      <!--
        - The aspect ratio is a preferred size only: expanded details extend the tile beyond it.
        - Light text on dark media, whatever the color scheme of the page.
        - Not stretched to its row, so that content exceeding the aspect ratio extends the tile in Safari too.
      -->
      <div
        id="disclosure-tile"
        class="col-basic justify-self-center w-full max-w-[560px] self-start group relative isolate grid grid-rows-[minmax(0,1fr)_auto] aspect-4/3 rounded-3xl scheme-only-dark"
      >
        <!--
          - Clips the image and its gradient, since a clipping tile could not be extended by its details.
          - Adopts the two rows of the tile, the lower one as high as the text. Its gradient is twice as high as that
            row, so the text lies in the dark half and stays legible on any image.
        -->
        <div
          class="relative -z-1 col-start-1 row-start-1 row-span-2 grid grid-rows-subgrid overflow-clip rounded-[inherit] after:absolute after:row-start-2 after:inset-x-0 after:bottom-0 after:h-[200%] after:bg-fade-to-t"
        >
          <!--
            - Decorative: it sets the mood and adds nothing to the text.
            - Dimmed while the details are expanded, so the attention rests on them.
          -->
          <img
            class="absolute inset-0 size-full object-cover motion-safe:transition-[filter] duration-md ease-in-out group-data-[open]:brightness-50"
            src="/examples/media/lights.jpg"
            alt
            width="1366"
            height="2048"
          />
        </div>
        <div class="col-start-1 row-start-2 p-fluid-md">
          <!--
            The heading is the summary, so subject and control are one element and the accordion carries a semantic
            heading.
          -->
          <p-accordion id="disclosure-accordion" align-marker="start" compact>
            <p-heading slot="summary" tag="h2" size="lg">Light design.¹</p-heading>
            <div class="grid gap-static-sm">
              <p-text>
                Distinctive light signatures at the front and rear make the vehicle recognisable at first glance, even
                in the dark.
              </p-text>
              <p-text size="2xs" color="contrast-medium">¹Optionally available.</p-text>
            </div>
          </p-accordion>
        </div>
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

// Behaviour of the disclosure tile: the accordion is controlled, so the page writes back the state it asks for.

const disclosureAccordion = document.getElementById('disclosure-accordion');
const disclosureTile = document.getElementById('disclosure-tile');

disclosureAccordion.addEventListener('update', (e) => {
  disclosureAccordion.open = e.detail.open;
  // The accordion keeps its state as a property rather than an attribute, so the tile carries one for the styles.
  disclosureTile.toggleAttribute('data-open', e.detail.open);
});
```
