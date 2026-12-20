export type CycleProgress = {
  phase: string;
  volumes_processed: number;
  volumes_total: number;
  batches_processed: number;
  archives_inspected?: number;
  last_archive_activity_at?: number | null;
};

export type LifecycleStatus = {
  running: boolean;
  healthy: boolean;
  stale: boolean;
  last_heartbeat: number | null;
  last_cycle_started: number | null;
  last_cycle_completed: number | null;
  last_success_at: number | null;
  last_failed_at?: number | null;
  last_failed_error?: string | null;
  last_status: string;
  last_error: string | null;
  next_cycle_at: number | null;
  next_run_seconds?: number | null;
  delay_reason: string | null;
  webhook_verified: boolean;
  webhook_last_received?: number | null;
  cycle_progress?: CycleProgress;
};

export type IntegrationDashboardStatus = {
  enabled: boolean;
  configured: boolean;
  credential: 'configured' | 'external' | 'missing';
  confirmed_identity?: string | null;
  verified: boolean;
  detected_identity?: string | null;
  identity_status?: string | null;
  last_tested_at?: number | null;
};

export type ModuleDashboardStatus = {
  enabled: boolean;
  implemented: boolean;
  status: string;
};

export type AdapterStatus = {
  enabled: boolean;
  endpoint_configured: boolean;
  credential_status: 'configured' | 'external' | 'missing';
  confirmed_identity: string | null;
  pending_verification: number;
  eligible: number;
  accepted: number;
  failed: number;
  review: number;
};

export type OpsJob = {
  id: string;
  library_id: string;
  relative_path: string;
  kind: string;
  mode: 'preview' | 'write';
  settings_revision?: number | null;
  status:
    'queued' | 'running' | 'completed' | 'failed' | 'review' | 'cancelled';
  attempts: number;
  max_attempts: number;
  cancel_requested: boolean;
  result: Record<string, unknown> | null;
  error: string | null;
  rollback_eligible?: boolean;
  retry_eligible?: boolean;
};

export type OpsDelivery = {
  id: string;
  adapter: 'kapowarr_refresh' | 'kavita_scan';
  library_id: string;
  target_key: string;
  state: 'pending_verification' | 'eligible' | 'accepted' | 'failed' | 'review';
  attempts: number;
  max_attempts: number;
  last_error: string | null;
  endpoint_configured: boolean;
};

export type DashboardData = {
  schema_version: number;
  mode: 'preview' | 'write';
  convert_cbr: boolean;
  remove_cbr_source: boolean;
  retention?: { last_run?: { status: string } | null };
  retention_mode: 'off' | 'preview' | 'write';
  discord_enabled: boolean;
  disabled_reasons?: string[];
  modules?: Record<string, ModuleDashboardStatus>;
  integrations?: Record<
    'kapowarr' | 'kavita' | 'discord',
    IntegrationDashboardStatus
  >;
  lifecycle: LifecycleStatus;
  adapters: Record<'kapowarr' | 'kavita', AdapterStatus>;
  queue_counts: Record<string, number>;
  per_library_totals: Record<string, Record<string, number>>;
  recent_jobs: OpsJob[];
  pending_deliveries: OpsDelivery[];
};

export type RetentionReport = {
  schema_version: number;
  mode: 'off' | 'preview' | 'write';
  minimum_age_days: number;
  keep_list_id: number | null;
  max_deletions_per_cycle: number;
  candidates: {
    candidate_key: string;
    library_id: string;
    relative_path: string;
    due_at: number;
    status: string;
    reason: string | null;
  }[];
  history_records: number;
};

export async function opsRequest<T>(
  token: string,
  path: string,
  method: 'GET' | 'POST' = 'GET',
  fetchImpl: typeof fetch = fetch,
): Promise<T> {
  const response = await fetchImpl('/api/ops' + path, {
    method,
    headers: {
      Authorization: 'Bearer ' + token,
      Accept: 'application/json',
    },
    cache: 'no-store',
  });
  if (!response.ok) {
    throw new Error(`Operational request failed (${response.status})`);
  }
  return (await response.json()) as T;
}

export function formatTimestamp(epochSeconds: number | null): string {
  if (!epochSeconds) return 'Never';
  return new Date(epochSeconds * 1000).toLocaleString();
}

const CYCLE_PHASE_LABELS: Record<string, string> = {
  starting: 'Starting cycle',
  snapshot_fetch: 'Fetching Kapowarr snapshot',
  inventory_scan: 'Scanning library inventory',
  mapping_index: 'Indexing library mappings',
  archive_planning: 'Planning archive changes',
  job_processing: 'Processing jobs',
  retention_snapshot: 'Scanning retention state',
  reconciling: 'Reconciling library',
  completed: 'Completed',
  failed: 'Failed',
  disabled: 'Disabled',
  idle: 'Idle',
};

export function formatCyclePhase(phase: string | null | undefined): string {
  if (!phase) return 'Idle';
  return CYCLE_PHASE_LABELS[phase] ?? phase.replace(/_/g, ' ');
}

export type ArchivePlanningActivity = {
  inspectedLabel: string | null;
  lastActivityLabel: string | null;
};

export function formatArchivePlanningActivity(
  progress: CycleProgress | null | undefined,
): ArchivePlanningActivity | null {
  if (!progress || progress.phase !== 'archive_planning') {
    return null;
  }
  const hasCount =
    typeof progress.archives_inspected === 'number' &&
    Number.isFinite(progress.archives_inspected) &&
    progress.archives_inspected >= 0;
  const hasTimestampField = progress.last_archive_activity_at !== undefined;
  if (!hasCount && !hasTimestampField) {
    return null;
  }
  const inspectedLabel = hasCount
    ? `${progress.archives_inspected} ${progress.archives_inspected === 1 ? 'archive' : 'archives'} inspected`
    : null;
  const lastActivityLabel =
    typeof progress.last_archive_activity_at === 'number' &&
    Number.isFinite(progress.last_archive_activity_at) &&
    progress.last_archive_activity_at > 0
      ? `Last archive activity: ${formatTimestamp(progress.last_archive_activity_at)}`
      : hasTimestampField
        ? 'Last archive activity: None yet'
        : null;
  return { inspectedLabel, lastActivityLabel };
}

export function formatNextRun(
  lifecycle: Pick<
    LifecycleStatus,
    'last_status' | 'next_run_seconds' | 'delay_reason'
  >,
): string {
  if (lifecycle.last_status === 'running') {
    return 'Cycle in progress';
  }
  if (lifecycle.next_run_seconds != null) {
    return `in ${Math.max(0, Math.round(lifecycle.next_run_seconds))}s`;
  }
  return lifecycle.delay_reason ?? 'Manual / idle';
}
