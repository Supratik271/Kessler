function boundedInt(name: string, raw: string | undefined, fallback: number, min: number, max: number) {
  if (raw === undefined) return fallback;
  const value = Number(raw);
  if (!/^\d+$/.test(raw.trim()) || value < min || value > max) {
    throw new Error(`${name} must be an integer from ${min} to ${max}`);
  }
  return value;
}

function apiBase(raw: string | undefined) {
  const base = raw?.trim().replace(/\/+$/, '') ?? '';
  if (!base || /^\/[^/\\?#][^?#\\]*$/.test(base)) return base;
  try {
    const url = new URL(base);
    if (['http:', 'https:'].includes(url.protocol) && !url.username && !url.password &&
        !url.search && !url.hash) return base;
  } catch {
    // Keep potentially sensitive input out of the error.
  }
  throw new Error('VITE_API_BASE_URL requires an HTTP(S) URL, absolute path or empty value');
}

export const frontendEnv = {
  apiBaseUrl: apiBase(import.meta.env.VITE_API_BASE_URL),
  defaultPositionsLimit: boundedInt('VITE_DEFAULT_POSITIONS_LIMIT', import.meta.env.VITE_DEFAULT_POSITIONS_LIMIT, 2000, 1, 2000),
  defaultTrajectoryHours: boundedInt('VITE_DEFAULT_TRAJECTORY_HOURS', import.meta.env.VITE_DEFAULT_TRAJECTORY_HOURS, 4, 1, 72),
  defaultTrajectoryStepSeconds: boundedInt('VITE_DEFAULT_TRAJECTORY_STEP_SECONDS', import.meta.env.VITE_DEFAULT_TRAJECTORY_STEP_SECONDS, 60, 10, 3600),
} as const;
