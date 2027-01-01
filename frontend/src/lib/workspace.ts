import { writable } from 'svelte/store';
import type { ModuleDashboardStatus } from './ops';

import core from '../../../assets/branding/icons/forgecore.svg';
import tag from '../../../assets/branding/icons/forgetag.svg';
import optimize from '../../../assets/branding/icons/forgeoptimize.svg';
import audit from '../../../assets/branding/icons/forgeaudit.svg';
import lists from '../../../assets/branding/icons/forgelists.svg';
import sync from '../../../assets/branding/icons/forgesync.svg';

export const modules = [
  {
    id: 'forgecore',
    label: 'ForgeCore',
    description: 'Shared engine',
    icon: core,
    section: 'libraries',
  },
  {
    id: 'forgetag',
    label: 'ForgeTag',
    description: 'Metadata & CBR',
    icon: tag,
    section: 'processing',
  },
  {
    id: 'forgeoptimize',
    label: 'ForgeOptimize',
    description: 'Image optimization',
    icon: optimize,
    section: 'observer',
  },
  {
    id: 'forgeaudit',
    label: 'ForgeAudit',
    description: 'Audits & retention',
    icon: audit,
    section: 'retention',
  },
  {
    id: 'forgelists',
    label: 'ForgeLists',
    description: 'Reading lists',
    icon: lists,
    section: 'modules',
  },
  {
    id: 'forgesync',
    label: 'ForgeSync',
    description: 'Integrations & export',
    icon: sync,
    section: 'integrations',
  },
] as const;

export type ModuleId = (typeof modules)[number]['id'];
export type ModuleStates = Record<string, ModuleDashboardStatus>;
export const workspaceModules = writable<ModuleStates | null>(null);

export function enabledModules(states: ModuleStates | null) {
  return modules.filter(
    ({ id }) =>
      id !== 'forgecore' && states?.[id]?.enabled && states[id].implemented,
  );
}

export function moduleStatus(
  id: ModuleId,
  states: ModuleStates | null,
): string {
  if (id === 'forgecore') return 'Built in';
  const state = states?.[id];
  if (!state) return 'Unknown';
  if (!state.implemented) return 'Planned';
  return state.enabled ? 'Enabled' : 'Disabled';
}

export function settingsModuleStates(
  flags: Record<string, boolean>,
): ModuleStates {
  return Object.fromEntries(
    Object.entries(flags).map(([id, enabled]) => [
      id,
      {
        enabled,
        implemented: ['forgetag', 'forgeoptimize', 'forgeaudit'].includes(id),
        status: enabled ? 'enabled' : 'disabled',
      },
    ]),
  );
}
