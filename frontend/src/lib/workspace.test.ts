import { describe, expect, it } from 'vitest';
import {
  enabledModules,
  moduleStatus,
  modules,
  settingsModuleStates,
} from './workspace';

describe('workspace module catalog', () => {
  it('contains the full suite and lists only enabled implemented optional modules', () => {
    const states = settingsModuleStates({
      forgetag: true,
      forgeoptimize: false,
      forgeaudit: true,
      forgelists: true,
      forgesync: false,
    });
    expect(modules).toHaveLength(6);
    expect(enabledModules(states).map((module) => module.id)).toEqual([
      'forgetag',
      'forgeaudit',
    ]);
    expect(moduleStatus('forgecore', states)).toBe('Built in');
    expect(moduleStatus('forgeoptimize', states)).toBe('Disabled');
    expect(moduleStatus('forgelists', states)).toBe('Planned');
    expect(enabledModules(null)).toEqual([]);
  });
});
