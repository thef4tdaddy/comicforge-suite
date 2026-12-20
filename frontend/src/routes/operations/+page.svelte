<script lang="ts">
  import { resolve } from '$app/paths';
  import { onDestroy, onMount } from 'svelte';
  import {
    clearAdminToken,
    dashboardPollIntervalMs,
    getAdminToken,
    getAuthGeneration,
    setAdminToken,
  } from '../../lib/auth';
  import {
    formatTimestamp,
    opsRequest,
    type DashboardData,
    type OpsDelivery,
    type OpsJob,
    type RetentionReport,
  } from '../../lib/ops';

  let token = $state(getAdminToken());
  let dashboard = $state<DashboardData | null>(null);
  let jobs = $state<OpsJob[]>([]);
  let deliveries = $state<OpsDelivery[]>([]);
  let selectedDeliveries = $state<string[]>([]);
  const dismissible = $derived(
    deliveries.filter(
      (delivery) =>
        delivery.dismissed_at == null &&
        (delivery.state === 'failed' || delivery.state === 'review'),
    ),
  );
  const selectedDismissible = $derived(
    dismissible
      .filter((delivery) => selectedDeliveries.includes(delivery.id))
      .map((delivery) => delivery.id),
  );

  async function dismissSelected() {
    if (!selectedDismissible.length || busy) return;
    busy = true;
    try {
      const result = await opsRequest<{ dismissed: number }>(
        token,
        '/deliveries/dismiss',
        'POST',
        fetch,
        selectedDismissible,
      );
      selectedDeliveries = [];
      await fetchOperations(true);
      notice = result.dismissed
        ? `Dismissed ${result.dismissed} delivery requests.`
        : 'No selected delivery requests are still eligible for dismissal.';
    } catch {
      notice = 'Could not dismiss selected deliveries.';
    } finally {
      busy = false;
    }
  }
  let retention = $state<RetentionReport | null>(null);
  let reportJson = $state('');
  let filterLibrary = $state('');
  let filterStatus = $state('');
  let search = $state('');
  let busy = $state(false);
  let notice = $state('');
  let pendingRollbackId = $state<string | null>(null);
  let pollTimer: ReturnType<typeof setTimeout> | null = null;
  let destroyed = false;

  function stopPolling() {
    if (pollTimer !== null) {
      clearTimeout(pollTimer);
      pollTimer = null;
    }
  }

  function schedulePoll() {
    stopPolling();
    if (destroyed || !token || !dashboard) return;
    const delay = dashboardPollIntervalMs(dashboard.lifecycle.last_status);
    pollTimer = setTimeout(() => {
      void fetchOperations(true);
    }, delay);
  }

  const monitorPaths = [
    {
      label: 'Readiness & scheduler (recommended for Uptime Kuma)',
      path: '/api/health/ready',
    },
    {
      label: 'Process liveness (Docker HEALTHCHECK)',
      path: '/api/health/live',
    },
    { label: 'Legacy health summary', path: '/api/health' },
  ];

  async function copyMonitorUrl(path: string) {
    const full =
      typeof window !== 'undefined' ? window.location.origin + path : path;
    try {
      await navigator.clipboard.writeText(full);
      notice = `Copied ${path} monitor URL.`;
    } catch {
      notice = `Monitor URL: ${full}`;
    }
  }

  async function fetchOperations(silent = false) {
    const reqToken = token.trim();
    if (!reqToken) return;
    const reqGen = getAuthGeneration();
    if (!silent) {
      busy = true;
      notice = '';
    }
    try {
      const parts: string[] = [];
      if (filterLibrary)
        parts.push('library_id=' + encodeURIComponent(filterLibrary));
      if (filterStatus)
        parts.push('status=' + encodeURIComponent(filterStatus));
      if (search.trim())
        parts.push('search=' + encodeURIComponent(search.trim()));
      const query = parts.length ? `?${parts.join('&')}` : '';

      const [dash, jobRes, delRes, retRes] = await Promise.all([
        opsRequest<DashboardData>(reqToken, '/dashboard'),
        opsRequest<{ jobs: OpsJob[] }>(reqToken, '/jobs' + query),
        opsRequest<{ deliveries: OpsDelivery[] }>(reqToken, '/deliveries'),
        opsRequest<RetentionReport>(reqToken, '/retention'),
      ]);
      if (
        destroyed ||
        reqGen !== getAuthGeneration() ||
        token.trim() !== reqToken
      ) {
        return;
      }
      if (!setAdminToken(reqToken, reqGen)) {
        return;
      }
      dashboard = dash;
      jobs = jobRes.jobs;
      deliveries = delRes.deliveries;
      retention = retRes;
      schedulePoll();
    } catch {
      if (
        destroyed ||
        reqGen !== getAuthGeneration() ||
        token.trim() !== reqToken
      ) {
        return;
      }
      if (!silent) {
        dashboard = null;
        notice =
          'Could not unlock operations. Check the local admin token and backend.';
      } else {
        schedulePoll();
      }
    } finally {
      if (!silent && !destroyed) {
        busy = false;
      }
    }
  }

  async function refreshAll() {
    await fetchOperations(false);
  }

  onMount(() => {
    if (token) {
      void refreshAll();
    }
  });

  onDestroy(() => {
    destroyed = true;
    stopPolling();
  });

  async function triggerReconcile() {
    busy = true;
    try {
      const res = await opsRequest<{
        accepted: boolean;
        already_pending: boolean;
      }>(token, '/reconcile', 'POST');
      notice = res.already_pending
        ? 'Reconciliation wake was already pending.'
        : 'Reconciliation wake queued.';
      await refreshAll();
    } catch {
      notice = 'Could not request reconciliation.';
    } finally {
      busy = false;
    }
  }

  async function cancelJob(id: string) {
    busy = true;
    try {
      await opsRequest(token, `/jobs/${id}/cancel`, 'POST');
      notice = 'Job cancellation requested.';
      await refreshAll();
    } catch {
      notice = 'Could not cancel job.';
    } finally {
      busy = false;
    }
  }

  async function acknowledgeJob(id: string) {
    busy = true;
    try {
      await opsRequest(token, `/jobs/${id}/acknowledge`, 'POST');
      notice = 'Review item acknowledged (marked failed, not replayed).';
      await refreshAll();
    } catch {
      notice = 'Could not acknowledge review item.';
    } finally {
      busy = false;
    }
  }

  async function retryJob(id: string) {
    busy = true;
    try {
      await opsRequest(token, `/jobs/${id}/retry`, 'POST');
      await fetchOperations(true);
      notice = 'Stale job cleared and fresh reconciliation queued.';
    } catch {
      notice =
        'Job cannot be blindly replayed (uncertain publication or ineligible).';
    } finally {
      busy = false;
    }
  }

  async function confirmRollback(id: string) {
    busy = true;
    try {
      await opsRequest(token, `/jobs/${id}/rollback?confirm=true`, 'POST');
      pendingRollbackId = null;
      await fetchOperations(true);
      notice =
        'Metadata-only rollback queued (restores ComicInfo.xml bytes only, not original archive bytes).';
    } catch {
      notice =
        'Metadata rollback rejected (requires write mode and unchanged settled CBZ).';
    } finally {
      busy = false;
    }
  }

  async function retryDelivery(id: string, rebind = false) {
    busy = true;
    try {
      await opsRequest(
        token,
        `/deliveries/${id}/retry${rebind ? '?rebind=true' : ''}`,
        'POST',
      );
      notice = 'External delivery queued for retry.';
      await refreshAll();
    } catch {
      notice = 'Could not retry external delivery.';
    } finally {
      busy = false;
    }
  }

  async function exportReport() {
    busy = true;
    try {
      const data = await opsRequest<Record<string, unknown>>(token, '/report');
      reportJson = JSON.stringify(data, null, 2);
      notice = 'Operational report exported (sanitized, no credentials).';
    } catch {
      notice = 'Could not export operational report.';
    } finally {
      busy = false;
    }
  }

  function lock() {
    stopPolling();
    clearAdminToken();
    token = '';
    dashboard = null;
    jobs = [];
    deliveries = [];
    selectedDeliveries = [];
    retention = null;
    reportJson = '';
    notice = '';
  }
