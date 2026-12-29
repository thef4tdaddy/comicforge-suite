<script lang="ts">
  import AdminSignIn from '../lib/AdminSignIn.svelte';
  import { accountRequest } from '../lib/session';

  import { resolve } from '$app/paths';
  import { onDestroy, onMount } from 'svelte';
  import suiteBanner from '../../../assets/branding/banner.svg';
  import forgeCoreIcon from '../../../assets/branding/icons/forgecore.svg';
  import forgeOptimizeIcon from '../../../assets/branding/icons/forgeoptimize.svg';
  import forgeSyncIcon from '../../../assets/branding/icons/forgesync.svg';
  import forgeTagIcon from '../../../assets/branding/icons/forgetag.svg';
  import forgeAuditIcon from '../../../assets/branding/icons/forgeaudit.svg';

  const moduleBrand: Record<string, { label: string; icon: string }> = {
    forgecore: { label: 'ForgeCore', icon: forgeCoreIcon },
    forgeoptimize: { label: 'ForgeOptimize', icon: forgeOptimizeIcon },
    forgesync: { label: 'ForgeSync', icon: forgeSyncIcon },
    forgetag: { label: 'ForgeTag', icon: forgeTagIcon },
    forgeaudit: { label: 'ForgeAudit', icon: forgeAuditIcon },
  };
  import {
    clearAdminToken,
    dashboardPollIntervalMs,
    getAuthGeneration,
  } from '../lib/auth';
  import {
    BackendConnectionError,
    fetchBackendStatus,
    type BackendReadiness,
    type BackendStatus,
  } from '../lib/backend';
  import {
    OpsRequestError,
    createNextRunTicker,
    formatArchivePlanningActivity,
    formatCyclePhase,
    formatLatestJob,
    formatTimestamp,
    retentionCountdown,
    sessionOpsRequest as opsRequest,
    type DashboardData,
  } from '../lib/ops';

  type ConnectionState =
    'checking' | 'connected' | 'degraded' | 'not_ready' | 'unavailable';

  let connectionState = $state<ConnectionState>('checking');
  let backend = $state<BackendStatus | null>(null);
  let failedReadiness = $state<BackendReadiness | null>(null);

  let signedIn = $state(false);
  let dashboard = $state<DashboardData | null>(null);
  const deliveryCounts = $derived(
    Object.values(dashboard?.adapters ?? {}).reduce(
      (counts, adapter) => ({
        pending:
          counts.pending + adapter.eligible + adapter.pending_verification,
        review: counts.review + adapter.review,
        failed: counts.failed + adapter.failed,
      }),
      { pending: 0, review: 0, failed: 0 },
    ),
  );
  const nextRetention = $derived(
    dashboard?.retention?.candidates?.find(
      (candidate) =>
        candidate.status === 'countdown' ||
        candidate.status === 'eligible_preview',
    ),
  );
  const archiveActivity = $derived(
    formatArchivePlanningActivity(dashboard?.lifecycle.cycle_progress),
  );
  const latestJobs = $derived(
    (dashboard?.recent_jobs ?? []).slice(0, 8).map((job) => ({
      id: job.id,
      ...formatLatestJob(job),
    })),
  );
  let busy = $state(false);
  let notice = $state('');
  let nextRunLabel = $state('');
  let pollTimer: ReturnType<typeof setTimeout> | null = null;
  let destroyed = false;
  let polling = false;
  let lastSummaryRefresh = 0;
  const summaryRefreshMs = 30_000;
  const nextRunTicker = createNextRunTicker((label) => {
    nextRunLabel = label;
  });

  function stopPolling() {
    if (pollTimer !== null) {
      clearTimeout(pollTimer);
      pollTimer = null;
    }
  }

  function schedulePoll() {
    stopPolling();
    if (destroyed || !signedIn || !dashboard || document.hidden) return;
    const delay = dashboardPollIntervalMs(dashboard.lifecycle.last_status);
    pollTimer = setTimeout(() => void pollDashboard(), delay);
  }

  async function pollDashboard() {
    if (!signedIn || destroyed || document.hidden || polling) return;
    if (busy) {
      schedulePoll();
      return;
    }

    polling = true;
    const generation = getAuthGeneration();
    try {
      if (!dashboard || Date.now() - lastSummaryRefresh >= summaryRefreshMs) {
        await Promise.all([refreshBackend(true), refreshDashboard(true)]);
      } else {
        const lifecycle = await opsRequest<DashboardData['lifecycle']>(
          '/runtime',
        );
        if (dashboard && generation === getAuthGeneration() && !destroyed) {
          dashboard = { ...dashboard, lifecycle };
          if (!document.hidden) nextRunTicker.update(lifecycle);
        }
      }
    } catch {
      // Retry through the full dashboard path, which handles session expiry.
      lastSummaryRefresh = 0;
    } finally {
      polling = false;
      schedulePoll();
    }
  }

  function handleVisibilityChange() {
    if (document.hidden) {
      stopPolling();
      nextRunTicker.stop();
    } else if (signedIn) {
      if (dashboard) nextRunTicker.update(dashboard.lifecycle);
      void pollDashboard();
    }
  }

  async function refreshBackend(silent = false) {
    if (!silent) {
      connectionState = 'checking';
      backend = null;
      failedReadiness = null;
    }

    try {
      const status = await fetchBackendStatus();
      backend = status;
      failedReadiness = null;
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

  async function refreshDashboard(silent = false) {
    if (!signedIn) return;
    const reqGen = getAuthGeneration();
    if (!silent) {
      busy = true;
      notice = '';
    }
    try {
      const dash = await opsRequest<DashboardData>('/dashboard?details=false');
      if (destroyed || reqGen !== getAuthGeneration() || !signedIn) {
        return;
      }
      dashboard = dash;
      lastSummaryRefresh = Date.now();
      if (!document.hidden) nextRunTicker.update(dash.lifecycle);
      schedulePoll();
    } catch (error) {
      if (destroyed || reqGen !== getAuthGeneration() || !signedIn) {
        return;
      }
      if (error instanceof OpsRequestError && error.status === 401) {
        stopPolling();
        nextRunTicker.stop();
        signedIn = false;
        dashboard = null;
        notice = 'Your session expired. Sign in again.';
        return;
      }
      if (!silent) {
        dashboard = null;
        nextRunTicker.update(null);
        notice = 'Could not load dashboard. Check your session and backend.';
      } else {
        schedulePoll();
      }
    } finally {
      if (!silent && !destroyed) {
        busy = false;
      }
    }
  }

  async function triggerReconcile() {
    if (!signedIn) return;
    busy = true;
    notice = '';
    try {
      const res = await opsRequest<{
        accepted: boolean;
        already_pending: boolean;
      }>('/reconcile', 'POST');
      notice = res.already_pending
        ? 'Reconciliation cycle was already queued.'
        : 'Reconciliation cycle requested.';
      await Promise.all([refreshBackend(true), refreshDashboard(true)]);
    } catch {
      notice = 'Could not request reconciliation cycle.';
    } finally {
      busy = false;
    }
  }

  async function lock() {
    try {
      await accountRequest('/logout', 'POST');
    } catch {
      notice = 'Could not sign out. Try again.';
      return;
    }
    stopPolling();
    nextRunTicker.stop();
    clearAdminToken();
    signedIn = false;
    dashboard = null;
    notice = '';
  }

  onMount(() => {
    void refreshBackend();
  });

  onDestroy(() => {
    destroyed = true;
    stopPolling();
    nextRunTicker.stop();
  });
</script>

<svelte:document onvisibilitychange={handleVisibilityChange} />

<svelte:head>
  <title>ComicForge — Operational Dashboard</title>
  <meta
    name="description"
    content="ComicForge is a self-hosted toolkit for managing digital comic libraries."
  />
</svelte:head>

<div class="dashboard">
  <section class="status-banner surface" aria-labelledby="status-title">
    <div class="card-heading">
      <div>
        <p class="eyebrow">SYSTEM STATUS</p>
        <h2 id="status-title">
          {#if connectionState === 'checking'}
            Checking backend connection…
          {:else if connectionState === 'connected' && backend}
            Connected · {backend.name} {backend.version}
          {:else if connectionState === 'degraded' && backend}
            Connected (attention needed) · {backend.name} {backend.version}
          {:else if connectionState === 'not_ready'}
            Backend not ready
          {:else}
            Backend unavailable
          {/if}
        </h2>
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

    <div class="status-meta" aria-live="polite">
      {#if connectionState === 'degraded' && backend}
        <p class="status-warning">
          {#if backend.scheduler === 'disabled'}
            Scheduler is currently disabled. Open Settings to finish setup or
            review Operations for held items.
          {:else}
            {#if dashboard && deliveryCounts.review > 0}
              {deliveryCounts.review} external deliveries await review.
            {/if}
            {#if dashboard && deliveryCounts.failed > 0}
              {deliveryCounts.failed} external deliveries failed.
            {/if}
            {#if dashboard?.retention?.last_run?.status === 'review' || dashboard?.retention?.last_run?.status === 'skipped'}
              The last retention cycle was marked {dashboard.retention.last_run
                .status}.
            {/if}
            {#if !dashboard}
              Sign in to see which items need attention.
            {:else if !deliveryCounts.review && !deliveryCounts.failed && !['review', 'skipped'].includes(dashboard.retention?.last_run?.status ?? '')}
              Readiness reported a warning. Refresh status or check Diagnostics.
            {/if}
          {/if}
        </p>
      {:else if connectionState === 'not_ready'}
        <p class="status-warning">
          {#if failedReadiness}
            Readiness reported storage: {failedReadiness.storage}, scheduler:
            {failedReadiness.scheduler}, cycle: {failedReadiness.cycleStatus}.
            You can still sign in below.
          {:else}
            The backend responded with a readiness failure. Check diagnostics
            below or container logs.
          {/if}
        </p>
      {:else if connectionState === 'unavailable'}
        <p class="status-detail">
          Could not reach the backend. Check that the container is running, then
          retry.
        </p>
      {/if}
    </div>

    <div class="card-actions">
      <button
        class="action-button"
        disabled={busy}
        onclick={() => {
          void refreshBackend();
          if (dashboard) void refreshDashboard();
        }}
      >
        Refresh status
      </button>
      <a class="action-link" href={resolve('/operations')}>Diagnostics</a>
      <a class="action-link" href={resolve('/settings')}>Settings</a>
      {#if dashboard}
        <button class="action-button" onclick={lock}>Sign out</button>
      {/if}
    </div>
  </section>

  {#if !dashboard}
    <section class="panel surface" aria-label="Administrator sign-in">
      <img
        class="signin-banner"
        src={suiteBanner}
        alt="ComicForge"
        width="1280"
        height="360"
      />
      <AdminSignIn
        onSignedIn={() => {
          signedIn = true;
          void refreshDashboard();
        }}
      />
      {#if notice}
        <p class="notice" role="status">{notice}</p>
      {/if}
    </section>
  {:else}
    {#if notice}
      <p class="notice" role="status">{notice}</p>
    {/if}

    {#if dashboard.disabled_reasons && dashboard.disabled_reasons.length > 0}
      <section
        class="panel warning-panel surface"
        aria-label="Processing disabled"
      >
        <h2>Automated processing is disabled</h2>
        <ul>
          {#each dashboard.disabled_reasons as reason (reason)}
            <li>{reason}</li>
          {/each}
        </ul>
        <a class="action-link" href={resolve('/settings')}>
          Configure in Settings
        </a>
      </section>
    {/if}

    <div class="grid overview">
      <section class="panel surface" aria-labelledby="scheduler-heading">
        <div class="panel-header">
          <div>
            <p class="eyebrow">SCHEDULER &amp; CYCLES</p>
            <h2 id="scheduler-heading">
              Cycle: {dashboard.lifecycle.last_status}
            </h2>
          </div>
          <button
            class="primary-button"
            disabled={busy}
            onclick={triggerReconcile}
          >
            Run cycle now
          </button>
        </div>

        <dl class="metrics">
          <div>
            <dt>Scheduler</dt>
            <dd>{dashboard.lifecycle.running ? 'Running' : 'Stopped'}</dd>
          </div>
          <div>
            <dt>Mode</dt>
            <dd>{dashboard.mode}</dd>
          </div>
          <div>
            <dt>Next run</dt>
            <dd>{nextRunLabel}</dd>
          </div>
          <div>
            <dt>Last success</dt>
            <dd>{formatTimestamp(dashboard.lifecycle.last_success_at)}</dd>
          </div>
          <div>
            <dt>Last failed</dt>
            <dd>
              {formatTimestamp(dashboard.lifecycle.last_failed_at ?? null)}
            </dd>
          </div>
        </dl>

        {#if dashboard.lifecycle.cycle_progress && dashboard.lifecycle.cycle_progress.phase !== 'idle'}
          <div class="progress-box">
            {#if dashboard.lifecycle.cycle_progress.phase === 'archive_planning' && dashboard.lifecycle.cycle_progress.volumes_total > 0 && dashboard.lifecycle.cycle_progress.volumes_processed <= dashboard.lifecycle.cycle_progress.volumes_total}
              <progress
                aria-label="Archive planning progress"
                value={dashboard.lifecycle.cycle_progress.volumes_processed}
                max={dashboard.lifecycle.cycle_progress.volumes_total}
              ></progress>
            {/if}
            <p class="progress-line">
              {formatCyclePhase(dashboard.lifecycle.cycle_progress.phase)}:
              <strong>
                {dashboard.lifecycle.cycle_progress.volumes_processed}
                {#if dashboard.lifecycle.cycle_progress.volumes_total > 0}
                  / {dashboard.lifecycle.cycle_progress.volumes_total}
                {/if}
              </strong>
              volumes complete ·
              {dashboard.lifecycle.cycle_progress.batches_processed}
              {dashboard.lifecycle.cycle_progress.batches_processed === 1
                ? 'batch'
                : 'batches'}
            </p>
            {#if archiveActivity}
              <p class="progress-subline">
                {#if archiveActivity.inspectedLabel}
                  <strong>{archiveActivity.inspectedLabel}</strong>
                {/if}
                {#if archiveActivity.inspectedLabel && archiveActivity.lastActivityLabel}
                  ·
                {/if}
                {#if archiveActivity.lastActivityLabel}
                  <span>{archiveActivity.lastActivityLabel}</span>
                {/if}
              </p>
            {/if}
          </div>
        {/if}

        {#if dashboard.lifecycle.last_failed_error || dashboard.lifecycle.last_error}
          <p class="error-box" role="alert">
            A cycle reported a failure.
            <!-- eslint-disable-next-line svelte/no-navigation-without-resolve -- fragment appended to resolved route -->
            <a href={resolve('/operations') + '#runtime-title'}>
              View runtime details
            </a>
          </p>
        {/if}
      </section>

      <section class="panel surface" aria-labelledby="queue-heading">
        <p class="eyebrow">QUEUE &amp; DELIVERIES</p>
        <h2 id="queue-heading">Work queue</h2>
        <dl class="metrics queue-metrics">
          <div>
            <dt>Queued</dt>
            <dd>{dashboard.queue_counts.queued ?? 0}</dd>
          </div>
          <div>
            <dt>Running</dt>
            <dd>{dashboard.queue_counts.running ?? 0}</dd>
          </div>
          <div
            class={{
              'needs-attention': (dashboard.queue_counts.review ?? 0) > 0,
            }}
          >
            <dt>Review</dt>
            <dd>{dashboard.queue_counts.review ?? 0}</dd>
          </div>
          <div
            class={{
              'needs-attention': (dashboard.queue_counts.failed ?? 0) > 0,
            }}
          >
            <dt>Failed</dt>
            <dd>{dashboard.queue_counts.failed ?? 0}</dd>
          </div>
          <div>
            <dt>Completed</dt>
            <dd>{dashboard.queue_counts.completed ?? 0}</dd>
          </div>
          <div>
            <dt>Pending deliveries</dt>
            <dd>{deliveryCounts.pending}</dd>
          </div>
          <div class={{ 'needs-attention': deliveryCounts.review > 0 }}>
            <dt>Deliveries in review</dt>
            <dd>{deliveryCounts.review}</dd>
          </div>
          <div class={{ 'needs-attention': deliveryCounts.failed > 0 }}>
            <dt>Failed deliveries</dt>
            <dd>{deliveryCounts.failed}</dd>
          </div>
        </dl>
        <div class="card-actions">
          <!-- eslint-disable-next-line svelte/no-navigation-without-resolve -- fragment appended to resolved route -->
          <a class="action-link" href={resolve('/operations') + '#jobs-title'}>
            Inspect jobs &amp; review queue
          </a>
        </div>
      </section>
    </div>

    <section class="panel surface" aria-labelledby="retention-summary">
      <div class="panel-header">
        <div>
          <h2 id="retention-summary">Retention</h2>
          <p class="muted">
            {dashboard.retention_mode === 'off'
              ? 'Off'
              : dashboard.retention_mode === 'preview'
                ? 'Preview only'
                : 'Cleanup enabled'}
            {#if dashboard.retention_mode !== 'off' && nextRetention}
              · {retentionCountdown(nextRetention.due_at)}{/if}
          </p>
        </div>
        <!-- eslint-disable-next-line svelte/no-navigation-without-resolve -- fragment appended to resolved route -->
        <a class="action-link" href={resolve('/operations') + '#ret-title'}>
          View cleanup queue
        </a>
      </div>
      {#if dashboard.retention_mode !== 'off' && nextRetention}
        <p class="muted">
          Earliest recorded eligibility: {formatTimestamp(nextRetention.due_at)}
        </p>
      {/if}
    </section>

    <section class="panel surface" aria-labelledby="activity-heading">
      <div class="panel-header">
        <div>
          <h2 id="activity-heading">Recent jobs</h2>
        </div>
        <a class="action-link" href={resolve('/operations')}>
          View details in Diagnostics
        </a>
      </div>
      {#if latestJobs.length === 0}
        <p class="status-detail">No jobs recorded yet.</p>
      {:else}
        <ul class="activity-list">
          {#each latestJobs as job (job.id)}
            <li>
              <span class="activity-title">{job.title}</span>
              <span class="activity-meta">
                <span
                  class={[
                    'pill',
                    {
                      ok: job.tone === 'ok',
                      warn: job.tone === 'warn',
                      err: job.tone === 'err',
                    },
                  ]}
                >
                  {job.outcome}
                </span>
                {#if job.relativeTime}
                  <time
                    class="muted activity-time"
                    title={job.timestampTitle ?? undefined}
                  >
                    {job.relativeTime}
                  </time>
                {/if}
              </span>
            </li>
          {/each}
        </ul>
      {/if}
    </section>

    <div class="grid">
      <section class="panel surface" aria-labelledby="integrations-heading">
        <h2 id="integrations-heading">Integrations</h2>
        <div class="badge-list">
          {#if dashboard.integrations}
            {#each ['kapowarr', 'kavita', 'discord'] as const as svc (svc)}
              <div class="integration-row">
                <strong>{svc}</strong>
                <span class="pill">
                  {dashboard.integrations[svc].configured
                    ? 'Configured'
                    : 'Not configured'}
                </span>
                <span
                  class={[
                    'pill',
                    {
                      ok: dashboard.integrations[svc].verified,
                      warn:
                        !dashboard.integrations[svc].verified &&
                        dashboard.integrations[svc].configured,
                    },
                  ]}
                >
                  {dashboard.integrations[svc].identity_status === 'mismatch'
                    ? 'Identity mismatch'
                    : dashboard.integrations[svc].verified
                      ? 'Verified'
                      : 'Unverified'}
                </span>
              </div>
            {/each}
          {/if}
          <div class="integration-row">
            <strong>webhook</strong>
            <span class="pill">
              {dashboard.lifecycle.webhook_verified
                ? 'Verified'
                : 'Polling fallback'}
            </span>
            {#if dashboard.lifecycle.webhook_last_received}
              <span class="muted">
                Last: {formatTimestamp(
                  dashboard.lifecycle.webhook_last_received,
                )}
              </span>
            {/if}
          </div>
        </div>
      </section>

      <section class="panel surface" aria-labelledby="modules-heading">
        <h2 id="modules-heading">Modules</h2>
        {#if dashboard.modules}
          <div class="badge-list">
            {#each Object.entries(dashboard.modules).filter(([, info]) => info.implemented) as [name, mod] (name)}
              <div class="integration-row">
                {#if moduleBrand[name]}<img
                    class="module-icon"
                    width="32"
                    height="32"
                    src={moduleBrand[name].icon}
                    alt=""
                  />{/if}
                <strong>{moduleBrand[name]?.label ?? name}</strong>
                <span class={['pill', { ok: mod.enabled && mod.implemented }]}>
                  {mod.status}
                </span>
              </div>
            {/each}
          </div>
        {/if}
      </section>
    </div>
  {/if}
</div>

<style>
  .eyebrow {
    color: #b6b8cb;
    font-size: 0.7rem;
    font-weight: 700;
    letter-spacing: 0.14em;
  }
  .signin-banner {
    display: block;
    width: min(100%, 36rem);
    height: auto;
    margin-bottom: 1rem;
  }

  .module-icon {
    width: 2rem;
    height: 2rem;
  }

  .dashboard {
    display: flex;
    flex-direction: column;
    gap: 1.25rem;
  }

  .warning-panel {
    border-color: rgb(255 212 119 / 45%);
    background: rgb(255 212 119 / 8%);
  }

  .card-heading,
  .panel-header {
    display: flex;
    align-items: flex-start;
    justify-content: space-between;
    gap: 1rem;
  }

  .eyebrow {
    margin: 0 0 0.4rem;
  }

  #status-title {
    margin: 0;
    font-size: 1.35rem;
    letter-spacing: -0.02em;
  }

  h2 {
    margin: 0;
    font-size: 1.1rem;
    letter-spacing: -0.015em;
  }

  .status-indicator {
    width: 0.75rem;
    height: 0.75rem;
    margin-top: 0.3rem;
    border-radius: 50%;
    background: #ffd477;
  }

  .status-indicator.connected {
    background: #76d9a5;
  }

  .status-indicator.degraded {
    background: #ffd477;
  }

  .status-indicator.unavailable {
    background: #ff887b;
  }

  .status-detail,
  .muted {
    color: #b6b8cb;
    font-size: 0.9rem;
    line-height: 1.55;
  }

  .status-warning,
  .progress-box {
    margin: 0.75rem 0 0;
    padding: 0.65rem 0.85rem;
    border: 1px solid rgb(255 212 119 / 35%);
    border-radius: 0.55rem;
    background: rgb(255 212 119 / 8%);
    color: #ffe3a3;
    font-size: 0.88rem;
  }

  .progress-line {
    margin: 0;
  }

  .progress-subline {
    margin: 0.3rem 0 0;
    color: #f3d796;
    font-size: 0.84rem;
  }

  .error-box {
    margin: 0.75rem 0 0;
    padding: 0.65rem 0.85rem;
    border: 1px solid rgb(255 136 123 / 45%);
    border-radius: 0.55rem;
    background: rgb(255 136 123 / 10%);
    color: #ffc2bb;
    font-size: 0.88rem;
  }

  .error-box a {
    color: inherit;
  }

  .notice {
    margin: 0.75rem 0 0;
    color: #ffd477;
    font-size: 0.9rem;
  }

  .card-actions {
    display: flex;
    flex-wrap: wrap;
    gap: 0.6rem;
    margin-top: 0.9rem;
  }

  .action-link,
  .action-button,
  .primary-button {
    padding: 0.55rem 0.9rem;
    border: 1px solid #555978;
    border-radius: 0.5rem;
    background: #292d49;
    color: #f7f3eb;
    cursor: pointer;
    font-size: 0.9rem;
    font-weight: 600;
    text-decoration: none;
  }

  .primary-button {
    border-color: #ffd477;
    background: #ffd477;
    color: #101222;
  }

  .grid {
    display: grid;
    gap: 1.25rem;
    grid-template-columns: repeat(auto-fit, minmax(min(100%, 24rem), 1fr));
  }

  .metrics {
    display: grid;
    gap: 0.8rem;
    grid-template-columns: repeat(auto-fit, minmax(min(100%, 8.5rem), 1fr));
    margin: 1rem 0 0;
  }

  .metrics dt {
    color: #9da0b7;
    font-size: 0.75rem;
    text-transform: uppercase;
  }

  .metrics dd {
    margin: 0.2rem 0 0;
    font-size: 0.95rem;
    font-weight: 650;
  }

  .badge-list {
    display: flex;
    flex-direction: column;
    gap: 0.6rem;
    margin-top: 0.85rem;
  }

  .integration-row {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.5rem;
    text-transform: capitalize;
  }

  .pill {
    padding: 0.18rem 0.55rem;
    border: 1px solid #4d5170;
    border-radius: 999px;
    background: #1c2038;
    color: #d3d4df;
    font-size: 0.78rem;
  }

  .pill.ok {
    border-color: rgb(118 217 165 / 50%);
    color: #76d9a5;
  }

  .pill.warn {
    border-color: rgb(255 212 119 / 50%);
    color: #ffd477;
  }

  .pill.err {
    border-color: rgb(255 136 123 / 50%);
    color: #ff887b;
  }

  .activity-list {
    display: flex;
    flex-direction: column;
    gap: 0.65rem;
    padding: 0;
    margin: 0.85rem 0 0;
    list-style: none;
  }

  .activity-list li {
    display: grid;
    grid-template-columns: minmax(0, 1fr) auto;
    align-items: start;
    column-gap: 0.85rem;
    row-gap: 0.2rem;
    padding-top: 0.65rem;
    border-top: 1px solid rgb(255 255 255 / 7%);
    font-size: 0.88rem;
  }

  .activity-list li:first-child {
    padding-top: 0;
    border-top: 0;
  }

  .activity-title {
    min-width: 0;
    font-weight: 600;
    line-height: 1.4;
    overflow-wrap: anywhere;
  }

  .activity-meta {
    display: flex;
    flex-direction: column;
    align-items: flex-end;
    gap: 0.2rem;
    flex-shrink: 0;
    text-align: right;
    white-space: nowrap;
  }

  .status-banner {
    background: linear-gradient(115deg, #24243b, #191c31 72%);
  }

  .panel-header {
    flex-wrap: wrap;
  }

  .queue-metrics > div {
    padding: 0.55rem 0.65rem;
    border-radius: 0.55rem;
    background: #14172a;
  }

  .queue-metrics dd {
    font-size: 1.2rem;
    font-variant-numeric: tabular-nums;
  }

  .queue-metrics .needs-attention {
    background: rgb(255 212 119 / 10%);
  }

  .needs-attention :is(dt, dd) {
    color: #ffd477;
  }

  .progress-box progress {
    display: block;
    width: 100%;
    height: 0.55rem;
    margin-bottom: 0.6rem;
    accent-color: #ffd477;
  }

  @media (min-width: 58rem) {
    .overview {
      grid-template-columns: minmax(0, 1.25fr) minmax(0, 1fr);
    }
  }

  @media (max-width: 34rem) {
    .activity-list li {
      grid-template-columns: minmax(0, 1fr);
    }

    .activity-meta {
      align-items: center;
      flex-flow: row wrap;
      gap: 0.5rem;
      white-space: normal;
    }
  }

  .activity-time {
    font-size: 0.78rem;
    line-height: 1.2;
  }
</style>
