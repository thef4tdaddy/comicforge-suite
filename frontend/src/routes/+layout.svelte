<script lang="ts">
  import { page } from '$app/state';
  import { onMount, type Snippet } from 'svelte';
  import AppHeader from '../lib/AppHeader.svelte';
  import { adminUnlocked, clearAdminToken } from '../lib/auth';

  import { fetchBackendVersion, type BackendVersion } from '../lib/backend';

  let build = $state<BackendVersion | null>(null);
  onMount(() => {
    void fetchBackendVersion().then(
      (details) => (build = details),
      () => (build = null),
    );
  });

  let { children }: { children: Snippet } = $props();
  let lockRevision = $state(0);
  const active = $derived.by(() => {
    const route = page.route.id ?? '';
    if (route === '/') return 'dashboard';
    if (route === '/operations' || route.startsWith('/operations/'))
      return 'diagnostics';
    if (route === '/settings' || route.startsWith('/settings/'))
      return 'settings';
    return null;
  });

  const titles = {
    dashboard: 'Dashboard',
    diagnostics: 'Diagnostics',
    settings: 'Settings',
  };

  function lock() {
    clearAdminToken();
    // Destroy page-local state, including staged credentials and polling.
    lockRevision += 1;
  }
</script>

<div class="shell">
  <a class="skip-link" href="#main-content">Skip to content</a>
  <AppHeader {active} onLock={$adminUnlocked ? lock : undefined} />
  <main id="main-content" tabindex="-1">
    {#if active}<h1>{titles[active]}</h1>{/if}
    {#key lockRevision}
      {@render children()}
    {/key}
  </main>
  <footer>
    {#if build}
      ComicForge {build.version}
      {#if build.channel}
        · {build.channel}{/if}
      {#if build.revision}
        · <code title={build.revision}>{build.revision.slice(0, 12)}</code>{/if}
    {:else}
      ComicForge · Build details unavailable
    {/if}
  </footer>
</div>

<style>
  :global(*) {
    box-sizing: border-box;
  }
  :global(body) {
    margin: 0;
    background: #101222;
    color: #ffedcb;
    font-family: Inter, ui-sans-serif, system-ui, sans-serif;
  }
  :global(button),
  :global(input),
  :global(select),
  :global(textarea) {
    font: inherit;
  }
  .skip-link {
    position: absolute;
    z-index: 2;
    inset-block-start: 0.5rem;
    padding: 0.55rem 0.8rem;
    border-radius: 0.4rem;
    background: #ffd477;
    color: #101222;
  }
  .skip-link:not(:focus) {
    clip-path: inset(50%);
  }
  .shell {
    width: min(100% - 2.5rem, 72rem);
    margin-inline: auto;
    min-height: 100vh;
    display: flex;
    flex-direction: column;
  }
  main {
    --panel-padding: clamp(0.9rem, 3vw, 1.35rem);
    flex: 1;
    min-width: 0;
    padding-block: 1.75rem 3rem;
  }
  h1 {
    margin: 0 0 1.25rem;
    font-size: clamp(1.55rem, 3vw, 2rem);
    letter-spacing: -0.025em;
  }
  main :global(.surface) {
    padding: var(--panel-padding);
    border: 1px solid #363951;
    border-radius: 0.85rem;
    background: #191c31;
  }
  footer {
    padding-block: 1rem;
    border-top: 1px solid #363951;
    color: #b6b8cb;
    font-size: 0.875rem;
  }
</style>
