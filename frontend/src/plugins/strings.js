// Only the two dashboard languages can select UI text.
const labels = {
  transfer: ['Aktarılıyor', 'Transferring'], processing: ['İşleniyor', 'Processing'], complete: ['Tamamlandı', 'Completed'],
  development: ['Geliştirme sürümü', 'Development version'], sourceData: ['Kaynak verisi', 'Source data'], available: ['Kullanılabilir', 'Available'],
  openPage: ['Sayfayı aç', 'Open page'],
  plugins: ['Eklentiler', 'Plugins'], market: ['Mağaza', 'Marketplace'], installed: ['Yüklü', 'Installed'], themes: ['Temalar', 'Themes'],
  id: ['Eklenti kimliği', 'Plugin ID'], age: ['Katalog yaşı', 'Catalog age'], replacement: ['Önerilen sürüm', 'Suggested release'],
  limits: ['Erişim', 'Access'], extensions: ['Eklenti özellikleri', 'Extensions'], secretAccess: ['Gizli anahtarlara erişim', 'Secret access'],
  resetDraft: ['Taslak anahtar değişikliğini geri al', 'Reset draft secret override'],
  rotateGenerate: ['Yeni anahtar üret ve eskisini değiştir', 'Generate a replacement secret'],
  back: ['Geri', 'Back'], refresh: ['Kataloğu yenile', 'Refresh catalog'], retry: ['Yeniden denetle', 'Check again'],
  loading: ['Yükleniyor…', 'Loading…'], offline: ['Kataloğa ulaşılamadı.', 'Catalog unavailable.'],
  noCatalog: ['Katalog henüz alınmadı.', 'No catalog has been retrieved.'],
  stale: ['Katalog güncelliğini yitirdi. Kurulum için kataloğu yenileyin.', 'This catalog is stale. Refresh it to install.'],
  off: ['Kayıt deposu kapalı.', 'Registry is off.'], origin: ['Kayıt kaynağı', 'Registry origin'],
  verified: ['Son denetim', 'Last checked'], generated: ['Katalog tarihi', 'Catalog issued'],
  search: ['Eklenti ara', 'Search plugins'], empty: ['Eklenti bulunamadı.', 'No plugins found.'],
  emptyInstalled: ['Yüklü eklenti yok.', 'No installed plugins.'], details: ['Ayrıntıları incele', 'Review release'],
  review: ['Sürüm incelemesi', 'Release review'], version: ['Sürüm', 'Version'], repository: ['Depo', 'Repository'],
  publisher: ['Yayımlayan', 'Publisher'], ownerId: ['Sahip kimliği', 'Owner ID'], repoId: ['Depo kimliği', 'Repository ID'],
  manifest: ['Bildirim SHA-256', 'Manifest SHA-256'], archive: ['Arşiv SHA-256', 'Archive SHA-256'],
  snapshot: ['Katalog SHA-256', 'Catalog SHA-256'], commit: ['Commit', 'Commit'], tag: ['Etiket', 'Tag'],
  purposes: ['Veri kullanım amacı', 'Data purpose'], health: ['Sağlık verisi erişimi', 'Health data access'],
  none: ['Yok', 'None'], read: ['Okuma', 'Read'], write: ['Yazma', 'Write'], hosts: ['Giden bağlantılar', 'Outbound hosts'],
  trust: [
    'Bu eklenti tüm sağlık verilerine ve sırlara erişebilir. Bildirilen izinler erişimi sınırlamaz.',
    'This plugin can access all health data and secrets. Declared permissions do not limit access.',
  ],
  updateChanges: ['Bu güncellemede değişenler', 'What changes in this update'],
  readSource: ['Okuma kaynağı', 'Read source'],
  readSourceReview: [
    'Her kurulum ve sürüm değişikliğinden sonra kaynak adresini ayrıca onaylayın; sürüm değişikliğinden sonra anahtarı da yeniden girin. '
      + 'Umay’da etkin olan okuma araçları döndürdükleri verileri OpenAI’ye gönderir.',
    'Approve the source URL separately after each installation or release change; after a release change, enter its bearer again too. '
      + 'Read tools enabled in Umay send the data they return to OpenAI.',
  ],
  readSourceURL: ['Kaynak adresi', 'Source URL'],
  readSourceSavedURL: ['Kayıtlı kaynak adresi', 'Saved source URL'],
  readSourceRelease: ['Sürüm özeti (SHA-256)', 'Release digest (SHA-256)'],
  readSourceReleaseChanged: ['Kurulu sürüm değişti. İncelemek için Ayarlar’ı yeniden açın.', 'The installed release changed. Reopen Settings to review it.'],
  readSourceScope: [
    'Onay verirseniz HealthOS, GET isteklerini sorgu verileriyle birlikte kayıtlı adrese gönderir. '
      + 'Kaynağı onaylamak eklentinin erişimini sınırlamaz. Yalnızca güvendiğiniz eklentileri kurun.',
    'Approval lets HealthOS send GET requests and query data to the saved URL. '
      + 'Approving a source does not confine the plugin. Install only plugins you trust.',
  ],
  readSourcePending: ['Onay bekliyor', 'Pending approval'],
  readSourceApproved: ['Onaylı', 'Approved'],
  readSourceSave: ['Adresi kaydet', 'Save URL'],
  readSourceApprove: ['Okuma izni ver', 'Approve reads'],
  readSourceRevoke: ['Okuma iznini kaldır', 'Revoke read approval'],
  upgrade: ['Sürüm yükseltme', 'Upgrade'],
  downgrade: ['Bu aday kurulu sürümden daha eski.', 'This candidate is older than the installed release.'],
  sameDeclarations: ['Beyanlar değişmedi.', 'The declarations are unchanged.'],
  before: ['Önceki', 'Previous'], after: ['Yeni', 'New'], added: ['Eklenen', 'Added'], removedItems: ['Çıkarılan', 'Removed'],
  healthExpanded: ['Bildirilen sağlık verisi erişimi genişliyor.', 'Declared health data access expands.'],
  secretsExpanded: ['Aday sırlara erişim beyan ediyor.', 'The candidate declares access to secrets.'],
  hostsExpanded: ['Aday yeni dış bağlantı hedefleri beyan ediyor.', 'The candidate declares new outbound hosts.'],
  receiversExpanded: ['Aday yeni veya koşulları değişen alıcılar beyan ediyor.', 'The candidate declares new receivers or changes receiver terms.'],
  publisherChanged: ['Yayıncı veya depo kimliği değişiyor.', 'Publisher or repository identity changes.'],
  packages: ['Gerekli paketler', 'Required packages'], optional: ['İsteğe bağlı', 'Optional'],
  migrationHead: ['Son şema göçü', 'Migration head'], compatibility: ['Uyumluluk', 'Compatibility'],
  migrationWarning: [
    'Göç uygulandıktan sonra yalnızca kodu geri almak yeterli değildir. Önceki sürüme dönmek için şema uyumluluğu kanıtlanmalıdır.',
    'After migration, reverting the code alone is insufficient. Returning to the earlier release requires evidence of schema compatibility.',
  ],
  installedManifestUnavailable: [
    'Kurulu sürümün beyanı okunamadı. Güncelleme incelenemiyor.',
    'The installed release declarations could not be read. The update cannot be reviewed.',
  ],
  missing: ['Eksik alanlar', 'Missing fields'], install: ['Kur', 'Install'], update: ['Güncelle', 'Update'], enable: ['Etkinleştir', 'Enable'],
  disable: ['Devre dışı bırak', 'Disable'], remove: ['Kaldır', 'Remove'], purge: ['Kalan verileri incele', 'Review retained data'],
  purgeConfirm: ['Ayarları, anahtarları ve önbelleği sil', 'Delete settings, secrets and cache'],
  cache: ['Önbellek girdileri', 'Cache entries'], settings: ['Ayarlar', 'Settings'], secrets: ['Gizli anahtarlar', 'Secrets'],
  save: ['Ayarları kaydet', 'Save settings'], saved: ['Ayarlar kaydedildi.', 'Settings saved.'],
  required: ['Gerekli', 'Required'], secret: ['Gizli anahtar', 'Secret'], set: ['Kaydet', 'Set'],
  rotate: ['Anahtarı değiştir', 'Rotate secret'], generate: ['Yeni anahtar üret', 'Generate secret'],
  showOnce: ['Yeni anahtar · yalnız bu kez gösterilir', 'New secret · shown once'], dismiss: ['Gizle', 'Hide'],
  clear: ['Anahtarı kaldır', 'Remove secret'], present: ['Kayıtlı', 'Present'], absent: ['Kayıtlı değil', 'Absent'],
  receiver: ['Dışarıdan veri alımı', 'Public delivery'], grant: ['Bu hedefe veri alımına izin ver', 'Allow delivery to this endpoint'],
  revoke: ['İzni geri al', 'Revoke access'], endpoint: ['HTTPS hedefi', 'HTTPS endpoint'], route: ['İstek', 'Request'],
  limit: ['İstek başına bayt', 'Bytes per request'], rpm: ['Dakikada istek', 'Requests per minute'],
  defaults: ['Bildirilen sınırlar', 'Declared limits'], effective: ['Etkin sınırlar', 'Effective limits'],
  unavailable: ['Bilgi yok', 'Unavailable'], permission: ['Alıcı izni', 'Receiver grant'], handler: ['Alıcı işleyicisi', 'Receiver handler'],
  ingress: ['Dış bağlantı denetimi', 'Ingress verification'], yes: ['Açık', 'On'], no: ['Kapalı', 'Off'],
  checked: ['Doğrulandı', 'Verified'], unchecked: ['Doğrulanmadı', 'Unverified'],
  separate: ['Dışarıdan veri alımı varsayılan olarak kapalıdır ve ayrıca izin gerektirir.', 'Public delivery is off by default and requires separate approval.'],
  bearer: ['Alıcı anahtarını bilen herkes veri gönderebilir.', 'Anyone holding the receiver token can send data.'],
  deploy: ['Hedefi açmak için sunucudaki giriş kurallarını uygulayıp yeniden yükleyin.', 'To expose this endpoint, apply and reload the ingress rules on the server.'],
  reviewAgain: ['Sürümü yeniden incele', 'Review release again'],
  changed: ['İnceleme sona erdi veya sürüm değişti. Onaylamak için ayrıntıları yeniden açın.', 'The review expired or the release changed. Reopen its details to approve.'],
  failed: ['İşlem tamamlanamadı.', 'The operation could not be completed.'], session: ['Oturum sona erdi. Tekrar giriş yapın.', 'Session expired. Sign in again.'],
  pluginStopped: ['Eklenti durdu (failed).', 'Plugin stopped (failed).'],
  enableAgain: ['Eklentiyi yeniden etkinleştirebilirsiniz.', 'You can enable the plugin again.'],
  reconnect: ['Bağlantı kesildi. İşlemin durumunu denetleyin.', 'Connection lost. Check the operation status.'],
  requiredSetup: ['Eklentileri yönetmek için oturum açmayı yapılandırın.', 'Configure sign-in to manage plugins.'],
  repair: ['Güvenli mod', 'Safe mode'], repairHint: ['Kurtarma için eklentileri devre dışı bırakabilir veya kaldırabilirsiniz.', 'Disable or remove plugins here to recover.'],
  operation: ['İşlem durumu', 'Operation status'], approvals: ['İzinler', 'Permissions'], share: ['Paylaş', 'Share'],
  withdrawn: ['Geri çekildi', 'Withdrawn'], revoked: ['İptal edildi', 'Revoked'], state: ['Durum', 'Status'],
  active: ['Etkin', 'Active'], disabled: ['Devre dışı', 'Disabled'], removed: ['Kaldırıldı', 'Removed'], invalid: ['Geçersiz ayar.', 'Invalid setting.'],
  staged: ['Hazırlanıyor', 'Staging'], starting: ['Başlatılıyor', 'Starting'], migrating: ['Veri yapısı güncelleniyor', 'Migrating'],
  pending_restart: ['Yeniden başlatma bekleniyor', 'Waiting for restart'], succeeded: ['Tamamlandı', 'Completed'], cancelled: ['İptal edildi', 'Cancelled'],
  incomplete: ['Yarım kaldı', 'Incomplete'], pending: ['Bekliyor', 'Pending'], running: ['Sürüyor', 'Running'],
  error: ['Hata kodu', 'Error code'], confirmRemove: ['Eklentiyi kaldırmayı onayla', 'Confirm removal'],
  keep: ['Vazgeç', 'Cancel'], retained: ['Ayarlar ve arşiv saklanır.', 'Settings and archive data are retained.'],
  runningVersion: ['Kurulu sürüm', 'Installed version'], granted: ['İzin verildi', 'Granted'], notGranted: ['İzin verilmedi', 'Not granted'],
  auth: ['Oturum açmanız gerekiyor.', 'Sign-in required.'], cancel: ['Önizlemeyi kapat', 'Close preview'],
};

