// Synthetic responses for one registry release. The preview starts with an empty inventory.
const id = 'example.daily', version = '1.0.0', now = '2026-10-16T14:30:00Z';
const digest = '5'.repeat(64), commit = 'a'.repeat(40), tag = 'v' + version;
const repository = 'https://github.com/example/daily';
const publisher = {owner_id: 17, repository_id: 43, repository};
const compatibility = {healthos_min: '0.2.5', healthos_max_exclusive: '1.0.0', plugin_api: 1};
const name = {tr: 'Günlük hareket özeti', en: 'Daily movement summary'};
const description = {
  tr: 'Birden fazla kaynaktaki günlük hareket kayıtlarını seçilen tarih aralığında karşılaştırır.',
  en: 'Compare daily movement records from multiple sources across the selected reporting window.',
};
const frontend = {
  module: 'frontend/main.js', styles: ['frontend/theme.css'], slots: ['overview.card', 'system.panel', 'plugin.page'],
  strings: {tr:'frontend/tr.json', en:'frontend/en.json'},
};
const manifest = {manifest_version:1, id, version, name, description, repository, license:'MIT', authors:['Example'],
  entrypoint:'plugin_example__daily:setup', compatibility, extensions:['frontend','imports','sources'], frontend,
  permissions:{health_data:'read', secrets:false, outbound_hosts:[], purposes:description},
  settings_schema:{type:'object', additionalProperties:false, required:['days'], properties:{
    days:{type:'integer', minimum:1, maximum:30, 'x-labels':{tr:'Gün sayısı', en:'Number of days'}},
  }},
};
const release = {version, tag, commit, publisher, manifest, archive_sha256:digest,
  manifest_sha256:'b'.repeat(64), generation:1, security_notice:null};
const catalog = {mode:'local', registry_identity:'preview', snapshot:{
  stale:false, generated_at:now, verified_at:now, age_seconds:60, generation:1, digest:'c'.repeat(64),
}, plugins:[{id, name, description, repository, publisher, listed:true, security_status:[],
  releases:[{version, tag, commit, sha256:digest, compatibility, publisher, migrations:[]}]}]};
const preview = {registry_identity:catalog.registry_identity, tag, publisher, handle:'preview-candidate',
  expires_at:'2099-01-01T00:00:00Z', manifest, requested_receivers:[], ready:true,
  warnings:{discovery_hidden:false, withdrawn:false, revoked:false, installed:false, notices:[]},
  requirements:{missing_settings:[], missing_secrets:[]}, archive_sha256:digest, manifest_sha256:release.manifest_sha256,
  commit, snapshot_generation:1, snapshot_digest:catalog.snapshot.digest, changes:null};
const changed = (before, after) => ({before, after, changed:true});
const receiverTerms = {handler:'sample_inbox', method:'POST', path:'/webhooks/sample-inbox', secret:'sample_token',
  max_body_bytes:4096, requests_per_minute:5};
const updatePreview = {...preview,
  manifest:{...manifest, extensions:[...manifest.extensions,'webhooks'], requires_packages:['httpx'],
    permissions:{...manifest.permissions, health_data:'write', secrets:true, outbound_hosts:['summary.example']},
    migrations:{directory:'migrations', head:'sample_head'}, public_receivers:[receiverTerms],
    secrets:[{name:'sample_token', min_length:32, title:{tr:'Alıcı anahtarı', en:'Receiver token'}}],
    settings_schema:{...manifest.settings_schema, properties:{...manifest.settings_schema.properties,
      sample_mode:{type:'boolean', default:false, 'x-labels':{tr:'Örnek kip', en:'Sample mode'}},
    }},
  },
  requested_receivers:[receiverTerms],
  changes:{
    from_version:'0.9.0', to_version:version, direction:'upgrade',
    health_data:changed('read','write'), secrets:changed(false,true),
    outbound_hosts:{added:['summary.example'], removed:['archive.example']},
    purposes:changed({tr:'Yalnızca günlük özet.', en:'Daily summary only.'}, description),
    extensions:{added:['webhooks'], removed:[]},
    requires_packages:{added:['httpx'], removed:['pyyaml']},
    receivers:{added:[receiverTerms], removed:[]},
    settings:{added:['sample_mode'], removed:['period'], required_changed:{days:changed(false,true)}},
    migration_head:changed(null,'sample_head'), adds_migrations:true,
    compatibility:changed({...compatibility, healthos_min:'0.2.4'},compatibility),
    publisher_changed:true, publisher:changed({...publisher, repository_id:42},publisher),
  },
};
const active = {id, desired_version:version, current_version:version, enabled:true, state:'active',
  generation:1, operation_id:null, error_code:null, source_status:'ok'};
const emptyInventory = {safe_mode:false, plugins:[]};
const inventory = {safe_mode:false, plugins:[active]};
const development = {id,version,archive_sha256:digest,generation:2**52 + parseInt(digest.slice(0,13),16),share:{repository,tag,version}};
const operation = {id:'00000000-0000-4000-8000-000000000019', plugin_id:id, action:'install',
  stage:'pending_restart', status:'running', desired_generation:1, created_at:now, finished_at:null, error_code:null};
const settings = {schema_version:1, generation:1, values:{days:7}, secrets_present:{}};
const importProgress = {operation_id:'00000000-0000-4000-8000-000000000020', stage:'processing',
  completed:5, total:10, summary:null};
const emptyReceiver = {installed:false, active:false, handler_enabled:false, public_grant:false,
  ingress_verified:false, token_present:false, imports:[], current_import:null, sources:[]};
const receiver = {...emptyReceiver, installed:true, active:true, current_import:importProgress,
  imports:[{operation_id:importProgress.operation_id, stage:'processing', completed:5, total:10, status:'running',
    bytes_read:640, records_read:5, failed:false, error_code:null}],
  sources:[{plugin_id:id, provider:'PLUGIN:' + id, source_code:id, key_prefix:'plugin:' + id + ':',
    first_import:now, last_import:now, last_data:now, channels:['steps'], record_counts:{steps:5}}]};
const device = {id:'preview-watch', name:'Preview watch', platform:id, provider:'PLUGIN:' + id, providers:['PLUGIN:' + id],
  source_code:id, model:null, form_factor:'WATCH', manufacturer:null, application:null, recording_method:null,
  fingerprints:[], previous_names:[], data_types:['steps'], data_type_count:1, record_counts:{steps:5}, channels:['steps'],
  first_seen:now, last_seen:now, last_data:now, precedence:{activity:'unranked',health:'unranked'}, status:'bagli'};
const descriptor = {id, version, generation:1, state:'active', enabled:true, archive_sha256:digest,
  frontend:{module:frontend.module, styles:frontend.styles, slots:frontend.slots},
  strings:{tr:{title:name.tr}, en:{title:name.en}}};
module.exports = {id, version, catalog, release, preview, updatePreview, inventory, emptyInventory, operation, settings,
  importProgress, receiver, emptyReceiver, descriptor, device, development};
