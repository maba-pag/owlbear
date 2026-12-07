# Tile: Product

A product tile links to the detail page of a product, e.g. within a product list of the Porsche Shop. It shows a tag and a button to add the product to the wishlist, the product image, the available colors, the name and the price. A link stretched over the tile, labelled with the product name for screen readers, makes it clickable as a whole, while the wishlist button and the color swatches stay independent actions above it. On hover, the image zooms in, unless the user prefers reduced motion.

- **Type:** Pattern
- **Components:** [`p-button-pure`](../../../components/p-button-pure/p-button-pure.md), [`p-tag`](../../../components/p-tag/p-tag.md), [`p-text`](../../../components/p-text/p-text.md)
- **Color schemes:** light and dark – see Conventions
- **Conventions and stylesheet:** shared by all examples, see [examples.md](../../../examples.md)

## Markup

```html
<html lang="en">
  <body class="bg-canvas grid content-center min-h-dvh">
    <main id="main" class="grid-template py-fluid-lg">
      <!--
        - Positioned, so that its link can span the whole tile.
        - Not stretched to its row, so that content exceeding the aspect ratio extends the tile in Safari too.
      -->
      <div
        class="col-basic justify-self-center w-full max-w-[400px] self-start @container group relative isolate flex flex-col gap-fluid-sm aspect-3/4 rounded-3xl bg-surface p-fluid-md"
      >
        <!-- Spans the tile above its content, so the whole tile is clickable. Its text is for screen readers only. -->
        <a href="#" class="absolute inset-0 z-1 rounded-[inherit] focus-visible:outline outline-focus outline-offset-2">
          <span class="sr-only">Weekender – Porsche Design Travel Collection</span>
        </a>
        <div class="flex flex-wrap items-center gap-fluid-sm">
          <p-tag variant="secondary">New</p-tag>
          <!--
            - Placed above the link spanning the tile, so it stays clickable on its own.
            - Its padding enlarges the target and makes it as tall as a tag, so it sits at the same height with or
              without one. The negative margin keeps the icon on the edge of the content.
          -->
          <p-button-pure
            class="ms-auto relative z-2 p-static-xs -me-static-xs"
            type="button"
            icon="heart"
            hide-label="true"
          >
            Add to wishlist
          </p-button-pure>
        </div>
        <!--
          - Decorative, since the link and the text below already name the product.
          - Takes the height left in the tile, but no less than a share of its width, so enlarged text extends the tile
            rather than squeezing the image.
          - Zooms in while the tile is hovered, unless the user prefers reduced motion.
        -->
        <img
          class="flex-1 min-h-[50cqw] object-contain motion-safe:transition-[scale] duration-md ease-in-out motion-safe:group-hover:scale-105"
          src="/examples/media/weekender.webp"
          alt
          width="960"
          height="1080"
        />
        <div class="grid justify-items-center gap-static-xs">
          <!--
            Native radio buttons above the link spanning the tile, so mouse and keyboard select a color without a
            script. Each has a target of 24 pixels and a contour that sets a dark color apart from a dark surface. High
            contrast mode would replace the colors, which are the content here, so the swatches keep theirs and take
            system colors for contour, selection and focus.
          -->
          <div class="relative z-2 flex gap-static-2xs" role="radiogroup" aria-label="Color">
            <input
              class="bg-[#4b4b4d] appearance-none size-6 p-static-xs bg-clip-content rounded-full border border-transparent cursor-pointer motion-safe:transition-colors duration-sm ease-in-out hover:not-checked:border-contrast-medium checked:border-primary outline-1 outline-contrast-low -outline-offset-5 focus-visible:outline-2 focus-visible:outline-focus focus-visible:outline-offset-2 forced-color-adjust-none forced-colors:outline-[CanvasText] forced-colors:hover:not-checked:border-[Highlight] forced-colors:checked:border-[CanvasText] forced-colors:focus-visible:outline-[Highlight]"
              type="radio"
              name="product-color"
              value="grey"
              aria-label="Grey"
              checked
            />
            <input
              class="bg-[#9a6a44] appearance-none size-6 p-static-xs bg-clip-content rounded-full border border-transparent cursor-pointer motion-safe:transition-colors duration-sm ease-in-out hover:not-checked:border-contrast-medium checked:border-primary outline-1 outline-contrast-low -outline-offset-5 focus-visible:outline-2 focus-visible:outline-focus focus-visible:outline-offset-2 forced-color-adjust-none forced-colors:outline-[CanvasText] forced-colors:hover:not-checked:border-[Highlight] forced-colors:checked:border-[CanvasText] forced-colors:focus-visible:outline-[Highlight]"
              type="radio"
              name="product-color"
              value="cognac"
              aria-label="Cognac"
            />
          </div>
          <p-text align="center">Weekender – Porsche Design Travel Collection</p-text>
          <p-text color="contrast-medium" align="center">€1,100.00</p-text>
        </div>
      </div>
    </main>
    <script type="module" src="main.js"></script>
  </body>
</html>
```

## Script

None – the components cover all of the behaviour.
