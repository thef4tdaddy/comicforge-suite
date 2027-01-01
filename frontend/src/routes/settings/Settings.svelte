<script lang="ts">
  import { resolve } from '$app/paths';
  import { page } from '$app/state';
  import { workspaceModules, settingsModuleStates } from '../../lib/workspace';
  import { onMount } from 'svelte';

  let { observerOnly = false }: { observerOnly?: boolean } = $props();

  onMount(() => {
    if (!observerOnly) return;
    signedIn = true;
    void load();
  });
  import AdminSignIn from '../../lib/AdminSignIn.svelte';
  import { accountRequest, adminActionHeaders } from '../../lib/session';
  import AdminAccount from '../../lib/AdminAccount.svelte';
  const settingsPages = [
    'Libraries',
    'Processing',
    'Retention',
    'Integrations',
    'Notifications',
    'Modules',
    'Import / export',
    'Account',
  ] as const;
  const sectionSlug = (section: (typeof settingsPages)[number]) =>
    section === 'Import / export' ? 'import-export' : section.toLowerCase();
  const settingsPage = $derived(
    observerOnly
      ? 'ForgeOptimize'
      : typeof window !== 'undefined'
        ? (settingsPages.find(
            (section) =>
              sectionSlug(section) === page.url.searchParams.get('section'),
          ) ?? 'Libraries')
        : 'Libraries',
  );
  import { onDestroy } from 'svelte';
  import {
    DEFAULT_DOCKER_WEBHOOK_BASE,
    buildWebhookEndpoint,
    clearAdminToken,
    getAuthGeneration,
  } from '../../lib/auth';
  import {
    defaultObserverConfig,
    defaultOptimizeProfile,
    type LibraryObserverConfig,
    type OptimizeSettingsConfig,
  } from '../../lib/optimize';
  import {
    confirmDetectedIdentity,
    formatDiscordTestResult,
    formatIdentityStatus,
    newlyDestructiveActions,
    type ConnectionTestResult,
    type DiscordTestResult,
    type IdentityStatusView,
    type IntegrationService,
    type WebhookStatus,
  } from '../../lib/settings';

  type Library = {
    id: string;
    root: string;
    kapowarr_root: string | null;
    kavita_root: string | null;
    kapowarr_volume_ids: number[] | null;
  };
  type Integration = {
    url: string;
    enabled: boolean;
    confirmed_identity: string | null;
  };
  type Modules = {
    forgetag: boolean;
    forgeoptimize: boolean;
    forgeaudit: boolean;
    forgelists: boolean;
    forgesync: boolean;
  };
  type Config = {
    libraries: Library[];
    settle_seconds: number;
    poll_seconds: number;
    reconcile_seconds: number | null;
    concurrency: number;
    processing_mode: 'preview' | 'write';
    convert_cbr: boolean;
    remove_cbr_source: boolean;
    modules: Modules;
    discord_enabled: boolean;
    retention: {
      mode: 'off' | 'preview' | 'write';
      minimum_age_days: number;
      keep_list_id: number | null;
      interval_seconds: number;
      max_deletions_per_cycle: number;
    };
    optimize?: OptimizeSettingsConfig;
    kapowarr: Integration;
    kavita: Integration;
  };
  type Credential =
    | 'kapowarr_api_key'
    | 'kavita_api_key'
    | 'comicvine_api_key'
    | 'discord_webhook'
    | 'webhook_token';
  type Snapshot = {
    revision: number;
    settings: Config;
    credentials: Record<Credential, 'configured' | 'external' | 'missing'>;
    setup_complete: boolean;
    disabled_reasons?: string[];
  };

  const services: IntegrationService[] = ['kapowarr', 'kavita'];
  const serviceCredentialKey: Record<IntegrationService, Credential> = {
    kapowarr: 'kapowarr_api_key',
    kavita: 'kavita_api_key',
  };
  const credentialLabels: Record<Credential, string> = {
    kapowarr_api_key: 'Kapowarr API key',
    kavita_api_key: 'Kavita API key',
    comicvine_api_key: 'ComicVine API key',
    discord_webhook: 'Discord webhook URL',
    webhook_token: 'Inbound webhook token',
  };
  const moduleDescriptions: Record<keyof Modules, string> = {
    forgetag: 'ForgeTag — Metadata tagging & CBR conversion (active)',
    forgeaudit: 'ForgeAudit — Opt-in retention & library checks (active)',
    forgeoptimize:
      'ForgeOptimize — Image optimization (explicit batches & opt-in Observer)',
    forgelists: 'ForgeLists — Reading orders & CBL (planned)',
    forgesync: 'ForgeSync — Library queries and reading-list exports (planned)',
  };
  let keepLists = $state<{ id: number; title: string }[]>([]);
  let verifiedKeep = $state<{
    id: number;
    title: string;
    protected_chapters: number;
    revision: number;
  } | null>(null);
  let keepNotice = $state('');
  let signedIn = $state(false);
  let data = $state<Snapshot | null>(null);
  let savedSettings = $state('');
  let pending = $state<Partial<Record<Credential, string | null>>>({});
  let libraryId = $state('');
  let libraryRoot = $state('');
  let volumeIds = $state<Record<string, string>>({});
  let connectionResults = $state<
    Partial<Record<IntegrationService, ConnectionTestResult>>
  >({});
  let discordNotice = $state('');
  let notice = $state('');
  let busy = $state(false);
  let portable = $state('');
  let confirmedActions = $state('');
  let webhookStatus = $state<WebhookStatus | null>(null);
  let revealedWebhookToken = $state<string | null>(null);
  let webhookBaseUrl = $state(DEFAULT_DOCKER_WEBHOOK_BASE);
  let webhookNotice = $state('');
  let confirmRotateWebhook = $state(false);
  let modalCredential = $state<Credential | null>(null);
  let modalValue = $state('');
  let identityViews = $derived<
    Partial<Record<IntegrationService, IdentityStatusView>>
  >({
    kapowarr: connectionResults.kapowarr
      ? formatIdentityStatus('kapowarr', connectionResults.kapowarr)
      : undefined,
    kavita: connectionResults.kavita
      ? formatIdentityStatus('kavita', connectionResults.kavita)
      : undefined,
  });
  let destructiveActions = $derived.by(() => {
    if (!data || !savedSettings) return [];
    try {
      return newlyDestructiveActions(
        JSON.parse(savedSettings) as Config,
        data.settings,
      );
    } catch {
      return [];
    }
  });
  let hasChanges = $derived(
    Boolean(
      data &&
      (JSON.stringify(data.settings) !== savedSettings ||
        Object.keys(pending).length > 0),
    ),
  );

  let destroyed = false;

  function captureSession() {
    const generation = getAuthGeneration();
    return {
      generation,
      current: () =>
        signedIn && !destroyed && generation === getAuthGeneration(),
    };
  }

  onDestroy(() => {
    destroyed = true;
  });

  async function request(
    path = '',
    method = 'GET',
    body?: unknown,
  ): Promise<Response> {
    return fetch('/api/settings' + path, {
      method,
      headers: {
        ...adminActionHeaders,
        'Content-Type': 'application/json',
      },
      cache: 'no-store',
      ...(body === undefined ? {} : { body: JSON.stringify(body) }),
    });
  }

  async function loadWebhookStatus() {
    const session = captureSession();
    try {
      const res = await request('/webhook');
      if (res.ok) {
        const status = (await res.json()) as WebhookStatus;
        if (session.current()) webhookStatus = status;
      }
    } catch {
      if (session.current()) webhookStatus = null;
    }
  }

  async function generateWebhookToken() {
    const session = captureSession();
    busy = true;
    webhookNotice = '';
    try {
      const res = await request('/webhook/generate', 'POST');
      if (!session.current()) return;
      if (!res.ok) throw new Error();
      const body = (await res.json()) as {
        generated: boolean;
        token: string;
      };
      if (!session.current()) return;
      revealedWebhookToken = body.token;
      if (data) {
        data.credentials.webhook_token = 'configured';
      }
      await loadWebhookStatus();
      if (!session.current()) return;
      webhookNotice = body.generated
        ? 'Generated new inbound webhook token. Unsaved settings were preserved.'
        : 'Existing webhook token preserved.';
    } catch {
      if (!session.current()) return;
      webhookNotice = 'Could not generate webhook token.';
    } finally {
      if (session.current()) busy = false;
    }
  }

  async function toggleRevealWebhook() {
    const session = captureSession();
    if (revealedWebhookToken) {
      revealedWebhookToken = null;
      return;
    }
    busy = true;
    webhookNotice = '';
    try {
      const res = await request('/webhook/reveal', 'POST');
      if (!session.current()) return;
      if (!res.ok) throw new Error();
      const body = (await res.json()) as { token: string };
      if (!session.current()) return;
      revealedWebhookToken = body.token;
    } catch {
      if (!session.current()) return;
      webhookNotice = 'Could not reveal webhook token.';
    } finally {
      if (session.current()) busy = false;
    }
  }

  async function copyWebhook(fullEndpoint: boolean) {
    const session = captureSession();
    let tok = revealedWebhookToken;
    if (!tok) {
      try {
        const res = await request('/webhook/reveal', 'POST');
        if (!session.current()) return;
        if (!res.ok) throw new Error();
        tok = ((await res.json()) as { token: string }).token;
        if (!session.current()) return;
      } catch {
        if (!session.current()) return;
        webhookNotice = 'Could not load webhook token for copy.';
        return;
      }
    }
    const text = fullEndpoint ? buildWebhookEndpoint(webhookBaseUrl, tok) : tok;
    try {
      await navigator.clipboard.writeText(text);
      if (!session.current()) return;
      webhookNotice = fullEndpoint
        ? 'Copied full webhook endpoint URL.'
        : 'Copied webhook token.';
    } catch {
      if (!session.current()) return;
      webhookNotice =
        'Clipboard unavailable; reveal the token to copy manually.';
    }
  }

  async function rotateWebhookToken() {
    const session = captureSession();
    busy = true;
    webhookNotice = '';
    try {
      const res = await request('/webhook/rotate', 'POST');
      if (!session.current()) return;
      if (!res.ok) throw new Error();
      const body = (await res.json()) as { token: string };
      if (!session.current()) return;
      revealedWebhookToken = body.token;
      confirmRotateWebhook = false;
      await loadWebhookStatus();
      if (!session.current()) return;
      webhookNotice =
        'Webhook token rotated. Update Kapowarr with the new endpoint URL.';
    } catch {
      if (!session.current()) return;
      webhookNotice = 'Could not rotate webhook token.';
    } finally {
      if (session.current()) busy = false;
    }
  }

  function openCredentialModal(key: Credential) {
    modalCredential = key;
    modalValue = pending[key] ?? '';
  }

  function applyCredentialModal() {
    if (!modalCredential) return;
    const trimmed = modalValue.trim();
    if (trimmed) {
      pending[modalCredential] = trimmed;
    }
    modalCredential = null;
    modalValue = '';
  }

  function stageCredentialRemoval(key: Credential) {
    pending[key] = null;
    if (modalCredential === key) {
      modalCredential = null;
      modalValue = '';
    }
  }

  async function load() {
    if (!signedIn) return;
    const session = captureSession();
    busy = true;
    notice = '';
    discordNotice = '';
    try {
      const response = await request();
      if (!response.ok) throw new Error('Could not unlock settings.');
      const snapshot = (await response.json()) as Snapshot;
      if (!session.current()) return;
      data = snapshot;
      workspaceModules.set(settingsModuleStates(snapshot.settings.modules));
      savedSettings = JSON.stringify(data.settings);
      pending = {};
      volumeIds = {};
      connectionResults = {};
      confirmedActions = '';
      revealedWebhookToken = null;
      await loadWebhookStatus();
    } catch {
      if (!session.current()) return;
      data = null;
      if (!observerOnly) workspaceModules.set(null);
      notice = 'Could not load settings. Check your session and backend.';
    } finally {
      if (session.current()) busy = false;
    }
  }

  function addLibrary() {
    if (!data || !libraryId.trim() || !libraryRoot.trim()) return;
    data.settings.libraries.push({
      id: libraryId.trim(),
      root: libraryRoot.trim(),
      kapowarr_root: null,
      kavita_root: null,
      kapowarr_volume_ids: null,
    });
    libraryId = '';
    libraryRoot = '';
  }

  function readObserverConfig(libId: string): LibraryObserverConfig {
    return (
      data?.settings.optimize?.observers?.[libId] ?? defaultObserverConfig()
    );
  }

  function getObserverConfig(libId: string): LibraryObserverConfig {
    if (!data) return defaultObserverConfig();
    if (!data.settings.optimize) {
      data.settings.optimize = {
        worker_concurrency: 1,
        default_profile: defaultOptimizeProfile(),
        observers: {},
      };
    }
    if (!data.settings.optimize.observers[libId]) {
      data.settings.optimize.observers[libId] = defaultObserverConfig();
    }
    return data.settings.optimize.observers[libId];
  }

  function toggleObserver(libId: string, enabled: boolean) {
    const obs = getObserverConfig(libId);
    obs.enabled = enabled;
    if (!enabled) {
      obs.mode = 'preview';
      obs.write_authorized = false;
    }
  }

  async function save() {
    const session = captureSession();
    if (!data) return;
    if (!hasChanges) {
      notice = 'No changes to save.';
      return;
    }
    if (
      Object.values(volumeIds).some(
        (raw) =>
          raw.trim() &&
          raw.split(',').some((value) => !/^\d+$/.test(value.trim())),
      )
    ) {
      notice = 'Volume filters must contain positive comma-separated IDs.';
      return;
    }
    if (data.settings.optimize?.observers) {
      const validIds = new Set(data.settings.libraries.map((lib) => lib.id));
      for (const id of Object.keys(data.settings.optimize.observers)) {
        if (!validIds.has(id)) {
          delete data.settings.optimize.observers[id];
        }
      }
    }
    if (
      destructiveActions.length > 0 &&
      confirmedActions !== destructiveActions.join('|')
    ) {
      notice = 'Confirm the destructive changes listed below before saving.';
      return;
    }
    busy = true;
    notice = '';
    try {
      const response = await request('', 'PUT', {
        revision: data.revision,
        settings: data.settings,
        secrets: pending,
      });
      if (!session.current()) return;
      if (!response.ok) {
        notice =
          response.status === 409
            ? 'Settings changed or a registered library cannot be remapped. Reload and try again.'
            : 'Settings not saved. Check numeric limits, endpoints and mounted library paths.';
        return;
      }
      const snapshot = (await response.json()) as Snapshot;
      if (!session.current()) return;
      data = snapshot;
      workspaceModules.set(settingsModuleStates(snapshot.settings.modules));
      savedSettings = JSON.stringify(data.settings);
      pending = {};
      volumeIds = {};
      connectionResults = {};
      confirmedActions = '';
      notice = 'Settings saved.';
    } catch {
      if (!session.current()) return;
      notice = 'Could not save settings. No success was confirmed.';
    } finally {
      if (session.current()) busy = false;
    }
  }

  async function connection(service: IntegrationService) {
    const session = captureSession();
    busy = true;
    notice = '';
    try {
      const response = await request('/test/' + service, 'POST');
      if (!session.current()) return;
      const result: ConnectionTestResult = response.ok
        ? ((await response.json()) as ConnectionTestResult)
        : { status: 'unavailable' };
      if (!session.current()) return;
      connectionResults[service] = result;
      notice = formatIdentityStatus(service, result).summary;
    } catch {
      if (!session.current()) return;
      connectionResults[service] = { status: 'unavailable' };
      notice = 'Connection test unavailable.';
    } finally {
      if (session.current()) busy = false;
    }
  }

  function applyConfirmedIdentity(service: IntegrationService) {
    if (!data) return;
    const result = connectionResults[service];
    if (!confirmDetectedIdentity(data.settings[service], result)) return;
    const label = service === 'kapowarr' ? 'Kapowarr' : 'Kavita';
    notice =
      result?.identity_status === 'mismatch'
        ? `Staged new confirmed ${label} identity "${data.settings[service].confirmed_identity}". Saving will switch the retention account scope and isolate prior history.`
        : `Staged confirmed ${label} identity "${data.settings[service].confirmed_identity}". Save settings to apply.`;
  }

  async function readKeepLists(verify: boolean) {
    if (!data || busy) return;
    const session = captureSession();
    const revision = data.revision;
    const id = data.settings.retention.keep_list_id;
    if (verify && id === null) return;
    busy = true;
    keepNotice = '';
    verifiedKeep = null;
    if (!verify) keepLists = [];
    try {
      const suffix = verify ? `?list_id=${id}` : '';
      const res = await request(`/retention/keep-lists${suffix}`);
      if (!session.current() || data?.revision !== revision) return;
      if (!res.ok) {
        keepNotice =
          res.status === 422
            ? 'Save an enabled Kavita connection first.'
            : 'Could not read the list from the saved Kavita connection.';
        return;
      }
      const result = await res.json();
      if (!session.current() || data?.revision !== revision) return;
      if (verify) {
        verifiedKeep = { ...result.verified, revision };
      } else {
        keepLists = result.lists;
        if (!keepLists.length)
          keepNotice = 'No reading lists found for this Kavita account.';
      }
    } catch {
      if (session.current()) keepNotice = 'Could not reach ComicForge.';
    } finally {
      if (session.current()) busy = false;
    }
  }

  async function testDiscord() {
    const session = captureSession();
    busy = true;
    discordNotice = '';
    try {
      const response = await request('/test/discord', 'POST');
      if (!session.current()) return;
      let body: DiscordTestResult | null = null;
      if (response.ok) {
        body = (await response.json()) as DiscordTestResult;
      }
      if (!session.current()) return;
      discordNotice = formatDiscordTestResult(response.status, body);
      notice = discordNotice;
    } catch {
      if (!session.current()) return;
      discordNotice =
        'Discord test notification unavailable. Check backend connectivity.';
      notice = discordNotice;
    } finally {
      if (session.current()) busy = false;
    }
  }

  async function exportConfig() {
    const session = captureSession();
    try {
      const response = await request('/export');
      if (!session.current()) return;
      if (!response.ok) throw new Error();
      const exported = await response.json();
      if (!session.current()) return;
      portable = JSON.stringify(exported, null, 2);
      notice = 'Export generated without credentials.';
    } catch {
      if (!session.current()) return;
      notice = 'Export unavailable.';
    }
  }

  function stageImport() {
    if (!data) return;
    try {
      const parsed = JSON.parse(portable);
      if (
        parsed.schema_version !== 1 ||
        !parsed.settings ||
        !Array.isArray(parsed.settings.libraries) ||
        !parsed.settings.libraries.every(
          (library: Library) =>
            library &&
            typeof library.id === 'string' &&
            typeof library.root === 'string' &&
            (library.kapowarr_root === undefined ||
              library.kapowarr_root === null ||
              typeof library.kapowarr_root === 'string') &&
            (library.kavita_root === undefined ||
              library.kavita_root === null ||
              typeof library.kavita_root === 'string') &&
            (library.kapowarr_volume_ids === undefined ||
              library.kapowarr_volume_ids === null ||
              Array.isArray(library.kapowarr_volume_ids)),
        ) ||
        !services.every(
          (service) =>
            parsed.settings[service] &&
            typeof parsed.settings[service].url === 'string' &&
            typeof parsed.settings[service].enabled === 'boolean',
        ) ||
        !['settle_seconds', 'poll_seconds', 'concurrency'].every((field) =>
          Number.isInteger(parsed.settings[field]),
        ) ||
        (parsed.settings.reconcile_seconds !== null &&
          !Number.isInteger(parsed.settings.reconcile_seconds)) ||
        (parsed.settings.processing_mode !== undefined &&
          !['preview', 'write'].includes(parsed.settings.processing_mode)) ||
        (parsed.settings.convert_cbr !== undefined &&
          typeof parsed.settings.convert_cbr !== 'boolean') ||
        (parsed.settings.remove_cbr_source !== undefined &&
          typeof parsed.settings.remove_cbr_source !== 'boolean') ||
        (parsed.settings.discord_enabled !== undefined &&
          typeof parsed.settings.discord_enabled !== 'boolean') ||
        (parsed.settings.modules !== undefined &&
          (!parsed.settings.modules ||
            typeof parsed.settings.modules !== 'object' ||
            Object.values(parsed.settings.modules).some(
              (value) => typeof value !== 'boolean',
            ))) ||
        (parsed.settings.retention !== undefined &&
          (!parsed.settings.retention ||
            !['off', 'preview', 'write'].includes(
              parsed.settings.retention.mode,
            ) ||
            !Number.isInteger(parsed.settings.retention.minimum_age_days)))
      )
        throw new Error();
      const defaults = JSON.parse(savedSettings) as Config;
      const imported = parsed.settings as Partial<Config>;
      data.settings = {
        ...defaults,
        ...imported,
        libraries: imported.libraries!.map((library) => ({
          ...library,
          kapowarr_root: library.kapowarr_root ?? null,
          kavita_root: library.kavita_root ?? null,
          kapowarr_volume_ids: library.kapowarr_volume_ids ?? null,
        })),
        kapowarr: { ...defaults.kapowarr, ...imported.kapowarr },
        kavita: { ...defaults.kavita, ...imported.kavita },
        modules: {
          ...defaults.modules,
          ...imported.modules,
        },
        processing_mode: 'preview',
        remove_cbr_source: false,
        retention: {
          ...defaults.retention,
          ...imported.retention,
          mode: 'off',
        },
      };
      pending = {};
      notice =
        'Imported configuration staged in preview mode; source removal and retention remain off. Review and save to apply.';
    } catch {
      notice = 'Invalid settings export.';
    }
  }
  async function lock() {
    try {
      await accountRequest('/logout', 'POST');
    } catch {
      notice = 'Could not sign out. Try again.';
      return;
    }
    clearAdminToken();
    data = null;
    workspaceModules.set(null);
    savedSettings = '';
    keepLists = [];
    verifiedKeep = null;
    keepNotice = '';
    signedIn = false;
    revealedWebhookToken = null;
    webhookStatus = null;
    webhookNotice = '';
    modalCredential = null;
    modalValue = '';
    confirmRotateWebhook = false;
    busy = false;
    pending = {};
    volumeIds = {};
    confirmedActions = '';
    notice = '';
  }

  function discardChanges() {
    if (!data || !savedSettings) return;
    data.settings = JSON.parse(savedSettings) as Config;
    pending = {};
    volumeIds = {};
    confirmedActions = '';
    notice = 'Staged changes discarded.';
  }
