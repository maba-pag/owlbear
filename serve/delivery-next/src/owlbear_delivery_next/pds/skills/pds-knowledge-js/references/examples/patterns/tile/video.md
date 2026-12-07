# Tile: Video

A video tile links to a category with an autoplaying mood video, e.g. a model range on porsche.com. The muted, looped video is decorative and covers the whole tile, a dark gradient at the bottom ensures the legibility of the heading. Moving content that starts on its own has to be pausable, so a pause button sits next to the link, which stretches its clickable area over the tile. The video does not start if the user prefers reduced motion.

- **Type:** Pattern
- **Components:** [`p-button`](../../../components/p-button/p-button.md), [`p-heading`](../../../components/p-heading/p-heading.md), [`p-link`](../../../components/p-link/p-link.md)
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
        class="col-basic justify-self-center w-full max-w-[560px] self-start group relative isolate grid grid-rows-[minmax(0,1fr)_auto] aspect-4/3 rounded-3xl scheme-only-dark [--p-link-cover-radius:var(--radius-3xl)]"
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
          <!--
            - Decorative, muted and looped. It does not start if the user prefers reduced motion, see the script.
            - Zooms in while the tile is hovered, unless the user prefers reduced motion.
          -->
          <video
            id="tile-video"
            class="absolute inset-0 size-full object-cover motion-safe:transition-[scale] duration-md ease-in-out motion-safe:group-hover:scale-105"
            poster="/examples/media/mood-porsche-gts.webp"
            aria-hidden="true"
            loop
            muted
            autoplay
            playsinline
          >
            <source src="/examples/media/mood-porsche-gts.mp4" type="video/mp4" />
            <source src="/examples/media/mood-porsche-gts.webm" type="video/webm" />
          </video>
        </div>
        <div class="col-start-1 row-start-2 flex flex-wrap items-center gap-fluid-sm p-fluid-md">
          <p-heading tag="h2" size="md">GTS models</p-heading>
          <!--
            - Moving content that starts on its own has to be pausable. The button follows the actual state of the
              video, see the script.
            - Placed above the link spanning the tile, so it stays clickable on its own.
          -->
          <p-button
            id="tile-video-button"
            class="ms-auto relative z-2"
            type="button"
            variant="secondary"
            icon="play"
            hide-label="true"
            compact="true"
          >
            Play video
          </p-button>
          <!-- Covers the whole tile, so a single link names and opens it. -->
          <p-link variant="secondary" icon="arrow-up-right" hide-label="true" compact="true" cover>
            <a href="#">GTS models</a>
          </p-link>
        </div>
      </div>
    </main>
    <script type="module" src="main.js"></script>
  </body>
</html>
```

## Script

```js
// DO NOT USE IN PRODUCTION!
// EXAMPLE CODE FOR DEMONSTRATION PURPOSE ONLY.

// Behaviour of the video tile: a pause button that follows the actual state of the video.

const tileVideo = document.getElementById('tile-video');
const tileVideoButton = document.getElementById('tile-video-button');

// Derived from the media events rather than the last click, since the autoplay can be refused by the browser.
// A video is paused until it plays, so the button starts in its paused state.
const syncTileVideoButton = () => {
  tileVideoButton.textContent = tileVideo.paused ? 'Play video' : 'Pause video';
  tileVideoButton.icon = tileVideo.paused ? 'play' : 'pause';
};

tileVideo.addEventListener('play', syncTileVideoButton);
tileVideo.addEventListener('pause', syncTileVideoButton);

tileVideoButton.addEventListener('click', () => {
  tileVideo[tileVideo.paused ? 'play' : 'pause']();
});

// An animation that starts on its own must not start at all when the user prefers reduced motion.
if (window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
  tileVideo.autoplay = false;
  tileVideo.pause();
}

syncTileVideoButton();
```
