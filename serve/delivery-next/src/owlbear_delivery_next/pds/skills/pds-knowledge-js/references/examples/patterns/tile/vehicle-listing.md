# Tile: Vehicle Listing

A vehicle listing presents a single vehicle in a search result, e.g. of the Porsche Finder, with the vehicle cut out above its details. The tile adapts its height to the content. It carries several controls of its own – a popover explaining the price, a link to the technical data and the two actions, one below the other – so it is no link as a whole: a link covering the tile would lie over all of them.

- **Type:** Pattern
- **Components:** [`p-heading`](../../../components/p-heading/p-heading.md), [`p-link`](../../../components/p-link/p-link.md), [`p-link-pure`](../../../components/p-link-pure/p-link-pure.md), [`p-popover`](../../../components/p-popover/p-popover.md), [`p-tag`](../../../components/p-tag/p-tag.md), [`p-text`](../../../components/p-text/p-text.md)
- **Color schemes:** light and dark – see Conventions
- **Conventions and stylesheet:** shared by all examples, see [examples.md](../../../examples.md)

## Markup

```html
<html lang="en">
  <body class="bg-surface grid content-center min-h-dvh">
    <main id="main" class="grid-template py-fluid-lg">
      <!--
        No link covers the tile: it would lie over its four controls. The heading names the vehicle, the actions open
        it.
      -->
      <div
        class="col-basic justify-self-center w-full max-w-[400px] grid gap-fluid-md rounded-3xl bg-canvas p-fluid-md"
      >
        <!--
          - Decorative, since the tile already names the model.
          - Cut out against the tile, so no box has to be clipped around it.
          - Its width is a share of the tile, so the vehicle keeps its scale at every size.
        -->
        <img
          class="justify-self-center w-4/5"
          src="/examples/media/718-gt4-rs-side-view.webp"
          alt
          width="1000"
          height="313"
        />
        <div class="grid gap-fluid-sm">
          <div class="grid gap-static-xs">
            <p-heading tag="h2" size="lg">718 Cayman GTS 4.0</p-heading>
            <!-- The popover sits in the line it explains, so it is reached right after the price. -->
            <p-text color="contrast-medium">
              From €103,500.00 incl. VAT or e.g. €1,256.94 / month 
              <p-popover aria="{ 'aria-label': 'More information about the price' }">
                The price includes VAT and country-specific equipment. The rate is an example and depends on the term,
                the deposit and the final instalment.
              </p-popover>
            </p-text>
          </div>
          <!-- A list, so the number of properties is announced before the first is read. -->
          <ul class="flex flex-wrap gap-static-xs">
            <li><p-tag variant="primary">2027</p-tag></li>
            <li><p-tag>Petrol</p-tag></li>
            <li><p-tag>Rear-wheel drive</p-tag></li>
            <li><p-tag>Manual</p-tag></li>
          </ul>
        </div>
        <!--
          A description list, so that every value is read with its term. The term comes first in the markup and is shown
          below its value.
        -->
        <dl class="grid grid-cols-2 gap-fluid-md">
          <div class="flex flex-col-reverse justify-end gap-static-xs">
            <dt>
              <p-text tag="span" size="xs" color="contrast-medium">
                Acceleration 0 - 100 km/h with Launch Control
              </p-text>
            </dt>
            <dd><p-text tag="span" size="md" weight="semibold">4.5 s</p-text></dd>
          </div>
          <div class="flex flex-col-reverse justify-end gap-static-xs">
            <dt><p-text tag="span" size="xs" color="contrast-medium">Power up to (kW) / Power up to (PS)</p-text></dt>
            <dd><p-text tag="span" size="md" weight="semibold">294 kW / 400 PS</p-text></dd>
          </div>
          <div class="flex flex-col-reverse justify-end gap-static-xs">
            <dt><p-text tag="span" size="xs" color="contrast-medium">Top speed</p-text></dt>
            <dd><p-text tag="span" size="md" weight="semibold">293 km/h</p-text></dd>
          </div>
          <div class="flex flex-col-reverse justify-end gap-static-xs">
            <dt><p-text tag="span" size="xs" color="contrast-medium">Fuel consumption combined (WLTP)</p-text></dt>
            <dd><p-text tag="span" size="md" weight="semibold">10.9 l/100 km</p-text></dd>
          </div>
        </dl>
        <!--
          - The three links each name the vehicle for screen readers, since a result list repeats these labels on every
            tile.
          - One below the other at any width: side by side, the first would look like the lesser half of the second.
        -->
        <div class="grid gap-static-md">
          <p-link-pure class="justify-self-center" icon="none" underline>
            <a href="#" aria-label="Technical data and standard equipment of the 718 Cayman GTS 4.0">
              Technical data and standard equipment
            </a>
          </p-link-pure>
          <p-link variant="primary"><a href="#" aria-label="Discover the 718 Cayman GTS 4.0">Discover</a></p-link>
          <p-link variant="secondary"><a href="#" aria-label="Configure the 718 Cayman GTS 4.0">Configure</a></p-link>
        </div>
        <p-text size="2xs" color="contrast-medium" align="center">
          Fuel consumption combined (WLTP): 10.9 l/100 km, CO₂ emissions combined (WLTP): 247 g/km, CO₂ class: G
        </p-text>
      </div>
    </main>
    <script type="module" src="main.js"></script>
  </body>
</html>
```

## Script

None – the components cover all of the behaviour.
