// Type-only contracts for stored uploads, unvalidated manifest fields and chat receipts.
export interface UploadRecord {
  kind: string; name: string; type: string; width: number; height: number;
  mode: string; files: Record<string, Blob | undefined>; createdAt: number;
}
export interface RawPreset {
  id?: unknown; label?: unknown; labelEn?: unknown; builtin?: unknown;
  files?: Record<string, unknown>;
}
export interface TransferRange { first?: string | null; last?: string | null }
export interface ScopePart {
  surface: string; included: string[]; excluded: {provider: string; reason: string}[];
}
export interface ProviderScope { version: string; parts: ScopePart[] }
export interface TransferCall {
  tool?: string; destination?: string; response_bytes?: number; chunk_bytes?: number;
  by_representation?: Record<string, number>;
  by_provider?: Record<string, number>;
  sample_data_dates?: TransferRange | null; sample_metadata_dates?: TransferRange | null;
  // Marked archive calls with sample rows only; absent on older receipts (subtotal unknown).
  sample_metadata_items?: number; sample_source_timezones?: string[];
  action: string; outcome: string; counts: Record<string, number>;
  requested: TransferRange | null; timezone: string; data_dates: TransferRange | null;
  profile_dates?: TransferRange | null; metadata_dates?: TransferRange | null;
  source_timezones: string[]; fields: string[];
  provider_scope?: ProviderScope | null;
}
export interface TransferReceipt {
  turn: string; status: string; counts: Record<string, number>;
  calls: TransferCall[]; failed_sends: number;
}
