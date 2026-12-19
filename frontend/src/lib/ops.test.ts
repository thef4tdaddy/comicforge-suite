import { describe, expect, it, vi } from 'vitest';
import { formatTimestamp, opsRequest } from './ops';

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
        Accept: 'application/json',
      },
      cache: 'no-store',
    });
  });

  it('rejects unsuccessful responses', async () => {
    const fetchMock = vi.fn().mockResolvedValue({ ok: false, status: 401 });
    await expect(
      opsRequest(
        'bad',
        '/dashboard',
        'GET',
        fetchMock as unknown as typeof fetch,
      ),
    ).rejects.toThrow('401');
  });

  it('formats null timestamps cleanly', () => {
    expect(formatTimestamp(null)).toBe('Never');
  });
});
