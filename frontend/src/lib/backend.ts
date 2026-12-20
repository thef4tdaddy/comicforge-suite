export type ReadinessStatus = 'ok' | 'degraded' | 'unhealthy';

export interface BackendReadiness {
  status: ReadinessStatus;
  ready: boolean;
  storage: string;
  scheduler: string;
  cycleStatus: string;
}

export interface BackendVersion {
  name: string;
  version: string;
  channel?: string;
  revision?: string;
}

export interface BackendStatus extends BackendVersion, BackendReadiness {}

export type BackendErrorKind = 'transport' | 'not_ready' | 'invalid';

export class BackendConnectionError extends Error {
  readonly kind: BackendErrorKind;
  readonly readiness?: BackendReadiness;

  constructor(
    kind: BackendErrorKind,
    message: string,
    readiness?: BackendReadiness,
  ) {
    super(message);
    this.name = 'BackendConnectionError';
    this.kind = kind;
    this.readiness = readiness;
  }
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null;
}

function parseReadiness(value: unknown): BackendReadiness | null {
  if (!isRecord(value)) {
    return null;
  }
  const { status, ready, storage, scheduler, cycle_status } = value;
  if (
    (status !== 'ok' && status !== 'degraded' && status !== 'unhealthy') ||
    typeof ready !== 'boolean' ||
    typeof storage !== 'string' ||
    typeof scheduler !== 'string' ||
    typeof cycle_status !== 'string'
  ) {
    return null;
  }
  return {
    status,
    ready,
    storage,
    scheduler,
    cycleStatus: cycle_status,
  };
}

export async function fetchBackendStatus(
  fetcher: typeof fetch = fetch,
): Promise<BackendStatus> {
  let readyResponse: Response;
  try {
    readyResponse = await fetcher('/api/health/ready');
  } catch {
    throw new BackendConnectionError(
      'transport',
      'Could not reach the ComicForge backend.',
    );
  }

  let rawReadiness: unknown = null;
  try {
    rawReadiness = await readyResponse.json();
  } catch {
    if (!readyResponse.ok) {
      throw new BackendConnectionError(
        'not_ready',
        'The backend readiness check failed.',
      );
    }
    throw new BackendConnectionError(
      'invalid',
      'The backend returned an invalid readiness response.',
    );
  }

  const readiness = parseReadiness(rawReadiness);
  if (!readyResponse.ok) {
    throw new BackendConnectionError(
      'not_ready',
      'The backend is reachable but not ready.',
      readiness ?? undefined,
    );
  }

  if (!readiness) {
    throw new BackendConnectionError(
      'invalid',
      'The backend returned an invalid readiness response.',
    );
  }

  if (!readiness.ready) {
    throw new BackendConnectionError(
      'not_ready',
      'The backend is reachable but not ready.',
      readiness,
    );
  }

  return { ...(await fetchBackendVersion(fetcher)), ...readiness };
}

export async function fetchBackendVersion(
  fetcher: typeof fetch = fetch,
): Promise<BackendVersion> {
  let versionResponse: Response;
  try {
    versionResponse = await fetcher('/api/version');
  } catch {
    throw new BackendConnectionError(
      'transport',
      'Could not reach the ComicForge version endpoint.',
    );
  }

  if (!versionResponse.ok) {
    throw new BackendConnectionError(
      'invalid',
      'The backend version check failed.',
    );
  }

  let version: unknown;
  try {
    version = await versionResponse.json();
  } catch {
    throw new BackendConnectionError(
      'invalid',
      'The backend returned an invalid version response.',
    );
  }

  if (
    !isRecord(version) ||
    typeof version.name !== 'string' ||
    typeof version.version !== 'string'
  ) {
    throw new BackendConnectionError(
      'invalid',
      'The backend returned an invalid version response.',
    );
  }

  return {
    name: version.name,
    version: version.version,
    ...(typeof version.channel === 'string'
      ? { channel: version.channel }
      : {}),
    ...(typeof version.revision === 'string'
      ? { revision: version.revision }
      : {}),
  };
}
