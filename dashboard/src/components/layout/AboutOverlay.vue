<script setup lang="ts">
  /**
   * First-visit overlay: auto-dismisses after ~5s. Opened via link/deep link: stays until dismissed.
   */
  import { nextTick, onMounted, onUnmounted, ref, useTemplateRef, watch } from 'vue'
  import HexIcon from '../base/HexIcon.vue'
  import IconLink from '../IconLink.vue'
  import { ICONS } from '../icons'
  import { readStored, writeStored } from '@/utils/safeStorage'
  import { afterSplash } from '@/utils/splash'

  const open = defineModel<boolean>({ default: false })
  // Looked up here, not in the template: vue-tsc 3.3.14 mis-types ICONS['chevron-right'] in this one template.
  const CHEVRON = ICONS['chevron-right']

  const SEEN_KEY = 'hw-seen-about'
  const AUTO_DISMISS_MS = 5200
  let autoTimer: ReturnType<typeof setTimeout> | undefined
  // True while the first-visit auto-dismiss clock is running; holdOpen() clears it.
  const autoDismissing = ref(false)
  // Set on a first-visit auto-open and never cleared. The hint is hidden, not removed, once the
  // clock stops: the card is centered, so removing it moves the Enter button between mousedown
  // and mouseup and the tap misses. Deliberate opens never render it.
  const autoOpened = ref(false)

  // Any interaction inside the card means the visitor is reading: stop the clock.
  function holdOpen(): void {
    clearTimeout(autoTimer)
    autoDismissing.value = false
  }

  const card = useTemplateRef<HTMLElement>('card')
  let returnFocusTo: HTMLElement | null = null

  // The first-visit auto-open must not yank focus from whatever the visitor was doing
  // (WCAG 3.2.1), so only a deliberate open moves focus into the card.
  watch(open, async (isOpen) => {
    if (isOpen) {
      returnFocusTo = document.activeElement instanceof HTMLElement ? document.activeElement : null
      if (autoDismissing.value) return
      await nextTick()
      card.value?.focus({ preventScroll: true })
    } else {
      // Only hand focus back if the card had it; an auto-open that never took focus must not steal it.
      if (card.value?.contains(document.activeElement)) {
        returnFocusTo?.focus({ preventScroll: true })
      }
      returnFocusTo = null
    }
  })

  const FOCUSABLE = 'a[href], button:not([disabled]), [tabindex]:not([tabindex="-1"])'

  // Same wrap technique as DrawerShell. Tab from outside the card (auto-open leaves focus
  // on the page) pulls focus in, and counts as reading.
  function trapTab(e: KeyboardEvent): void {
    const items = Array.from(card.value?.querySelectorAll<HTMLElement>(FOCUSABLE) ?? [])
    if (!items.length) return
    const first = items[0]!
    const last = items[items.length - 1]!
    const active = document.activeElement
    const inCard = card.value?.contains(active) ?? false
    if (e.shiftKey) {
      if (!inCard || active === first || active === card.value) {
        e.preventDefault()
        last.focus()
      }
    } else if (!inCard || active === last) {
      e.preventDefault()
      first.focus()
    }
    holdOpen()
  }

  function stripHash(): void {
    if (location.hash === '#about') {
      history.replaceState(null, '', location.pathname + location.search)
    }
  }

  function dismiss(): void {
    holdOpen()
    open.value = false
    stripHash()
  }

  function onBackdropClick(e: MouseEvent): void {
    if (e.target === e.currentTarget) dismiss()
  }

  function onKeydown(e: KeyboardEvent): void {
    if (!open.value) return
    if (e.key === 'Escape') dismiss()
    else if (e.key === 'Tab') trapTab(e)
  }

  // Never close under a visitor who has moved focus into the card.
  function autoClose(): void {
    if (card.value?.contains(document.activeElement)) holdOpen()
    else dismiss()
  }

  function onHashChange(): void {
    if (location.hash === '#about') open.value = true
  }

  // Open the card only once the loading splash is gone, so it does not open behind it
  // and its 5.2s auto-dismiss timer does not run while nobody can see it.
  let cancelAfterSplash = () => {}

  onMounted(() => {
    const firstVisit = !readStored('localStorage', SEEN_KEY)
    cancelAfterSplash = afterSplash(() => {
      if (location.hash === '#about') {
        open.value = true // deep link: stays open, no timer
      } else if (firstVisit) {
        open.value = true
        autoDismissing.value = true
        autoOpened.value = true
        autoTimer = setTimeout(autoClose, AUTO_DISMISS_MS)
      }
      if (firstVisit) writeStored('localStorage', SEEN_KEY, '1')
    })
    window.addEventListener('hashchange', onHashChange)
    window.addEventListener('keydown', onKeydown)
  })

  onUnmounted(() => {
    cancelAfterSplash()
    clearTimeout(autoTimer)
    window.removeEventListener('hashchange', onHashChange)
    window.removeEventListener('keydown', onKeydown)
  })
