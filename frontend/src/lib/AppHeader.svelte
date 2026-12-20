<script lang="ts">
  import { resolve } from '$app/paths';
  import logo from '../../../assets/comicforge.svg';

  let {
    active,
    onLock,
  }: {
    active: 'dashboard' | 'diagnostics' | 'settings';
    onLock?: () => void;
  } = $props();
</script>

<svelte:head><link rel="icon" href={logo} type="image/svg+xml" /></svelte:head>

<header>
  <a class="brand" href={resolve('/')}>
    <img src={logo} alt="" />
    ComicForge
  </a>
  <nav aria-label="Primary">
    <a
      href={resolve('/')}
      aria-current={active === 'dashboard' ? 'page' : undefined}
    >
      Dashboard
    </a>
    <a
      href={resolve('/operations')}
      aria-current={active === 'diagnostics' ? 'page' : undefined}
    >
      Diagnostics
    </a>
    <a
      href={resolve('/settings')}
      aria-current={active === 'settings' ? 'page' : undefined}
    >
      Settings
    </a>
    {#if onLock}<button onclick={onLock}>Lock</button>{/if}
  </nav>
</header>

<style>
  header {
    width: min(100% - 2.5rem, 72rem);
    margin-inline: auto;
    min-height: 4.75rem;
    display: flex;
    align-items: center;
    justify-content: space-between;
    flex-wrap: wrap;
    gap: 0.75rem;
    padding-block: 0.75rem;
    border-bottom: 1px solid #363951;
  }
  nav,
  .brand {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 0.8rem;
  }
  a {
    color: #b6b8cb;
    text-decoration: none;
    font-weight: 650;
  }
  .brand {
    color: #ffedcb;
    font-size: 1.15rem;
  }
  img {
    width: 2.25rem;
    height: 2.25rem;
  }
  a[aria-current='page'] {
    color: #ffd477;
  }
  button {
    font: inherit;
    color: #ffedcb;
    background: #232741;
    border: 1px solid #555978;
    border-radius: 0.45rem;
    padding: 0.35rem 0.7rem;
    cursor: pointer;
  }
  :is(a, button):focus-visible {
    outline: 2px solid #ffd477;
    outline-offset: 4px;
  }
</style>
