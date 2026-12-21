/**
 * In-memory-only admin token sharing across SPA routes (never persisted to
 * localStorage, sessionStorage, or cookies) plus webhook endpoint & polling helpers.
 */

import { readonly, writable } from 'svelte/store';

const unlocked = writable(false);
export const adminUnlocked = readonly(unlocked);

let inMemoryAdminToken = '';
let authGeneration = 0;

export const DEFAULT_DOCKER_WEBHOOK_BASE = 'http://comicforge:8000';

export function getAdminToken(): string {
  return inMemoryAdminToken;
}

export function getAuthGeneration(): number {
  return authGeneration;
}

/**
 * Set the shared in-memory token. When expectedGeneration is provided, refuses
 * stale updates if the user locked or rotated sessions while a request was in flight.
 */
export function setAdminToken(
  token: string,
  expectedGeneration?: number,
): boolean {
  if (
    expectedGeneration !== undefined &&
    expectedGeneration !== authGeneration
  ) {
    return false;
  }
  inMemoryAdminToken = token.trim();
  unlocked.set(Boolean(inMemoryAdminToken));
  return true;
}

export function isAdminRequestCurrent(
  requestToken: string,
  generation: number,
  currentToken: string,
  destroyed: boolean,
): boolean {
  return (
    !destroyed && requestToken === currentToken && generation === authGeneration
  );
}

export function clearAdminToken(): void {
  authGeneration += 1;
  inMemoryAdminToken = '';
  unlocked.set(false);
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
