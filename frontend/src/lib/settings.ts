export type IntegrationService = 'kapowarr' | 'kavita';

export type IdentityStatus = 'matched' | 'unconfirmed' | 'mismatch' | 'unknown';

export type ConnectionTestResult = {
  status: 'connected' | 'unavailable' | 'stale';
  detected_identity?: string | null;
  confirmed_identity?: string | null;
  identity_status?: IdentityStatus;
  accessible_libraries?: number | null;
  reason?: string;
};

export type DiscordTestResult = {
  status: 'sent' | 'unavailable' | 'stale';
  reason?: string;
};

export type IdentityStatusView = {
  tone: 'ok' | 'warn' | 'error';
  summary: string;
  detail: string;
  canConfirm: boolean;
  allowManualFallback: boolean;
};

function serviceLabel(service: IntegrationService): string {
  return service === 'kapowarr' ? 'Kapowarr' : 'Kavita';
}

export function formatIdentityStatus(
  service: IntegrationService,
  result: ConnectionTestResult,
): IdentityStatusView {
  const label = serviceLabel(service);

  if (result.status === 'stale') {
    return {
      tone: 'warn',
      summary: `${label} test result is stale — retest required.`,
      detail:
        'Settings changed while the connection test was running. Save or reload settings and run the test again before confirming identity.',
      canConfirm: false,
      allowManualFallback: false,
    };
  }

  if (result.status !== 'connected') {
    return {
      tone: 'error',
      summary: `${label} connection unavailable.`,
      detail: 'Save the server URL and API key first, then test again.',
      canConfirm: false,
      allowManualFallback: false,
    };
  }

  const librariesNote =
    typeof result.accessible_libraries === 'number'
      ? ` Accessible libraries: ${result.accessible_libraries}.`
      : '';
  const detected = result.detected_identity ?? null;
  const confirmed = result.confirmed_identity ?? null;
  const status: IdentityStatus = result.identity_status ?? 'unknown';

  if (status === 'matched' && detected) {
    return {
      tone: 'ok',
      summary: `${label} connected — confirmed identity matches (${detected}).`,
      detail: `Operational actions and retention history remain scoped to this confirmed account.${librariesNote}`,
      canConfirm: false,
      allowManualFallback: false,
    };
  }

  if (status === 'unconfirmed' && detected) {
    return {
      tone: 'warn',
      summary: `${label} connected — detected identity "${detected}" is not confirmed yet.`,
      detail: `Confirm this detected identity and save settings to bind account scope and retention history to this ${label} instance.${librariesNote}`,
      canConfirm: true,
      allowManualFallback: false,
    };
  }

  if (status === 'mismatch' && detected) {
    return {
      tone: 'error',
      summary: `${label} identity mismatch — fail closed.`,
      detail: `Detected "${detected}", but saved confirmed identity is "${confirmed ?? 'unset'}". Changing the confirmed identity switches the retention account scope and isolates previous or migrated retention history. Verify you are connected to the intended account before confirming and saving.${librariesNote}`,
      canConfirm: true,
      allowManualFallback: false,
    };
  }

  return {
    tone: 'warn',
    summary: `${label} connected — automatic identity detection unavailable.`,
    detail: `The connected ${label} server did not expose a stable unique identity. ComicForge will not fabricate an ID; use the manual fallback only if required for your deployment.${librariesNote}`,
    canConfirm: false,
    allowManualFallback: true,
  };
}

export function confirmDetectedIdentity(
  target: { confirmed_identity: string | null },
  result: ConnectionTestResult | null | undefined,
): boolean {
  if (!result || result.status !== 'connected') return false;
  const detected = result.detected_identity?.trim();
  if (!detected) return false;
  target.confirmed_identity = detected;
  return true;
}

export function formatDiscordTestResult(
  httpStatus: number,
  body: DiscordTestResult | null,
): string {
  if (httpStatus === 422) {
    return 'Save a Discord webhook URL first before sending a test notification.';
  }
  if (httpStatus === 401) {
    return 'Admin authorization required. Unlock settings and try again.';
  }
  if (httpStatus >= 200 && httpStatus < 300 && body?.status === 'stale') {
    return 'Settings changed while testing Discord; save or reload and test again.';
  }
  if (httpStatus >= 200 && httpStatus < 300 && body?.status === 'sent') {
    return 'Discord test notification sent.';
  }
  return 'Discord test notification failed. Verify the saved webhook URL and network connectivity.';
}

export type DestructiveSlice = {
  processing_mode: 'preview' | 'write';
  convert_cbr: boolean;
  remove_cbr_source: boolean;
  retention: { mode: 'off' | 'preview' | 'write' };
};

export function newlyDestructiveActions(
  saved: DestructiveSlice | null,
  current: DestructiveSlice | null,
): string[] {
  if (!current) return [];
  const actions: string[] = [];
  if (current.processing_mode !== 'write') return [];
  const wasWriting = saved?.processing_mode === 'write';
  if (
    current.convert_cbr &&
    current.remove_cbr_source &&
    !(wasWriting && saved.convert_cbr && saved.remove_cbr_source)
  ) {
    actions.push('Enable CBR source file removal after verified conversion');
  }
  if (
    current.retention.mode === 'write' &&
    !(wasWriting && saved.retention.mode === 'write')
  ) {
    actions.push('Enable retention write mode (verified file deletion)');
  }
  return actions;
}

export type WebhookStatus = {
  configured: boolean;
  source: 'configured' | 'external' | 'missing';
  masked_token: string | null;
  verified: boolean;
  last_received_at: number | null;
  endpoint_path_template: string;
};
