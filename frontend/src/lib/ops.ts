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
  title?: string | null;
  issue_number?: string | number | null;
  kind: string;
  mode: 'preview' | 'write';
  settings_revision?: number | null;
  status:
    'queued' | 'running' | 'completed' | 'failed' | 'review' | 'cancelled';
  created_at?: number | null;
  updated_at?: number | null;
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
  dismissed_at?: number | null;
  endpoint_configured: boolean;
};

export type DashboardData = {
  schema_version: number;
  mode: 'preview' | 'write';
  convert_cbr: boolean;
  remove_cbr_source: boolean;
  retention?: Partial<RetentionReport>;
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
  last_run?: { status: string; error?: string | null } | null;
};

export class OpsRequestError extends Error {
  readonly status: number;

  constructor(status: number) {
    super(`Operational request failed (${status})`);
    this.name = 'OpsRequestError';
    this.status = status;
  }
}

export async function opsRequest<T>(
  token: string,
  path: string,
  method: 'GET' | 'POST' = 'GET',
  fetchImpl: typeof fetch = fetch,
  body?: unknown,
): Promise<T> {
  const response = await fetchImpl('/api/ops' + path, {
    method,
    headers: {
      ...(token ? { Authorization: 'Bearer ' + token } : {}),
      'X-ComicForge-Request': '1',
      Accept: 'application/json',
      ...(body === undefined ? {} : { 'Content-Type': 'application/json' }),
    },
    cache: 'no-store',
    ...(body === undefined ? {} : { body: JSON.stringify(body) }),
  });
  if (!response.ok) {
    throw new OpsRequestError(response.status);
  }
  return (await response.json()) as T;
}

export function formatTimestamp(epochSeconds: number | null): string {
  if (!epochSeconds) return 'Never';
  return new Date(epochSeconds * 1000).toLocaleString();
}

export function sessionOpsRequest<T>(
  path: string,
  method: 'GET' | 'POST' = 'GET',
  body?: unknown,
): Promise<T> {
  return opsRequest<T>('', path, method, fetch, body);
}

export function formatRelativeTime(
  epochSeconds: number | null | undefined,
  nowMs: number = Date.now(),
): string | null {
  if (
    typeof epochSeconds !== 'number' ||
    !Number.isFinite(epochSeconds) ||
    epochSeconds <= 0
  ) {
    return null;
  }
  const diffSeconds = Math.max(0, Math.floor(nowMs / 1000 - epochSeconds));
  if (diffSeconds < 60) {
    return 'Just now';
  }
  const diffMinutes = Math.floor(diffSeconds / 60);
  if (diffMinutes < 60) {
    return `${diffMinutes}m ago`;
  }
  const diffHours = Math.floor(diffMinutes / 60);
  if (diffHours < 24) {
    return `${diffHours}h ago`;
  }
  const diffDays = Math.floor(diffHours / 24);
  return `${diffDays}d ago`;
}

export function formatJobTitle(
  job: Pick<OpsJob, 'title' | 'issue_number' | 'relative_path'>,
): string {
  const title = typeof job.title === 'string' ? job.title.trim() : '';
  if (title) {
    const rawIssue =
      job.issue_number !== null && job.issue_number !== undefined
        ? String(job.issue_number).trim()
        : '';
    if (rawIssue) {
      const normalizedIssue = rawIssue.startsWith('#')
        ? rawIssue
        : `#${rawIssue}`;
      return `${title} ${normalizedIssue}`;
    }
    return title;
  }
  const parts = job.relative_path.split(/[/\\]/).filter(Boolean);
  const filename = parts.at(-1) ?? job.relative_path;
  const stem = filename.replace(/\.[^./\\]+$/, '').trim();
  return stem || filename;
}

export function formatJobOutcome(
  job: Pick<OpsJob, 'status' | 'mode' | 'result'>,
): string {
  const action =
    job.result && typeof job.result.action === 'string'
      ? job.result.action
      : null;
  const modeLabel = job.mode === 'write' ? 'Write mode' : 'Preview';
  if (job.status === 'completed') {
    if (job.mode === 'write') {
      if (action === 'written') return 'Metadata written';
      if (action === 'converted') return 'Converted to CBZ';
      return 'Completed · Write mode';
    }
    return 'Preview completed';
  }
  if (job.status === 'review') {
    return `Needs review · ${modeLabel}`;
  }
  if (job.status === 'failed') {
    return `Failed · ${modeLabel}`;
  }
  if (job.status === 'running') {
    return `Running · ${modeLabel}`;
  }
  if (job.status === 'queued') {
    return `Queued · ${modeLabel}`;
  }
  return `Cancelled · ${modeLabel}`;
}

