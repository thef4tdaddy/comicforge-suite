/**
 * In-memory-only admin token sharing across SPA routes (never persisted to
 * localStorage, sessionStorage, or cookies) plus webhook endpoint & polling helpers.
 */

let inMemoryAdminToken = '';

export const DEFAULT_DOCKER_WEBHOOK_BASE = 'http://comicforge:8000';

export function getAdminToken(): string {
  return inMemoryAdminToken;
}

export function setAdminToken(token: string): void {
  inMemoryAdminToken = token.trim();
}

export function clearAdminToken(): void {
  inMemoryAdminToken = '';
}

export function buildWebhookEndpoint(baseUrl: string, token: string): string {
  const cleaned = baseUrl.trim().replace(/\/+$/, '');
  const base = cleaned || DEFAULT_DOCKER_WEBHOOK_BASE;
  return `${base}/hooks/${token}`;
}

export function dashboardPollIntervalMs(
  cycleStatus: string | null | undefined,
): number {
  return cycleStatus === 'running' ? 3000 : 15000;
}
