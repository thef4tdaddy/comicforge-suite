<script lang="ts">
  import { resolve } from '$app/paths';
  import logo from '../../../assets/comicforge.svg';

  let {
    active,
    onLock,
  }: {
    active: 'dashboard' | 'diagnostics' | 'settings' | null;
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
  nav {
    gap: 0.25rem;
  }
  nav a {
    padding: 0.55rem 0.8rem;
    border: 1px solid transparent;
    border-radius: 0.55rem;
    font-size: 0.9rem;
  }
  nav a:hover {
    background: #232741;
    color: #ffedcb;
  }
  nav a[aria-current='page'] {
    border-color: rgb(255 212 119 / 24%);
    background: rgb(255 212 119 / 10%);
    color: #ffd477;
  }
  @media (max-width: 34rem) {
    nav {
      width: 100%;
    }

    nav a {
      flex: 1 1 auto;
      padding-inline: 0.45rem;
      text-align: center;
    }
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
