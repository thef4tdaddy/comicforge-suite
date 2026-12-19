<script lang="ts">
  import { resolve } from '$app/paths';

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
  };

  const services = ['kapowarr', 'kavita'] as const;
  const credentials: { key: Credential; label: string }[] = [
    { key: 'kapowarr_api_key', label: 'Kapowarr API key' },
    { key: 'kavita_api_key', label: 'Kavita API key' },
    { key: 'comicvine_api_key', label: 'ComicVine API key' },
    { key: 'discord_webhook', label: 'Discord webhook URL' },
    { key: 'webhook_token', label: 'Webhook token' },
  ];
  let token = $state('');
  let data = $state<Snapshot | null>(null);
  let savedSettings = $state('');
  let pending = $state<Partial<Record<Credential, string | null>>>({});
  let libraryId = $state('');
  let libraryRoot = $state('');
  let volumeIds = $state<Record<string, string>>({});
  let notice = $state('');
  let busy = $state(false);
  let portable = $state('');
  let confirmDestructive = $state(false);
  let isDestructive = $derived(
    Boolean(
      data &&
      (data.settings.processing_mode === 'write' ||
        data.settings.remove_cbr_source ||
        data.settings.retention.mode === 'write'),
    ),
  );
  let hasChanges = $derived(
    Boolean(
      data &&
      (JSON.stringify(data.settings) !== savedSettings ||
        Object.keys(pending).length > 0),
    ),
  );

  async function request(
    path = '',
    method = 'GET',
    body?: unknown,
  ): Promise<Response> {
    return fetch('/api/settings' + path, {
      method,
      headers: {
        Authorization: 'Bearer ' + token,
        'Content-Type': 'application/json',
      },
      cache: 'no-store',
      ...(body === undefined ? {} : { body: JSON.stringify(body) }),
    });
  }

  async function load() {
    if (isDestructive && !confirmDestructive) {
      notice = 'Confirm destructive/write settings below before saving.';
      return;
    }
    busy = true;
    notice = '';
    try {
      const response = await request();
      if (!response.ok) throw new Error('Could not unlock settings.');
      data = (await response.json()) as Snapshot;
      savedSettings = JSON.stringify(data.settings);
      pending = {};
      volumeIds = {};
    } catch {
      data = null;
      notice =
        'Could not unlock settings. Check the local admin token and backend.';
    } finally {
      busy = false;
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

  async function save() {
    if (!data) return;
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
    if (isDestructive && !confirmDestructive) {
      notice = 'Confirm destructive/write settings below before saving.';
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
      if (!response.ok) {
        notice =
          response.status === 409
            ? 'Settings changed or a registered library cannot be remapped. Reload and try again.'
            : 'Settings not saved. Check numeric limits, endpoints and mounted library paths.';
        return;
      }
      data = (await response.json()) as Snapshot;
      savedSettings = JSON.stringify(data.settings);
      pending = {};
      volumeIds = {};
      confirmDestructive = false;
      notice = 'Settings saved.';
    } catch {
      notice = 'Could not save settings. No success was confirmed.';
    } finally {
      busy = false;
    }
  }

  async function connection(service: 'kapowarr' | 'kavita') {
    if (isDestructive && !confirmDestructive) {
      notice = 'Confirm destructive/write settings below before saving.';
      return;
    }
    busy = true;
    try {
      const response = await request('/test/' + service, 'POST');
      const result = response.ok ? await response.json() : null;
      notice =
        result?.status === 'connected'
          ? 'Connection verified.'
          : 'Connection unavailable; save the endpoint and credential first.';
    } catch {
      notice = 'Connection test unavailable.';
    } finally {
      busy = false;
    }
  }

  async function exportConfig() {
    try {
      const response = await request('/export');
      if (!response.ok) throw new Error();
      portable = JSON.stringify(await response.json(), null, 2);
      notice = 'Export generated without credentials.';
    } catch {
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

  function lock() {
    data = null;
    savedSettings = '';
    token = '';
    pending = {};
    volumeIds = {};
    portable = '';
    notice = '';
  }
</script>

<svelte:head><title>Settings · ComicForge</title></svelte:head>

<main>
  <header>
    <a href={resolve('/')}>ComicForge</a>
    <a href={resolve('/operations')}>Operations</a>
    <h1>Settings</h1>
    {#if data}<button onclick={lock}>Lock settings</button>{/if}
  </header>
  {#if !data}
    <section>
      <h2>Unlock configuration</h2>
      <p>
        Enter the local administrator token from the persistent state directory.
        It is not saved in the browser.
      </p>
      <label>
        Admin token <input
          type="password"
          bind:value={token}
          autocomplete="off"
        />
      </label>
      <button disabled={busy || !token} onclick={load}>Unlock</button>
    </section>
  {:else}
    {#if !data.setup_complete}<p>
        Add your first mounted comic library to finish setup.
      </p>{/if}
    <section>
      <h2>Libraries</h2>
      <p>
        Paths are inside the server or container. Registered roots cannot be
        removed or remapped yet.
      </p>
      {#each data.settings.libraries as library (library.id)}
        <div class="library">
          <strong>{library.id}</strong><code>ComicForge: {library.root}</code>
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
                  values.length && values.every((value) => /^\d+$/.test(value))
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
        Mounted path <input bind:value={libraryRoot} placeholder="/comics" />
      </label>
      <button onclick={addLibrary}>Add to configuration</button>
    </section>
    <section>
      <h2>Processing defaults</h2>
      <label>
        Default processing mode
        <select bind:value={data.settings.processing_mode}>
          <option value="preview">Preview only</option>
          <option value="write">
            Write (still requires per-job authorization)
          </option>
        </select>
      </label>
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
        <input type="checkbox" bind:checked={data.settings.convert_cbr} /> Allow CBR
        conversion in explicitly authorized jobs
      </label>
      <label class="check">
        <input
          type="checkbox"
          bind:checked={data.settings.remove_cbr_source}
          disabled={!data.settings.convert_cbr}
        /> Remove CBR source after verified conversion
      </label>
      <p>
        These are saved defaults; automatic processing and source removal are
        not active in this release.
      </p>
      <h3>Modules</h3>
      {#each Object.entries(data.settings.modules) as [module, enabled] (module)}
        <label class="check">
          <input
            type="checkbox"
            checked={enabled}
            onchange={(event) => {
              data!.settings.modules[module as keyof Modules] =
                event.currentTarget.checked;
            }}
          />
          Enable {module}
        </label>
      {/each}
      <h3>Retention</h3>
      <label>
        Retention mode
        <select bind:value={data.settings.retention.mode}>
          <option value="off">Off</option>
          <option value="preview">Preview only</option>
          <option value="write">Write</option>
        </select>
      </label>
      <label>
        Minimum age in days <input
          type="number"
          min="1"
          max="36500"
          bind:value={data.settings.retention.minimum_age_days}
        />
      </label>
      <label>
        Keep reading list ID (optional) <input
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
      <label>
        Retention interval seconds <input
          type="number"
          min="60"
          max="604800"
          bind:value={data.settings.retention.interval_seconds}
        />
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
        Retention defaults to off and requires explicit authorization before
        performing deletions.
      </p>
    </section>
    <section>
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
          <label class="check">
            <input
              type="checkbox"
              bind:checked={data.settings[service].enabled}
            /> Enable preference for future job integration
          </label>
          <label>
            Confirmed account identity (optional)
            <input
              value={data.settings[service].confirmed_identity ?? ''}
              oninput={(event) => {
                const value = event.currentTarget.value.trim();
                data!.settings[service].confirmed_identity = value || null;
              }}
              placeholder="Confirm this identity against the connected service"
            />
          </label>
          <button disabled={busy} onclick={() => connection(service)}>
            Test saved connection
          </button>
        </div>
      {/each}
      <label class="check">
        <input type="checkbox" bind:checked={data.settings.discord_enabled} />
        Enable Discord notifications (not supported yet)
      </label>
      {#each credentials as item (item.key)}
        <div class="credential">
          <label>
            {item.label} ({data.credentials[item.key]})
            <input
              type="password"
              autocomplete="off"
              disabled={data.credentials[item.key] === 'external'}
              value={pending[item.key] ?? ''}
              oninput={(e) => {
                const value = e.currentTarget.value;
                if (value) pending[item.key] = value;
                else delete pending[item.key];
              }}
            />
          </label>
          <button
            disabled={data.credentials[item.key] === 'external'}
            onclick={() => {
              pending[item.key] = null;
            }}
          >
            Remove on save
          </button>
          {#if pending[item.key] === null}<span>Removal staged</span>{/if}
        </div>
      {/each}
      <p>
        ComicVine and notification credentials are stored for future module
        wiring; connection tests are available for Kapowarr and Kavita only.
      </p>
    </section>
    <section>
      <h2>Configuration import / export</h2>
      <p>
        Exports omit credentials. Imported settings are staged until you save.
      </p>
      <label>
        Settings JSON <textarea rows="7" bind:value={portable}></textarea>
      </label>
      {#if isDestructive}
        <label class="check">
          <input type="checkbox" bind:checked={confirmDestructive} />
          I confirm saving write / source-removal / retention-write settings
        </label>
      {/if}
      <div class="actions">
        <button onclick={exportConfig}>
          Export saved configuration
        </button><button onclick={stageImport}>Stage import</button>
      </div>
    </section>
    {#if isDestructive}
      <label class="check">
        <input type="checkbox" bind:checked={confirmDestructive} />
        I confirm saving write / source-removal / retention-write settings
      </label>
    {/if}
    <div class="actions">
      <span>
        {hasChanges
          ? 'Unsaved changes staged'
          : `Saved revision ${data.revision}`}
      </span>
      <button class="primary" disabled={busy} onclick={save}>
        Save settings
      </button><button disabled={busy} onclick={load}>
        Reload saved settings
      </button>
    </div>
  {/if}
  <p role="status">{notice}</p>
</main>

<style>
  :global(body) {
    margin: 0;
    background: #101222;
    color: #f7f3eb;
    font-family: system-ui, sans-serif;
  }
  main {
    max-width: 54rem;
    margin: 0 auto;
    padding: 2rem 1.25rem 4rem;
  }
  header {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 1rem;
  }
  header a {
    color: #ffd477;
    text-decoration: none;
    font-weight: 750;
  }
  h1 {
    flex: 1;
    margin: 0;
  }
  section {
    background: #191c31;
    border: 1px solid #373a55;
    border-radius: 0.8rem;
    padding: 1.25rem;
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
</style>
