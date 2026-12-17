// Private response of /api/dashboard/explanation.
export type Metric = 'steps' | 'sleep_seconds' | 'resting_bpm' | 'hrv_ms' | 'spo2';
export type Unit = 'count' | 's' | 'bpm' | 'ms' | 'percent';
export type Comparison = 'configured' | 'listed_before_unlisted' | 'google_fallback' | 'unlisted_name' | 'fit_last' | 'stable_tie';
export type Incomplete = 'plugin_reader_not_cached' | 'selected_evidence_unavailable' | 'input_budget_exceeded';
export type Coverage = 'recorded' | 'partial' | 'unavailable' | 'inapplicable';
export type EventKind = 'correction' | 'superseded' | 'quarantine_raw' | 'quarantine_normalized' | 'quarantine_both' |
  'sleep_main' | 'sleep_auto' | 'budget_cached' | 'budget_history';
export type Relation = 'contributor' | 'related_record' | 'excluded_candidate' | 'owner_choice' | 'read_scope';

export interface Cell {
  ref: string | null | undefined;
  day: string;
  timezone: string;
  metric: Metric;
  selection_key: string | undefined;
  value: number | null;
}

export interface Interval {
  start: string;
  end: string;
}

export interface ExplanationEvent {
  kind: EventKind;
  relation: Relation;
  provider: string | null;
  source: string | null;
  at: string | null;
  version: number | null;
  from_hash: string | null;
  to_hash: string | null;
  session_key: string | null;
  interval: Interval | null;
}

export interface Alternative {
  source: string;
  provider: string;
  value: number;
  definition: string | null;
  rule: Comparison;
}

export interface DashboardExplanation {
  day: string;
  timezone: string;
  metric: Metric;
  selection_key: string;
  state: 'selected' | 'empty' | 'displaced' | 'uncertain';
  reason: Incomplete | 'no_selected_measurement' | null;
  displayed: {
    value: number | null;
    source: string | null;
    provider: string | null;
    origin_kind: 'core' | 'live_plugin' | null;
    unit: Unit;
    definition: string | null;
    method_version: string | null;
    observation_id: string | null;
  };
  rule: Comparison | 'empty' | 'single';
  google_rivals: number | null;
  alternatives: Alternative[];
  alternatives_total: number;
  next_offset: number | null;
  evidence: {
    ids: string[];
    count: number | null;
    digest: string | null;
    complete: boolean;
    unavailable: Incomplete | null;
  };
  history: ExplanationEvent[];
  history_more: boolean;
  history_coverage: Record<'corrections' | 'quarantine' | 'sleep_choices' | 'budgets', Coverage>;
  sleep: {
    state: 'listed' | 'none' | 'daily_total_only' | 'over_limit';
    main_by: 'rule' | 'user' | null;
    main_session_key: string | null;
    main_interval: Interval | null;
    choice_stale: boolean;
  } | null;
}
