import { afterEach, expect, it, vi } from 'vitest';

afterEach(() => {
  vi.unstubAllEnvs();
  vi.resetModules();
});

it('supports a separate HTTPS backend and a valid trajectory step', async () => {
  vi.stubEnv('VITE_API_BASE_URL', 'https://api.example.org/');
  vi.stubEnv('VITE_DEFAULT_TRAJECTORY_STEP_SECONDS', '120');
  const { frontendEnv } = await import('../lib/env');
  expect(frontendEnv.apiBaseUrl).toBe('https://api.example.org');
  expect(frontendEnv.defaultTrajectoryStepSeconds).toBe(120);
});

it.each([
  ['VITE_API_BASE_URL', 'https://user:secret@example.org'],
  ['VITE_DEFAULT_POSITIONS_LIMIT', '2001'],
  ['VITE_DEFAULT_TRAJECTORY_HOURS', '4h'],
  ['VITE_DEFAULT_TRAJECTORY_STEP_SECONDS', '9'],
])('rejects invalid %s', async (key, value) => {
  vi.stubEnv(key, value);
  await expect(import('../lib/env')).rejects.toThrow(key);
});
