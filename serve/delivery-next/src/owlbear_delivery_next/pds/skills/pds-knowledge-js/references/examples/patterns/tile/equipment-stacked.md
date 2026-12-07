# Tile: Equipment Stacked

The equipment tile with its two panels stacked rather than beside one another, e.g. within a column too narrow for the two halves. The photograph takes the upper panel and the text the lower one, and this version carries no action: it describes an equipment option a reader cannot act on here. Like the tile it varies, it frames both panels rather than letting the photograph reach the edges.

- **Type:** Pattern
- **Components:** [`p-heading`](../../../components/p-heading/p-heading.md), [`p-text`](../../../components/p-text/p-text.md)
- **Color schemes:** light and dark – see Conventions
- **Conventions and stylesheet:** shared by all examples, see [examples.md](../../../examples.md)

## Markup

```html
<html lang="en">
  <body class="bg-canvas grid content-center min-h-dvh">
    <main id="main" class="grid-template py-fluid-lg">
      <!--
        Panel radius plus padding equals the radius of the tile, so the two curves stay parallel. Nothing in the tile is
        interactive, so no focus indicator has to stay outside the frame.
      -->
      <div
        class="col-basic justify-self-center w-full max-w-[560px] flex flex-col gap-static-sm rounded-3xl bg-surface p-static-sm"
      >
        <!-- The photograph is cropped to the panel, so it follows its corners. -->
        <div class="shrink-0 overflow-clip rounded-2xl">
          <img
            class="aspect-9/4 size-full object-cover"
            src="/examples/media/burmester-speaker.webp"
            alt="Perforated metal cover of a Burmester loudspeaker in a door panel trimmed in brown leather"
            width="1696"
            height="754"
          />
        </div>
        <div class="flex grow flex-col gap-fluid-md p-fluid-md">
          <div class="grid gap-static-md">
            <p-heading tag="h2" size="lg">Burmester® High-End Surround Sound.¹</p-heading>
            <p-text color="contrast-medium">
              Twenty-one loudspeakers, each driven by its own amplifier channel, are placed and tuned to the acoustics
              of this interior. The result is a sound image that stays precise at every speed, from the first row to the
              last.
            </p-text>
          </div>
          <!-- The marker ties the note to the claim it qualifies. -->
          <p-text size="2xs" color="contrast-medium">¹Optionally available at extra cost.</p-text>
        </div>
      </div>
    </main>
    <script type="module" src="main.js"></script>
  </body>
</html>
```

## Script

None – the components cover all of the behaviour.
