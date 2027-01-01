<script lang="ts">
  import { page } from '$app/state';
  import { onMount, type Snippet } from 'svelte';
  import AppHeader from '../lib/AppHeader.svelte';
  import { fetchBackendStatus } from '../lib/backend';

  import { fetchBackendVersion, type BackendVersion } from '../lib/backend';

  let build = $state<BackendVersion | null>(null);
  let connection = $state('Checking system…');
  onMount(() => {
    void fetchBackendStatus().then(
      (details) => {
        build = details;
        connection =
          details.status === 'degraded'
            ? 'System needs attention'
            : 'System connected';
      },
      () => {
        connection = 'System unavailable';
        void fetchBackendVersion().then(
          (details) => (build = details),
          () => (build = null),
        );
      },
    );
  });

  let { children }: { children: Snippet } = $props();
  const active = $derived.by(() => {
    const route = page.route.id ?? '';
    if (route === '/') return 'dashboard';
    if (route === '/operations' || route.startsWith('/operations/'))
      return 'diagnostics';
    if (route === '/settings/forgeoptimize') return 'optimize';
    if (route === '/settings' || route.startsWith('/settings/'))
      return 'settings';
    return null;
  });

  const titles = {
    dashboard: 'ComicForge overview',
    optimize: 'ForgeOptimize',
    diagnostics: 'Diagnostics',
    settings: 'Settings',
  };
</script>

<div class="shell">
  <a class="skip-link" href="#main-content">Skip to content</a>
  <AppHeader {active} {connection} />
  <main id="main-content" tabindex="-1">
    {#if active}<h1>{titles[active]}</h1>{/if}
    {@render children()}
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
    background: #0a101b;
    color: #f0f5ff;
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
    background: #b39aff;
    color: #0a101b;
  }
  .skip-link:not(:focus) {
    clip-path: inset(50%);
  }
  .shell {
    min-height: 100vh;
    display: grid;
    grid-template-columns: 234px minmax(0, 1fr);
    grid-template-rows: 1fr auto;
  }
  .shell > :global(header) {
    grid-row: 1 / 3;
  }
  main {
    --panel-padding: clamp(1rem, 2vw, 1.4rem);
    min-width: 0;
    padding: 2.6rem clamp(1.2rem, 3vw, 2.65rem) 2rem;
  }
  @media (max-width: 760px) {
    .shell {
      display: flex;
      flex-direction: column;
    }
    main {
      padding: 1.25rem;
    }
  }
  h1 {
    margin: 0 0 1.25rem;
    font-size: clamp(1.55rem, 3vw, 2rem);
    letter-spacing: -0.025em;
  }
  main :global(.surface) {
    padding: var(--panel-padding);
    border: 1px solid #2a3950;
    border-radius: 0.85rem;
    background: #172338;
  }
  footer {
    grid-column: 2;
    margin-inline: 2.65rem;
    padding-block: 1rem;
    border-top: 1px solid #363951;
    color: #9db0c7;
    font-size: 0.875rem;
  }
</style>
