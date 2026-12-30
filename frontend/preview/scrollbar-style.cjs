// The one Chromium argument that every browser here starts with: the screenshot tool (shoot.cjs) and
// the checks (tests/browser/lib.cjs, blocked-storage.cjs).
//
// macOS switches between overlay and classic scrollbars when a mouse goes or comes back, and a running
// Chromium follows: `scrollbar-gutter: stable` (the Sports panel) then takes 0 or 11 px on the same
// page. A Bluetooth mouse that woke up during a run failed preview-shoot that way. Without the overlay
// kind the scrollbars are classic whatever is plugged in.
//
// Chromium keeps only the last --disable-features it is given, so this list replaces Playwright's own
// and has to repeat it. tests/browser/scrollbar-style.cjs compares the two.
const PLAYWRIGHT_DISABLED = ['AvoidUnnecessaryBeforeUnloadCheckSync', 'DestroyProfileOnBrowserClose', 'HttpsUpgrades',
  'HttpsFirstBalancedModeAutoEnable', 'LensOverlay', 'MediaRouter', 'PaintHolding', 'ThirdPartyStoragePartitioning',
  'AvoidCorsURLLoaderRestartOnRedirect', 'TcpPortRandomizationWin', 'OptimizationHints', 'NetworkTimeServiceQuerying',
  'AimEnabled', 'PreconnectToSearch', 'msForceBrowserSignIn', 'msEdgeUpdateLaunchServicesPreferredVersion'];

module.exports = { CLASSIC_SCROLLBARS: `--disable-features=${[...PLAYWRIGHT_DISABLED, 'OverlayScrollbar'].join(',')}` };
