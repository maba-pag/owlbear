# Tile: Model Selection

A model selection lets users pick a model range as entry point, e.g. to browse the available vehicles of the Porsche Finder. The tile shows the model signature and a side view of the vehicle, while a link stretched over the tile makes it clickable as a whole, with the model name as its label for screen readers. On hover, the vehicle zooms in, unless the user prefers reduced motion.

- **Type:** Pattern
- **Components:** [`p-model-signature`](../../../components/p-model-signature/p-model-signature.md)
- **Color schemes:** light and dark – see Conventions
- **Conventions and stylesheet:** shared by all examples, see [examples.md](../../../examples.md)

## Markup

```html
<html lang="en">
  <body class="bg-surface grid content-center min-h-dvh">
    <main id="main" class="grid-template py-fluid-lg">
      <!--
        - Positioned, so that its link can span the whole tile.
        - Not stretched to its row, so that content exceeding the aspect ratio extends the tile in Safari too.
      -->
      <div
        class="col-basic justify-self-center w-full max-w-[560px] self-start group relative isolate grid place-items-center aspect-16/9 rounded-3xl bg-canvas p-fluid-md"
      >
        <!--
          - The vehicle covers the lower part of the signature, which takes the surface color to stand out subtly from
            the canvas of the tile.
          - Its width is a share of the tile, so the vehicle keeps its scale at every size.
        -->
        <div class="grid grid-cols-1 w-4/5">
          <!--
            Signatures differ in width, Panamera being almost three times as wide as 911. The share below suits the
            narrow ones: set it anew for another model.
          -->
          <p-model-signature
            class="[grid-area:1/1] justify-self-center [--p-model-signature-width:85%] [--p-model-signature-color:var(--color-surface)]"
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
        <!--
          - Spans the tile above its content, so the whole tile is clickable. Its text is for screen readers only.
          - It follows the vehicle, which shares its stacking order, so that the link stays on top.
        -->
        <a href="#" class="absolute inset-0 z-1 rounded-[inherit] focus-visible:outline outline-focus outline-offset-2">
          <span class="sr-only">Porsche 911</span>
        </a>
      </div>
    </main>
    <script type="module" src="main.js"></script>
  </body>
</html>
```

## Script

None – the components cover all of the behaviour.
