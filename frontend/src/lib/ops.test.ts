import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  OpsRequestError,
  createNextRunTicker,
  formatArchivePlanningActivity,
  formatCyclePhase,
  formatJobOutcome,
  formatJobTitle,
  formatLatestJob,
  formatNextRun,
  formatRelativeTime,
  formatTimestamp,
  opsRequest,
  type OpsJob,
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
        'X-ComicForge-Request': '1',
        Accept: 'application/json',
      },
      cache: 'no-store',
    });
  });

  it('rejects unsuccessful responses with status preserved', async () => {
    const fetchMock = vi.fn().mockResolvedValue({ ok: false, status: 401 });
    let caught: unknown;
    try {
      await opsRequest(
        'bad',
        '/dashboard',
        'GET',
        fetchMock as unknown as typeof fetch,
      );
    } catch (error) {
      caught = error;
    }
    expect(caught).toBeInstanceOf(OpsRequestError);
    expect((caught as OpsRequestError).status).toBe(401);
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

  it('shows Cycle in progress while running and computes countdown from next_cycle_at', () => {
    const nowMs = 1_700_000_000_000;
    expect(
      formatNextRun(
        {
          last_status: 'running',
          next_cycle_at: 1_700_000_120,
          next_run_seconds: 120,
          delay_reason: 'fallback_poll',
        },
        nowMs,
      ),
    ).toBe('Cycle in progress');

    expect(
      formatNextRun(
        {
          last_status: 'completed',
          next_cycle_at: 1_700_000_042.2,
          next_run_seconds: 99,
          delay_reason: 'fallback_poll',
        },
        nowMs,
      ),
    ).toBe('in 43s');

    expect(
      formatNextRun(
        {
          last_status: 'completed',
          next_cycle_at: 1_700_000_000,
          next_run_seconds: 0,
          delay_reason: 'fallback_poll',
        },
        nowMs,
      ),
    ).toBe('Due now');

    expect(
      formatNextRun(
        {
          last_status: 'completed',
          next_cycle_at: 1_699_999_995,
          next_run_seconds: 0,
          delay_reason: 'fallback_poll',
        },
        nowMs,
      ),
    ).toBe('Due now');

    expect(
      formatNextRun(
        {
          last_status: 'completed',
          next_cycle_at: null,
          next_run_seconds: 42.4,
          delay_reason: 'fallback_poll',
        },
        nowMs,
      ),
    ).toBe('in 42s');

    expect(
      formatNextRun(
        {
          last_status: 'idle',
          next_cycle_at: null,
          next_run_seconds: null,
          delay_reason: null,
        },
        nowMs,
      ),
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

describe('createNextRunTicker', () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  it('advances countdown once per second without another API request, catches up after background jumps, shows Due now at zero, picks up schedule changes, and cleans up on stop', async () => {
    vi.useFakeTimers();
    const baseMs = 1_700_000_000_000;
    vi.setSystemTime(baseMs);

    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({
        lifecycle: {
          last_status: 'completed',
          next_cycle_at: baseMs / 1000 + 10,
          next_run_seconds: 10,
          delay_reason: 'fallback_poll',
        },
      }),
    });

    const dash = await opsRequest<{
      lifecycle: {
        last_status: string;
        next_cycle_at: number | null;
        next_run_seconds: number | null;
        delay_reason: string | null;
      };
    }>('admin-tok', '/dashboard', 'GET', fetchMock as unknown as typeof fetch);

    const labels: string[] = [];
    const ticker = createNextRunTicker((label) => {
      labels.push(label);
    });

    ticker.update(dash.lifecycle);
    expect(labels.at(-1)).toBe('in 10s');
    expect(fetchMock).toHaveBeenCalledTimes(1);

    // Advances every second locally with no additional API requests.
    vi.advanceTimersByTime(1000);
    expect(labels.at(-1)).toBe('in 9s');
    vi.advanceTimersByTime(1000);
    expect(labels.at(-1)).toBe('in 8s');
    expect(fetchMock).toHaveBeenCalledTimes(1);

    // Simulates a throttled background tab: clock jumps 5s ahead before next tick.
    vi.setSystemTime(baseMs + 7000);
    vi.advanceTimersByTime(1000);
    expect(labels.at(-1)).toBe('in 2s');
    expect(fetchMock).toHaveBeenCalledTimes(1);

    // Reaches zero before the API reports a new state -> Due now.
    vi.advanceTimersByTime(2000);
    expect(labels.at(-1)).toBe('Due now');
    vi.advanceTimersByTime(2000);
    expect(labels.at(-1)).toBe('Due now');
    expect(fetchMock).toHaveBeenCalledTimes(1);

    // New response with updated schedule immediately replaces the countdown.
    const rescheduledAt = Date.now() / 1000 + 45;
    ticker.update({
      last_status: 'completed',
      next_cycle_at: rescheduledAt,
      next_run_seconds: 45,
      delay_reason: 'fallback_poll',
    });
    expect(labels.at(-1)).toBe('in 45s');
    vi.advanceTimersByTime(1000);
    expect(labels.at(-1)).toBe('in 44s');

    // While a cycle is running, show Cycle in progress and pause countdown ticks.
    ticker.update({
      last_status: 'running',
      next_cycle_at: rescheduledAt,
      next_run_seconds: 44,
      delay_reason: 'fallback_poll',
    });
    expect(labels.at(-1)).toBe('Cycle in progress');
    const countWhileRunning = labels.length;
    vi.advanceTimersByTime(5000);
    expect(labels).toHaveLength(countWhileRunning);

    // Restore scheduled countdown, then clean up on navigation (stop()).
    ticker.update({
      last_status: 'completed',
      next_cycle_at: Date.now() / 1000 + 30,
      next_run_seconds: 30,
      delay_reason: 'fallback_poll',
    });
    expect(labels.at(-1)).toBe('in 30s');
    ticker.stop();
    const countAfterStop = labels.length;
    vi.advanceTimersByTime(5000);
    expect(labels).toHaveLength(countAfterStop);
  });
});

describe('Latest jobs formatting', () => {
  const baseJob: OpsJob = {
    id: 'job-1',
    library_id: 'comics',
    relative_path: 'Saga (2012)/Saga 001 (2012).cbz',
    kind: 'forgetag.automatic',
    mode: 'write',
    status: 'completed',
    attempts: 1,
    max_attempts: 3,
    cancel_requested: false,
    result: null,
    error: null,
  };

  it('uses comic title and issue when available, otherwise archive filename without directory or extension', () => {
    expect(
      formatJobTitle({
        title: 'Saga',
        issue_number: '1',
        relative_path: 'Saga (2012)/Saga 001 (2012).cbz',
      }),
    ).toBe('Saga #1');

    expect(
      formatJobTitle({
        title: 'Saga',
        issue_number: '#12.5',
        relative_path: 'Saga/Saga 12.5.cbz',
      }),
    ).toBe('Saga #12.5');

    expect(
      formatJobTitle({
        title: 'Watchmen',
        issue_number: null,
        relative_path: 'Watchmen/Watchmen.cbz',
      }),
    ).toBe('Watchmen');

    expect(
      formatJobTitle({
        title: null,
        issue_number: null,
        relative_path: 'Marvel/Dr. Strange/Dr. Strange #01 (2024).CBZ',
      }),
    ).toBe('Dr. Strange #01 (2024)');

    expect(
      formatJobTitle({
        relative_path: 'Single.cbr',
      }),
    ).toBe('Single');
  });

  it('only shows Metadata written or Converted to CBZ when confirmed by write job result, and keeps preview vs write distinguishable', () => {
    expect(
      formatJobOutcome({
        status: 'completed',
        mode: 'write',
        result: { action: 'written' },
      }),
    ).toBe('Metadata written');

    expect(
      formatJobOutcome({
        status: 'completed',
        mode: 'write',
        result: { action: 'converted' },
      }),
    ).toBe('Converted to CBZ');

    expect(
      formatJobOutcome({
        status: 'completed',
        mode: 'write',
        result: { action: 'unchanged' },
      }),
    ).toBe('Completed · Write mode');

    expect(
      formatJobOutcome({
        status: 'completed',
        mode: 'write',
        result: null,
      }),
    ).toBe('Completed · Write mode');

    expect(
      formatJobOutcome({
        status: 'completed',
        mode: 'preview',
        result: { action: 'proposed' },
      }),
    ).toBe('Preview completed');

    // Preview mode must never claim Metadata written even if result action were unexpected.
    expect(
      formatJobOutcome({
        status: 'completed',
        mode: 'preview',
        result: { action: 'written' },
      }),
    ).toBe('Preview completed');

    expect(
      formatJobOutcome({
        status: 'review',
        mode: 'preview',
        result: null,
      }),
    ).toBe('Needs review · Preview');

    expect(
      formatJobOutcome({
        status: 'failed',
        mode: 'write',
        result: null,
      }),
    ).toBe('Failed · Write mode');

    expect(
      formatJobOutcome({
        status: 'queued',
        mode: 'preview',
        result: null,
      }),
    ).toBe('Queued · Preview');
  });

  it('formats relative timestamps when available and omits them when absent', () => {
    const nowMs = 1_700_000_000_000;
    expect(formatRelativeTime(1_700_000_000 - 20, nowMs)).toBe('Just now');
    expect(formatRelativeTime(1_700_000_000 - 180, nowMs)).toBe('3m ago');
    expect(formatRelativeTime(1_700_000_000 - 7200, nowMs)).toBe('2h ago');
    expect(formatRelativeTime(1_700_000_000 - 172_800, nowMs)).toBe('2d ago');
    expect(formatRelativeTime(null, nowMs)).toBeNull();
    expect(formatRelativeTime(undefined, nowMs)).toBeNull();

    const summary = formatLatestJob(
      {
        ...baseJob,
        title: 'Saga',
        issue_number: '4',
        result: { action: 'written' },
        updated_at: 1_700_000_000 - 300,
      },
      nowMs,
    );
    expect(summary.title).toBe('Saga #4');
    expect(summary.outcome).toBe('Metadata written');
    expect(summary.relativeTime).toBe('5m ago');
    expect(summary.tone).toBe('ok');
  });
});
