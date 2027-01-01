<script lang="ts">
  import AdminSignIn from '../lib/AdminSignIn.svelte';
  import { accountRequest } from '../lib/session';

  import { resolve } from '$app/paths';
  import { onDestroy, onMount } from 'svelte';
  import suiteBanner from '../../../assets/branding/banner.svg';
  import { modules, moduleStatus, workspaceModules } from '../lib/workspace';
  import { sessionOptimizeRequest, type OptimizeBatch } from '../lib/optimize';
  let batches = $state<OptimizeBatch[] | null>(null);
  let lastBatchRefresh = 0;
  const activeBatches = $derived(
    batches?.filter((batch) => ['running', 'queued'].includes(batch.status)) ??
      [],
  );
  const currentBatch = $derived(
    activeBatches.find((batch) => batch.status === 'running') ??
      activeBatches[0],
  );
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
        const lifecycle =
          await opsRequest<DashboardData['lifecycle']>('/runtime');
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
      workspaceModules.set(dash.modules ?? null);
      if (
        !document.hidden &&
        dash.modules?.forgeoptimize?.enabled &&
        Date.now() - lastBatchRefresh >= 30_000
      ) {
        lastBatchRefresh = Date.now();
        void sessionOptimizeRequest<{ batches: OptimizeBatch[] }>(
          '/batches',
        ).then(
          (result) => {
            if (
              !destroyed &&
              reqGen === getAuthGeneration() &&
              signedIn &&
              dashboard?.modules?.forgeoptimize?.enabled
            )
              batches = result.batches;
          },
          () => {
            if (!destroyed && reqGen === getAuthGeneration()) batches = null;
          },
        );
      } else if (!dash.modules?.forgeoptimize?.enabled) {
        batches = null;
        lastBatchRefresh = 0;
      }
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
        workspaceModules.set(null);
        batches = null;
        notice = 'Your session expired. Sign in again.';
        return;
      }
      if (!silent) {
        dashboard = null;
        workspaceModules.set(null);
        batches = null;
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
    workspaceModules.set(null);
    batches = null;
    lastBatchRefresh = 0;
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
  <div class="overview-heading">
    <p class="muted">Library health, automation and actions in one workspace</p>
    {#if dashboard}
      <div class="card-actions top-actions">
        <!-- eslint-disable svelte/no-navigation-without-resolve -- fragment appended to resolved route -->
        <a class="action-link" href={resolve('/operations') + '#jobs-title'}>
          Search jobs
        </a>
        <!-- eslint-enable svelte/no-navigation-without-resolve -->
        <button
          class="action-button"
          disabled={busy}
          onclick={triggerReconcile}
        >
          Run cycle now
        </button>
      </div>
    {/if}
  </div>
  <section
    class={[
      'status-banner surface',
      { 'compact-status': dashboard && connectionState === 'connected' },
    ]}
    aria-labelledby="status-title"
  >
    <div class="card-heading">
      <div>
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

    <div class="summary-grid">
      <section class="surface summary-card">
        <span>Completed jobs</span><strong>
          {(dashboard.queue_counts.completed ?? 0).toLocaleString()}
        </strong>
      </section>
      <section class="surface summary-card">
        <span>Needs review</span><strong class="warn-text">
          {(dashboard.queue_counts.review ?? 0).toLocaleString()}
        </strong>
      </section>
      <section class="surface summary-card">
        <span>Active optimizations</span><strong class="accent">
          {dashboard.modules?.forgeoptimize?.enabled
            ? batches
              ? activeBatches.length
              : '—'
            : 'Off'}
        </strong>
      </section>
      <section class="surface summary-card">
        <span>Kavita connection</span><strong
          class={{
            'ok-text':
              dashboard.integrations?.kavita.verified &&
              dashboard.integrations?.kavita.identity_status !== 'mismatch',
          }}
        >
          {dashboard.integrations?.kavita.identity_status === 'mismatch'
            ? 'Mismatch'
            : dashboard.integrations?.kavita.verified
              ? 'Verified'
              : dashboard.integrations?.kavita.configured
                ? 'Unverified'
                : 'Not configured'}
        </strong>
      </section>
    </div>
    <div class="overview-main">
      <section class="surface optimize-overview">
        <div class="panel-header">
          <h2>ForgeOptimize</h2>
          <span class="observer-chip">
            {dashboard.modules?.forgeoptimize?.enabled
              ? dashboard.modules.forgeoptimize.status === 'observer_active'
                ? 'Observer mode: on'
                : 'Observer mode: off'
              : 'Module disabled'}
          </span>
        </div>
        <p class="muted">
          Optimize your library with a reviewed selection and explicit write
          approval.
        </p>
        {#if dashboard.modules?.forgeoptimize?.enabled}
          <div class="workflow-steps">
            <span>1 Select library</span>
            <span> 2 Review detected changes </span>
            <span>3 Apply safe fixes</span>
          </div>
          <div class="card-actions">
            <a class="primary-button" href={resolve('/settings/forgeoptimize')}>
              Review recommendations
            </a>
            <!-- eslint-disable svelte/no-navigation-without-resolve -- fragment appended to resolved route -->
            <a
              class="action-link"
              href={resolve('/settings/forgeoptimize') + '?section=observer'}
            >
              Observer settings
            </a>
            <!-- eslint-enable svelte/no-navigation-without-resolve -->
          </div>
          {#if currentBatch}
            <p class="muted">
              Current batch: {currentBatch.completed_items} / {currentBatch.eligible_items}
              completed
            </p>
            <progress
              aria-label="Optimization batch progress"
              value={currentBatch.completed_items}
              max={Math.max(1, currentBatch.eligible_items)}
            ></progress>
          {:else}
            <p class="muted">
              {batches
                ? 'No active optimization batch.'
                : 'Optimization progress unavailable.'}
            </p>
          {/if}
        {:else}
          <!-- eslint-disable svelte/no-navigation-without-resolve -- fragment appended to resolved route -->
          <a
            class="action-link"
            href={resolve('/settings') + '?section=modules'}
          >
            Manage modules
          </a>
          <!-- eslint-enable svelte/no-navigation-without-resolve -->
        {/if}
      </section>
      <section class="panel surface" aria-labelledby="activity-heading">
        <div class="panel-header">
          <div>
            <h2 id="activity-heading">Recent activity</h2>
          </div>
          <a class="action-link" href={resolve('/operations')}> All jobs </a>
        </div>
        {#if latestJobs.length === 0}
          <p class="status-detail">No jobs recorded yet.</p>
        {:else}
          <ul class="activity-list">
            {#each latestJobs.slice(0, 4) as job (job.id)}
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
    </div>
    <section class="surface module-catalog" aria-labelledby="catalog-title">
      <div class="panel-header">
        <h2 id="catalog-title">Module catalog</h2>
        <!-- eslint-disable svelte/no-navigation-without-resolve -- fragment appended to resolved route -->
        <a class="muted" href={resolve('/settings') + '?section=modules'}>
          Manage module settings
        </a>
        <!-- eslint-enable svelte/no-navigation-without-resolve -->
      </div>
      <div class="catalog-grid">
        {#each modules as module (module.id)}
          <!-- eslint-disable svelte/no-navigation-without-resolve -- fragment appended to resolved route -->
          <a
            class="catalog-card"
            href={module.id === 'forgeoptimize' &&
            moduleStatus(module.id, dashboard.modules ?? null) === 'Enabled'
              ? resolve('/settings/forgeoptimize') + '?section=observer'
              : resolve('/settings') +
                '?section=' +
                (moduleStatus(module.id, dashboard.modules ?? null) ===
                  'Enabled' || module.id === 'forgecore'
                  ? module.section
                  : 'modules')}
          >
            <img src={module.icon} width="46" height="46" alt="" />
            <span>
              <strong>{module.label}</strong><small
                class={{
                  'ok-text':
                    moduleStatus(module.id, dashboard.modules ?? null) ===
                    'Enabled',
                }}
              >
                {module.description} · {moduleStatus(
                  module.id,
                  dashboard.modules ?? null,
                )}
              </small>
            </span>
          </a>
          <!-- eslint-enable svelte/no-navigation-without-resolve -->
        {/each}
      </div>
    </section>
    <div class="grid overview">
      <section class="panel surface" aria-labelledby="scheduler-heading">
        <div class="panel-header">
          <div>
            <p class="eyebrow">SCHEDULER &amp; CYCLES</p>
            <h2 id="scheduler-heading">
              Cycle: {dashboard.lifecycle.last_status}
            </h2>
          </div>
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
            <!-- eslint-disable svelte/no-navigation-without-resolve -- fragment appended to resolved route -->
            <a href={resolve('/operations') + '#runtime-title'}>
              View runtime details
            </a>
            <!-- eslint-enable svelte/no-navigation-without-resolve -->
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
          <!-- eslint-disable svelte/no-navigation-without-resolve -- fragment appended to resolved route -->
          <a class="action-link" href={resolve('/operations') + '#jobs-title'}>
            Inspect jobs &amp; review queue
          </a>
          <!-- eslint-enable svelte/no-navigation-without-resolve -->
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
        <!-- eslint-disable svelte/no-navigation-without-resolve -- fragment appended to resolved route -->
        <a class="action-link" href={resolve('/operations') + '#ret-title'}>
          View cleanup queue
        </a>
        <!-- eslint-enable svelte/no-navigation-without-resolve -->
      </div>
      {#if dashboard.retention_mode !== 'off' && nextRetention}
        <p class="muted">
          Earliest recorded eligibility: {formatTimestamp(nextRetention.due_at)}
        </p>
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
    </div>
  {/if}
</div>

<style>
  .eyebrow {
    color: #9db0c7;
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
    color: #9db0c7;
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
    border: 1px solid #2a3950;
    border-radius: 0.5rem;
    background: #223650;
    color: #f0f5ff;
    cursor: pointer;
    font-size: 0.9rem;
    font-weight: 600;
    text-decoration: none;
  }

  .primary-button {
    border-color: #b39aff;
    background: #b39aff;
    color: #0a101b;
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
    background: #223650;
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
    background: #172338;
  }
  .compact-status {
    order: 10;
  }
  .overview-heading {
    display: flex;
    justify-content: space-between;
    align-items: center;
    flex-wrap: wrap;
    gap: 0.5rem;
  }
  .overview-heading p,
  .top-actions {
    margin: 0;
  }
  .summary-grid {
    display: grid;
    grid-template-columns: repeat(4, minmax(0, 1fr));
    gap: 1rem;
  }
  .summary-card {
    display: grid;
    align-content: center;
    gap: 0.65rem;
    min-height: 7rem;
  }
  .summary-card span {
    font-size: 0.78rem;
    color: #9db0c7;
  }
  .summary-card strong {
    font-size: clamp(1.2rem, 2vw, 1.65rem);
    overflow-wrap: anywhere;
  }
  .warn-text {
    color: #f6b85c;
  }
  .accent {
    color: #b39aff;
  }
  .ok-text {
    color: #a6ff00 !important;
  }
  .overview-main {
    display: grid;
    grid-template-columns: minmax(0, 2.7fr) minmax(0, 1fr);
    gap: 1rem;
  }
  .observer-chip {
    padding: 0.4rem 0.65rem;
    border-radius: 0.5rem;
    font-size: 0.75rem;
    background: #223650;
  }
  .workflow-steps {
    display: grid;
    grid-template-columns: repeat(3, minmax(0, 1fr));
    gap: 0.75rem;
    margin: 1.25rem 0;
  }
  .workflow-steps span,
  .catalog-card {
    background: #223650;
    border-radius: 0.55rem;
    color: #f0f5ff;
    text-decoration: none;
    padding: 0.8rem;
  }
  .workflow-steps span {
    min-height: 4rem;
    display: flex;
    align-items: center;
    font-size: 0.85rem;
    font-weight: 600;
  }
  .optimize-overview progress {
    width: 100%;
    height: 0.5rem;
    accent-color: #b39aff;
  }
  .catalog-grid {
    display: grid;
    grid-template-columns: repeat(3, minmax(0, 1fr));
    gap: 0.75rem;
    margin-top: 1rem;
  }
  .catalog-card {
    display: flex;
    align-items: center;
    gap: 0.75rem;
  }
  .catalog-card img {
    flex: none;
    object-fit: contain;
  }
  .catalog-card span {
    min-width: 0;
    display: grid;
    gap: 0.25rem;
  }
  .catalog-card small {
    color: #9db0c7;
    font-size: 0.75rem;
  }
  .catalog-card:hover {
    background: #2a3950;
  }
  @media (max-width: 1100px) {
    .overview-main {
      grid-template-columns: 1fr;
    }
    .catalog-grid {
      grid-template-columns: repeat(2, minmax(0, 1fr));
    }
  }
  @media (max-width: 760px) {
    .summary-grid {
      grid-template-columns: repeat(2, minmax(0, 1fr));
    }
    .workflow-steps,
    .catalog-grid {
      grid-template-columns: 1fr;
    }
  }

  .panel-header {
    flex-wrap: wrap;
  }

  .queue-metrics > div {
    padding: 0.55rem 0.65rem;
    border-radius: 0.55rem;
    background: #101a2a;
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
    accent-color: #b39aff;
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