export type LatestJobSummary = {
  title: string;
  outcome: string;
  relativeTime: string | null;
  timestampTitle: string | null;
  tone: 'ok' | 'warn' | 'err' | 'neutral';
};

export function formatLatestJob(
  job: OpsJob,
  nowMs: number = Date.now(),
): LatestJobSummary {
  const timestamp = job.updated_at ?? job.created_at ?? null;
  const relativeTime = formatRelativeTime(timestamp, nowMs);
  const timestampTitle =
    relativeTime !== null && timestamp ? formatTimestamp(timestamp) : null;
  const tone =
    job.status === 'completed'
      ? 'ok'
      : job.status === 'review'
        ? 'warn'
        : job.status === 'failed'
          ? 'err'
          : 'neutral';
  return {
    title: formatJobTitle(job),
    outcome: formatJobOutcome(job),
    relativeTime,
    timestampTitle,
    tone,
  };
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

export type NextRunLifecycle = Pick<
  LifecycleStatus,
  'last_status' | 'next_cycle_at' | 'next_run_seconds' | 'delay_reason'
>;

export function formatNextRun(
  lifecycle: NextRunLifecycle,
  nowMs: number = Date.now(),
): string {
  if (lifecycle.last_status === 'running') {
    return 'Cycle in progress';
  }
  if (
    typeof lifecycle.next_cycle_at === 'number' &&
    Number.isFinite(lifecycle.next_cycle_at)
  ) {
    const remainingSeconds = Math.ceil(lifecycle.next_cycle_at - nowMs / 1000);
    if (remainingSeconds <= 0) {
      return 'Due now';
    }
    return `in ${remainingSeconds}s`;
  }
  if (
    typeof lifecycle.next_run_seconds === 'number' &&
    Number.isFinite(lifecycle.next_run_seconds)
  ) {
    const remainingSeconds = Math.round(lifecycle.next_run_seconds);
    if (remainingSeconds <= 0) {
      return 'Due now';
    }
    return `in ${remainingSeconds}s`;
  }
  return lifecycle.delay_reason ?? 'Manual / idle';
}

export type NextRunTicker = {
  update: (lifecycle: NextRunLifecycle | null | undefined) => string;
  stop: () => void;
};

export function createNextRunTicker(
  onLabelChange: (label: string) => void,
  options: {
    now?: () => number;
    intervalMs?: number;
  } = {},
): NextRunTicker {
  const now = options.now ?? (() => Date.now());
  const intervalMs = options.intervalMs ?? 1000;
  let currentLifecycle: NextRunLifecycle | null = null;
  let timer: ReturnType<typeof setInterval> | null = null;
  let listeningVisibility = false;
  let lastLabel = '';

  function emit(): string {
    const label = currentLifecycle
      ? formatNextRun(currentLifecycle, now())
      : '';
    if (label !== lastLabel) {
      lastLabel = label;
      onLabelChange(label);
    }
    return label;
  }

  function handleVisibilityChange() {
    if (
      typeof document !== 'undefined' &&
      document.visibilityState === 'visible'
    ) {
      emit();
    }
  }

  function stopTimer() {
    if (timer !== null) {
      clearInterval(timer);
      timer = null;
    }
    if (listeningVisibility && typeof document !== 'undefined') {
      document.removeEventListener('visibilitychange', handleVisibilityChange);
      listeningVisibility = false;
    }
  }

  function shouldTick(lifecycle: NextRunLifecycle | null): boolean {
    return (
      lifecycle !== null &&
      lifecycle.last_status !== 'running' &&
      typeof lifecycle.next_cycle_at === 'number' &&
      Number.isFinite(lifecycle.next_cycle_at)
    );
  }

  function update(lifecycle: NextRunLifecycle | null | undefined): string {
    currentLifecycle = lifecycle ?? null;
    const label = emit();
    if (shouldTick(currentLifecycle)) {
      if (timer === null) {
        timer = setInterval(() => {
          emit();
        }, intervalMs);
      }
      if (!listeningVisibility && typeof document !== 'undefined') {
        document.addEventListener('visibilitychange', handleVisibilityChange);
        listeningVisibility = true;
      }
    } else {
      stopTimer();
    }
    return label;
  }

  function stop() {
    stopTimer();
    currentLifecycle = null;
  }

  return { update, stop };
}

export function retentionCountdown(dueAt: number): string {
  const minutes = Math.ceil((dueAt * 1000 - Date.now()) / 60000);
  if (minutes <= 0) return 'Eligible now';
  const days = Math.floor(minutes / 1440);
  const hours = Math.floor((minutes % 1440) / 60);
  if (days > 0) return `Eligible in ${days}d ${hours}h`;
  if (hours > 0) return `Eligible in ${hours}h ${minutes % 60}m`;
  return `Eligible in ${minutes}m`;
}
