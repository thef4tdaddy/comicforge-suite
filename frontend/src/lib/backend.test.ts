import { describe, expect, it, vi } from 'vitest';
import { BackendConnectionError, fetchBackendStatus } from './backend';

function response(body: unknown, ok = true, status = ok ? 200 : 503): Response {
  return {
    ok,
    status,
    json: vi.fn().mockResolvedValue(body),
  } as unknown as Response;
}

describe('fetchBackendStatus', () => {
  it('accepts healthy readiness and returns backend name, version, and status', async () => {
    const fetcher = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(
        response({
          status: 'ok',
          ready: true,
          storage: 'ok',
          scheduler: 'running',
          cycle_status: 'completed',
        }),
      )
      .mockResolvedValueOnce(
        response({ name: 'ComicForge', version: '0.1.0' }),
      );

    await expect(fetchBackendStatus(fetcher)).resolves.toEqual({
      name: 'ComicForge',
      version: '0.1.0',
      status: 'ok',
      ready: true,
      storage: 'ok',
      scheduler: 'running',
      cycleStatus: 'completed',
    });
    expect(fetcher.mock.calls.map(([url]) => url)).toEqual([
      '/api/health/ready',
      '/api/version',
    ]);
  });

  it('treats degraded ready=true with disabled scheduler as connected, not unavailable (#99)', async () => {
    const fetcher = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(
        response({
          status: 'degraded',
          ready: true,
          storage: 'ok',
          scheduler: 'disabled',
          cycle_status: 'disabled',
        }),
      )
      .mockResolvedValueOnce(
        response({ name: 'ComicForge', version: '0.1.0' }),
      );

    await expect(fetchBackendStatus(fetcher)).resolves.toEqual({
      name: 'ComicForge',
      version: '0.1.0',
      status: 'degraded',
      ready: true,
      storage: 'ok',
      scheduler: 'disabled',
      cycleStatus: 'disabled',
    });
  });

  it('distinguishes HTTP 503 readiness failures from transport failures', async () => {
    const fetcher = vi.fn<typeof fetch>().mockResolvedValue(
      response(
        {
          status: 'unhealthy',
          ready: false,
          storage: 'ok',
          scheduler: 'crashed',
          cycle_status: 'failed',
        },
        false,
        503,
      ),
    );

    const err = await fetchBackendStatus(fetcher).catch((e: unknown) => e);
    expect(err).toBeInstanceOf(BackendConnectionError);
    expect((err as BackendConnectionError).kind).toBe('not_ready');
    expect((err as BackendConnectionError).readiness).toEqual({
      status: 'unhealthy',
      ready: false,
      storage: 'ok',
      scheduler: 'crashed',
      cycleStatus: 'failed',
    });
    expect(fetcher).toHaveBeenCalledTimes(1);
  });

  it('classifies genuine network errors as transport failures', async () => {
    const fetcher = vi
      .fn<typeof fetch>()
      .mockRejectedValue(new TypeError('Failed to fetch'));

    const err = await fetchBackendStatus(fetcher).catch((e: unknown) => e);
    expect(err).toBeInstanceOf(BackendConnectionError);
    expect((err as BackendConnectionError).kind).toBe('transport');
  });

  it('rejects malformed readiness and version payloads as invalid', async () => {
    const badReady = vi
      .fn<typeof fetch>()
      .mockResolvedValue(response({ status: 'down' }));
    const err1 = await fetchBackendStatus(badReady).catch((e: unknown) => e);
    expect(err1).toBeInstanceOf(BackendConnectionError);
    expect((err1 as BackendConnectionError).kind).toBe('invalid');

    const badVersion = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(
        response({
          status: 'ok',
          ready: true,
          storage: 'ok',
          scheduler: 'not_started',
          cycle_status: 'idle',
        }),
      )
      .mockResolvedValueOnce(response({ name: 'ComicForge' }));
    const err2 = await fetchBackendStatus(badVersion).catch((e: unknown) => e);
    expect(err2).toBeInstanceOf(BackendConnectionError);
    expect((err2 as BackendConnectionError).kind).toBe('invalid');
  });

  it('recovers cleanly when backend transitions from 503/network failure to ready', async () => {
    const fetcher = vi
      .fn<typeof fetch>()
      .mockRejectedValueOnce(new TypeError('Network down'))
      .mockResolvedValueOnce(
        response(
          {
            status: 'unhealthy',
            ready: false,
            storage: 'unavailable',
            scheduler: 'unknown',
            cycle_status: 'unknown',
          },
          false,
          503,
        ),
      )
      .mockResolvedValueOnce(
        response({
          status: 'degraded',
          ready: true,
          storage: 'ok',
          scheduler: 'disabled',
          cycle_status: 'disabled',
        }),
      )
      .mockResolvedValueOnce(
        response({ name: 'ComicForge', version: '0.1.0' }),
      );

    await expect(fetchBackendStatus(fetcher)).rejects.toMatchObject({
      kind: 'transport',
    });
    await expect(fetchBackendStatus(fetcher)).rejects.toMatchObject({
      kind: 'not_ready',
    });
    await expect(fetchBackendStatus(fetcher)).resolves.toMatchObject({
      ready: true,
      status: 'degraded',
      scheduler: 'disabled',
    });
  });
});
