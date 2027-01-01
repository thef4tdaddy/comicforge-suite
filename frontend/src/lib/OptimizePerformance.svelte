<script lang="ts">
  import { onMount } from 'svelte';
  import { adminActionHeaders } from './session';

  type Performance = {
    observer_scan_interval_seconds: number;
    archive_pause_seconds: number;
  };

  type Snapshot = {
    revision: number;
    settings: { optimize: Performance } & Record<string, unknown>;
  };

  let snapshot = $state<Snapshot>();
  let scanInterval = $state<number>();
  let archivePause = $state<number>();
  let busy = $state(false);
  let notice = $state('');

  function applySnapshot(value: Snapshot) {
    snapshot = value;
    scanInterval = value.settings.optimize.observer_scan_interval_seconds;
    archivePause = value.settings.optimize.archive_pause_seconds;
  }

  async function load() {
    busy = true;
    notice = '';
    try {
      const response = await fetch('/api/settings', { cache: 'no-store' });
      if (!response.ok) throw new Error('Could not load performance settings.');
      applySnapshot((await response.json()) as Snapshot);
    } catch {
      notice = 'Could not load performance settings.';
    } finally {
      busy = false;
    }
  }

  async function save(event: SubmitEvent) {
    event.preventDefault();
    if (!snapshot || scanInterval === undefined || archivePause === undefined)
      return;
    busy = true;
    notice = '';
    try {
      const response = await fetch('/api/settings', {
        method: 'PUT',
        headers: { ...adminActionHeaders, 'Content-Type': 'application/json' },
        body: JSON.stringify({
          revision: snapshot.revision,
          settings: {
            ...snapshot.settings,
            optimize: {
              ...snapshot.settings.optimize,
              observer_scan_interval_seconds: scanInterval,
              archive_pause_seconds: archivePause,
            },
          },
        }),
      });
      if (response.status === 409) {
        notice = 'Settings changed. Reload before saving again.';
        return;
      }
      if (!response.ok) throw new Error('Could not save performance settings.');
      applySnapshot((await response.json()) as Snapshot);
      notice = 'Performance settings saved.';
    } catch {
      notice = 'Could not save performance settings.';
    } finally {
      busy = false;
    }
  }

  onMount(() => {
    void load();
  });
</script>

<section class="surface">
  <h2>Performance</h2>
  {#if snapshot}
    <form onsubmit={save}>
      <label>
        Observer scan interval (seconds)
        <input
          type="number"
          min="60"
          max="3600"
          bind:value={scanInterval}
          required
        />
      </label>
      <p>
        Observer reuses recent scans and picks up files already seen by
        ForgeCore.
      </p>
      <label>
        Pause between archives (seconds)
        <input
          type="number"
          min="0"
          max="60"
          bind:value={archivePause}
          required
        />
      </label>
      <p>
        A longer pause gives the server more time for other work during a batch.
      </p>
      <button disabled={busy}>Save performance settings</button>
    </form>
  {/if}
  {#if notice}<p role="status">{notice}</p>{/if}
  {#if !snapshot || notice.includes('Reload')}
    <button type="button" disabled={busy} onclick={load}>
      Reload settings
    </button>
  {/if}
</section>

<style>
  section {
    margin-block: 1rem;
  }
  h2 {
    margin-top: 0;
  }
  label {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.5rem;
  }
  input,
  button {
    padding: 0.5rem 0.75rem;
    border: 1px solid #555978;
    border-radius: 0.5rem;
    background: #292d49;
    color: #ffedcb;
  }
  input {
    width: 8rem;
  }
</style>