</script>

{#if !data && observerOnly}
  <p role="status">{notice || 'Loading Observer settings…'}</p>
{:else if !data}
  <section class="surface" aria-label="Administrator sign-in">
    <AdminSignIn
      onSignedIn={() => {
        signedIn = true;
        void load();
      }}
    />
  </section>
{:else}
  {#if !observerOnly && !data.setup_complete}<p>
      Add your first mounted comic library to finish setup.
    </p>{/if}
  {#if !observerOnly && data.disabled_reasons && data.disabled_reasons.length > 0}
    <section class="identity-box warn" role="status">
      <strong>Automated processing is currently disabled:</strong>
      <ul>
        {#each data.disabled_reasons as reason (reason)}
          <li>{reason}</li>
        {/each}
      </ul>
    </section>
  {/if}
  <div class={{ 'settings-layout': !observerOnly }}>
    {#if !observerOnly}<nav
        class="settings-pages"
        aria-label="Settings sections"
      >
        {#each settingsPages as section (section)}
          <!-- eslint-disable svelte/no-navigation-without-resolve -- query appended to resolved route -->
          <a
            class="settings-tab"
            aria-current={settingsPage === section ? 'page' : undefined}
            href={resolve('/settings') + '?section=' + sectionSlug(section)}
          >
            {section}
          </a>
          <!-- eslint-enable svelte/no-navigation-without-resolve -->
        {/each}
        <button onclick={lock}>Sign out</button>
      </nav>{/if}
    <div class="settings-content">
      {#if settingsPage === 'Account'}
        <section class="surface"><AdminAccount /></section>
      {:else if settingsPage === 'Libraries'}
        <section class="surface">
          <h2>Libraries</h2>
          <p>
            Paths are inside the server or container. Registered roots cannot be
            removed or remapped yet.
          </p>
          {#each data.settings.libraries as library (library.id)}
            <div class="library">
              <strong>{library.id}</strong><code>
                ComicForge: {library.root}
              </code>
              <label>
                Kapowarr path root <input
                  value={library.kapowarr_root ?? ''}
                  oninput={(event) => {
                    const value = event.currentTarget.value.trim();
                    library.kapowarr_root = value || null;
                  }}
                  placeholder="/kapowarr/comics"
                />
              </label>
              <label>
                Kavita path root <input
                  value={library.kavita_root ?? ''}
                  oninput={(event) => {
                    const value = event.currentTarget.value.trim();
                    library.kavita_root = value || null;
                  }}
                  placeholder="/kavita/comics"
                />
              </label>
              <label>
                Kapowarr volume IDs (optional, comma-separated) <input
                  value={volumeIds[library.id] ??
                    library.kapowarr_volume_ids?.join(', ') ??
                    ''}
                  oninput={(event) => {
                    const raw = event.currentTarget.value;
                    volumeIds[library.id] = raw;
                    const values = raw
                      .split(',')
                      .map((value) => value.trim())
                      .filter(Boolean);
                    library.kapowarr_volume_ids =
                      values.length &&
                      values.every((value) => /^\d+$/.test(value))
                        ? values.map(Number)
                        : values.length
                          ? null
                          : null;
                  }}
                />
              </label>
            </div>
          {/each}
          <label>
            Library ID <input bind:value={libraryId} placeholder="comics" />
          </label>
          <label>
            Mounted path <input
              bind:value={libraryRoot}
              placeholder="/comics"
            />
          </label>
          <button onclick={addLibrary}>Add to configuration</button>
        </section>
      {:else if settingsPage === 'Processing'}
        <section class="surface">
          <h2>Processing defaults</h2>
          <label>
            Default processing mode
            <select bind:value={data.settings.processing_mode}>
              <option value="preview">Preview (read-only)</option>
              <option value="write">Automatic processing (write)</option>
            </select>
          </label>
          <p>
            Automatic processing applies eligible changes. Unsafe or ambiguous
            matches still go to review. Configure retention separately.
          </p>
          <label>
            Settling seconds <input
              type="number"
              min="0"
              max="86400"
              bind:value={data.settings.settle_seconds}
            />
          </label>
          <label>
            Polling seconds <input
              type="number"
              min="60"
              max="86400"
              bind:value={data.settings.poll_seconds}
            />
          </label>
          <label>
            Reconciliation seconds <input
              type="number"
              min="60"
              max="604800"
              value={data.settings.reconcile_seconds ?? ''}
              oninput={(event) => {
                const value = event.currentTarget.value;
                data!.settings.reconcile_seconds = value ? Number(value) : null;
              }}
            />
          </label>
          <label class="check">
            <input
              type="checkbox"
              checked={data.settings.reconcile_seconds !== null}
              onchange={(event) => {
                data!.settings.reconcile_seconds = event.currentTarget.checked
                  ? 3600
                  : null;
              }}
            /> Enable reconciliation
          </label>
          <label>
            Worker concurrency <input
              type="number"
              min="1"
              max="16"
              bind:value={data.settings.concurrency}
            />
          </label>
          <label class="check">
            <input type="checkbox" bind:checked={data.settings.convert_cbr} /> Allow
            CBR conversion in explicitly authorized jobs
          </label>
          <label class="check">
            <input
              type="checkbox"
              bind:checked={data.settings.remove_cbr_source}
              disabled={!data.settings.convert_cbr}
            /> Remove CBR source after verified conversion
          </label>
          <p>
            Preview mode is non-destructive and reports planned changes without
            modifying archives. Write mode runs automatic ForgeTag writes and
            conversions when enabled. CBR source removal only runs when
            explicitly enabled alongside write mode.
          </p>
        </section>
      {:else if settingsPage === 'Modules'}
        <section class="surface">
          <h2>Modules</h2>
          {#each Object.entries(data.settings.modules) as [module, enabled] (module)}
            <div class="module-row">
              <label class="check">
                <input
                  type="checkbox"
                  checked={enabled}
                  onchange={(event) => {
                    data!.settings.modules[module as keyof Modules] =
                      event.currentTarget.checked;
                  }}
                />
                {moduleDescriptions[module as keyof Modules]}
              </label>
              {#if module === 'forgetag'}
                <!-- eslint-disable svelte/no-navigation-without-resolve -- query appended to resolved route -->
                <a
                  class="module-action"
                  href={resolve('/settings') + '?section=processing'}
                >
                  Processing settings
                </a>
                <!-- eslint-enable svelte/no-navigation-without-resolve -->
              {:else if module === 'forgeaudit'}
                <!-- eslint-disable svelte/no-navigation-without-resolve -- query appended to resolved route -->
                <a
                  class="module-action"
                  href={resolve('/settings') + '?section=retention'}
                >
                  Retention settings
                </a>
                <!-- eslint-enable svelte/no-navigation-without-resolve -->
              {:else if module === 'forgesync'}
                <!-- eslint-disable svelte/no-navigation-without-resolve -- query appended to resolved route -->
                <a
                  class="module-action"
                  href={resolve('/settings') + '?section=integrations'}
                >
                  Integration settings
                </a>
                <!-- eslint-enable svelte/no-navigation-without-resolve -->
              {:else if module === 'forgeoptimize' && enabled}
                <a
                  class="module-action"
                  href={resolve('/settings/forgeoptimize')}
                >
                  Open ForgeOptimize
                </a>
              {/if}
            </div>
          {/each}
        </section>
      {:else if settingsPage === 'ForgeOptimize'}
        <section class="surface">
          <h2>Observer settings</h2>
          <p>
            Enabling ForgeOptimize alone schedules zero jobs and starts zero
            writes. Observer mode is a separate per-library toggle (off by
            default) that starts in preview and requires explicit write
            authorization.
          </p>
          {#if data.settings.libraries.length === 0}
            <p>Add a library first to configure Observer mode.</p>
          {:else}
            {#each data.settings.libraries as lib (lib.id)}
              <div class="observer-card">
                <label class="check">
                  <input
                    type="checkbox"
                    checked={readObserverConfig(lib.id).enabled}
                    onchange={(event) =>
                      toggleObserver(lib.id, event.currentTarget.checked)}
                  />
                  Observer enabled for <strong>{lib.id}</strong>
                </label>
                {#if readObserverConfig(lib.id).enabled}
                  <label>
                    Observer mode
                    <select
                      value={readObserverConfig(lib.id).mode}
                      onchange={(event) => {
                        const target = getObserverConfig(lib.id);
                        const nextMode = event.currentTarget.value as
                          'preview' | 'write';
                        target.mode = nextMode;
                        if (nextMode === 'preview') {
                          target.write_authorized = false;
                        }
                      }}
                    >
                      <option value="preview">Preview only</option>
                      <option value="write"> Automatic writes (opt-in) </option>
                    </select>
                  </label>
                  {#if readObserverConfig(lib.id).mode === 'write'}
                    <label class="check">
                      <input
                        type="checkbox"
                        checked={readObserverConfig(lib.id).write_authorized}
                        onchange={(event) => {
                          getObserverConfig(lib.id).write_authorized =
                            event.currentTarget.checked;
                        }}
                      />
                      Authorize automatic optimization writes for {lib.id} with the
                      selected profile
                    </label>
                  {/if}
                  <label>
                    Compression profile
                    <select
                      value={readObserverConfig(lib.id).profile.mode}
                      onchange={(event) => {
                        const target = getObserverConfig(lib.id);
                        const nextComp = event.currentTarget.value as
                          'lossless' | 'lossy';
                        target.profile.mode = nextComp;
                        if (nextComp === 'lossless') {
                          target.profile.allow_lossy = false;
                        }
                      }}
                    >
                      <option value="lossless">
                        Lossless WebP (default)
                      </option>
                      <option value="lossy">Lossy WebP (opt-in)</option>
                    </select>
                  </label>
                  {#if readObserverConfig(lib.id).profile.mode === 'lossy'}
                    <label class="check">
                      <input
                        type="checkbox"
                        checked={readObserverConfig(lib.id).profile.allow_lossy}
                        onchange={(event) => {
                          getObserverConfig(lib.id).profile.allow_lossy =
                            event.currentTarget.checked;
                        }}
                      />
                      Explicitly opt in to lossy compression for {lib.id}
                    </label>
                  {/if}
                  <label class="check">
                    <input
                      type="checkbox"
                      checked={readObserverConfig(lib.id).keep_originals}
                      onchange={(event) => {
                        getObserverConfig(lib.id).keep_originals =
                          event.currentTarget.checked;
                      }}
                    />
                    Keep original archive copies in state backup (trial runs)
                  </label>
                {/if}
              </div>
            {/each}
          {/if}
        </section>
      {:else if settingsPage === 'Retention'}
        <section class="surface">
          <h2>Retention</h2>
          <label>
            Retention mode
            <select bind:value={data.settings.retention.mode}>
              <option value="off">Off</option>
              <option value="preview">Preview only</option>
              <option value="write">Write</option>
            </select>
          </label>
          <label>
            Days after reading completion <input
              type="number"
              min="1"
              max="36500"
              bind:value={data.settings.retention.minimum_age_days}
            />
          </label>
          <div class="integration">
            <h3>Keep list</h3>
            <div class="actions">
              <button disabled={busy} onclick={() => readKeepLists(false)}>
                Load Kavita lists
              </button>
              <button
                disabled={busy || !data.settings.retention.keep_list_id}
                onclick={() => readKeepLists(true)}
              >
                Verify selected list
              </button>
            </div>
            {#if keepLists.length}
              <label>
                Kavita reading list
                <select bind:value={data.settings.retention.keep_list_id}>
                  <option value={null}>Select a list</option>
                  {#if data.settings.retention.keep_list_id && !keepLists.some((list) => list.id === data?.settings.retention.keep_list_id)}
                    <option value={data.settings.retention.keep_list_id}>
                      Current list ID {data.settings.retention.keep_list_id}
                    </option>
                  {/if}
                  {#each keepLists as list (list.id)}
                    <option value={list.id}>{list.title}</option>
                  {/each}
                </select>
              </label>
            {/if}
            <details>
              <summary>
                List ID: {data.settings.retention.keep_list_id ?? 'not set'}
              </summary>
              <label>
                Kavita list ID <input
                  type="number"
                  min="1"
                  value={data.settings.retention.keep_list_id ?? ''}
                  oninput={(event) => {
                    const value = event.currentTarget.value.trim();
                    data!.settings.retention.keep_list_id = value
                      ? Number(value)
                      : null;
                  }}
                />
              </label>
            </details>
            {#if verifiedKeep && verifiedKeep.id === data.settings.retention.keep_list_id && verifiedKeep.revision === data.revision}
              <p role="status">
                <strong>{verifiedKeep.title}</strong> verified using saved
                Kavita settings · {verifiedKeep.protected_chapters} chapters in list.
              </p>
            {/if}
            {#if keepNotice}<p role="status">{keepNotice}</p>{/if}
          </div>
          <label>
            Check retention every
            <select bind:value={data.settings.retention.interval_seconds}>
              {#if data.settings.retention.interval_seconds % 86400 !== 0}
                <option value={data.settings.retention.interval_seconds}>
                  Keep current custom interval
                </option>
              {/if}
              {#each [1, 2, 3, 4, 5, 6, 7] as days (days)}
                <option value={days * 86400}>
                  {days}
                  {days === 1 ? 'day' : 'days'}
                </option>
              {/each}
            </select>
          </label>
          <label>
            Max deletions per cycle <input
              type="number"
              min="1"
              max="100"
              bind:value={data.settings.retention.max_deletions_per_cycle}
            />
          </label>
          <p>
            Eligible comics are evaluated at a scheduled retention check.
            Preview never deletes files.
          </p>
        </section>
      {:else if settingsPage === 'Integrations'}
        <section class="surface">
          <h2>Integrations</h2>
          {#each services as service (service)}
            <div class="integration">
              <h3>{service === 'kapowarr' ? 'Kapowarr' : 'Kavita'}</h3>
              <label>
                Server URL <input
                  bind:value={data.settings[service].url}
                  placeholder="http://server:port"
                />
              </label>
              <div class="credential-inline">
                <p class="hint">
                  {credentialLabels[serviceCredentialKey[service]]}:
                  <strong>
                    {pending[serviceCredentialKey[service]] === null
                      ? 'Removal staged'
                      : pending[serviceCredentialKey[service]]
                        ? 'Update staged'
                        : data.credentials[serviceCredentialKey[service]]}
                  </strong>
                </p>
                <div class="actions">
                  <button
                    disabled={data.credentials[
                      serviceCredentialKey[service]
                    ] === 'external'}
                    onclick={() =>
                      openCredentialModal(serviceCredentialKey[service])}
                  >
                    {data.credentials[serviceCredentialKey[service]] ===
                    'missing'
                      ? 'Set API key'
                      : 'Change API key'}
                  </button>
                  {#if data.credentials[serviceCredentialKey[service]] === 'configured'}
                    <button
                      onclick={() =>
                        stageCredentialRemoval(serviceCredentialKey[service])}
                    >
                      Remove on save
                    </button>
                  {/if}
                </div>
              </div>
              <label class="check">
                <input
                  type="checkbox"
                  bind:checked={data.settings[service].enabled}
                />
                {service === 'kapowarr'
                  ? 'Enable Kapowarr integration'
                  : 'Enable Kavita integration'}
              </label>
              <p class="hint">
                Confirmed identity:
                <code>
                  {data.settings[service].confirmed_identity ?? 'Unset'}
                </code>. Account identity scopes operational deliveries and
                preserves retention history per account.
              </p>
              <div class="actions">
                <button disabled={busy} onclick={() => connection(service)}>
                  Test saved connection
                </button>
                {#if identityViews[service]?.canConfirm && connectionResults[service]?.detected_identity}
                  <button
                    class="primary"
                    disabled={busy}
                    onclick={() => applyConfirmedIdentity(service)}
                  >
                    Confirm detected identity
                  </button>
                {/if}
              </div>
              {#if identityViews[service]}
                <div
                  class="identity-box {identityViews[service].tone}"
                  role="status"
                >
                  <strong>{identityViews[service].summary}</strong>
                  <p>{identityViews[service].detail}</p>
                </div>
              {/if}
              {#if identityViews[service]?.allowManualFallback}
                <label>
                  Manual confirmed identity fallback
                  <input
                    value={data.settings[service].confirmed_identity ?? ''}
                    oninput={(event) => {
                      const value = event.currentTarget.value.trim();
                      data!.settings[service].confirmed_identity =
                        value || null;
                    }}
                    placeholder="Enter a verified instance or account identity"
                  />
                </label>
              {/if}
            </div>
          {/each}
          <div class="integration">
            <h3>Incoming Kapowarr webhook</h3>
            <p class="hint">
              Status:
              <strong>
                {webhookStatus?.verified
                  ? 'Verified'
                  : webhookStatus?.configured
                    ? 'Configured (polling fallback until first event)'
                    : 'Not configured (polling fallback active)'}
              </strong>
              {#if webhookStatus?.last_received_at}
                · Last received:
                {new Date(
                  webhookStatus.last_received_at * 1000,
                ).toLocaleString()}
              {/if}
            </p>
            {#if webhookStatus?.configured}
              <p class="hint">
                Token:
                <code>
                  {revealedWebhookToken ?? webhookStatus.masked_token}
                </code>
              </p>
              <label>
                Webhook base URL (reachable from Kapowarr, e.g. Docker network)
                <input
                  bind:value={webhookBaseUrl}
                  placeholder={DEFAULT_DOCKER_WEBHOOK_BASE}
                />
              </label>
              <p class="hint">
                Endpoint:
                <code>
                  {buildWebhookEndpoint(
                    webhookBaseUrl,
                    revealedWebhookToken ?? '<token>',
                  )}
                </code>
              </p>
              <div class="actions">
                <button disabled={busy} onclick={toggleRevealWebhook}>
                  {revealedWebhookToken ? 'Hide token' : 'Reveal token'}
                </button>
                <button disabled={busy} onclick={() => copyWebhook(false)}>
                  Copy token
                </button>
                <button disabled={busy} onclick={() => copyWebhook(true)}>
                  Copy full endpoint URL
                </button>
                <button
                  type="button"
                  onclick={() => (webhookBaseUrl = DEFAULT_DOCKER_WEBHOOK_BASE)}
                >
                  Use Docker default
                </button>
                {#if typeof window !== 'undefined'}
                  <button
                    type="button"
                    onclick={() => (webhookBaseUrl = window.location.origin)}
                  >
                    Use browser origin
                  </button>
                {/if}
                {#if webhookStatus.source !== 'external'}
                  {#if confirmRotateWebhook}
                    <button
                      class="primary"
                      disabled={busy}
                      onclick={rotateWebhookToken}
                    >
                      Confirm rotate token
                    </button>
                    <button
                      disabled={busy}
                      onclick={() => (confirmRotateWebhook = false)}
                    >
                      Cancel
                    </button>
                  {:else}
                    <button
                      disabled={busy}
                      onclick={() => (confirmRotateWebhook = true)}
                    >
                      Rotate token
                    </button>
                  {/if}
                {/if}
              </div>
            {:else if webhookStatus?.source !== 'external'}
              <div class="actions">
                <button
                  class="primary"
                  disabled={busy}
                  onclick={generateWebhookToken}
                >
                  Generate webhook token
                </button>
              </div>
            {/if}
            {#if webhookNotice}
              <p class="hint" role="status">{webhookNotice}</p>
            {/if}
          </div>
          <div class="integration">
            <h3>ComicVine API key (optional)</h3>
            <p class="hint">
              Status:
              <strong>
                {pending.comicvine_api_key === null
                  ? 'Removal staged'
                  : pending.comicvine_api_key
                    ? 'Update staged'
                    : data.credentials.comicvine_api_key}
              </strong>
              · Optional for future metadata enrichment.
            </p>
            <div class="actions">
              <button
                disabled={data.credentials.comicvine_api_key === 'external'}
                onclick={() => openCredentialModal('comicvine_api_key')}
              >
                {data.credentials.comicvine_api_key === 'missing'
                  ? 'Set API key'
                  : 'Change API key'}
              </button>
              {#if data.credentials.comicvine_api_key === 'configured'}
                <button
                  onclick={() => stageCredentialRemoval('comicvine_api_key')}
                >
                  Remove on save
                </button>
              {/if}
            </div>
          </div>
        </section>
      {:else if settingsPage === 'Notifications'}
        <section class="surface">
          <h2>Notifications</h2>
          <div class="integration">
            <h3>Discord notifications</h3>
            <label class="check">
              <input
                type="checkbox"
                bind:checked={data.settings.discord_enabled}
              />
              Enable Discord notifications
            </label>
            <div class="credential-inline">
              <p class="hint">
                Discord webhook URL:
                <strong>
                  {pending.discord_webhook === null
                    ? 'Removal staged'
                    : pending.discord_webhook
                      ? 'Update staged'
                      : data.credentials.discord_webhook}
                </strong>
              </p>
              <div class="actions">
                <button
                  disabled={data.credentials.discord_webhook === 'external'}
                  onclick={() => openCredentialModal('discord_webhook')}
                >
                  {data.credentials.discord_webhook === 'missing'
                    ? 'Set webhook URL'
                    : 'Change webhook URL'}
                </button>
                {#if data.credentials.discord_webhook === 'configured'}
                  <button
                    onclick={() => stageCredentialRemoval('discord_webhook')}
                  >
                    Remove on save
                  </button>
                {/if}
                <button disabled={busy} onclick={testDiscord}>
                  Send test notification
                </button>
              </div>
            </div>
            {#if discordNotice}
              <p class="hint" role="status">{discordNotice}</p>
            {/if}
          </div>
        </section>
      {:else if settingsPage === 'Import / export'}
        <section class="surface">
          <h2>Configuration import / export</h2>
          <p>
            Exports omit credentials. Imported settings are staged until you
            save.
          </p>
          <label>
            Settings JSON <textarea rows="7" bind:value={portable}></textarea>
          </label>
          <div class="actions">
            <button onclick={exportConfig}>
              Export saved configuration
            </button><button onclick={stageImport}>Stage import</button>
          </div>
        </section>
      {/if}
      <div class={['settings-save-bar', { 'observer-save': observerOnly }]}>
        {#if destructiveActions.length > 0}
          <div class="identity-box warn">
            <strong>Confirm destructive changes before saving:</strong>
            <ul>
              {#each destructiveActions as action (action)}
                <li>{action}</li>
              {/each}
            </ul>
            <label class="check">
              <input
                type="checkbox"
                checked={confirmedActions === destructiveActions.join('|')}
                onchange={(event) => {
                  confirmedActions = event.currentTarget.checked
                    ? destructiveActions.join('|')
                    : '';
                }}
              />
              I confirm these destructive actions
            </label>
          </div>
        {/if}
        <div class="save-bar-row">
          <span class="save-bar-status">
            {hasChanges
              ? 'Unsaved changes staged'
              : `Saved revision ${data.revision}`}
          </span>
          <div class="actions">
            <button
              class="primary"
              disabled={busy || !hasChanges}
              onclick={save}
            >
              {observerOnly ? 'Save Observer settings' : 'Save settings'}
            </button>
            <button disabled={busy || !hasChanges} onclick={discardChanges}>
              Discard changes
            </button>
            <button disabled={busy} onclick={load}>
              Reload saved settings
            </button>
          </div>
        </div>
      </div>
    </div>
  </div>
{/if}
<p role="status">{notice}</p>
{#if modalCredential}
  <div class="modal-backdrop" role="dialog" aria-modal="true">
    <div class="modal-card">
      <h3>Change {credentialLabels[modalCredential]}</h3>
      <p class="hint">
        Enter the new value below. It will be staged and persisted when you
        click Save settings.
      </p>
      <label>
        {credentialLabels[modalCredential]}
        <input
          type="password"
          autocomplete="off"
          bind:value={modalValue}
          placeholder="Paste new credential"
        />
      </label>
      <div class="actions">
        <button
          class="primary"
          disabled={!modalValue.trim()}
          onclick={applyCredentialModal}
        >
          Stage credential
        </button>
        <button
          onclick={() => {
            modalCredential = null;
            modalValue = '';
          }}
        >
          Cancel
        </button>
      </div>
    </div>
  </div>
{/if}

<style>
  .settings-content {
    min-width: 0;
  }

  @media (min-width: 52rem) {
    .settings-layout {
      display: grid;
      grid-template-columns: 11rem minmax(0, 1fr);
      align-items: start;
      gap: 1.1rem;
    }

    .settings-layout .settings-pages {
      position: sticky;
      top: 1rem;
      flex-direction: column;
    }

    .settings-pages :is(button, .settings-tab) {
      text-align: left;
    }
  }

  .settings-pages {
    display: flex;
    flex-wrap: wrap;
    gap: 0.5rem;
    margin-top: 1rem;
  }
  .settings-pages :is(button, .settings-tab):hover {
    border-color: #8b8eaa;
  }

  .settings-pages :is(button, .settings-tab):focus-visible {
    outline: 2px solid #ffd477;
    outline-offset: 2px;
  }

  .settings-pages .settings-tab[aria-current='page'] {
    background: #223650;
    border-color: #b39aff;
    color: #b39aff;
  }
  section {
    margin: 1rem 0;
  }
  h2 {
    margin-top: 0;
  }
  p {
    color: #b6b8cb;
    line-height: 1.5;
  }
  label {
    display: grid;
    gap: 0.4rem;
    margin: 0.85rem 0;
  }
  input:not([type='checkbox']),
  select,
  textarea {
    box-sizing: border-box;
    width: 100%;
    background: #101222;
    border: 1px solid #555978;
    padding: 0.6rem;
    border-radius: 0.4rem;
    color: inherit;
    font: inherit;
  }
  button {
    font: inherit;
    color: inherit;
    border: 1px solid #555978;
    border-radius: 0.4rem;
    background: #292d49;
    padding: 0.6rem 0.9rem;
    cursor: pointer;
  }
  button:disabled {
    opacity: 0.5;
    cursor: not-allowed;
  }
  .primary {
    background: #ffd477;
    color: #101222;
    font-weight: 700;
  }
  .actions {
    display: flex;
    gap: 0.6rem;
    flex-wrap: wrap;
  }
  .settings-save-bar {
    position: sticky;
    bottom: 0;
    z-index: 20;
    margin-top: 1.25rem;
    padding: 0.85rem 1rem;
    border: 1px solid #4d5170;
    border-radius: 0.75rem;
    background: rgb(20 23 43 / 96%);
    backdrop-filter: blur(8px);
    box-shadow: 0 -0.5rem 1.5rem rgb(0 0 0 / 32%);
  }
  .observer-save {
    position: static;
  }
  .save-bar-row {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 0.75rem;
  }
  .save-bar-status {
    color: #d3d4df;
    font-size: 0.9rem;
    font-weight: 600;
  }
  @media (max-width: 40rem) {
    .settings-save-bar {
      padding: 0.75rem;
    }
    .save-bar-row {
      flex-direction: column;
      align-items: stretch;
    }
    .save-bar-row .actions {
      width: 100%;
    }
    .save-bar-row .actions button {
      flex: 1 1 auto;
    }
  }
  .module-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    flex-wrap: wrap;
    gap: 0.5rem 1rem;
    margin-block: 0.6rem;
  }
  .module-action,
  .module-action:visited {
    border: 1px solid #555978;
    border-radius: 0.5rem;
    background: #292d49;
    color: #ffedcb;
    padding: 0.6rem 0.9rem;
    text-decoration: none;
  }
  .module-action:hover {
    color: #ffd477;
  }
  .check {
    display: flex;
    align-items: center;
  }
  .library {
    display: flex;
    gap: 0.8rem;
    overflow-wrap: anywhere;
  }
  .integration,
  .credential {
    border-top: 1px solid #373a55;
    padding: 0.8rem 0;
  }
  .credential-inline {
    margin: 0.5rem 0;
  }
  .hint {
    font-size: 0.92rem;
    margin: 0.6rem 0;
  }
  .identity-box {
    margin: 0.8rem 0;
    padding: 0.75rem 0.9rem;
    border-radius: 0.5rem;
    border: 1px solid #555978;
    background: #14172b;
  }
  .identity-box p {
    margin: 0.35rem 0 0;
  }
  .identity-box.ok {
    border-color: #2ecc71;
  }
  .identity-box.warn {
    border-color: #f1c40f;
  }
  .identity-box.error {
    border-color: #e74c3c;
  }
  .modal-backdrop {
    position: fixed;
    inset: 0;
    display: grid;
    place-items: center;
    background: rgb(5 7 15 / 72%);
    padding: 1rem;
    z-index: 40;
  }
  .modal-card {
    width: min(100%, 28rem);
    padding: 1.25rem;
    border: 1px solid #373a55;
    border-radius: 0.9rem;
    background: #171a30;
  }
  .settings-tab {
    display: block;
    text-decoration: none;
    padding: 0.55rem 0.75rem;
    border-radius: 0.5rem;
    color: #9db0c7;
    background: #223650;
    border: 1px solid transparent;
  }
  .settings-tab[aria-current='page'] {
    font-weight: 650;
  }
</style>
