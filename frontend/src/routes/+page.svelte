<script lang="ts">
  import { resolve } from '$app/paths';
  import { onMount } from 'svelte';
  import logo from '../../../assets/comicforge.svg';
  import {
    BackendConnectionError,
    fetchBackendStatus,
    type BackendReadiness,
    type BackendStatus,
  } from '../lib/backend';

  type ConnectionState =
    'checking' | 'connected' | 'degraded' | 'not_ready' | 'unavailable';

  let connectionState = $state<ConnectionState>('checking');
  let backend = $state<BackendStatus | null>(null);
  let failedReadiness = $state<BackendReadiness | null>(null);

  async function refreshBackend() {
    connectionState = 'checking';
    backend = null;
    failedReadiness = null;

    try {
      const status = await fetchBackendStatus();
      backend = status;
      connectionState = status.status === 'degraded' ? 'degraded' : 'connected';
    } catch (error) {
      if (
        error instanceof BackendConnectionError &&
        error.kind === 'not_ready'
      ) {
        failedReadiness = error.readiness ?? null;
        connectionState = 'not_ready';
      } else {
        connectionState = 'unavailable';
      }
    }
  }

  onMount(() => {
    void refreshBackend();
  });
</script>

<svelte:head>
  <title>ComicForge — Your library, in good order</title>
  <meta
    name="description"
    content="ComicForge is a self-hosted toolkit for managing digital comic libraries."
  />
</svelte:head>

