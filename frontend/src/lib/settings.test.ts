import { describe, expect, it } from 'vitest';
import {
  confirmDetectedIdentity,
  formatDiscordTestResult,
  formatIdentityStatus,
  newlyDestructiveActions,
} from './settings';

describe('formatIdentityStatus', () => {
  it('handles unavailable connections without enabling confirmation', () => {
    const view = formatIdentityStatus('kapowarr', { status: 'unavailable' });
    expect(view.tone).toBe('error');
    expect(view.canConfirm).toBe(false);
    expect(view.allowManualFallback).toBe(false);
  });

  it('formats matched identity with accessible libraries for Kavita', () => {
    const view = formatIdentityStatus('kavita', {
      status: 'connected',
      detected_identity: 'alice (id:1)',
      confirmed_identity: 'alice (id:1)',
      identity_status: 'matched',
      accessible_libraries: 4,
    });
    expect(view.tone).toBe('ok');
    expect(view.canConfirm).toBe(false);
    expect(view.allowManualFallback).toBe(false);
    expect(view.summary).toContain('alice (id:1)');
    expect(view.detail).toContain('Accessible libraries: 4.');
  });

  it('prompts operator to confirm unconfirmed detected identity', () => {
    const view = formatIdentityStatus('kapowarr', {
      status: 'connected',
      detected_identity: 'kap-inst-1',
      confirmed_identity: null,
      identity_status: 'unconfirmed',
      accessible_libraries: null,
    });
    expect(view.tone).toBe('warn');
    expect(view.canConfirm).toBe(true);
    expect(view.allowManualFallback).toBe(false);
    expect(view.detail).toContain('retention history');
  });

  it('warns fail-closed on mismatch with retention account scope explanation', () => {
    const view = formatIdentityStatus('kavita', {
      status: 'connected',
      detected_identity: 'bob (id:2)',
      confirmed_identity: 'alice (id:1)',
      identity_status: 'mismatch',
      accessible_libraries: 2,
    });
    expect(view.tone).toBe('error');
    expect(view.canConfirm).toBe(true);
    expect(view.summary).toContain('mismatch');
    expect(view.detail).toContain('bob (id:2)');
    expect(view.detail).toContain('alice (id:1)');
    expect(view.detail).toContain('retention account scope');
  });

  it('falls back to manual input only when identity is unknown', () => {
    const view = formatIdentityStatus('kapowarr', {
      status: 'connected',
      detected_identity: null,
      confirmed_identity: null,
      identity_status: 'unknown',
      accessible_libraries: null,
    });
    expect(view.tone).toBe('warn');
    expect(view.canConfirm).toBe(false);
    expect(view.allowManualFallback).toBe(true);
    expect(view.detail).toContain('will not fabricate');
  });
});

describe('confirmDetectedIdentity', () => {
  it('applies detected identity only when connected and non-empty', () => {
    const target: { confirmed_identity: string | null } = {
      confirmed_identity: null,
    };
    expect(
      confirmDetectedIdentity(target, {
        status: 'connected',
        detected_identity: null,
        identity_status: 'unknown',
      }),
    ).toBe(false);
    expect(target.confirmed_identity).toBeNull();

    expect(
      confirmDetectedIdentity(target, {
        status: 'connected',
        detected_identity: 'alice (id:1)',
        identity_status: 'unconfirmed',
      }),
    ).toBe(true);
    expect(target.confirmed_identity).toBe('alice (id:1)');
  });
});

describe('formatDiscordTestResult', () => {
  it('returns clear redacted messages for 422, 401, sent, and failure', () => {
    expect(formatDiscordTestResult(422, null)).toContain(
      'Save a Discord webhook URL first',
    );
    expect(formatDiscordTestResult(401, null)).toContain(
      'Admin authorization required',
    );
    expect(formatDiscordTestResult(200, { status: 'sent' })).toBe(
      'Discord test notification sent.',
    );
    const failed = formatDiscordTestResult(200, {
      status: 'unavailable',
      reason: 'discord_delivery_failed',
    });
    expect(failed).toContain('failed');
    expect(failed).not.toContain('https://');
  });
});

describe('newlyDestructiveActions', () => {
  const preview = {
    processing_mode: 'preview' as const,
    convert_cbr: false,
    remove_cbr_source: false,
    retention: { mode: 'off' as const },
  };
  const write = { ...preview, processing_mode: 'write' as const };
  const destructive = {
    ...write,
    convert_cbr: true,
    remove_cbr_source: true,
    retention: { mode: 'write' as const },
  };
  const actions = [
    'Enable CBR source file removal after verified conversion',
    'Enable retention write mode (verified file deletion)',
  ];

  it('allows ordinary saves, automatic writes, and conversion without removal', () => {
    expect(newlyDestructiveActions(preview, preview)).toEqual([]);
    expect(newlyDestructiveActions(preview, write)).toEqual([]);
    expect(
      newlyDestructiveActions(write, { ...write, convert_cbr: true }),
    ).toEqual([]);
  });

  it('confirms destructive actions when they become effective', () => {
    expect(newlyDestructiveActions(write, destructive)).toEqual(actions);
    expect(
      newlyDestructiveActions(
        { ...destructive, processing_mode: 'preview' },
        destructive,
      ),
    ).toEqual(actions);
    expect(
      newlyDestructiveActions(
        { ...destructive, convert_cbr: false },
        destructive,
      ),
    ).toEqual(actions.slice(0, 1));
  });

  it('does not reconfirm actions already enabled or disabled by preview mode', () => {
    expect(newlyDestructiveActions(destructive, destructive)).toEqual([]);
    expect(
      newlyDestructiveActions(preview, {
        ...destructive,
        processing_mode: 'preview',
      }),
    ).toEqual([]);
  });
});

describe('stale connection test handling', () => {
  it('marks stale integration tests as non-confirmable and warns to retest', () => {
    const view = formatIdentityStatus('kapowarr', {
      status: 'stale',
      reason: 'settings_changed_during_test',
    });
    expect(view.tone).toBe('warn');
    expect(view.canConfirm).toBe(false);
    expect(view.summary).toContain('stale');

    const target = { confirmed_identity: null as string | null };
    expect(
      confirmDetectedIdentity(target, {
        status: 'stale',
        detected_identity: 'old-id',
      }),
    ).toBe(false);
    expect(target.confirmed_identity).toBeNull();
  });

  it('formats stale Discord test responses clearly', () => {
    expect(
      formatDiscordTestResult(200, {
        status: 'stale',
        reason: 'settings_changed_during_test',
      }),
    ).toContain('Settings changed');
  });
});
