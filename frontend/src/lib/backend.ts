export interface BackendVersion {
  name: string;
  version: string;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null;
}

export async function fetchBackendStatus(
  fetcher: typeof fetch = fetch,
): Promise<BackendVersion> {
  const healthResponse = await fetcher('/api/health');
  if (!healthResponse.ok) {
    throw new Error('The backend health check failed.');
  }

  const health: unknown = await healthResponse.json();
  if (!isRecord(health) || health.status !== 'ok') {
    throw new Error('The backend returned an invalid health response.');
  }

  const versionResponse = await fetcher('/api/version');
  if (!versionResponse.ok) {
    throw new Error('The backend version check failed.');
  }

  const version: unknown = await versionResponse.json();
  if (
    !isRecord(version) ||
    typeof version.name !== 'string' ||
    typeof version.version !== 'string'
  ) {
    throw new Error('The backend returned an invalid version response.');
  }

  return { name: version.name, version: version.version };
}
