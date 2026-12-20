import { describe, expect, it, vi } from 'vitest';
import {
  formatArchivePlanningActivity,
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

  it('formats in-batch archive planning activity separately from completed volumes', () => {
    const ts = 1_700_000_123;
    const active = formatArchivePlanningActivity({
      phase: 'archive_planning',
      volumes_processed: 50,
      volumes_total: 347,
      batches_processed: 1,
      archives_inspected: 64,
      last_archive_activity_at: ts,
    });
    expect(active).toEqual({
      inspectedLabel: '64 archives inspected',
      lastActivityLabel: `Last archive activity: ${formatTimestamp(ts)}`,
    });

    // Single large archive updating timestamp while count is still 0.
    const largeArchive = formatArchivePlanningActivity({
      phase: 'archive_planning',
      volumes_processed: 0,
      volumes_total: 347,
      batches_processed: 0,
      archives_inspected: 0,
      last_archive_activity_at: ts,
    });
    expect(largeArchive).toEqual({
      inspectedLabel: '0 archives inspected',
      lastActivityLabel: `Last archive activity: ${formatTimestamp(ts)}`,
    });

    // Singular archive label.
    expect(
      formatArchivePlanningActivity({
        phase: 'archive_planning',
        volumes_processed: 0,
        volumes_total: 10,
        batches_processed: 0,
        archives_inspected: 1,
        last_archive_activity_at: ts,
      })?.inspectedLabel,
    ).toBe('1 archive inspected');

    // Explicit zero count and null timestamp before first observed archive work.
    expect(
      formatArchivePlanningActivity({
        phase: 'archive_planning',
        volumes_processed: 0,
        volumes_total: 347,
        batches_processed: 0,
        archives_inspected: 0,
        last_archive_activity_at: null,
      }),
    ).toEqual({
      inspectedLabel: '0 archives inspected',
      lastActivityLabel: 'Last archive activity: None yet',
    });

    // Older backend responses lacking both fields gracefully omit the activity line.
    expect(
      formatArchivePlanningActivity({
        phase: 'archive_planning',
        volumes_processed: 50,
        volumes_total: 347,
        batches_processed: 1,
      }),
    ).toBeNull();

    // Other phases do not show archive-planning activity.
    expect(
      formatArchivePlanningActivity({
        phase: 'snapshot_fetch',
        volumes_processed: 50,
        volumes_total: 347,
        batches_processed: 1,
        archives_inspected: 0,
        last_archive_activity_at: null,
      }),
    ).toBeNull();
  });
});