/** @type {Record<string, [string, string]>} */
const errors = {
  changed_release_history: [
    'Katalog, daha önce yayımlanmış bir sürümün içeriğini değiştiriyor ya da sürümü kaldırıyor; reddedildi.',
    'The catalog changes or removes an already published release; refused.',
  ],
  lost_entry_history: ['Katalog, daha önce listelenen bir eklentiyi düşürüyor; reddedildi.', 'The catalog drops a previously listed plugin; refused.'],
  lost_security_history: ['Katalog, kayıtlı bir güvenlik bildirimini geri alıyor; reddedildi.', 'The catalog rolls back a recorded security notice; refused.'],
  catalog_rollback: [
    'Katalog kabul edilenden eski ya da aynı nesilde farklı; reddedildi.',
    'The catalog is older than the accepted one, or differs at the same generation; refused.',
  ],
  future_catalog: ['Kataloğun tarihi bu makinenin saatinden ileride; saati denetleyin.', 'The catalog is dated ahead of this machine’s clock; check the clock.'],
  read_source_changed: ['Kaynak değişti. Güncel adresi inceleyin.', 'The source changed. Review the current URL.'],
  read_source_network_unavailable: ['Bu kaynak için ağ erişimi doğrulanamadı.', 'Network access for this source could not be verified.'],
  worker_crashed: ['Eklenti işlemi beklenmedik biçimde durdu.', 'The plugin process stopped unexpectedly.'],
  worker_timeout: ['Eklenti işlemi süresinde tamamlanmadı.', 'The plugin operation timed out.'],
  worker_limit: ['İşlem sınırına ulaşıldı veya sınır uygulanamadı.', 'A process limit was reached or could not be applied.'],
  worker_protocol: ['Eklenti işleminden geçersiz yanıt alındı.', 'The plugin process sent an invalid response.'],
  worker_start_failed: ['Eklenti işlemi başlatılamadı.', 'The plugin process could not start.'],
  stop_failed: ['Eklentinin kapandığı doğrulanamadı.', 'Plugin shutdown could not be confirmed.'],
  outcome_unknown: ['İşlemin sonucu doğrulanamadı.', 'The operation outcome could not be confirmed.'],
  sdk_unavailable: ['Bu çağrıda eklenti işlevi kullanılamıyor.', 'This plugin capability is unavailable for this call.'],
  worker_in_use: ['Eklenti başka bir uygulama işleminde çalışıyor.', 'The plugin is running in another application process.'],
};

/** @param {import('./management').Language} lang @param {string} code */
export function errorText(lang, code) {
  return Object.hasOwn(errors, code) ? `${errors[code][lang === 'en' ? 1 : 0]} (${code})` : code;
}

/** @param {import('./management').Language} lang @param {keyof typeof labels} key */
export function t(lang, key) { return labels[key][lang === 'en' ? 1 : 0]; }

/** @param {import('./management').Language} lang @param {string} key */
export function statusText(lang, key) {
  return Object.hasOwn(labels, key) ? t(lang, /** @type {keyof typeof labels} */ (key)) : key;
}

/** @param {import('./management').Language} lang @param {unknown} issue */
export function failure(lang, issue) {
  const code = issue && typeof issue === 'object' && 'code' in issue ? issue.code : '';
  if (code === 'session_expired' || code === 'auth_required') return t(lang, 'session');
  if (code === 'plugin_authentication_required') return t(lang, 'requiredSetup');
  if (code === 'installed_manifest_unavailable') return t(lang, 'installedManifestUnavailable');
  if (typeof code === 'string' && Object.hasOwn(errors, code)) return errorText(lang, code);
  return t(lang, 'failed');
}