<div class="app-shell">
  <header class="topbar">
    <a class="brand" href={resolve('/')} aria-label="ComicForge home">
      <img src={logo} alt="" />
      <span>ComicForge</span>
    </a>
    <nav class="topbar-nav" aria-label="Primary">
      <a class="topbar-label" href={resolve('/operations')}>Operations</a>
      <a class="topbar-label" href={resolve('/settings')}>Settings</a>
    </nav>
  </header>

  <main>
    <section class="welcome" aria-labelledby="welcome-title">
      <p class="eyebrow">ENGINEERED FOR COMIC COLLECTORS</p>
      <h1 id="welcome-title">Your library, <span>in good order.</span></h1>
      <p class="intro">
        A thoughtful home for keeping your digital comic collection organized,
        healthy, and yours.
      </p>
    </section>

    <section class="status-card" aria-labelledby="status-title">
      <div class="card-heading">
        <div>
          <p class="eyebrow">SYSTEM STATUS</p>
          <h2 id="status-title">Backend connection</h2>
        </div>
        <span
          class={[
            'status-indicator',
            {
              connected: connectionState === 'connected',
              degraded: connectionState === 'degraded',
              unavailable:
                connectionState === 'unavailable' ||
                connectionState === 'not_ready',
            },
          ]}
          aria-hidden="true"
        ></span>
      </div>

      <div class="status-content" aria-live="polite">
        {#if connectionState === 'checking'}
          <p class="status-title">Checking connection…</p>
          <p class="status-detail">Contacting your ComicForge backend.</p>
        {:else if connectionState === 'connected' && backend}
          <p class="status-title">Connected</p>
          <p class="status-detail">
            {backend.name} · version {backend.version}
          </p>
        {:else if connectionState === 'degraded' && backend}
          <p class="status-title">Connected (attention needed)</p>
          <p class="status-detail">
            {backend.name} · version {backend.version}
          </p>
          <p class="status-warning">
            {#if backend.scheduler === 'disabled'}
              Scheduler is currently disabled. Open Settings to finish setup or
              review Operations for held items.
            {:else}
              Backend is ready, with operational items awaiting review in
              Operations.
            {/if}
          </p>
        {:else if connectionState === 'not_ready'}
          <p class="status-title">Backend not ready</p>
          <p class="status-detail">
            {#if failedReadiness}
              The backend responded but is not ready (storage:
              {failedReadiness.storage}, scheduler:
              {failedReadiness.scheduler}, cycle:
              {failedReadiness.cycleStatus}).
            {:else}
              The backend responded with a readiness failure. Check Operations
              or container logs, then try again.
            {/if}
          </p>
        {:else}
          <p class="status-title">Backend unavailable</p>
          <p class="status-detail">
            We couldn’t reach your backend. Check that it’s running, then try
            again.
          </p>
        {/if}
      </div>

      <div class="card-actions">
        {#if connectionState === 'connected' || connectionState === 'degraded'}
          <a class="action-link" href={resolve('/settings')}>Open Settings</a>
          <a class="action-link" href={resolve('/operations')}>Operations</a>
        {/if}
        {#if connectionState === 'unavailable' || connectionState === 'not_ready' || connectionState === 'degraded'}
          <button class="retry-button" onclick={refreshBackend}>
            {connectionState === 'degraded'
              ? 'Refresh status'
              : 'Retry connection'}
          </button>
        {/if}
      </div>
    </section>
  </main>

  <footer>
    <span>ComicForge</span>
    <span>Built for the collection you care about.</span>
  </footer>
</div>

<style>
  :global(*) {
    box-sizing: border-box;
  }

  :global(body) {
    margin: 0;
    background: #101222;
    color: #f7f3eb;
    font-family:
      Inter,
      ui-sans-serif,
      system-ui,
      -apple-system,
      BlinkMacSystemFont,
      'Segoe UI',
      sans-serif;
    -webkit-font-smoothing: antialiased;
  }

  :global(button),
  :global(a) {
    font: inherit;
  }

  .app-shell {
    display: flex;
    min-height: 100vh;
    flex-direction: column;
    background:
      radial-gradient(
        ellipse at 50% 24%,
        rgb(71 77 129 / 25%),
        transparent 48%
      ),
      #101222;
  }

  .topbar,
  main,
  footer {
    width: min(100% - 3rem, 68rem);
    margin-inline: auto;
  }

  .topbar {
    display: flex;
    min-height: 5.5rem;
    align-items: center;
    justify-content: space-between;
    border-bottom: 1px solid #2d3048;
  }

  .brand {
    display: inline-flex;
    align-items: center;
    gap: 0.7rem;
    color: inherit;
    font-size: 1.15rem;
    font-weight: 750;
    letter-spacing: -0.035em;
    text-decoration: none;
  }

  .brand img {
    width: 2rem;
    height: 2rem;
  }

  .topbar-nav {
    display: inline-flex;
    align-items: center;
    gap: 1.25rem;
  }

  .topbar-label,
  .eyebrow {
    color: #b6b8cb;
    font-size: 0.7rem;
    font-weight: 700;
    letter-spacing: 0.14em;
  }

  main {
    flex: 1;
    padding-block: clamp(4.5rem, 13vh, 8rem) 4rem;
  }

  .welcome {
    max-width: 46rem;
    margin-bottom: 3.5rem;
  }

  .eyebrow {
    margin: 0 0 1rem;
  }

  h1 {
    max-width: 11ch;
    margin: 0;
    font-size: clamp(2.9rem, 8vw, 5.7rem);
    font-weight: 750;
    letter-spacing: -0.075em;
    line-height: 0.98;
  }

  h1 span {
    color: #ffd477;
  }

  .intro {
    max-width: 35rem;
    margin: 1.5rem 0 0;
    color: #c1c3d2;
    font-size: clamp(1rem, 2vw, 1.15rem);
    line-height: 1.7;
  }

  .status-card {
    max-width: 42rem;
    padding: clamp(1.25rem, 4vw, 2rem);
    border: 1px solid #373a55;
    border-radius: 1.1rem;
    background: rgb(25 28 49 / 88%);
    box-shadow: 0 1.5rem 4rem rgb(0 0 0 / 16%);
  }

  .card-heading {
    display: flex;
    align-items: flex-start;
    justify-content: space-between;
    gap: 1rem;
  }

  h2 {
    margin: 0;
    font-size: 1.25rem;
    letter-spacing: -0.025em;
  }

  .status-indicator {
    width: 0.7rem;
    height: 0.7rem;
    margin-top: 0.3rem;
    border-radius: 50%;
    background: #ffd477;
    box-shadow: 0 0 1rem rgb(255 212 119 / 50%);
  }

  .status-indicator.connected {
    background: #76d9a5;
    box-shadow: 0 0 1rem rgb(118 217 165 / 45%);
  }

  .status-indicator.degraded {
    background: #ffd477;
    box-shadow: 0 0 1rem rgb(255 212 119 / 50%);
  }

  .status-indicator.unavailable {
    background: #ff887b;
    box-shadow: 0 0 1rem rgb(255 136 123 / 45%);
  }

  .status-content {
    min-height: 4.5rem;
    padding-top: 1.5rem;
  }

  .status-title {
    margin: 0;
    font-weight: 700;
  }

  .status-detail {
    margin: 0.45rem 0 0;
    color: #b6b8cb;
    font-size: 0.92rem;
    line-height: 1.6;
  }

  .status-warning {
    margin: 0.7rem 0 0;
    padding: 0.65rem 0.85rem;
    border: 1px solid rgb(255 212 119 / 35%);
    border-radius: 0.55rem;
    background: rgb(255 212 119 / 8%);
    color: #ffe3a3;
    font-size: 0.88rem;
    line-height: 1.5;
  }

  .card-actions {
    display: flex;
    flex-wrap: wrap;
    gap: 0.65rem;
    margin-top: 0.9rem;
  }

  .action-link,
  .retry-button {
    padding: 0.65rem 0.9rem;
    border: 1px solid #555978;
    border-radius: 0.55rem;
    background: #292d49;
    color: #f7f3eb;
    cursor: pointer;
    font-weight: 650;
    text-decoration: none;
  }

  .action-link:hover,
  .retry-button:hover {
    border-color: #ffd477;
  }

  .action-link:focus-visible,
  .retry-button:focus-visible,
  .brand:focus-visible {
    outline: 2px solid #ffd477;
    outline-offset: 4px;
  }

  footer {
    display: flex;
    justify-content: space-between;
    gap: 1rem;
    padding-block: 1.5rem;
    border-top: 1px solid #2d3048;
    color: #9da0b7;
    font-size: 0.82rem;
  }

  footer span:first-child {
    color: #d3d4df;
    font-weight: 650;
  }

  @media (max-width: 36rem) {
    .topbar,
    main,
    footer {
      width: min(100% - 2rem, 68rem);
    }

    .topbar {
      min-height: 4.75rem;
    }

    .topbar-label {
      font-size: 0.58rem;
      letter-spacing: 0.09em;
    }

    main {
      padding-block: 4.5rem 3rem;
    }

    .welcome {
      margin-bottom: 2.5rem;
    }

    footer {
      flex-direction: column;
      gap: 0.4rem;
    }
  }
</style>
