<script lang="ts">
  import { accountRequest } from './session';

  type Key = { id: string; label: string; created: number };
  let keys = $state<Key[] | null>(null);
  let keyLabel = $state('');
  let newKey = $state('');
  let currentPassword = $state('');
  let newPassword = $state('');
  let message = $state('');
  let busy = $state(false);

  async function run(action: () => Promise<void>) {
    if (busy) return;
    busy = true;
    message = '';
    try {
      await action();
    } catch (error) {
      message =
        error instanceof Error ? error.message : 'Account update failed.';
    } finally {
      busy = false;
    }
  }

  async function loadKeys() {
    keys = (await accountRequest<{ keys: Key[] }>('/keys')).keys;
  }

  function createKey(event: SubmitEvent) {
    event.preventDefault();
    void run(async () => {
      newKey = (
        await accountRequest<{ key: string }>('/keys', 'POST', {
          label: keyLabel,
        })
      ).key;
      keyLabel = '';
      await loadKeys();
    });
  }

  function changePassword(event: SubmitEvent) {
    event.preventDefault();
    void run(async () => {
      try {
        await accountRequest('/password', 'POST', {
          current_password: currentPassword,
          new_password: newPassword,
        });
        message = 'Password changed. Other browser sessions were signed out.';
      } finally {
        currentPassword = '';
        newPassword = '';
      }
    });
  }
</script>

<h2>Administrator account</h2>
<form onsubmit={changePassword}>
  <label>
    Current password <input
      type="password"
      autocomplete="current-password"
      bind:value={currentPassword}
      required
      maxlength="128"
    />
  </label>
  <label>
    New password <input
      type="password"
      autocomplete="new-password"
      bind:value={newPassword}
      required
      minlength="12"
      maxlength="128"
    />
  </label>
  <button disabled={busy}>Change password</button>
</form>
<h3>Automation API keys</h3>
<p>
  API keys have administrator access. Create a separate key for each integration
  and revoke it when no longer needed.
</p>
{#if keys === null}
  <button disabled={busy} onclick={() => void run(loadKeys)}>
    Manage API keys
  </button>
{:else}
  {#if keys.length === 0}<p>No API keys.</p>{/if}
  <ul>
    {#each keys as key (key.id)}
      <li>
        {key.label}
        <button
          disabled={busy}
          onclick={() =>
            void run(async () => {
              await accountRequest('/keys/' + key.id, 'DELETE');
              newKey = '';
              await loadKeys();
            })}
        >
          Revoke
        </button>
      </li>
    {/each}
  </ul>
  <form onsubmit={createKey}>
    <label>
      Key label <input bind:value={keyLabel} required maxlength="80" />
    </label>
    <button disabled={busy}>Create key</button>
  </form>
{/if}
{#if newKey}
  <label>New API key (shown once) <input readonly value={newKey} /></label>
  <button onclick={() => (newKey = '')}>Hide key</button>
{/if}
{#if message}<p role="status">{message}</p>{/if}

<style>
  h2 {
    margin-top: 0;
  }
  form {
    display: grid;
    gap: 0.6rem;
    max-width: 30rem;
  }
  label {
    display: grid;
    gap: 0.3rem;
  }
  input,
  button {
    font: inherit;
    padding: 0.55rem;
    border: 1px solid #555978;
    border-radius: 0.4rem;
    color: inherit;
    background: #191c31;
  }
  button {
    justify-self: start;
    background: #292d49;
    cursor: pointer;
  }
</style>
