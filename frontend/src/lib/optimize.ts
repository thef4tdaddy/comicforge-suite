import { getAuthGeneration } from './auth';
import { OpsRequestError } from './ops';
import { adminActionHeaders } from './session';

export type OptimizeProfile = {
  target_format: 'webp' | 'jpeg' | 'png' | 'preserve';
  mode: 'lossy' | 'lossless';
  allow_lossy: boolean;
  quality: number;
  cover_policy: 'preserve' | 'lossless' | 'same';
  preserve_dimensions: boolean;
  skip_already_target_format: boolean;
  min_savings_percent: number;
  min_savings_bytes: number;
  min_psnr_db: number;
  webp_method: number;
};

export type LibraryObserverConfig = {
  enabled: boolean;
  mode: 'preview' | 'write';
  write_authorized: boolean;
  keep_originals: boolean;
  profile: OptimizeProfile;
};

export type OptimizeSettingsConfig = {
  worker_concurrency: number;
  default_profile: OptimizeProfile;
  observers: Record<string, LibraryObserverConfig>;
};

export type OptimizeSelectionScope =
  'archives' | 'series' | 'reading_list' | 'library';

export type OptimizePreviewResult = {
  scope_type: OptimizeSelectionScope;
  library_id: string | null;
  mode: 'preview' | 'write';
  profile: OptimizeProfile;
  profile_hash: string;
  max_archives: number | null;
  reading_list: { id: number; title: string; item_count: number } | null;
  total_candidates: number;
  deduplicated_count: number;
  eligible_count: number;
  selection_revision?: string;
  skipped_count: number;
  unresolved_count: number;
  eligible: Array<{ library_id: string; relative_path: string }>;
  skipped: Array<{ library_id: string; relative_path: string; reason: string }>;
  unresolved: Array<Record<string, unknown>>;
};

export type OptimizeBatch = {
  id: string;
  source: 'manual' | 'observer';
  library_id: string | null;
  scope_type: string;
  mode: 'preview' | 'write';
  profile: OptimizeProfile;
  keep_originals: boolean;
  status:
    'queued' | 'running' | 'paused' | 'completed' | 'cancelled' | 'failed';
  total_items: number;
  eligible_items: number;
  skipped_items: number;
  unresolved_items: number;
  completed_items: number;
  failed_items: number;
  review_items: number;
  queued_items: number;
  paused_items: number;
  running_items: number;
  created: number;
  updated: number;
};

export type OptimizeReadingList = {
  id: number;
  title: string;
  promoted?: boolean;
};

export function defaultOptimizeProfile(): OptimizeProfile {
  return {
    target_format: 'webp',
    mode: 'lossless',
    allow_lossy: false,
    quality: 85,
    cover_policy: 'preserve',
    preserve_dimensions: true,
    skip_already_target_format: true,
    min_savings_percent: 5.0,
    min_savings_bytes: 65536,
    min_psnr_db: 35.0,
    webp_method: 4,
  };
}

export function defaultObserverConfig(): LibraryObserverConfig {
  return {
    enabled: false,
    mode: 'preview',
    write_authorized: false,
    keep_originals: false,
    profile: defaultOptimizeProfile(),
  };
}

export function canStartWriteBatch(
  preview: OptimizePreviewResult | null,
  profile: OptimizeProfile,
  confirmWrite: boolean,
): boolean {
  if (!preview || preview.eligible_count <= 0 || !confirmWrite) {
    return false;
  }
  if (profile.mode === 'lossy' && !profile.allow_lossy) {
    return false;
  }
  return true;
}

export async function sessionOptimizeRequest<T>(
  path: string,
  method: 'GET' | 'POST' = 'GET',
  body?: unknown,
  signal?: AbortSignal,
): Promise<T> {
  const gen = getAuthGeneration();
  const headers: Record<string, string> =
    method === 'POST' ? { ...adminActionHeaders } : {};
  if (body !== undefined) {
    headers['Content-Type'] = 'application/json';
  }
  const response = await fetch(`/api/optimize${path}`, {
    method,
    headers,
    body: body !== undefined ? JSON.stringify(body) : undefined,
    credentials: 'same-origin',
    signal,
  });
  if (getAuthGeneration() !== gen) {
    throw new Error('Request cancelled due to session change');
  }
  if (!response.ok) {
    const err = new OpsRequestError(response.status);
    try {
      const parsed = (await response.json()) as { detail?: string };
      if (parsed.detail) err.message = parsed.detail;
    } catch {
      // Keep default status detail.
    }
    throw err;
  }
  return (await response.json()) as T;
}
