<script lang="ts">
  import { resolve } from '$app/paths';
  import { page } from '$app/state';
  import { workspaceModules } from '../../lib/workspace';
  import OptimizePerformance from '../../lib/OptimizePerformance.svelte';
  import Settings from '../settings/Settings.svelte';
  import AdminSignIn from '../../lib/AdminSignIn.svelte';
  import { accountRequest } from '../../lib/session';
  import { onDestroy } from 'svelte';
  import { SvelteURLSearchParams } from 'svelte/reactivity';
  import {
    clearAdminToken,
    dashboardPollIntervalMs,
    getAuthGeneration,
  } from '../../lib/auth';
  import {
    OpsRequestError,
    formatTimestamp,
    retentionCountdown,
    sessionOpsRequest as opsRequest,
    type DashboardData,
    type OpsDelivery,
    type OpsJob,
    type RetentionReport,
  } from '../../lib/ops';
  import {
    canStartWriteBatch,
    defaultOptimizeProfile,
    sessionOptimizeRequest as optimizeRequest,
    type OptimizeBatch,
    type OptimizePreviewResult,
    type OptimizeProfile,
    type OptimizeReadingList,
    type OptimizeSelectionScope,
  } from '../../lib/optimize';

  let signedIn = $state(false);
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
        '/deliveries/dismiss',
        'POST',
        selectedDismissible,
      );
      selectedDeliveries = [];
      await refreshAll();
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
  let optimizeBatches = $state<OptimizeBatch[]>([]);
  let optimizeReadingLists = $state<OptimizeReadingList[]>([]);
  let { optimizeWorkspace = false }: { optimizeWorkspace?: boolean } = $props();
  let observerSection = $state<HTMLDivElement>();
  $effect(() => {
    if (
      optimizeWorkspace &&
      observerSection &&
      page.url.searchParams.get('section') === 'observer'
    ) {
      observerSection.scrollIntoView({ block: 'start' });
    }
  });
  let seriesSearch = $state('');
  let seriesFolders = $state<string[]>([]);
  let seriesPickerOpen = $state(false);
  let seriesLoading = $state(false);
  let seriesError = $state('');
  let libraryRestored = false;
  const optimizeLibraryKey = 'comicforge.optimize.library';

  $effect(() => {
    if (!optimizeWorkspace || libraryRestored || !libraryIds.length) return;
    libraryRestored = true;
    const savedLibrary = localStorage.getItem(optimizeLibraryKey);
    if (savedLibrary && libraryIds.includes(savedLibrary)) {
      optimizeLibraryId = savedLibrary;
    } else if (libraryIds.length === 1) {
      optimizeLibraryId = libraryIds[0];
    }
  });

  function selectOptimizeLibrary(library: string) {
    localStorage.setItem(optimizeLibraryKey, library);
    seriesSearch = '';
  }

  $effect(() => {
    if (
      !signedIn ||
      !seriesPickerOpen ||
      optimizeScope !== 'series' ||
      !optimizeLibraryId
    )
      return;

    const library = optimizeLibraryId;
    const search = seriesSearch;
    const controller = new AbortController();
    seriesFolders = [];
    seriesError = '';
    seriesLoading = true;
    const timer = setTimeout(
      () => void loadSeriesFolders(library, search, controller.signal),
      search ? 250 : 0,
    );
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  });
  let previewRequest = $state('');
  let optimizeScope = $state<OptimizeSelectionScope>('series');
  let optimizeLibraryId = $state('');
  let optimizeArchivesText = $state('');
  let optimizeSeriesText = $state('');
  let optimizeReadingListId = $state<number | undefined>();
  let optimizeMaxArchives = $state<number | undefined>();
  let optimizeProfile = $state<OptimizeProfile>(defaultOptimizeProfile());
  let optimizeKeepOriginals = $state(false);
  let optimizePreview = $state<OptimizePreviewResult | null>(null);
  let optimizeConfirmWrite = $state(false);
  const currentPreview = $derived(
    optimizePreview &&
      previewRequest ===
        JSON.stringify([
          buildOptimizePayload(optimizePreview.mode),
          optimizeKeepOriginals,
        ])
      ? optimizePreview
      : null,
  );
  $effect(() => {
    if (!currentPreview) optimizeConfirmWrite = false;
  });
  const libraryIds = $derived(Object.keys(dashboard?.per_library_totals ?? {}));
  let reportJson = $state('');
  let filterLibrary = $state('');
  let filterStatus = $state('');
  let search = $state('');
  let jobPage = $state(0);
  let appliedFilters = $state({ library: '', status: '', search: '' });
  let hasMoreJobs = $state(false);
  const jobPageSize = 50;

  function applyJobFilters() {
    appliedFilters = {
      library: filterLibrary.trim(),
      status: filterStatus,
      search: search.trim(),
    };
    jobPage = 0;
    void loadJobPage(true);
  }

  function changeJobPage(delta: number) {
    jobPage += delta;
    void loadJobPage(true);
  }
  let busy = $state(false);
  let notice = $state('');
  let refreshWarning = $state('');
  let jobError = $state('');
  let jobsLoading = $state(false);
  let runtimeRefreshFailed = $state(false);
  let jobRequest = 0;
  let refreshRequest = 0;
  let lastPanelRefresh = 0;
  const panelRefreshIntervalMs = 30_000;
  let pendingRollbackId = $state<string | null>(null);
  let pollTimer: ReturnType<typeof setTimeout> | null = null;
  let destroyed = false;

  function stopPolling() {
    if (pollTimer !== null) {
      clearTimeout(pollTimer);
      pollTimer = null;
    }
  }

  function sessionIsCurrent(generation: number) {
    return !destroyed && signedIn && generation === getAuthGeneration();
  }

  function expireSession(error: unknown): boolean {
    if (!(error instanceof OpsRequestError) || error.status !== 401)
      return false;
    stopPolling();
    signedIn = false;
    dashboard = null;
    workspaceModules.set(null);
    jobs = [];
    deliveries = [];
    retention = null;
    optimizeBatches = [];
    notice = 'Your session expired. Sign in again.';
    return true;
  }

  function schedulePoll() {
    stopPolling();
    if (destroyed || !signedIn || document.hidden) return;
    const delay = optimizeWorkspace
      ? panelRefreshIntervalMs
      : dashboardPollIntervalMs(dashboard?.lifecycle.last_status);
    pollTimer = setTimeout(() => {
      if (!dashboard || Date.now() - lastPanelRefresh >= panelRefreshIntervalMs)
        void fetchOperations(true);
      else void refreshRuntime();
    }, delay);
  }

  async function refreshRuntime() {
    const generation = getAuthGeneration();
    const request = refreshRequest;
    try {
      const lifecycle =
        await opsRequest<DashboardData['lifecycle']>('/runtime');
      if (
        sessionIsCurrent(generation) &&
        request === refreshRequest &&
        dashboard
      ) {
        dashboard = { ...dashboard, lifecycle };
        runtimeRefreshFailed = false;
      }
    } catch (error) {
      if (sessionIsCurrent(generation) && request === refreshRequest) {
        if (!expireSession(error)) runtimeRefreshFailed = true;
      }
    } finally {
      if (sessionIsCurrent(generation) && request === refreshRequest)
        schedulePoll();
    }
  }

  function handleVisibilityChange() {
    if (document.hidden) stopPolling();
    else if (signedIn && !busy) void fetchOperations(true);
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

  async function loadJobPage(reset = false) {
    if (!signedIn) return;
    const generation = getAuthGeneration();
    const request = ++jobRequest;
    const query = new SvelteURLSearchParams({
      limit: String(jobPageSize + 1),
      offset: String(jobPage * jobPageSize),
    });
    if (appliedFilters.library) query.set('library_id', appliedFilters.library);
    if (appliedFilters.status) query.set('status', appliedFilters.status);
    if (appliedFilters.search) query.set('search', appliedFilters.search);

    if (reset) {
      jobs = [];
      hasMoreJobs = false;
    }
    jobsLoading = reset || jobsLoading;
    jobError = '';
    try {
      const result = await opsRequest<{ jobs: OpsJob[] }>(`/jobs?${query}`);
      if (!sessionIsCurrent(generation) || request !== jobRequest) return;
      jobs = result.jobs.slice(0, jobPageSize);
      hasMoreJobs = result.jobs.length > jobPageSize;
    } catch (error) {
      if (!sessionIsCurrent(generation) || request !== jobRequest) return;
      if (!expireSession(error)) jobError = 'Could not load job history.';
    } finally {
      if (request === jobRequest) jobsLoading = false;
    }
  }

  async function fetchOperations(silent = false) {
    if (!signedIn) return;
    if (silent && busy) {
      schedulePoll();
      return;
    }
    stopPolling();
    const generation = getAuthGeneration();
    const request = ++refreshRequest;
    const workspace = optimizeWorkspace;
    lastPanelRefresh = Date.now();
    if (!silent) busy = true;
    if (!workspace && (!silent || (!appliedFilters.search && jobPage === 0)))
      void loadJobPage();

    try {
      const [dash, delRes] = await Promise.allSettled([
        opsRequest<DashboardData>('/dashboard?include_records=false'),
        workspace
          ? Promise.resolve(null)
          : opsRequest<{ deliveries: OpsDelivery[] }>('/deliveries'),
      ]);
      if (!sessionIsCurrent(generation) || request !== refreshRequest) return;

      const missing: string[] = [];
      if (dash.status === 'fulfilled') {
        dashboard = dash.value;
        workspaceModules.set(dash.value.modules ?? null);
        runtimeRefreshFailed = false;
      } else {
        if (expireSession(dash.reason)) return;
        missing.push('Runtime');
      }
      if (delRes.status === 'fulfilled') {
        if (delRes.value) deliveries = delRes.value.deliveries;
      } else {
        if (expireSession(delRes.reason)) return;
        missing.push('Deliveries');
      }
      const summary =
        dash.status === 'fulfilled' ? dash.value.retention : undefined;
      if (summary?.candidates && summary.mode) {
        retention = summary as RetentionReport;
      } else if (!workspace) {
        try {
          const report = await opsRequest<RetentionReport>('/retention');
          if (!sessionIsCurrent(generation) || request !== refreshRequest)
            return;
          retention = report;
        } catch (error) {
          if (!sessionIsCurrent(generation) || request !== refreshRequest)
            return;
          if (expireSession(error)) return;
          missing.push('Retention');
        }
      }
      if (!workspace && dashboard?.modules?.forgeoptimize?.enabled) {
        try {
          const result = await optimizeRequest<{ batches: OptimizeBatch[] }>(
            '/batches',
          );
          if (!sessionIsCurrent(generation) || request !== refreshRequest)
            return;
          optimizeBatches = result.batches;
        } catch {
          missing.push('ForgeOptimize');
        }
      }
      if (sessionIsCurrent(generation) && request === refreshRequest)
        refreshWarning = missing.length
          ? `Could not refresh ${missing.join(', ')}. Showing last available results.`
          : '';
    } finally {
      if (request === refreshRequest) {
        if (!silent) busy = false;
        if (sessionIsCurrent(generation)) schedulePoll();
      }
    }
  }

  async function refreshAll() {
    await fetchOperations();
  }

  onDestroy(() => {
    destroyed = true;
    stopPolling();
  });

  function buildOptimizePayload(mode: 'preview' | 'write') {
    const base: Record<string, unknown> = {
      scope_type: optimizeScope,
      mode,
      profile: optimizeProfile,
      max_archives: optimizeMaxArchives ?? null,
    };
    if (optimizeLibraryId.trim()) {
      base.library_id = optimizeLibraryId.trim();
    }
    if (optimizeScope === 'archives') {
      base.archives = optimizeArchivesText
        .split('\n')
        .map((line) => line.trim())
        .filter(Boolean)
        .map((relative_path) => ({
          library_id: optimizeLibraryId.trim() || null,
          relative_path,
        }));
    } else if (optimizeScope === 'series') {
      base.series = optimizeSeriesText
        .split('\n')
        .map((line) => line.trim())
        .filter(Boolean);
    } else if (optimizeScope === 'reading_list') {
      base.reading_list_id = optimizeReadingListId ?? null;
    }
    return base;
  }

  async function loadOptimizeReadingLists() {
    busy = true;
    try {
      const res = await optimizeRequest<{
        reading_lists: OptimizeReadingList[];
      }>('/reading-lists');
      optimizeReadingLists = res.reading_lists;
      notice = `Loaded ${res.reading_lists.length} Kavita reading list(s).`;
    } catch (error) {
      notice =
        error instanceof Error
          ? error.message
          : 'Could not load Kavita reading lists.';
    } finally {
      busy = false;
    }
  }

  async function loadSeriesFolders(
    library: string,
    search: string,
    signal: AbortSignal,
  ) {
    const query = new SvelteURLSearchParams({ library_id: library, search });
    try {
      const result = await optimizeRequest<{ folders: string[] }>(
        `/series-folders?${query}`,
        'GET',
        undefined,
        signal,
      );
      if (!signal.aborted) seriesFolders = result.folders;
    } catch (error) {
      if (!signal.aborted && !expireSession(error))
        seriesError =
          error instanceof Error
            ? error.message
            : 'Could not load series folders.';
    } finally {
      if (!signal.aborted) seriesLoading = false;
    }
  }

  function addSeriesFolder(folder: string) {
    const selected = optimizeSeriesText.split('\n');
    if (!selected.includes(folder))
      optimizeSeriesText = [...selected, folder].filter(Boolean).join('\n');
  }

  async function runOptimizePreview(targetMode: 'preview' | 'write') {
    busy = true;
    optimizeConfirmWrite = false;
    optimizePreview = null;
    const payload = buildOptimizePayload(targetMode);
    previewRequest = JSON.stringify([payload, optimizeKeepOriginals]);
    try {
      optimizePreview = await optimizeRequest<OptimizePreviewResult>(
        '/preview',
        'POST',
        payload,
      );
      notice = `Preview ready: ${optimizePreview.eligible_count} eligible, ${optimizePreview.skipped_count} skipped, ${optimizePreview.unresolved_count} unresolved.`;
    } catch (error) {
      notice =
        error instanceof Error ? error.message : 'Could not preview selection.';
    } finally {
      busy = false;
    }
  }

  async function startOptimizeBatch(mode: 'preview' | 'write') {
    if (
      mode === 'write' &&
      (!currentPreview?.selection_revision ||
        !canStartWriteBatch(
          currentPreview,
          optimizeProfile,
          optimizeConfirmWrite,
        ))
    ) {
      notice = 'Preview and explicitly confirm the write batch first.';
      return;
    }
    busy = true;
    try {
      const payload = {
        ...buildOptimizePayload(mode),
        keep_originals: optimizeKeepOriginals,
        confirm_write: mode === 'write' ? optimizeConfirmWrite : false,
        expected_count:
          currentPreview?.mode === mode ? currentPreview.eligible_count : null,
        selection_revision:
          currentPreview?.mode === mode
            ? currentPreview.selection_revision
            : undefined,
      };
      const batch = await optimizeRequest<OptimizeBatch>(
        '/batches',
        'POST',
        payload,
      );
      optimizeConfirmWrite = false;
      notice = `Started ForgeOptimize ${mode} batch (${batch.eligible_items} eligible archive(s)).`;
      await refreshAll();
    } catch (error) {
      notice =
        error instanceof Error
          ? error.message
          : 'Could not start optimization batch.';
    } finally {
      busy = false;
    }
  }

  async function controlOptimizeBatch(
    batchId: string,
    action: 'pause' | 'resume' | 'cancel',
  ) {
    busy = true;
    try {
      await optimizeRequest(`/batches/${batchId}/${action}`, 'POST');
      notice = `Optimization batch ${action} requested.`;
      await refreshAll();
    } catch (error) {
      notice =
        error instanceof Error
          ? error.message
          : `Could not ${action} optimization batch.`;
    } finally {
      busy = false;
    }
  }

  async function cancelJob(id: string) {
    busy = true;
    try {
      await opsRequest(`/jobs/${id}/cancel`, 'POST');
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
      await opsRequest(`/jobs/${id}/acknowledge`, 'POST');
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
      await opsRequest(`/jobs/${id}/retry`, 'POST');
      await refreshAll();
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
      await opsRequest(`/jobs/${id}/rollback?confirm=true`, 'POST');
      pendingRollbackId = null;
      await refreshAll();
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
      const data = await opsRequest<Record<string, unknown>>('/report');
      reportJson = JSON.stringify(data, null, 2);
      notice = 'Operational report exported (sanitized, no credentials).';
    } catch {
      notice = 'Could not export operational report.';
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
    clearAdminToken();
    signedIn = false;
    dashboard = null;
    workspaceModules.set(null);
    jobs = [];
    deliveries = [];
    retention = null;
    reportJson = '';
    notice = '';
  }
</script>

<svelte:document onvisibilitychange={handleVisibilityChange} />

<svelte:head>
  <title>
    {optimizeWorkspace ? 'ForgeOptimize' : 'Diagnostics'} · ComicForge
  </title>
</svelte:head>

{#if signedIn}
  <nav
    class="actions section-nav"
    aria-label={optimizeWorkspace
      ? 'ForgeOptimize actions'
      : 'Diagnostics sections'}
  >
    {#if optimizeWorkspace}
      <a class="section-link" href={resolve('/operations#optimize')}>
        Show progress
      </a>
    {:else if dashboard?.modules?.forgeoptimize?.enabled}
      <a class="section-link" href="#optimize">Optimization progress</a>
    {/if}
    {#if !optimizeWorkspace}
      <a class="section-link" href="#jobs-title">Jobs &amp; review</a>
      <a class="section-link" href="#del-title">Deliveries</a>
      <a class="section-link" href="#runtime-title">Runtime details</a>
      {#if retention}<a class="section-link" href="#ret-title">
          Retention
        </a>{/if}
      <a class="section-link" href="#rep-title">Logs &amp; report</a>
      <a class="section-link" href="#mon-title">Monitoring</a>
    {/if}
    {#if !optimizeWorkspace}
      <button disabled={busy} onclick={refreshAll}>Refresh</button>
      <button onclick={lock}>Sign out</button>
    {/if}
  </nav>
{/if}

{#if !signedIn}
  <section class="surface" aria-label="Administrator sign-in">
    <AdminSignIn
      onSignedIn={() => {
        signedIn = true;
        void refreshAll();
      }}
    />
  </section>
{:else}
  {#if refreshWarning}<p role="status">{refreshWarning}</p>{/if}
  {#if !optimizeWorkspace}
    <section class="surface" aria-labelledby="jobs-title">
      <h2 id="jobs-title">Jobs &amp; review queue</h2>
      <form
        class="filters"
        onsubmit={(event) => {
          event.preventDefault();
          applyJobFilters();
        }}
      >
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
        <button disabled={busy} type="submit">Apply filters</button>
      </form>
      {#if jobPage > 0 || hasMoreJobs}
        <div class="actions" aria-label="Job history pages">
          <button
            disabled={busy || jobsLoading || jobPage === 0}
            onclick={() => changeJobPage(-1)}
          >
            Previous
          </button>
          <span>Page {jobPage + 1}</span>
          <button
            disabled={busy || jobsLoading || !hasMoreJobs}
            onclick={() => changeJobPage(1)}
          >
            Next
          </button>
        </div>
      {/if}
      {#if appliedFilters.search || jobPage > 0}
        <p>Use Refresh to update these results.</p>
      {/if}
      {#if jobError}<p role="status">{jobError}</p>{/if}
      {#if jobsLoading}
        <p role="status">Loading job history…</p>
      {:else if jobs.length === 0}
        {#if !jobError}<p>No jobs match the current filter.</p>{/if}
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

    <section class="surface" aria-labelledby="del-title">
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

    {#if dashboard}
      <section class="surface" aria-labelledby="runtime-title">
        <h2 id="runtime-title">Runtime</h2>
        {#if runtimeRefreshFailed}<p role="status">
            Runtime status could not be refreshed.
          </p>{/if}
        <dl class="runtime-metrics">
          <div>
            <dt>Scheduler</dt>
            <dd>
              {dashboard.lifecycle.stale
                ? 'Stale'
                : dashboard.lifecycle.running
                  ? 'Running'
                  : 'Stopped'}
            </dd>
          </div>
          <div>
            <dt>Cycle status</dt>
            <dd>{dashboard.lifecycle.last_status}</dd>
          </div>
          <div>
            <dt>Last heartbeat</dt>
            <dd>{formatTimestamp(dashboard.lifecycle.last_heartbeat)}</dd>
          </div>
          <div>
            <dt>Last cycle started</dt>
            <dd>{formatTimestamp(dashboard.lifecycle.last_cycle_started)}</dd>
          </div>
          <div>
            <dt>Last cycle completed</dt>
            <dd>{formatTimestamp(dashboard.lifecycle.last_cycle_completed)}</dd>
          </div>
          <div>
            <dt>Next scheduled cycle</dt>
            <dd>{formatTimestamp(dashboard.lifecycle.next_cycle_at)}</dd>
          </div>
          {#if dashboard.lifecycle.delay_reason}
            <div>
              <dt>Schedule reason</dt>
              <dd><code>{dashboard.lifecycle.delay_reason}</code></dd>
            </div>
          {/if}
          <div>
            <dt>Runtime refresh interval</dt>
            <dd>
              {dashboardPollIntervalMs(dashboard.lifecycle.last_status) / 1000}s
            </dd>
          </div>
        </dl>
        {#if dashboard.lifecycle.last_failed_error || dashboard.lifecycle.last_error}
          <p>
            Last error <code>
              {dashboard.lifecycle.last_failed_error ??
                dashboard.lifecycle.last_error}
            </code>
          </p>
        {/if}
        {#if Object.keys(dashboard.per_library_totals).length > 0}
          <h3>Library activity</h3>
          {#each Object.entries(dashboard.per_library_totals) as [library, counts] (library)}
            <div class="library-runtime-row">
              <strong>{library}</strong>
              <span>
                {#each Object.entries(counts).filter(([, count]) => count > 0) as [status, count] (status)}
                  <span class="library-count">
                    {count}
                    {status.replaceAll('_', ' ')}
                  </span>
                {:else}
                  No activity recorded
                {/each}
              </span>
            </div>
          {/each}
        {/if}
      </section>
    {/if}
    {#if retention}
      <section class="surface" aria-labelledby="ret-title">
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
                <strong>{item.status}</strong>
                {#if retention.mode !== 'off' && (item.status === 'countdown' || item.status === 'eligible_preview')}
                  · {retentionCountdown(item.due_at)} ({formatTimestamp(
                    item.due_at,
                  )})
                {/if}
                {#if item.reason}· {item.reason}{/if}
              </li>
            {/each}
          </ul>
        {/if}
      </section>
    {/if}

    <section class="surface" aria-labelledby="rep-title">
      <div class="row-between">
        <h2 id="rep-title">Logs &amp; diagnostic report</h2>
        <button disabled={busy} onclick={exportReport}>Export report</button>
      </div>
      <p>
        Open the ComicForge container’s Logs view in Portainer, or run
        <code>docker logs --tail 200 comicforge</code> on the host if the
        container is named <code>comicforge</code>.
      </p>
      {#if reportJson}
        <textarea rows="10" readonly value={reportJson}></textarea>
      {/if}
    </section>
  {/if}
  {#if dashboard?.modules?.forgeoptimize?.enabled}
    <section id="optimize" class="surface">
      <div class="row-between">
        <h2>{optimizeWorkspace ? 'ForgeOptimize' : 'Optimization progress'}</h2>
        <span>{dashboard.modules.forgeoptimize.status}</span>
      </div>
      {#if optimizeWorkspace}
        <div class="filters">
          <label>
            Selection scope
            <select
              bind:value={optimizeScope}
              onchange={() => {
                optimizePreview = null;
                optimizeConfirmWrite = false;
              }}
            >
              <option value="archives">Individual archives</option>
              <option value="series">Series folders</option>
              <option value="reading_list">Kavita reading list</option>
              <option value="library">Entire library (explicit)</option>
            </select>
          </label>
          {#if optimizeScope !== 'reading_list'}
            <label>
              Library
              <select
                bind:value={optimizeLibraryId}
                onchange={(event) =>
                  selectOptimizeLibrary(event.currentTarget.value)}
              >
                <option value="">Select a library</option>
                {#each libraryIds as id (id)}<option value={id}>
                    {id}
                  </option>{/each}
              </select>
            </label>
          {/if}
          {#if optimizeScope === 'reading_list'}
            <label>
              Kavita reading list ID
              <input
                type="number"
                min="1"
                bind:value={optimizeReadingListId}
                placeholder="Reading list ID"
              />
            </label>
            <button onclick={loadOptimizeReadingLists} disabled={busy}>
              Load Kavita lists
            </button>
            {#if optimizeReadingLists.length > 0}
              <label>
                Pick list
                <select
                  onchange={(event) => {
                    optimizeReadingListId =
                      Number(event.currentTarget.value) || undefined;
                  }}
                >
                  <option value="">Select…</option>
                  {#each optimizeReadingLists as item (item.id)}
                    <option value={String(item.id)}>{item.title}</option>
                  {/each}
                </select>
              </label>
            {/if}
          {/if}
          <label>
            Max archives (trial cap)
            <input
              type="number"
              min="1"
              bind:value={optimizeMaxArchives}
              placeholder="All eligible"
            />
          </label>
          <label>
            Compression
            <select
              value={optimizeProfile.mode}
              onchange={(event) => {
                const mode = event.currentTarget.value as 'lossless' | 'lossy';
                optimizeProfile.mode = mode;
                if (mode === 'lossless') optimizeProfile.allow_lossy = false;
                optimizePreview = null;
                optimizeConfirmWrite = false;
              }}
            >
              <option value="lossless">Lossless WebP (default)</option>
              <option value="lossy">Lossy WebP (opt-in)</option>
            </select>
          </label>
        </div>
        {#if optimizeScope === 'archives'}
          <label>
            Archive relative paths (one per line)
            <textarea
              rows="3"
              bind:value={optimizeArchivesText}
              placeholder="Series/Issue 01.cbz"></textarea>
          </label>
        {:else if optimizeScope === 'series'}
          <label>
            Selected folders (one per line)
            <textarea
              rows="3"
              bind:value={optimizeSeriesText}
              placeholder="Batman"></textarea>
          </label>
        {/if}
        {#if optimizeScope === 'series'}
          {#if optimizeLibraryId}
            <div>
              <div class="filters">
                <label>
                  Find a series
                  <input
                    maxlength="200"
                    bind:value={seriesSearch}
                    onfocus={() => (seriesPickerOpen = true)}
                    oninput={() => (seriesPickerOpen = true)}
                    onkeydown={(event) => {
                      if (event.key === 'Escape') seriesPickerOpen = false;
                    }}
                  />
                </label>
                <button
                  type="button"
                  aria-expanded={seriesPickerOpen}
                  onclick={() => (seriesPickerOpen = !seriesPickerOpen)}
                >
                  Browse folders
                </button>
              </div>
              {#if seriesPickerOpen}
                {#if seriesLoading}
                  <p role="status">Loading folders…</p>
                {:else if seriesError}
                  <p role="status">{seriesError}</p>
                {:else if seriesFolders.length}
                  <ul class="series-folder-options">
                    {#each seriesFolders as folder (folder)}
                      <li>
                        <button
                          type="button"
                          disabled={optimizeSeriesText
                            .split('\n')
                            .includes(folder)}
                          onclick={() => addSeriesFolder(folder)}
                        >
                          {folder}
                        </button>
                      </li>
                    {/each}
                  </ul>
                  {#if seriesFolders.length === 100}
                    <p>
                      Showing the first 100 folders. Type to narrow the list.
                    </p>
                  {/if}
                {:else}
                  <p>
                    No observed folders match. You can enter a folder above.
                  </p>
                {/if}
              {/if}
            </div>
          {/if}
        {/if}
        {#if optimizeProfile.mode === 'lossy'}
          <label class="delivery-select">
            <input type="checkbox" bind:checked={optimizeProfile.allow_lossy} />
            Explicitly opt in to lossy compression
          </label>
        {/if}
        <label class="delivery-select">
          <input type="checkbox" bind:checked={optimizeKeepOriginals} />
          Keep original archive copies in state backup (trial runs)
        </label>
        <div class="actions">
          <button onclick={() => runOptimizePreview('preview')} disabled={busy}>
            Preview selection
          </button>
          <button onclick={() => runOptimizePreview('write')} disabled={busy}>
            Preview for write
          </button>
          <button
            onclick={() => startOptimizeBatch('preview')}
            disabled={busy ||
              !currentPreview ||
              currentPreview.mode !== 'preview' ||
              currentPreview.eligible_count === 0}
          >
            Start preview batch
          </button>
        </div>

        {#if currentPreview}
          {#if currentPreview.eligible.length}
            <details>
              <summary>Selected archives</summary>
              <ul>
                {#each currentPreview.eligible.slice(0, 10) as item (item.library_id + ':' + item.relative_path)}
                  <li>{item.relative_path}</li>
                {/each}
              </ul>
              {#if currentPreview.eligible_count > 10}<p>
                  Showing the first 10 archives.
                </p>{/if}
            </details>
          {/if}
          <p>
            <strong>Scope:</strong>
            {currentPreview.scope_type} ·
            <strong>Profile:</strong>
            {currentPreview.profile.mode}
            {currentPreview.profile.target_format} ·
            <strong>Eligible:</strong>
            {currentPreview.eligible_count} ·
            <strong>Skipped:</strong>
            {currentPreview.skipped_count} ·
            <strong>Unresolved:</strong>
            {currentPreview.unresolved_count}
          </p>
          {#if currentPreview.mode === 'write' && currentPreview.eligible_count > 0}
            <label class="delivery-select">
              <input type="checkbox" bind:checked={optimizeConfirmWrite} />
              Confirm write batch for {currentPreview.eligible_count} archive(s) ({currentPreview.scope_type},
              {currentPreview.profile.mode}
              {currentPreview.profile.target_format})
            </label>
            <div class="actions">
              <button
                class="primary"
                onclick={() => startOptimizeBatch('write')}
                disabled={busy ||
                  !currentPreview.selection_revision ||
                  !canStartWriteBatch(
                    currentPreview,
                    optimizeProfile,
                    optimizeConfirmWrite,
                  )}
              >
                Start write batch
              </button>
            </div>
          {/if}
        {/if}
      {/if}

      {#if !optimizeWorkspace}
        <a class="section-link" href={resolve('/settings/forgeoptimize')}>
          Open ForgeOptimize
        </a>
      {/if}
      {#if !optimizeWorkspace && optimizeBatches.length > 0}
        <div class="table-wrap">
          <table>
            <thead>
              <tr>
                <th>Source</th>
                <th>Scope</th>
                <th>Mode</th>
                <th>Status</th>
                <th>Progress</th>
                <th>Actions</th>
              </tr>
            </thead>
            <tbody>
              {#each optimizeBatches as batch (batch.id)}
                <tr>
                  <td>{batch.source}</td>
                  <td>
                    {batch.scope_type}{batch.library_id
                      ? ` (${batch.library_id})`
                      : ''}
                  </td>
                  <td>{batch.mode}</td>
                  <td>{batch.status}</td>
                  <td>
                    {batch.completed_items}/{batch.eligible_items} done ·
                    {batch.running_items} running · {batch.queued_items} queued ·
                    {batch.failed_items} failed · {batch.skipped_items} skipped ·
                    {batch.unresolved_items} unresolved
                  </td>
                  <td class="actions">
                    {#if batch.status === 'queued' || batch.status === 'running'}
                      <button
                        onclick={() => controlOptimizeBatch(batch.id, 'pause')}
                        disabled={busy}
                      >
                        Pause
                      </button>
                    {/if}
                    {#if batch.status === 'paused'}
                      <button
                        onclick={() => controlOptimizeBatch(batch.id, 'resume')}
                        disabled={busy}
                      >
                        Resume
                      </button>
                    {/if}
                    {#if batch.status === 'queued' || batch.status === 'running' || batch.status === 'paused'}
                      <button
                        onclick={() => controlOptimizeBatch(batch.id, 'cancel')}
                        disabled={busy}
                      >
                        Cancel
                      </button>
                    {/if}
                  </td>
                </tr>
              {/each}
            </tbody>
          </table>
        </div>
      {:else if !optimizeWorkspace}
        <p>No optimization batches to display.</p>
      {/if}
    </section>
    {#if optimizeWorkspace}<div bind:this={observerSection}>
        <Settings observerOnly />
      </div>{/if}
  {:else if optimizeWorkspace && dashboard}
    <p>Enable ForgeOptimize in Settings → Modules to create a batch.</p>
  {/if}

  {#if !optimizeWorkspace}
    <section class="surface" aria-labelledby="mon-title">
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
{/if}

<p role="status">{notice}</p>

{#if signedIn && optimizeWorkspace && dashboard?.modules?.forgeoptimize?.enabled}
  <OptimizePerformance />
{/if}

<style>
  .series-folder-options {
    max-height: 16rem;
    overflow-y: auto;
  }

  section {
    margin: 1rem 0;
  }
  h2 {
    margin-top: 0;
  }
  .runtime-metrics {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(min(100%, 12rem), 1fr));
    gap: 0.9rem;
    margin: 0;
  }
  .runtime-metrics dt {
    color: #b6b8cb;
    font-size: 0.82rem;
  }
  .runtime-metrics dd {
    margin: 0.2rem 0 0;
    overflow-wrap: anywhere;
  }
  .library-runtime-row {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.6rem;
    padding-block: 0.4rem;
  }
  .library-count {
    display: inline-block;
    margin: 0.15rem 0.4rem 0.15rem 0;
  }
  .row-between {
    display: flex;
    justify-content: space-between;
    align-items: center;
    flex-wrap: wrap;
    gap: 0.75rem;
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
    align-items: center;
    gap: 0.5rem;
    flex-wrap: wrap;
  }
  .section-link,
  .section-link:visited {
    display: inline-flex;
    align-items: center;
    padding: 0.55rem 0.85rem;
    border: 1px solid #555978;
    border-radius: 0.4rem;
    background: #292d49;
    color: #f7f3eb;
    font: inherit;
    font-weight: 600;
    text-decoration: none;
  }
  .section-link:hover {
    border-color: #ffd477;
    background: #33385a;
    color: #ffedcb;
  }
  .section-link:focus-visible {
    border-color: #ffd477;
    outline: 2px solid #ffd477;
    outline-offset: 2px;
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
