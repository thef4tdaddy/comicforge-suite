import { describe, expect, it } from 'vitest';
import {
  DEFAULT_DOCKER_WEBHOOK_BASE,
  buildWebhookEndpoint,
  clearAdminToken,
  dashboardPollIntervalMs,
  getAdminToken,
  getAuthGeneration,
  isAdminRequestCurrent,
  setAdminToken,
} from './auth';

describe('in-memory admin token store', () => {
  it('shares token in memory and clears cleanly without persistence', () => {
    clearAdminToken();
    expect(getAdminToken()).toBe('');

    expect(setAdminToken('  local-admin-token-123  ')).toBe(true);
    expect(getAdminToken()).toBe('local-admin-token-123');

    clearAdminToken();
    expect(getAdminToken()).toBe('');
  });

  it('discards settings responses after navigation, token change or lock', () => {
    clearAdminToken();
    const generation = getAuthGeneration();
    expect(isAdminRequestCurrent('token', generation, 'token', false)).toBe(
      true,
    );
    expect(isAdminRequestCurrent('token', generation, 'token', true)).toBe(
      false,
    );
    expect(isAdminRequestCurrent('token', generation, 'other', false)).toBe(
      false,
    );
    clearAdminToken();
    expect(isAdminRequestCurrent('token', generation, 'token', false)).toBe(
      false,
    );
  });

  it('rejects stale async re-unlock after lock increments generation', () => {
    clearAdminToken();
    const genBeforeLock = getAuthGeneration();
    clearAdminToken();

    expect(setAdminToken('stale-token', genBeforeLock)).toBe(false);
    expect(getAdminToken()).toBe('');
  });
});

describe('webhook endpoint builder', () => {
  it('defaults to the Docker-network ComicForge endpoint', () => {
    expect(buildWebhookEndpoint('', 'abc123token')).toBe(
      `${DEFAULT_DOCKER_WEBHOOK_BASE}/hooks/abc123token`,
    );
  });

  it('normalizes trailing slashes on custom Docker/LAN base URLs', () => {
    expect(
      buildWebhookEndpoint('http://192.168.1.50:8000///', 'abc123token'),
    ).toBe('http://192.168.1.50:8000/hooks/abc123token');
  });
});

describe('dashboard auto-refresh interval', () => {
  it('polls rapidly while a cycle is running and slower when idle', () => {
    expect(dashboardPollIntervalMs('running')).toBe(3000);
    expect(dashboardPollIntervalMs('completed')).toBe(15000);
    expect(dashboardPollIntervalMs('failed')).toBe(15000);
    expect(dashboardPollIntervalMs(undefined)).toBe(15000);
  });
});
