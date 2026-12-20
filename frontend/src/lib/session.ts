export const adminActionHeaders = { 'X-ComicForge-Request': '1' };

export async function accountRequest<T>(
  path: string,
  method: 'GET' | 'POST' | 'DELETE' = 'GET',
  body?: unknown,
): Promise<T> {
  const response = await fetch('/api/auth' + path, {
    method,
    cache: 'no-store',
    headers: {
      ...adminActionHeaders,
      ...(body === undefined ? {} : { 'Content-Type': 'application/json' }),
    },
    ...(body === undefined ? {} : { body: JSON.stringify(body) }),
  });
  if (!response.ok) {
    const result: { detail?: unknown } = await response
      .json()
      .catch(() => ({}));
    throw new Error(
      typeof result.detail === 'string'
        ? result.detail
        : 'Account request failed.',
    );
  }
  return (await response.json()) as T;
}

export type SessionStatus = {
  enrolled: boolean;
  authenticated: boolean;
  username: string | null;
};
