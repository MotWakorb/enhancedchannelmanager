/**
 * The Settings → General → Timezone choices (Settings `user_timezone`).
 *
 * Shared by the Settings dropdown and by every place that names the
 * operator's timezone (Channel Pipeline / Event Sync rule date windows, bead
 * oo2mx), so both show the same friendly label.
 */
export interface UserTimezoneOption {
  value: string;
  label: string;
}

export const USER_TIMEZONE_OPTIONS: readonly UserTimezoneOption[] = [
  { value: '', label: 'UTC (Default)' },
  // US & Canada
  { value: 'America/New_York', label: 'US: Eastern Time (ET)' },
  { value: 'America/Chicago', label: 'US: Central Time (CT)' },
  { value: 'America/Denver', label: 'US: Mountain Time (MT)' },
  { value: 'America/Los_Angeles', label: 'US: Pacific Time (PT)' },
  { value: 'America/Anchorage', label: 'US: Alaska Time (AKT)' },
  { value: 'Pacific/Honolulu', label: 'US: Hawaii Time (HT)' },
  // Europe
  { value: 'Europe/London', label: 'EU: London (GMT/BST)' },
  { value: 'Europe/Paris', label: 'EU: Paris (CET/CEST)' },
  { value: 'Europe/Berlin', label: 'EU: Berlin (CET/CEST)' },
  { value: 'Europe/Amsterdam', label: 'EU: Amsterdam (CET/CEST)' },
  { value: 'Europe/Rome', label: 'EU: Rome (CET/CEST)' },
  { value: 'Europe/Madrid', label: 'EU: Madrid (CET/CEST)' },
  // Asia & Pacific
  { value: 'Asia/Tokyo', label: 'Asia: Tokyo (JST)' },
  { value: 'Asia/Shanghai', label: 'Asia: Shanghai (CST)' },
  { value: 'Asia/Hong_Kong', label: 'Asia: Hong Kong (HKT)' },
  { value: 'Asia/Singapore', label: 'Asia: Singapore (SGT)' },
  { value: 'Asia/Dubai', label: 'Asia: Dubai (GST)' },
  { value: 'Australia/Sydney', label: 'AU: Sydney (AEST/AEDT)' },
  { value: 'Australia/Melbourne', label: 'AU: Melbourne (AEST/AEDT)' },
  { value: 'Pacific/Auckland', label: 'NZ: Auckland (NZST/NZDT)' },
];

/**
 * The friendly label for an IANA name, e.g. "US: Central Time (CT)" for
 * America/Chicago. Empty means UTC. A name not in the list (set through the
 * API, or restored from a backup) is shown as the raw IANA name.
 */
export function userTimezoneLabel(name: string): string {
  if (!name || name === 'UTC') return 'UTC';
  return USER_TIMEZONE_OPTIONS.find(option => option.value === name)?.label ?? name;
}
