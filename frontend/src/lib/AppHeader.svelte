<script lang="ts">
  import { resolve } from '$app/paths';
  import { page } from '$app/state';
  import logo from '../../../assets/comicforge.svg';
  import { enabledModules, workspaceModules } from './workspace';

  let {
    active,
    connection,
  }: {
    active: 'dashboard' | 'diagnostics' | 'settings' | 'optimize' | null;
    connection: string;
  } = $props();
  const enabled = $derived(enabledModules($workspaceModules));
  const section = $derived(
    typeof window !== 'undefined' ? page.url.searchParams.get('section') : null,
  );
  const jobsView = $derived(
    typeof window !== 'undefined' &&
      page.url.searchParams.get('view') === 'jobs',
  );
</script>

<svelte:head><link rel="icon" href={logo} type="image/svg+xml" /></svelte:head>

<header>
  <a class="brand" href={resolve('/')}>
    <img src={logo} alt="" width="48" height="48" />
    ComicForge
  </a>
  <nav aria-label="Primary">
    <p class="label">Workspace</p>
    <a
      href={resolve('/')}
      aria-current={active === 'dashboard' ? 'page' : undefined}
    >
      Overview
    </a>
    <!-- eslint-disable svelte/no-navigation-without-resolve -- query appended to resolved route -->
    <a
      href={resolve('/settings') + '?section=libraries'}
      aria-current={active === 'settings' &&
      (!section || section === 'libraries')
        ? 'page'
        : undefined}
    >
      Library
    </a>
    <!-- eslint-enable svelte/no-navigation-without-resolve -->
    <!-- eslint-disable svelte/no-navigation-without-resolve -- query appended to resolved route -->
    <a
      class="modules-label"
      href={resolve('/settings') + '?section=modules'}
      aria-current={active === 'settings' && section === 'modules'
        ? 'page'
        : undefined}
    >
      Modules
    </a>
    <!-- eslint-enable svelte/no-navigation-without-resolve -->
    {#if enabled.length}
      <div class="nested">
        {#each enabled as module (module.id)}
          {#if module.id === 'forgeoptimize'}
            <a
              href={resolve('/settings/forgeoptimize')}
              aria-current={active === 'optimize' ? 'page' : undefined}
            >
              <img
                src={module.icon}
                alt=""
                width="26"
                height="26"
              />{module.label}
            </a>
          {:else}
            <!-- eslint-disable svelte/no-navigation-without-resolve -- query appended to resolved route -->
            <a
              href={resolve('/settings') + '?section=' + module.section}
              aria-current={active === 'settings' && section === module.section
                ? 'page'
                : undefined}
            >
              <img
                src={module.icon}
                alt=""
                width="26"
                height="26"
              />{module.label}
            </a>
            <!-- eslint-enable svelte/no-navigation-without-resolve -->
          {/if}
        {/each}
      </div>
    {/if}
    <!-- eslint-disable svelte/no-navigation-without-resolve -- query appended to resolved route -->
    <a
      href={resolve('/operations') + '?view=jobs'}
      aria-current={active === 'diagnostics' && jobsView ? 'page' : undefined}
    >
      Activity &amp; jobs
    </a>
    <!-- eslint-enable svelte/no-navigation-without-resolve -->
    <a
      href={resolve('/operations')}
      aria-current={active === 'diagnostics' && !jobsView ? 'page' : undefined}
    >
      Diagnostics
    </a>
    <a href={resolve('/settings')}>Settings</a>
  </nav>
  <div class="footer-status">
    <strong class={{ connected: connection === 'System connected' }}>
      {connection}
    </strong>
    <div>
      <a href={resolve('/settings')}>Settings</a> ·
      <!-- eslint-disable svelte/no-navigation-without-resolve -- query appended to resolved route -->
      <a href={resolve('/settings') + '?section=account'}>Account</a>
      <!-- eslint-enable svelte/no-navigation-without-resolve -->
    </div>
  </div>
</header>

<style>
  header {
    position: sticky;
    top: 0;
    align-self: start;
    height: 100dvh;
    overflow-y: auto;
    display: flex;
    flex-direction: column;
    gap: 1.2rem;
    padding: 1.1rem 0.85rem;
    background: #101a2a;
  }
  .brand {
    display: flex;
    align-items: center;
    gap: 0.75rem;
    color: #f0f5ff;
    font-size: 1.12rem;
    font-weight: 650;
    padding: 0 0.25rem;
  }
  a {
    text-decoration: none;
    color: #9db0c7;
  }
  nav {
    display: flex;
    flex-direction: column;
    gap: 0.35rem;
  }
  .label {
    margin: 0.7rem 0.65rem 0.3rem;
    font-size: 0.68rem;
    text-transform: uppercase;
    color: #9db0c7;
    font-weight: 650;
  }
  nav a {
    min-height: 2.45rem;
    padding: 0.65rem 0.9rem;
    display: flex;
    align-items: center;
    gap: 0.5rem;
    border-radius: 0.55rem;
    font-size: 0.84rem;
  }
  nav a:hover,
  nav a[aria-current='page'] {
    background: #223650;
    color: #f0f5ff;
  }
  nav a[aria-current='page'] {
    font-weight: 650;
  }
  nav .modules-label {
    color: #b39aff;
    font-weight: 650;
  }
  .nested {
    padding-left: 0.8rem;
    display: grid;
    gap: 0.15rem;
  }
  .nested a {
    min-height: 2rem;
    padding: 0.25rem 0.4rem;
    color: #f0f5ff;
  }
  .nested img,
  .brand img {
    flex: none;
    object-fit: contain;
  }
  .footer-status {
    margin-top: auto;
    padding: 0.85rem;
    border-radius: 0.75rem;
    background: #172338;
    font-size: 0.78rem;
    color: #9db0c7;
  }
  .footer-status strong {
    display: block;
    margin-bottom: 0.35rem;
  }
  .footer-status .connected {
    color: #a6ff00;
  }
  a:focus-visible {
    outline: 2px solid #b39aff;
    outline-offset: 3px;
  }
  @media (max-width: 760px) {
    header {
      position: static;
      height: auto;
      gap: 0.5rem;
      padding: 0.75rem;
    }
    nav {
      flex-direction: row;
      flex-wrap: wrap;
      align-items: center;
    }
    .label,
    .footer-status {
      display: none;
    }
    .nested {
      display: flex;
      flex-wrap: wrap;
      padding: 0;
    }
    nav a {
      padding: 0.45rem 0.65rem;
      min-height: 2rem;
    }
  }
</style>
