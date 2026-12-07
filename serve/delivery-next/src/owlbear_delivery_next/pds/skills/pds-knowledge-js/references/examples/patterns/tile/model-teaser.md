# Tile: Model Teaser

A model teaser introduces a model range with its starting price and links to discover and configure it, e.g. on the homepage of porsche.com. The side view of the vehicle overlaps the model signature behind it, followed by a heading, the price and the two links. The link to discover the model stretches its clickable area over the tile, while the link to configure it stays an independent action above it. On hover, the vehicle zooms in, unless the user prefers reduced motion.

- **Type:** Pattern
- **Components:** [`p-heading`](../../../components/p-heading/p-heading.md), [`p-link`](../../../components/p-link/p-link.md), [`p-model-signature`](../../../components/p-model-signature/p-model-signature.md), [`p-text`](../../../components/p-text/p-text.md)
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
        - Its content follows the width of the tile rather than of the window, so it fits any column.
      -->
      <div
        class="col-basic self-start @container group relative isolate flex flex-col items-center justify-center gap-fluid-md aspect-16/9 rounded-3xl bg-surface p-fluid-lg [--p-link-cover-radius:var(--radius-3xl)]"
      >
        <!--
          - The vehicle covers the lower part of the signature without being moved, since its image keeps free room
            above the roof. The signature takes the canvas color to stand out subtly from the surface of the tile.
          - As wide as a narrow tile allows. From 20rem inside the padding on, a share of the tile, so the vehicle keeps
            its scale.
        -->
        <div class="grid grid-cols-1 w-full @xs:w-4/5">
          <!--
            Signatures differ in width, Panamera being almost three times as wide as 911. The share below suits the
            narrow ones: set it anew for another model.
          -->
          <p-model-signature
            class="[grid-area:1/1] justify-self-center [--p-model-signature-width:65%] [--p-model-signature-color:var(--color-canvas)]"
            model="911"
            safe-zone="false"
          ></p-model-signature>
          <!--
            - Decorative, since the tile already names the model.
            - Zooms in while the tile is hovered, unless the user prefers reduced motion.
          -->
          <img
            class="[grid-area:1/1] z-1 w-full motion-safe:transition-[scale] duration-md ease-in-out motion-safe:group-hover:scale-105"
            src="/examples/media/911-gts-side-view.webp"
            alt
            width="1280"
            height="459"
          />
        </div>
        <div class="grid gap-static-xs">
          <p-heading tag="h2" size="md" align="center">The iconic sports car with rear engine</p-heading>
          <p-text size="xs" color="contrast-medium" align="center">From €123,456.00* or €1,234.00/month*</p-text>
        </div>
        <!-- Stacked at full width in a narrow tile, where two buttons side by side would not fit. -->
        <div class="flex flex-col w-full gap-static-md @xs:w-auto @xs:flex-row @xs:flex-wrap @xs:justify-center">
          <!-- Covers the whole tile, so a single link names and opens it. -->
          <p-link variant="primary" cover><a href="#">Discover 911</a></p-link>
          <!--
            - Placed above the link spanning the tile, so it stays clickable on its own.
            - Its accessible name identifies the model and contains the label it shows.
          -->
          <p-link class="relative z-2" variant="secondary" href="#" aria="{ 'aria-label': 'Configure 911' }">
            Configure
          </p-link>
        </div>
      </div>
    </main>
    <script type="module" src="main.js"></script>
  </body>
</html>
```

## Script

None – the components cover all of the behaviour.