</script>

<template>
  <Transition name="intro-fade">
    <!-- eslint-disable-next-line vuejs-accessibility/click-events-have-key-events, vuejs-accessibility/no-static-element-interactions -->
    <div
      v-if="open"
      class="intro"
      role="dialog"
      aria-modal="true"
      aria-label="About Honeywatch"
      @click="onBackdropClick"
    >
      <!-- eslint-disable-next-line vuejs-accessibility/click-events-have-key-events, vuejs-accessibility/no-static-element-interactions -->
      <div
        ref="card"
        class="intro-card glass"
        tabindex="-1"
        @click="holdOpen"
        @keydown="holdOpen"
        @focusin="holdOpen"
      >
        <HexIcon :size="44" />
        <h2>Honeywatch</h2>
        <p>
          Honeywatch is a honeypot monitoring system. Server in Helsinki lets attackers in on
          purpose and records everything they do.
        </p>
        <p>
          Watch them on the map, analyze commands they ran, what they downloaded and see what they
          were after.
        </p>
        <p>
          Map detail starts at <i>Regular</i>. If it feels slow on a phone or a bigger screen - pick
          <i>Low</i> in the bottom right corner. <i>High</i> offers the highest quality.
        </p>
        <section class="intro-credits">
          <h3>Map attributions</h3>
          <dl>
            <div>
              <dt>Borders</dt>
              <dd>
                <a href="https://www.naturalearthdata.com" target="_blank" rel="noopener noreferrer"
                  >Natural Earth</a
                >. Dotted lines mark disputed borders.
              </dd>
            </div>
            <div>
              <dt>Locations</dt>
              <dd>
                Origins of the attacks are from GeoLite2 data created by
                <a href="https://www.maxmind.com" target="_blank" rel="noopener noreferrer"
                  >MaxMind</a
                >.
              </dd>
            </div>
          </dl>
        </section>
        <div class="intro-authors">
          <span class="author">
            Piotr Krzysztof Lis
            <IconLink
              icon="linkedin"
              href="https://www.linkedin.com/in/straightchlorine/"
              label="Piotr on LinkedIn"
            />
            <IconLink
              icon="github"
              href="https://github.com/straightchlorine"
              label="Piotr on GitHub"
            />
            <IconLink
              icon="codeberg"
              href="https://codeberg.org/piotrkrzysztof"
              label="Piotr on Codeberg"
            />
          </span>
          <span class="author">
            Jakub Kucharski
            <IconLink
              icon="linkedin"
              href="https://www.linkedin.com/in/jakub-kucharski-360811305/"
              label="Jakub on LinkedIn"
            />
            <IconLink icon="github" href="https://github.com/kubson2002k" label="Jakub on GitHub" />
          </span>
        </div>
        <button type="button" class="intro-enter" @click="dismiss">
          Enter
          <svg
            class="arrow-icon"
            width="16"
            height="16"
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            stroke-width="2"
            stroke-linecap="round"
            stroke-linejoin="round"
            aria-hidden="true"
          >
            <path :d="CHEVRON" fill="currentColor" />
          </svg>
        </button>
        <div v-if="autoOpened" class="intro-hint" :class="{ stopped: !autoDismissing }">
          Closes on its own - find it again under About.
        </div>
      </div>
    </div>
  </Transition>
