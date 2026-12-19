import { describe, expect, it, vi } from 'vitest';
import { fetchBackendStatus } from './backend';

function response(body: unknown, ok = true): Response {
  return {
    ok,
    json: vi.fn().mockResolvedValue(body),
  } as unknown as Response;
}

describe('fetchBackendStatus', () => {
  it('checks health before returning the backend name and version', async () => {
    const fetcher = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(response({ status: 'ok' }))
      .mockResolvedValueOnce(
        response({ name: 'ComicForge', version: '0.1.0' }),
      );

    await expect(fetchBackendStatus(fetcher)).resolves.toEqual({
      name: 'ComicForge',
      version: '0.1.0',
    });
    expect(fetcher.mock.calls.map(([url]) => url)).toEqual([
      '/api/health',
      '/api/version',
    ]);
  });

  it('rejects an unavailable or invalid health response', async () => {
    const fetcher = vi
      .fn<typeof fetch>()
      .mockResolvedValue(response({ status: 'down' }));

    await expect(fetchBackendStatus(fetcher)).rejects.toThrow(
      'The backend returned an invalid health response.',
    );
    expect(fetcher).toHaveBeenCalledTimes(1);
  });

  it('rejects a malformed version response', async () => {
    const fetcher = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(response({ status: 'ok' }))
      .mockResolvedValueOnce(response({ name: 'ComicForge' }));

    await expect(fetchBackendStatus(fetcher)).rejects.toThrow(
      'The backend returned an invalid version response.',
    );
  });

  it('rejects unsuccessful HTTP responses', async () => {
    const fetcher = vi
      .fn<typeof fetch>()
      .mockResolvedValue(response({}, false));

    await expect(fetchBackendStatus(fetcher)).rejects.toThrow(
      'The backend health check failed.',
    );
  });
});
