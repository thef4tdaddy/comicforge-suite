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
  cycle_progress?: {
    phase: string;
    volumes_processed: number;
    volumes_total: number;
    batches_processed: number;
  };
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
      ...(token ? { Authorization: 'Bearer ' + token } : {}),
      'X-ComicForge-Request': '1',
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

export function sessionOpsRequest<T>(
  path: string,
  method: 'GET' | 'POST' = 'GET',
): Promise<T> {
  return opsRequest<T>('', path, method);
}
