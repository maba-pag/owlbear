# Tile: Equipment

An equipment tile describes a single option of a vehicle, e.g. within a configurator of porsche.com. A photograph of the option fills one half of the tile, its name and description the other, and a button at the bottom offers the one action the option has. The tile is not a link: unlike the other tiles of this collection it carries an action of its own rather than opening a page of its own.

- **Type:** Pattern
- **Components:** [`p-button`](../../../components/p-button/p-button.md), [`p-heading`](../../../components/p-heading/p-heading.md), [`p-text`](../../../components/p-text/p-text.md)
- **Color schemes:** light and dark – see Conventions
- **Conventions and stylesheet:** shared by all examples, see [examples.md](../../../examples.md)

## Markup

```html
<html lang="en">
  <body class="bg-canvas grid content-center min-h-dvh">
    <main id="main" class="grid-template py-fluid-lg">
      <!-- The tile follows the width of this wrapper rather than of the window, so it fits any column. -->
      <div class="col-basic @container">
        <!--
          - Panel radius plus padding equals the radius of the tile, so the two curves stay parallel.
          - The photograph sets the height of the tile, a longer description extends it.
        -->
        <div class="flex flex-col gap-static-sm rounded-3xl bg-surface p-static-sm @lg:flex-row @lg:gap-0">
          <!--
            - The photograph is cropped to the panel, so it follows its corners.
            - The ratio sits on the photograph rather than on the panel, where a longer description would leave empty
              space under the photograph.
            - Nothing separates the two panels but the padding of the text, as in the design.
          -->
          <div class="shrink-0 overflow-clip rounded-2xl @lg:w-1/2 @2xl:w-2/3">
            <img
              class="aspect-5/4 size-full object-cover"
              src="/examples/media/anniversary-leather-seat.webp"
              alt="Backrest of a seat in cream leather with brown bolsters and an embossed Porsche lettering"
              width="800"
              height="640"
            />
          </div>
          <!--
            Beside the photograph in halves from a column of 32rem on. The third of the design only from 42rem on, since
            it would leave a few words per line before.
          -->
          <div class="flex grow flex-col gap-fluid-md p-fluid-md">
            <div class="grid gap-static-md">
              <p-heading tag="h2" size="lg">Perforated Nappa Leather</p-heading>
              <p-text color="contrast-medium">
                The seats combine luxurious comfort with sporty precision. Designed for long-distance relaxation and
                dynamic driving support, they feature ergonomic contours, premium materials, and meticulous
                craftsmanship.
              </p-text>
            </div>
            <!--
              - The only interactive element of the tile, which is why no link covers the tile.
              - Pushed to the lower edge of the panel, however short the description is.
            -->
            <p-button class="self-start mt-auto" type="button" variant="secondary" compact>
              Available as Update
            </p-button>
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
