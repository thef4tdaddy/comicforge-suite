import { describe, expect, it, vi } from 'vitest';
import {
  formatCyclePhase,
  formatNextRun,
  formatTimestamp,
  opsRequest,
} from './ops';

describe('opsRequest', () => {
  it('sends bearer authorization with no-store cache', async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({ mode: 'preview' }),
    });
    const result = await opsRequest<{ mode: string }>(
      'admin-tok',
      '/dashboard',
      'GET',
      fetchMock as unknown as typeof fetch,
    );
    expect(result).toEqual({ mode: 'preview' });
    expect(fetchMock).toHaveBeenCalledWith('/api/ops/dashboard', {
      method: 'GET',
      headers: {
        Authorization: 'Bearer admin-tok',
        Accept: 'application/json',
      },
      cache: 'no-store',
    });
  });

  it('rejects unsuccessful responses', async () => {
    const fetchMock = vi.fn().mockResolvedValue({ ok: false, status: 401 });
    await expect(
      opsRequest(
        'bad',
        '/dashboard',
        'GET',
        fetchMock as unknown as typeof fetch,
      ),
    ).rejects.toThrow('401');
  });

  it('formats null timestamps cleanly', () => {
    expect(formatTimestamp(null)).toBe('Never');
  });

  it('formats readable phase labels including archive_planning', () => {
    expect(formatCyclePhase('archive_planning')).toBe(
      'Planning archive changes',
    );
    expect(formatCyclePhase('snapshot_fetch')).toBe(
      'Fetching Kapowarr snapshot',
    );
    expect(formatCyclePhase('custom_phase')).toBe('custom phase');
    expect(formatCyclePhase(null)).toBe('Idle');
  });

  it('shows Cycle in progress while running and restores countdown when idle', () => {
    expect(
      formatNextRun({
        last_status: 'running',
        next_run_seconds: 120,
        delay_reason: 'fallback_poll',
      }),
    ).toBe('Cycle in progress');

    expect(
      formatNextRun({
        last_status: 'completed',
        next_run_seconds: 42.4,
        delay_reason: 'fallback_poll',
      }),
    ).toBe('in 42s');

    expect(
      formatNextRun({
        last_status: 'idle',
        next_run_seconds: null,
        delay_reason: null,
      }),
    ).toBe('Manual / idle');
  });
});
