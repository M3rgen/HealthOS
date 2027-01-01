// The JSON the app's own endpoints answer with, as the interface reads it. Fields the interface
// does not use are left out. Keep in step with frontend/preview/fixtures.cjs and app/api/.
import type { CoverageDay, CoverageSource, CoverageTotals, CoverageType } from './coverage.js';
import type { DisplayChoice } from './display-preferences.js';
import type { ProviderScope } from './ui-types';

export type { CoverageDay, CoverageSource, CoverageTotals, CoverageType };

export interface SyncStatusRow {
  data_type: string;
  status: string;
  last_successful_sync?: string | null;
  last_error?: string | null;
  records_downloaded?: number;
  last_run?: { sequence?: number; inserted?: number; updated?: number; failed?: boolean } | null;
}

export interface CoveragePage {
  supported_data_types: string[];
  types: CoverageType[];
  summary: Partial<CoverageTotals>;
  next_offset: number | null;
}

export interface StoredPreferences {
  schema_version?: number;
  updated_at?: string | null;
  preferences?: DisplayChoice;
}

/** GET/PUT /api/profile: `sex` is null until it is answered. */
export interface StoredProfile {
  sex?: 'male' | 'female' | null;
  updated_at?: string | null;
}

/** One counted body record of GET /api/dashboard/body. */
export interface BodyPoint {
  measured_at: string;
  value: number | null;
  source?: string;
  origin?: string;
  /** `conflicting_values`: records of this instant contradict each other and `value` is null. */
  uncertainties?: string[];
}

/**
 * One metric of GET /api/dashboard/body, oldest first. `unreadable` lists times whose only records
 * have no readable value; from then until the next point the profile shows their `profile`.
 */
export interface BodySeries {
  points: BodyPoint[];
  before: BodyPoint | null;
  unreadable: { measured_at: string; source?: string; origin?: string; profile: BodyPoint | null }[];
  truncated: boolean;
}

export type BodyMetric = 'height' | 'weight' | 'body_fat' | 'muscle';

export interface BodyMeasurements {
  timezone: string;
  start_date: string;
  end_date: string;
  metrics: Record<BodyMetric, BodySeries>;
}

export interface StoredAppearance {
  selection?: Record<string, string>;
  updated_at?: string | null;
}

export interface SyncStarted {
  data_types: string[];
  sequence: number;
}

export interface BaselineStatistics {
  count: number;
  median: number | null;
  mad: number | null;
  minimum: number | null;
  maximum: number | null;
  p10: number | null;
  p90: number | null;
}

export interface BaselineRow {
  provider?: string;
  evidence_digest?: string;
  state: 'insufficient' | 'unavailable' | 'available';
  metric: 'steps' | 'sleep_seconds' | 'resting_bpm' | 'hrv_ms' | 'spo2';
  source: string;
  definition: string;
  unit: string;
  method_version: string;
  method_details: Record<string, unknown>;
  time_basis: string;
  reason_codes: string[];
  date: string;
  value: number | null;
  eligible: boolean;
  support_days: number;
  expected_days: number;
  minimum_support: number;
  statistics: BaselineStatistics;
  percentile: number | null;
  robust_z: number | null;
}

export interface DashboardBaseline {
  basis?: 'streams';
  selection_key?: string;
  not_comparable?: Partial<Record<BaselineRow['metric'], string>>;
  date: string;
  timezone: string;
  state: 'ready' | 'refused';
  refusal: string | null;
  method: 'median-mad-linear-quantile-midrank/2';
  band: 'p10_p90';
  lookback_days: number;
  required_days: number;
  rows: BaselineRow[];
  provider_scope: ProviderScope;
}
