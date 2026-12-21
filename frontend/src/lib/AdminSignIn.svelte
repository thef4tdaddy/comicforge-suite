<script lang="ts">
  import { onMount } from 'svelte';
  import { accountRequest, type SessionStatus } from './session';

  let { onSignedIn }: { onSignedIn: () => void } = $props();
  let status = $state<SessionStatus | null>(null);
  let username = $state('');
  let password = $state('');
  let bootstrap = $state('');
  let remember = $state(false);
  let busy = $state(false);
  let error = $state('');

  async function checkSession() {
    busy = true;
    error = '';
    try {
      status = await accountRequest<SessionStatus>('/session');
      if (status.authenticated) onSignedIn();
    } catch {
      error = 'Could not check administrator setup.';
    } finally {
      busy = false;
    }
  }

  onMount(() => {
    void checkSession();
  });

  async function submit(event: SubmitEvent) {
    event.preventDefault();
    if (!status || busy) return;
    busy = true;
    error = '';
    try {
      await accountRequest(status.enrolled ? '/login' : '/enroll', 'POST', {
        username,
        password,
        remember,
        ...(status.enrolled ? {} : { bootstrap }),
      });
      onSignedIn();
    } catch (cause) {
      error = cause instanceof Error ? cause.message : 'Sign-in failed.';
    } finally {
      password = '';
      bootstrap = '';
      busy = false;
    }
  }
</script>

{#if status}
  <h2>{status.enrolled ? 'Sign in' : 'Set up your administrator account'}</h2>
  {#if !status.enrolled}
    <p>
      Use the existing token from <code>/config/core/admin-token</code> once to claim
      this installation. Choose the username and password you’ll use afterward.
    </p>
  {/if}
  <form onsubmit={submit}>
    {#if !status.enrolled}
      <label>
        Existing admin token
        <input
          type="password"
          bind:value={bootstrap}
          autocomplete="off"
          required
          maxlength="256"
        />
      </label>
    {/if}
    <label>
      Username
      <input
        bind:value={username}
        autocomplete="username"
        required
        maxlength="64"
        pattern="[A-Za-z0-9][A-Za-z0-9_.\-]*"
      />
    </label>
    <label>
      {status.enrolled ? 'Password' : 'New password (at least 12 characters)'}
      <input
        type="password"
        bind:value={password}
        autocomplete={status.enrolled ? 'current-password' : 'new-password'}
        minlength={status.enrolled ? 1 : 12}
        maxlength="128"
        required
      />
    </label>
    <label class="remember">
      <input type="checkbox" bind:checked={remember} /> Remember me for 30 days
    </label>
    <button disabled={busy}>
      {status.enrolled ? 'Sign in' : 'Create administrator'}
    </button>
  </form>
{:else if busy}
  <p>Checking administrator setup…</p>
{:else}
  <button onclick={checkSession}>Check sign-in status</button>
{/if}
{#if error}<p role="alert">{error}</p>{/if}

<style>
  h2 {
    margin-top: 0;
  }
  form {
    display: grid;
    gap: 0.8rem;
    max-width: 30rem;
  }
  label {
    display: grid;
    gap: 0.3rem;
  }
  .remember {
    display: flex;
    align-items: center;
    gap: 0.4rem;
  }
  input:not([type='checkbox']) {
    padding: 0.6rem;
    color: inherit;
    background: #101222;
    border: 1px solid #555978;
    border-radius: 0.4rem;
    font: inherit;
  }
  button {
    justify-self: start;
    color: #101222;
    background: #ffd477;
    border: 0;
    border-radius: 0.4rem;
    padding: 0.6rem 0.9rem;
    cursor: pointer;
    font: inherit;
    font-weight: 700;
  }
  button:disabled {
    opacity: 0.6;
    cursor: wait;
  }
</style>