</script>

<svelte:head><title>Operations · ComicForge</title></svelte:head>

<main>
  <header>
    <nav aria-label="Primary">
      <a href={resolve('/')}>ComicForge</a>
      <a href={resolve('/operations')} aria-current="page">Operations</a>
      <a href={resolve('/settings')}>Settings</a>
    </nav>
    {#if dashboard}
      <div class="actions">
        <button disabled={busy} onclick={refreshAll}>Refresh</button>
        <button onclick={lock}>Lock</button>
      </div>
    {/if}
  </header>

  <h1>Operations &amp; Review Queue</h1>

  {#if !dashboard}
    <section>
      <h2>Unlock operations</h2>
      <p>
        Enter the local administrator token from the state directory. It is kept
        in memory only.
      </p>
      <label>
        Admin token
        <input type="password" bind:value={token} autocomplete="off" />
      </label>
      <button class="primary" disabled={busy || !token} onclick={refreshAll}>
        Unlock
      </button>
    </section>
  {:else}
    <section aria-labelledby="dash-title">
      <div class="row-between">
        <h2 id="dash-title">Runtime dashboard</h2>
        <button class="primary" disabled={busy} onclick={triggerReconcile}>
          Run reconciliation
        </button>
      </div>
      <div class="badges">
        <span class="badge" data-mode={dashboard.mode}>
          Mode: {dashboard.mode.toUpperCase()}
        </span>
        <span class="badge" data-mode={dashboard.retention_mode}>
          Retention: {dashboard.retention_mode.toUpperCase()}
        </span>
        <span
          class="badge"
          data-healthy={dashboard.lifecycle.healthy ? 'yes' : 'no'}
        >
          Health: {dashboard.lifecycle.healthy
            ? 'HEALTHY'
            : dashboard.lifecycle.stale
              ? 'STALE'
              : 'DEGRADED'}
        </span>
        <span class="badge">
          Webhook: {dashboard.lifecycle.webhook_verified
            ? 'Verified'
            : 'Fallback poll'}
        </span>
      </div>
      {#if dashboard.disabled_reasons && dashboard.disabled_reasons.length > 0}
        <div class="callout-warn" role="status">
          <strong>Processing is currently disabled:</strong>
          <ul>
            {#each dashboard.disabled_reasons as reason (reason)}
              <li>{reason}</li>
            {/each}
          </ul>
        </div>
      {/if}
      <dl class="meta-grid">
        <div>
          <dt>Scheduler &amp; progress</dt>
          <dd>
            {dashboard.lifecycle.running ? 'Running' : 'Not started'} · status
            <code>{dashboard.lifecycle.last_status}</code>
            {#if dashboard.lifecycle.cycle_progress}
              · {dashboard.lifecycle.cycle_progress.phase}
              ({dashboard.lifecycle.cycle_progress.volumes_processed}/{dashboard
                .lifecycle.cycle_progress.volumes_total} volumes,
              {dashboard.lifecycle.cycle_progress.batches_processed} batches)
            {/if}
          </dd>
        </div>
        <div>
          <dt>Last successful cycle</dt>
          <dd>{formatTimestamp(dashboard.lifecycle.last_success_at)}</dd>
        </div>
        <div>
          <dt>Last failed cycle</dt>
          <dd>
            {formatTimestamp(dashboard.lifecycle.last_failed_at ?? null)}
            {#if dashboard.lifecycle.last_failed_error || dashboard.lifecycle.last_error}
              · <code>
                {dashboard.lifecycle.last_failed_error ??
                  dashboard.lifecycle.last_error}
              </code>
            {/if}
          </dd>
        </div>
        <div>
          <dt>Next scheduled cycle</dt>
          <dd>
            {formatTimestamp(dashboard.lifecycle.next_cycle_at)}
            {#if dashboard.lifecycle.next_run_seconds != null}
              (in {Math.ceil(dashboard.lifecycle.next_run_seconds)}s)
            {/if}
            {#if dashboard.lifecycle.delay_reason}
              · {dashboard.lifecycle.delay_reason}
            {/if}
          </dd>
        </div>
        <div>
          <dt>Inbound webhook</dt>
          <dd>
            {dashboard.lifecycle.webhook_verified
              ? 'Verified'
              : 'Fallback polling'}
            · last received:
            {formatTimestamp(dashboard.lifecycle.webhook_last_received ?? null)}
          </dd>
        </div>
        <div>
          <dt>Queue totals</dt>
          <dd>
            queued {dashboard.queue_counts.queued ?? 0} · running
            {dashboard.queue_counts.running ?? 0} · completed
            {dashboard.queue_counts.completed ?? 0} · review
            {dashboard.queue_counts.review ?? 0} · failed
            {dashboard.queue_counts.failed ?? 0}
          </dd>
        </div>
      </dl>
      {#if dashboard.integrations}
        <h3>Integrations (configured vs verified)</h3>
        <dl class="meta-grid">
          {#each Object.entries(dashboard.integrations) as [name, info] (name)}
            <div>
              <dt>{name}</dt>
              <dd>
                {info.configured ? 'Configured' : 'Not configured'} ·
                <strong>
                  {info.verified ? 'Verified' : 'Unverified'}
                </strong>
                {#if info.identity_status}
                  · identity: <code>{info.identity_status}</code>
                {/if}
                {#if info.last_tested_at}
                  · tested {formatTimestamp(info.last_tested_at)}
                {/if}
              </dd>
            </div>
          {/each}
        </dl>
      {/if}
      {#if dashboard.modules}
        <h3>Modules</h3>
        <div class="badges">
          {#each Object.entries(dashboard.modules) as [mod, info] (mod)}
            <span class="badge">
              {mod}: {info.status}
            </span>
          {/each}
        </div>
      {/if}
      <dl class="meta-grid">
        <div>
          <dt>Kapowarr deliveries</dt>
          <dd>
            {dashboard.adapters.kapowarr.enabled ? 'Enabled' : 'Disabled'} · eligible
            {dashboard.adapters.kapowarr.eligible}, accepted
            {dashboard.adapters.kapowarr.accepted}, failed
            {dashboard.adapters.kapowarr.failed}
          </dd>
        </div>
        <div>
          <dt>Kavita deliveries</dt>
          <dd>
            {dashboard.adapters.kavita.enabled ? 'Enabled' : 'Disabled'} · eligible
            {dashboard.adapters.kavita.eligible}, accepted
            {dashboard.adapters.kavita.accepted}, failed
            {dashboard.adapters.kavita.failed}
          </dd>
        </div>
      </dl>
      {#if Object.keys(dashboard.per_library_totals).length > 0}
        <h3>Per-library totals</h3>
        <div class="table-wrap">
          <table>
            <thead>
              <tr>
                <th>Library</th>
                <th>Settling</th>
                <th>Unmapped</th>
                <th>Review</th>
                <th>Unchanged</th>
                <th>Proposed</th>
                <th>Written</th>
                <th>Converted</th>
                <th>Failed</th>
              </tr>
            </thead>
            <tbody>
              {#each Object.entries(dashboard.per_library_totals) as [lib, counts] (lib)}
                <tr>
                  <td><code>{lib}</code></td>
                  <td>{counts.settling}</td>
                  <td>{counts.unmapped}</td>
                  <td>{counts.review}</td>
                  <td>{counts.unchanged}</td>
                  <td>{counts.proposed}</td>
                  <td>{counts.written}</td>
                  <td>{counts.converted}</td>
                  <td>{counts.failed}</td>
                </tr>
              {/each}
            </tbody>
          </table>
        </div>
      {/if}
    </section>

    <section aria-labelledby="jobs-title">
      <h2 id="jobs-title">Jobs &amp; review queue</h2>
      <div class="filters">
        <label>
          Library
          <input bind:value={filterLibrary} placeholder="All libraries" />
        </label>
        <label>
          Status
          <select bind:value={filterStatus}>
            <option value="">All</option>
            <option value="review">Review</option>
            <option value="failed">Failed</option>
            <option value="queued">Queued</option>
            <option value="running">Running</option>
            <option value="completed">Completed</option>
            <option value="cancelled">Cancelled</option>
          </select>
        </label>
        <label>
          Search
          <input bind:value={search} placeholder="Filename or job kind" />
        </label>
        <button disabled={busy} onclick={refreshAll}>Apply filters</button>
      </div>
      {#if jobs.length === 0}
        <p>No jobs match the current filter.</p>
      {:else}
        <div class="table-wrap">
          <table>
            <thead>
              <tr>
                <th>Library / File</th>
                <th>Kind / Mode</th>
                <th>Status</th>
                <th>Error / Outcome</th>
                <th>Actions</th>
              </tr>
            </thead>
            <tbody>
              {#each jobs as job (job.id)}
                <tr>
                  <td><code>{job.library_id}/{job.relative_path}</code></td>
                  <td>
                    {job.kind} ({job.mode}{#if job.settings_revision != null},
                      rev {job.settings_revision}{/if})
                  </td>
                  <td><strong>{job.status}</strong></td>
                  <td>
                    {job.error ??
                      (job.result?.action ? String(job.result.action) : '—')}
                    {#if job.result?.backup_sha256}
                      <br /><small>
                        backup: {String(job.result.backup_sha256).slice(0, 12)}
                      </small>
                    {/if}
                  </td>
                  <td class="actions">
                    {#if job.status === 'queued' || job.status === 'running'}
                      <button disabled={busy} onclick={() => cancelJob(job.id)}>
                        Cancel
                      </button>
                    {/if}
                    {#if job.retry_eligible}
                      <button disabled={busy} onclick={() => retryJob(job.id)}>
                        Retry / Reconcile
                      </button>
                    {/if}
                    {#if job.status === 'review'}
                      <button
                        disabled={busy}
                        onclick={() => acknowledgeJob(job.id)}
                      >
                        Acknowledge (mark failed)
                      </button>
                    {/if}
                    {#if job.rollback_eligible}
                      {#if pendingRollbackId === job.id}
                        <div class="rollback-details">
                          <strong>Review metadata rollback</strong>
                          <p>
                            Restores ComicInfo.xml only. It cannot restore the
                            original archive bytes or removed CBR files.
                          </p>
                          <dl>
                            <dt>Source</dt>
                            <dd>{job.library_id}/{job.relative_path}</dd>
                            <dt>Write settings revision</dt>
                            <dd>{job.settings_revision ?? 'Unavailable'}</dd>
                            <dt>Changed fields</dt>
                            <dd>
                              {Array.isArray(job.result?.changed_fields)
                                ? job.result.changed_fields.join(', ')
                                : 'Unavailable for this write'}
                            </dd>
                            <dt>Expected archive SHA-256</dt>
                            <dd>
                              <code>
                                {String(job.result?.sha256 ?? 'Unavailable')}
                              </code>
                            </dd>
                            <dt>Metadata backup</dt>
                            <dd>
                              {String(job.result?.backup ?? 'Unavailable')}
                            </dd>
                            <dt>Backup SHA-256</dt>
                            <dd>
                              <code>
                                {String(
                                  job.result?.backup_sha256 ?? 'Unavailable',
                                )}
                              </code>
                            </dd>
                          </dl>
                        </div>
                        <button
                          class="primary"
                          disabled={busy}
                          onclick={() => confirmRollback(job.id)}
                        >
                          Confirm metadata-only rollback
                        </button>
                        <button
                          disabled={busy}
                          onclick={() => (pendingRollbackId = null)}
                        >
                          Cancel
                        </button>
                      {:else}
                        <button
                          disabled={busy}
                          onclick={() => (pendingRollbackId = job.id)}
                        >
                          Rollback metadata
                        </button>
                      {/if}
                    {/if}
                  </td>
                </tr>
              {/each}
            </tbody>
          </table>
        </div>
      {/if}
    </section>

    <section aria-labelledby="del-title">
      <h2 id="del-title">External refreshes &amp; scans</h2>
      <p>
        An <code>accepted</code> status means the remote API accepted the request;
        import completion is not confirmed by HTTP acceptance.
      </p>
      {#if dismissible.length > 0}
        <div class="actions">
          <button
            disabled={busy}
            onclick={() =>
              (selectedDeliveries = dismissible.map((delivery) => delivery.id))}
          >
            Select all failed and review requests
          </button>
          <button
            disabled={busy || !selectedDismissible.length}
            onclick={dismissSelected}
          >
            Dismiss selected ({selectedDismissible.length})
          </button>
        </div>
        <p>
          Dismissed requests stay in history and are excluded from active
          delivery warnings.
        </p>
      {/if}
      {#if deliveries.length === 0}
        <p>No external refresh or scan deliveries recorded.</p>
      {:else}
        <div class="table-wrap">
          <table>
            <thead>
              <tr>
                <th>Adapter</th>
                <th>Target</th>
                <th>State</th>
                <th>Attempts</th>
                <th>Error</th>
                <th>Actions</th>
              </tr>
            </thead>
            <tbody>
              {#each deliveries as del (del.id)}
                <tr>
                  <td>{del.adapter}</td>
                  <td><code>{del.library_id}:{del.target_key}</code></td>
                  <td>
                    <strong>
                      {del.dismissed_at == null ? del.state : 'dismissed'}
                    </strong>
                    {#if del.dismissed_at != null}<br /><small>
                        {formatTimestamp(del.dismissed_at)}
                      </small>{/if}
                  </td>
                  <td>{del.attempts}/{del.max_attempts}</td>
                  <td>{del.last_error ?? '—'}</td>
                  <td class="actions">
                    {#if del.dismissed_at == null && (del.state === 'failed' || del.state === 'review')}
                      <label class="delivery-select">
                        <input
                          type="checkbox"
                          disabled={busy}
                          bind:group={selectedDeliveries}
                          value={del.id}
                        />
                        <span>
                          Select<span class="delivery-target">
                            {del.target_key}
                          </span>
                        </span>
                      </label>
                      <button
                        disabled={busy}
                        onclick={() => retryDelivery(del.id, false)}
                      >
                        Retry
                      </button>
                      {#if del.state === 'review'}
                        <button
                          disabled={busy}
                          onclick={() => retryDelivery(del.id, true)}
                        >
                          Rebind &amp; retry
                        </button>
                      {/if}
                    {/if}
                  </td>
                </tr>
              {/each}
            </tbody>
          </table>
        </div>
      {/if}
    </section>

    {#if retention}
      <section aria-labelledby="ret-title">
        <h2 id="ret-title">Retention status</h2>
        <p>
          Mode: <strong>{retention.mode}</strong> · Minimum age:
          {retention.minimum_age_days} days · History records:
          {retention.history_records}
        </p>
        {#if retention.candidates.length === 0}
          <p>No active retention candidates.</p>
        {:else}
          <ul>
            {#each retention.candidates as item (item.candidate_key)}
              <li>
                <code>{item.library_id}/{item.relative_path}</code> —
                <strong>{item.status}</strong> (due {formatTimestamp(
                  item.due_at,
                )})
                {#if item.reason}· {item.reason}{/if}
              </li>
            {/each}
          </ul>
        {/if}
      </section>
    {/if}

    <section aria-labelledby="rep-title">
      <div class="row-between">
        <h2 id="rep-title">Sanitized JSON report</h2>
        <button disabled={busy} onclick={exportReport}>Export report</button>
      </div>
      {#if reportJson}
        <textarea rows="10" readonly value={reportJson}></textarea>
      {/if}
    </section>

    <section aria-labelledby="mon-title">
      <h2 id="mon-title">Monitoring endpoints (Uptime Kuma)</h2>
      <p>
        Public, unauthenticated endpoints that expose no credentials, paths, or
        library details. Point Uptime Kuma at <code>/api/health/ready</code>
        (HTTP 200 when ready, HTTP 503 when unhealthy or stalled).
      </p>
      <ul>
        {#each monitorPaths as item (item.path)}
          <li class="monitor-row">
            <span>{item.label}: <code>{item.path}</code></span>
            <button onclick={() => copyMonitorUrl(item.path)}>Copy URL</button>
          </li>
        {/each}
      </ul>
    </section>
  {/if}

  <p role="status">{notice}</p>
</main>

<style>
  :global(body) {
    margin: 0;
    background: #101222;
    color: #f7f3eb;
    font-family: system-ui, sans-serif;
  }
  main {
    max-width: 68rem;
    margin: 0 auto;
    padding: 1.5rem 1.25rem 4rem;
  }
  header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    flex-wrap: wrap;
    gap: 1rem;
    padding-bottom: 1rem;
    border-bottom: 1px solid #2d3048;
  }
  nav {
    display: flex;
    gap: 1.25rem;
    align-items: center;
  }
  nav a {
    color: #b6b8cb;
    text-decoration: none;
    font-weight: 650;
  }
  nav a[aria-current='page'],
  nav a:first-child {
    color: #ffd477;
  }
  section {
    background: #191c31;
    border: 1px solid #373a55;
    border-radius: 0.8rem;
    padding: 1.25rem;
    margin: 1rem 0;
  }
  h2 {
    margin-top: 0;
  }
  .row-between {
    display: flex;
    justify-content: space-between;
    align-items: center;
    flex-wrap: wrap;
    gap: 0.75rem;
  }
  .badges {
    display: flex;
    flex-wrap: wrap;
    gap: 0.5rem;
    margin: 0.75rem 0 1rem;
  }
  .badge {
    padding: 0.3rem 0.65rem;
    border-radius: 999px;
    border: 1px solid #555978;
    background: #232744;
    font-size: 0.8rem;
    font-weight: 700;
  }
  .badge[data-mode='write'] {
    border-color: #ffd477;
    color: #ffd477;
  }
  .badge[data-healthy='no'] {
    border-color: #ff887b;
    color: #ff887b;
  }
  .meta-grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(14rem, 1fr));
    gap: 0.75rem;
    margin: 0;
  }
  dt {
    color: #9da0b7;
    font-size: 0.8rem;
  }
  dd {
    margin: 0.2rem 0 0;
  }
  .filters {
    display: flex;
    flex-wrap: wrap;
    gap: 0.75rem;
    align-items: flex-end;
    margin-bottom: 1rem;
  }
  label {
    display: grid;
    gap: 0.35rem;
  }
  input,
  select,
  textarea {
    box-sizing: border-box;
    background: #101222;
    border: 1px solid #555978;
    padding: 0.55rem;
    border-radius: 0.4rem;
    color: inherit;
    font: inherit;
  }
  textarea {
    width: 100%;
    margin-top: 0.75rem;
  }
  button {
    font: inherit;
    color: inherit;
    border: 1px solid #555978;
    border-radius: 0.4rem;
    background: #292d49;
    padding: 0.55rem 0.85rem;
    cursor: pointer;
  }
  button.primary {
    background: #ffd477;
    color: #101222;
    font-weight: 700;
  }
  button:disabled {
    opacity: 0.5;
    cursor: not-allowed;
  }
  .actions {
    display: flex;
    gap: 0.5rem;
    flex-wrap: wrap;
  }
  .rollback-details {
    flex-basis: 100%;
    overflow-wrap: anywhere;
    min-width: 12rem;
  }
  .delivery-select {
    display: flex;
    align-items: center;
    gap: 0.35rem;
  }
  .delivery-target {
    position: absolute;
    width: 1px;
    height: 1px;
    overflow: hidden;
    clip-path: inset(50%);
  }
  .table-wrap {
    overflow-x: auto;
  }
  table {
    width: 100%;
    border-collapse: collapse;
    font-size: 0.9rem;
  }
  th,
  td {
    text-align: left;
    padding: 0.5rem 0.6rem;
    border-bottom: 1px solid #2d3048;
  }
</style>