</template>

<style scoped>
  .intro-fade-enter-active,
  .intro-fade-leave-active {
    transition: opacity var(--motion-slow) ease;
  }
  .intro-fade-enter-from,
  .intro-fade-leave-to {
    opacity: 0;
  }

  .intro {
    /* Fixed position anchors to viewport; 100dvh enables internal scrolling on mobile. */
    position: fixed;
    inset: 0;
    /* Inside the zoomed .shell, where 100dvh is scaled too; divide it back. */
    height: calc(100dvh / var(--ui-zoom, 1));
    z-index: 30;
    display: flex;
    /* margin: auto centers without clipping overflow; align-items: center would hide the top on mobile. */
    overflow-y: auto;
    padding: 16px 0;
    background: rgba(14, 10, 7, 0.55);
    backdrop-filter: blur(5px);
  }

  .intro-card {
    margin: auto;
    flex: 0 0 auto;
    /* Wide enough to keep each attribution on one line on desktop. */
    width: min(560px, calc(100% - 48px));
    border-radius: var(--radius-lg);
    padding: 34px 38px 26px;
    text-align: center;
    display: flex;
    flex-direction: column;
    align-items: center;
    gap: 14px;
  }

  .intro-card h2 {
    margin: 0;
    font-family: var(--font-display);
    font-size: 30px;
    font-weight: 800;
  }

  .intro-card p {
    margin: 0;
    color: var(--text-muted);
    font-size: 14px;
    line-height: 1.65;
    /* No single word stranded on the last line of a centred paragraph. */
    text-wrap: pretty;
  }

  /* Attribution fine print: smaller and dimmer than the intro text above it, centred
     like the rest of the card, one label + text line per source. */
  .intro-credits {
    width: 100%;
    font-size: 11.5px;
    line-height: 1.5;
    color: var(--text-dim);
    text-wrap: pretty;
  }

  .intro-credits h3 {
    margin: 0 0 8px;
    font: 500 11.5px var(--font-mono);
  }

  .intro-credits dl {
    display: grid;
    gap: 6px;
    margin: 0;
  }

  /* Flex, not inline text: it drops the stray space Vue keeps before text that starts
     on a new line, so every label sits the same 8px from its text. */
  .intro-credits dl > div {
    display: flex;
    flex-wrap: wrap;
    justify-content: center;
    column-gap: 8px;
  }

  .intro-credits dd {
    margin: 0;
  }

  .intro-credits dt {
    color: var(--text-muted);
    font-weight: 650;
  }

  /* Underlined: the amber link alone is too close in contrast to the dim text around it. */
  .intro-credits a {
    text-decoration: underline;
  }

  /* One author per line, each line centred as a unit rather than left-aligned
     against the widest name. */
  .intro-authors {
    display: flex;
    flex-direction: column;
    align-items: center;
    gap: 10px;
    font-size: 12.5px;
    color: var(--text);
    font-weight: 600;
  }

  .author {
    display: inline-flex;
    align-items: center;
    gap: 8px;
  }

  .intro-card:focus {
    outline: none;
  }

  .intro-enter {
    margin-top: 4px;
    padding: 10px 22px;
    border-radius: 999px;
    border: none;
    background: var(--accent);
    color: var(--bg-0);
    font: 650 14px var(--font-sans);
    cursor: pointer;
  }

  .intro-enter:hover {
    background: var(--accent-hot);
  }

  .arrow-icon {
    display: inline;
    width: 14px;
    height: 14px;
    margin-left: 4px;
    vertical-align: -0.125em;
  }

  .intro-hint {
    font: 500 11px var(--font-mono);
    color: var(--text-dim);
  }
  .intro-hint.stopped {
    visibility: hidden;
  }

  @media (max-width: 900px) {
    .intro-card {
      padding: 24px 20px 20px;
    }
    .intro-authors {
      flex-direction: column;
      gap: 8px;
    }
  }
</style>
