# Tile: Model Navigation

A model navigation tile links to the vehicles of a model, e.g. within the navigation of the Porsche Finder. At rest, the tile is transparent and blends into the surface it is placed on. On hover, it reveals its background and moves the vehicle slightly towards the end, which follows the writing direction, unless the user prefers reduced motion.

- **Type:** Pattern
- **Components:** [`p-heading`](../../../components/p-heading/p-heading.md), [`p-tag`](../../../components/p-tag/p-tag.md)
- **Color schemes:** light and dark – see Conventions
- **Conventions and stylesheet:** shared by all examples, see [examples.md](../../../examples.md)

## Markup

```html
<html lang="en">
  <body class="bg-surface grid content-center min-h-dvh">
    <main id="main" class="grid-template py-fluid-lg">
      <!--
        - Positioned, so that its link can span the whole tile.
        - No background at rest, so the tile blends into its surface until it is hovered.
        - Not stretched to its row, so that content exceeding the aspect ratio extends the tile in Safari too.
      -->
      <div
        class="col-basic justify-self-center w-full max-w-[560px] self-start group relative isolate flex flex-col justify-between gap-fluid-xs aspect-16/9 rounded-3xl p-fluid-md motion-safe:transition-colors duration-sm ease-in-out hover:bg-canvas"
      >
        <!-- Spans the tile above its content, so the whole tile is clickable. Its text is for screen readers only. -->
        <a href="#" class="absolute inset-0 z-1 rounded-[inherit] focus-visible:outline outline-focus outline-offset-2">
          <span class="sr-only">718</span>
        </a>
        <p-heading tag="h2" size="md">718</p-heading>
        <!--
          - Decorative, since the tile already names the model.
          - Its width is a share of the tile, so the vehicle keeps its scale at every size.
          - Moves into the room beside it while the tile is hovered, mirrored for right to left, unless the user prefers
            reduced motion.
        -->
        <img
          class="self-center w-4/5 motion-safe:transition-[translate] duration-md ease-in-out motion-safe:group-hover:translate-x-static-md motion-safe:rtl:group-hover:-translate-x-static-md"
          src="/examples/media/718-gt4-rs-side-view.webp"
          alt
          width="1000"
          height="313"
        />
        <p-tag>Petrol</p-tag>
      </div>
    </main>
    <script type="module" src="main.js"></script>
  </body>
</html>
```

## Script

None – the components cover all of the behaviour.
