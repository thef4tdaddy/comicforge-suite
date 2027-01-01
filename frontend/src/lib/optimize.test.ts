import { describe, expect, it } from 'vitest';
import {
  canStartWriteBatch,
  defaultObserverConfig,
  defaultOptimizeProfile,
  type OptimizePreviewResult,
} from './optimize';

describe('ForgeOptimize frontend helpers', () => {
  it('defaults to lossless profile and disabled preview-only observer', () => {
    const profile = defaultOptimizeProfile();
    expect(profile.mode).toBe('lossless');
    expect(profile.allow_lossy).toBe(false);
    expect(profile.target_format).toBe('webp');

    const observer = defaultObserverConfig();
    expect(observer.enabled).toBe(false);
    expect(observer.mode).toBe('preview');
    expect(observer.write_authorized).toBe(false);
    expect(observer.profile.mode).toBe('lossless');
  });

  it('requires preview, eligible items, confirmation, and lossy opt-in for write batches', () => {
    const profile = defaultOptimizeProfile();
    const preview: OptimizePreviewResult = {
      scope_type: 'library',
      library_id: 'comics',
      mode: 'write',
      profile,
      profile_hash: 'abc',
      max_archives: 10,
      reading_list: null,
      total_candidates: 2,
      deduplicated_count: 0,
      eligible_count: 2,
      skipped_count: 0,
      unresolved_count: 0,
      eligible: [],
      skipped: [],
      unresolved: [],
    };

    expect(canStartWriteBatch(null, profile, true)).toBe(false);
    expect(canStartWriteBatch(preview, profile, false)).toBe(false);
    expect(
      canStartWriteBatch({ ...preview, eligible_count: 0 }, profile, true),
    ).toBe(false);
    expect(canStartWriteBatch(preview, profile, true)).toBe(true);

    const unoptedLossy = {
      ...profile,
      mode: 'lossy' as const,
      allow_lossy: false,
    };
    expect(canStartWriteBatch(preview, unoptedLossy, true)).toBe(false);

    const optedLossy = {
      ...profile,
      mode: 'lossy' as const,
      allow_lossy: true,
    };
    expect(canStartWriteBatch(preview, optedLossy, true)).toBe(true);
  });
});
