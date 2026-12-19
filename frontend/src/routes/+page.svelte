<script lang="ts">
  import { resolve } from '$app/paths';
  import { onMount } from 'svelte';
  import logo from '../../../assets/comicforge.svg';
  import { fetchBackendStatus, type BackendVersion } from '../lib/backend';

  type ConnectionState = 'checking' | 'connected' | 'unavailable';

  let connectionState = $state<ConnectionState>('checking');
  let backend = $state<BackendVersion | null>(null);

  async function refreshBackend() {
    connectionState = 'checking';
    backend = null;

    try {
      backend = await fetchBackendStatus();
      connectionState = 'connected';
    } catch {
      connectionState = 'unavailable';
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
              unavailable: connectionState === 'unavailable',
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
        {:else}
          <p class="status-title">Backend unavailable</p>
          <p class="status-detail">
            We couldn’t reach your backend. Check that it’s running, then try
            again.
          </p>
        {/if}
      </div>

      {#if connectionState === 'unavailable'}
        <button class="retry-button" onclick={refreshBackend}>
          Retry connection
        </button>
      {/if}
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

  .retry-button {
    margin-top: 0.7rem;
    padding: 0.65rem 0.9rem;
    border: 1px solid #555978;
    border-radius: 0.55rem;
    background: #292d49;
    color: #f7f3eb;
    cursor: pointer;
    font-weight: 650;
  }

  .retry-button:hover {
    border-color: #ffd477;
  }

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
