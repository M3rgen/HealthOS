export type Language = 'tr' | 'en';
export type Localized = Record<Language, string>;
export type Value = string | number | boolean;
export interface Field {
  type: 'integer' | 'number' | 'boolean' | 'string';
  'x-labels': Localized;
  default?: Value;
  enum?: Value[];
  minimum?: number;
  maximum?: number;
  minLength?: number;
  maxLength?: number;
}
export interface Receiver {
  method: string; path: string; handler: string; secret: string;
  max_body_bytes: number; requests_per_minute: number;
}
export interface ReadSource {name: string; purpose: Localized; secret: string}
export interface ReadSourceState {
  endpoint: string | null; approved: boolean; generation: number; release_sha256: string;
  descriptor: ReadSource | null; secret_present: boolean; confirmation: string | null;
}
export interface Manifest {
  id: string; version: string; name: Localized; description: Localized; repository: string;
  permissions: { health_data: string; secrets: boolean; outbound_hosts: string[]; purposes: Localized };
  extensions: string[];
  secrets?: { name: string; title: Localized; min_length: number; required_for_activation?: boolean }[];
  settings_schema?: { properties: Record<string, Field>; required?: string[] };
  public_receivers?: Receiver[];
  read_source?: ReadSource;
}
export interface Notice { version: string; sha256: string; state: string; reason: Localized; replacement_version?: string }
export interface Release { version: string; sha256: string; tag: string }
export interface Entry {
  id: string; name: Localized; description: Localized; repository: string; releases: Release[];
  security_status: Notice[];
}
export interface Catalog {
  registry_identity: string | null; mode: string;
  snapshot: { stale: boolean; generated_at: string; verified_at: string; age_seconds: number; generation: number; digest: string } | null;
  plugins: Entry[];
}
type HealthAccess = 'none' | 'read' | 'write';
type Publisher = {repository: string; owner_id: number; repository_id: number};
type Compatibility = {healthos_min: string; healthos_max_exclusive: string; plugin_api: number};
type ValueChange<T> = {before: T; after: T; changed: boolean};
type ItemChanges<T> = {added: T[]; removed: T[]};
export interface ReleaseChanges {
  from_version: string; to_version: string; direction: 'upgrade' | 'downgrade';
  health_data: ValueChange<HealthAccess>; secrets: ValueChange<boolean>;
  outbound_hosts: ItemChanges<string>; purposes: ValueChange<Localized> | null;
  extensions: ItemChanges<string>; requires_packages: ItemChanges<string>;
  receivers: ItemChanges<Receiver>;
  read_source?: ValueChange<ReadSource | null>;
  settings: ItemChanges<string> & {required_changed: Record<string, ValueChange<boolean>>};
  migration_head: ValueChange<string | null>; adds_migrations: boolean;
  compatibility: ValueChange<Compatibility> | null;
  publisher_changed: boolean; publisher: ValueChange<Publisher> | null;
}
export interface Candidate {
  manifest: Manifest; registry_identity: string; handle: string; expires_at: string; snapshot_generation: number;
  commit: string; archive_sha256: string; manifest_sha256: string; tag: string; snapshot_digest: string;
  publisher: Publisher;
  warnings: { revoked: boolean; withdrawn: boolean; notices: Notice[] };
  requested_receivers: Receiver[]; ready: boolean;
  requirements: { missing_settings: string[]; missing_secrets: string[] };
  changes: ReleaseChanges | null;
}
export interface Settings {values: Record<string, Value>; secrets_present: Record<string, boolean>}
export interface ReceiverState {
  granted: boolean; handler_enabled: boolean; token_present: boolean; endpoint: string | null;
  ingress_verified: boolean; last_ingress_check: string | null; confirmation: string | null;
  effective_max_body_bytes: number | null; effective_requests_per_minute: number | null;
}
export interface Installed {
  id: string; state: string; enabled: boolean; current_version: string | null;
  source_status?: 'ok' | 'off';
  desired_version: string | null; operation_id: string | null; error_code: string | null;
}
export interface Development {
  id: string; version: string; generation: number; archive_sha256: string; share?: ShareDetails;
}
export interface Inventory {
  safe_mode: boolean; plugins: Installed[]; development?: Development;
}
export interface Operation {id: string; plugin_id: string; stage: string; status: string; error_code: string | null}
/** A theme route's answer (app/schemas/themes.py): why a theme or the whole list is refused. */
export interface ThemeFault {
  rule: number | null; message: string | null; line: number | null; field: string | null;
  /** The CSS name it concerns, and what may stand there instead, in English for the theme's author. */
  about: string | null; allowed: string | null;
}
/** The first broken rule, and up to 20 of them in `refusals`. */
export interface ThemeProblem extends ThemeFault {code: string; refusals: ThemeFault[]}
export interface ThemeInfo {
  id: string; version: string; name: Localized; style: Localized; swatches: string[]; light: boolean; changes: Localized;
  healthos_min: string; healthos_max_exclusive: string; author: string; license: string; sha256: string;
}
export interface ListedTheme extends ThemeInfo {installed_version: string | null; update: boolean; problem: ThemeProblem | null}
export type Tab = 'market' | 'installed' | 'themes';
export type View = {kind: Tab} | {kind: 'settings'; id: string; version: string; safe: boolean}
  | {kind: 'candidate'; id: string; version: string; action: 'install' | 'enable' | 'update'; back: 'market' | 'installed'; active?: boolean}
  | {kind: 'operation'; op: Operation} | {kind: 'purge'; id: string};
export interface RequestOptions {query?: URLSearchParams; method?: string; body?: unknown; candidate?: string; sourceReview?: string; signal?: AbortSignal}
export interface API {request(parts: string[], options?: RequestOptions): Promise<any>}
export interface ShareDetails { repository: string; tag: string; version: string }
export interface Options {
  operation?: string | null; themes?: boolean; onView?: (view: View) => void; onComplete?: () => void;
  api: API; locale: Language; shareDetails?: ReadonlyMap<string, ShareDetails>;
}
export type Click = () => void | Promise<void>;
export interface Page {
  panel: HTMLElement; lang: Language; signal: AbortSignal; api: API;
  open(view: View): Promise<void>;
  button(label: string, action: Click, disabled?: boolean, navigation?: boolean): HTMLButtonElement;
  onBack(action: Click): void;
  message(text: string): void;
}
