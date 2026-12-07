# Tile: Category

A category tile links to a category of a shop, e.g. vehicle accessories of the Porsche Shop. The heading and an icon-only link sit at the top, the cut-out product image fills the rest of the tile up to its edges. The link stretches its clickable area over the tile, and on hover the image zooms in, unless the user prefers reduced motion.

- **Type:** Pattern
- **Components:** [`p-heading`](../../../components/p-heading/p-heading.md), [`p-link`](../../../components/p-link/p-link.md)
- **Color schemes:** light and dark – see Conventions
- **Conventions and stylesheet:** shared by all examples, see [examples.md](../../../examples.md)

## Markup

```html
<html lang="en">
  <body class="bg-canvas grid content-center min-h-dvh">
    <main id="main" class="grid-template py-fluid-lg">
      <!--
        - Positioned, so that its covering link spans it. The cover radius variable gives the focus indicator of that
          link the corners of the tile.
        - Not stretched to its row, so that content exceeding the aspect ratio extends the tile in Safari too.
      -->
      <div
        class="col-basic justify-self-center w-full max-w-[400px] self-start @container group relative isolate flex flex-col aspect-3/4 rounded-3xl bg-surface pt-fluid-md [--p-link-cover-radius:var(--radius-3xl)]"
      >
        <div class="flex flex-wrap items-center gap-fluid-sm px-fluid-md">
          <p-heading tag="h2" size="md">Vehicle Accessories</p-heading>
          <!-- Covers the whole tile, so a single link names and opens it. -->
          <p-link class="ms-auto" variant="secondary" icon="arrow-up-right" hide-label="true" compact="true" cover>
            <a href="#">Vehicle Accessories</a>
          </p-link>
        </div>
        <!--
          - Takes the height left in the tile, but no less than a share of its width, so enlarged text extends the tile
            rather than squeezing the image.
          - Clips the zooming media to the corners, which the tile cannot do without cutting off the focus indicator of
            its link.
          - Its padding keeps the distance to the heading and is the room the image zooms into.
        -->
        <div class="flex-1 min-h-[80cqw] overflow-clip rounded-b-[inherit] pt-fluid-lg">
          <!--
            - The image is cropped at the bottom, so the lower edge of the tile cuts the product.
            - Zooms in while the tile is hovered, unless the user prefers reduced motion.
          -->
          <img
            class="size-full object-contain motion-safe:transition-[scale] duration-md ease-in-out motion-safe:group-hover:scale-105"
            src="/examples/media/wall-charger.webp"
            alt="A Porsche wall charger"
            width="595"
            height="800"
          />
        </div>
      </div>
    </main>
    <script type="module" src="main.js"></script>
  </body>
</html>
```

## Script

None – the components cover all of the behaviour.
