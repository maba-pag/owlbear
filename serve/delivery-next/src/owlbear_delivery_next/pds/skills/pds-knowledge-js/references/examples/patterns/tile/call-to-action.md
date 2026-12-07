# Tile: Call to Action

A call to action tile promotes a service with a mood image and a link to it, e.g. Porsche Connect on porsche.com. Heading and text are limited to a readable line length and stacked with the link at the start of the tile, on a dark gradient that follows the height of the text and ensures its legibility on any image. The link stretches its clickable area over the tile, and on hover the image zooms in, unless the user prefers reduced motion. When the text needs more space than the aspect ratio provides, the tile grows beyond it.

- **Type:** Pattern
- **Components:** [`p-heading`](../../../components/p-heading/p-heading.md), [`p-link`](../../../components/p-link/p-link.md), [`p-text`](../../../components/p-text/p-text.md)
- **Color schemes:** light and dark – see Conventions
- **Conventions and stylesheet:** shared by all examples, see [examples.md](../../../examples.md)

## Markup

```html
<html lang="en">
  <body class="bg-canvas grid content-center min-h-dvh">
    <main id="main" class="grid-template py-fluid-lg">
      <!-- The tile follows the width of this wrapper rather than of the window, so it fits any column. -->
      <div class="col-extended @container">
        <!--
          - Positioned, so that its covering link spans it. The cover radius variable gives the focus indicator of that
            link the corners of the tile.
          - Light text on dark media, whatever the color scheme of the page.
          - Upright in a narrow column, where the text needs the height. Longer text extends the tile beyond its aspect
            ratio.
        -->
        <div
          class="group relative isolate grid grid-rows-[minmax(0,1fr)_auto] aspect-3/4 @lg:aspect-16/9 rounded-3xl scheme-only-dark [--p-link-cover-radius:var(--radius-3xl)]"
        >
          <!--
            - Clips the zooming media to the corners, which the tile cannot do without cutting off the focus indicator
              of its link.
            - Adopts the two rows of the tile, the lower one as high as the text. Its gradient is twice as high as that
              row, so the text lies in the dark half and stays legible on any image.
          -->
          <div
            class="relative -z-1 col-start-1 row-start-1 row-span-2 grid grid-rows-subgrid overflow-clip rounded-[inherit] after:absolute after:row-start-2 after:inset-x-0 after:bottom-0 after:h-[200%] after:bg-fade-to-t"
          >
            <!--
              - Decorative: it sets the mood and adds nothing to the text.
              - Zooms in while the tile is hovered, unless the user prefers reduced motion.
            -->
            <img
              class="absolute inset-0 size-full object-cover motion-safe:transition-[scale] duration-md ease-in-out motion-safe:group-hover:scale-105"
              src="/examples/media/gipfeltreffen.webp"
              alt
              width="2000"
              height="1125"
            />
          </div>
          <div class="col-start-1 row-start-2 grid justify-items-start gap-fluid-md p-fluid-lg">
            <!-- Keeps the lines at a readable length, however wide the tile is. -->
            <div class="grid gap-fluid-sm max-w-[40ch]">
              <p-heading tag="h2" size="lg">Porsche Connect.</p-heading>
              <p-text>
                Porsche Connect enhances the driving experience with a wide range of music and video streaming services,
                the integrated Voice Pilot and remote services via the My Porsche app.
              </p-text>
            </div>
            <!-- Covers the whole tile, so a single link names and opens it. -->
            <p-link variant="secondary" cover><a href="#">Discover Porsche Connect</a></p-link>
          </div>
        </div>
      </div>
    </main>
    <script type="module" src="main.js"></script>
  </body>
</html>
```

## Script

None – the components cover all of the behaviour.
