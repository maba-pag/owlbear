# Tile: Image

An image tile links to a category with a mood image, e.g. a model range on porsche.com. The image covers the whole tile, an icon-only link sits in its upper corner, and a dark gradient at the bottom ensures the legibility of the heading. The link stretches its clickable area over the tile, and on hover the image zooms in, unless the user prefers reduced motion.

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
        - Light text on dark media, whatever the color scheme of the page.
        - Not stretched to its row, so that content exceeding the aspect ratio extends the tile in Safari too.
      -->
      <div
        class="col-basic justify-self-center w-full max-w-[400px] self-start group relative isolate grid grid-rows-[minmax(0,1fr)_auto] aspect-square rounded-3xl scheme-only-dark [--p-link-cover-radius:var(--radius-3xl)]"
      >
        <!--
          - Clips the zooming media to the corners, which the tile cannot do without cutting off the focus indicator of
            its link.
          - Adopts the two rows of the tile, the lower one as high as the text. Its gradient is twice as high as that
            row, so the text lies in the dark half and stays legible on any image.
        -->
        <div
          class="relative -z-1 col-start-1 row-start-1 row-span-2 grid grid-rows-subgrid overflow-clip rounded-[inherit] after:absolute after:row-start-2 after:inset-x-0 after:bottom-0 after:h-[200%] after:bg-fade-to-t"
        >
          <!-- Zooms in while the tile is hovered, unless the user prefers reduced motion. -->
          <img
            class="absolute inset-0 size-full object-cover motion-safe:transition-[scale] duration-md ease-in-out motion-safe:group-hover:scale-105"
            src="/examples/media/porsche-992-carrera-s.jpg"
            alt="Porsche 992 Carrera S"
            width="1728"
            height="664"
          />
        </div>
        <!-- Covers the whole tile, so a single link names and opens it. -->
        <p-link
          class="col-start-1 row-start-1 self-start justify-self-end mt-fluid-md me-fluid-md"
          variant="secondary"
          icon="arrow-up-right"
          hide-label="true"
          compact="true"
          cover
        >
          <a href="#">911</a>
        </p-link>
        <div class="col-start-1 row-start-2 p-fluid-md"><p-heading tag="h2" size="xl">911</p-heading></div>
      </div>
    </main>
    <script type="module" src="main.js"></script>
  </body>
</html>
```

## Script

None – the components cover all of the behaviour.
