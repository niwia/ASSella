# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Changed
- **Steam Tab: One Click, One Action Popup**: A single click on a game in **Library → Steam → Games** now opens a themed action popup with **Game Details**, **Download DLCs** / **Manage DLCs**, **Steam Store**, **SteamDB** and **Open Install Folder** (when installed). Double-click no longer hides a separate DLC action and the Steam right-click menu is gone, so the Steam tab uses the same one-click gesture as every other tab. Details, DLC setup (DepotSelectionDialog with the DLC-only guard and the active manifest provider), Store and SteamDB all reuse their existing paths.
- **Game Details Respects Steam Ownership**: New `utils.game_modes.resolve_game_tier()` classifies each record as **managed**, **DLC-only** or **catalogue** from the record itself rather than the visible tab or a stale status. Unmanaged Steam installs no longer offer **Verify/Install**, branch switching, **Move to AT0-M** or **Uninstall**; DLC-only installs keep those disabled and leave the base game to Steam. DLC depot, unlock and tool actions stay available for configuring DLCs.

### Fixed
- Steam-tab context menu no longer calls the nonexistent `_open_install_folder` (the folder action now opens the resolved install path), and the DLC discovery callbacks post through `utils.main_thread.post_to_main_thread` instead of scheduling `QTimer.singleShot` from a worker thread.
- DLC-Only sorting (`dlc_only_first`) now uses the record-aware predicate, so a record-flagged DLC-only game can no longer sort as a normal game.
- Game Details' DRM tiles (SLSonline, Netsock, EOS proxy, Steamless, Goldberg) are now disabled for record-flagged DLC-only games, not only for setting-flagged ones.

## [3.2.0beta3] - 2026-11-29

### Added
- **Unified Manifest Provider Registry & Stealth Integration**: Consolidated Hubcap, Ryuu's Manifests, and LuaTools behind a shared provider registry with capability flags (`CONTENTS`, `STATS`, `AUTH`, `WORKSHOP`), bundle provenance tracking, soft-fallback prompts gated on Hubcap API key availability, and Stealth proxy pre-warming / live status reporting in Visor.
- **Consent-Gated Hubcap Fallback**: When Ryu or LuaTools is set as primary, falling back to Hubcap now requires both a configured Hubcap API key and explicit user approval via a session-remembered prompt; Vapor's local MRC/CDN path stays free of hidden Hubcap calls.
- **Settings Split into Providers & Services**: Separated manifest/key providers (`Hubcap`, `Ryu (beta)`, `LuaTools`, `OpenValve`) into **Providers** and combined `SteamDB` + `SteamGridDB` into a single scrollable **Services** page above `Theme`, leaving room for future services.
- **Extensible Visor Health Evaluator**: Added `utils.visor_health` as a pure, Qt-free health evaluator with an `extra_issues` port for future modules.
- **Parallel Missing-Manifest Fetching**: Bounded 4-worker parallel missing-manifest fetching with a network-error circuit breaker, thread-local HTTP sessions (`WudrmMRCFetcher`, `SteamCDNDownloader`), and live `x/y` progress reporting in the Fetch Manifest dialog.
- **Interactive Installer Overhaul**: Added animated block logo, locale-aware UTF-8 detection, and gamepad/TTY input support.

### Changed
- **Core Architectural Consolidation**:
  - Extracted `"I bought the game"` de-integration (`wipe_sls_only`) and atomic Goldberg backup restoration into `core.deintegration` with a single `batch_config_edit` pass and structured `WipeOutcome`, removing `ui/` imports from `utils/` and `managers/`.
  - Centralized `installed_buildid` key shapes, read precedence (`settings` vs `acf`), stamping, and clearing in `utils.build_identity`.
  - Centralized `depot_selection/{appid}` JSON storage in `utils.depot_selection_store`.
  - Consolidated AT0-M migration eligibility rules across Batch, Game Details, and Depot Selection into `utils.atom_migration_plan`.
  - Collapsed the Verify continuation state machine into `core.verify_flow.VerifySession`, leaving the Library dialog as a thin UI host.
  - Extracted headless depot metadata resolution (`core.native_steam.depot_metadata`) and SLS registration (`core.native_steam.sls_registration`) out of `NativeSteamDownloadTask`.
  - Consolidated provider selection, credential gating, health TTL, and canonical acquisition into `core.manifest_provider` so opening Settings no longer mutates saved provider choices.
- **True Lazy Imports for Settings Tabs**: Tab modules under `settings_tabs` are now imported on demand when their tab is opened, preventing unused tabs from loading on cold Settings opens and preventing unbuilt tabs (like `Advanced`) from resetting settings on close.
- **Depot Selection & ProtonDB UI Polish**:
  - Replaced multi-button storage selectors and `Remember choice` toggles in Single- and Multi-Depot selection dialogs with a unified `ModernComboBox` storage dropdown including `Custom folder...`.
  - Made left-pane Content categories (`DLC`, `Soundtracks`, `Extras`) collapsible/expandable with tri-state checkboxes, removed the redundant bottom-bar summary label, and wired `Filter content...` to filter both Content groups and Depots simultaneously.
  - Styled ProtonDB library badges as clean, borderless Title Case text (`Platinum`, `Gold`, `Silver`, `Bronze`, `Borked`, `Native`).
- **Provider-Agnostic Status Polling**: `_check_hubcap_status_async` and the missing-`/contents` check gate on `providers_with(Capability.CONTENTS)` and call the facade, so `auto` and non-Hubcap providers are no longer skipped.
- **Depot Dialog Cleanup**: Removed the unused storage-button-group restyle block, the overflow-combo helper and `_add_section_header`; the base dialog's `should_remember_storage()` legacy hook now consistently reports `False` (storage is configured in Settings → Downloads).
- **Content Filter Debounce**: Typing in `Filter content...` reuses the existing 30 ms refresh coalescer instead of rebuilding both panes per keystroke.
- Version bumped to **3.2.0beta3** (build `2026-11-29T12:01:00Z`).

### Fixed
- **Visor Health Offline False-Positive**: Offline Steam with SLS Native API enabled now reports `Good` instead of `Attention`; `Attention` is reserved for running Steam without SLS injection, missing/outdated SLS binaries, config/watcher issues, or external health issues.
- **Lua-Only Bundle Cache Redundancy**: Dropped the `.manifest`-file-only filter in `ProcessZipTask`'s `available_depots` baseline so valid `.lua`-only bundles use their already-parsed GIDs instead of re-fetching every depot sequentially.
- **Provider-Agnostic Missing-Key Status & Checks**: Replaced Hubcap-only `"Awaiting Hubcap Key"` labels and tooltips with provider-agnostic `"Missing Key"` wording and gated `/contents` background checks on `Capability.CONTENTS`.
- **Stealth Tunnel Churn & Silent Bypass**: Tunnel construction is now single-flight (concurrent callers join one background build instead of each spawning a wireproxy that tears down the others), a cold WARP/WireGuard handshake gets a second probe instead of being killed, failures back off 1s → 60s and reset on a successful proxied response instead of muting the proxy for a flat 60s, and a failed pre-warm re-arms itself after 45s. The Visor reports a `Bypassing` state with the remaining window and the last error.
- **Lua-Only Baseline Regression**: `build_available_depots()` now feeds `check_hubcap_vs_steam_depots`, so a depot is "available" only when its GID is actually known — the previous dict comprehension inserted `None` keys and hid genuinely missing depots. Covered by `scripts/test_bundle_matrix.py`.
- **Manifest Fetch Overlay Resurrection**: Progress ticks emitted after `FetchManifestDialog` closed no longer rebuild the dismissed loading overlay.
- **MRC Cache Drops Under Parallel Fetch**: The at0-m MRC SQLite cache runs in WAL mode with a 10s busy timeout, so concurrent manifest workers stop silently losing rows.
- **Circuit-Breaker Log Noise**: Depots skipped because the fetch breaker opened are logged at info level instead of as per-depot failures.
- **Crash When Reusing a TaskRunner**: `TaskRunner.stop()` checks `sip.isdeleted(worker)` before disconnecting signals, fixing a SIGSEGV after the worker was already deleted.
- **Custom Storage Subtitle**: Custom storage entries use `setItemSubtitle()` rather than writing to `UserRole + 1`, which the combo delegate never read.

## [3.2.0beta1] - 2026-11-22

### Added
- **Standalone Custom Folder Installs**: Download a game directly into any arbitrary directory without requiring a Steam library, `.acf` manifest, or SLSsteam involvement. Features a dedicated storage picker in depot selection, persistent tracking in `standalone_games`, dedicated "Standalone install" badge in library view, safe uninstallation refusing system paths, and isolated cancel cleanup that removes only files created by the job.
- **Modernized Interactive Uninstall Modal**: Redesigned uninstall dialog with inline option cards, reclaimable disk size calculation, pre- and post-uninstall transparency summaries, prefix preservation guarantees, and a direct "Open Prefix" tool button.
- **Stealth Proxy Multi-Endpoint Rotation Pool**: Multi-endpoint proxy rotation with sequential benchmarking, alive probing, latency probe suppression, and automated failover guards.
- **UI Modernization & Material You Checkmarks**: Vector checkmarks and glyphs replacing emojis and legacy controls, hero banner layout in Game Details with ProtonDB / SteamDB lockup parity, and active notifications when adding a new Steam library while Steam is running.
- **Updated Bundled Plugins**: Upgraded bundled Styx to 2.5 and SpaceBunny to 2.0.5 with modern test harness recognition.
- **Hermetic Testing & CI Gates**: Added `scripts/test_config_write_safety.py` and `scripts/test_yaml_and_ratings_fixes.py` to CI; made test suites completely hermetic and independent of external Hubcap network dependencies and local Steam installations.

### Fixed
- **Failed Job Status Reporting**: Worker exceptions and finalize errors are now properly propagated and reported as `Failed` in terminal history and DDM status; `job_finished()` consumes an explicit failure flag, preventing failed jobs from falsely reporting success or marking games up-to-date.
- **AT0-M & Plugin Game Classification**: Library scans no longer stamp `is_accela_install=True` onto AT0-M and plugin installs, restoring their visibility in `At0mUpdateChecker` and preventing them from being falsely routed through ACCELA update routines.
- **ACF Depot Discovery Fallback**: Repaired the depot cache manifest discovery regex (`app<appid>_depot(\d+)`), which previously failed due to a string-split assumption; enables repair of adopted ACFs with empty `InstalledDepots`.
- **Stale Scope Pruning on Re-registration**: Plugin re-registration and DLC-only purging now diff against previous records to remove deselected DLC AppIDs, depots, keys, and tokens from `config.yaml` while strictly preserving shared redists and entitlements.
- **Unkeyed AT0-M Depot Transparency**: AT0-M handoff performs an emergency Hubcap refresh when encountering unkeyed depots; if still missing, displays an explicit themed warning dialog detailing the excluded depots instead of silently installing an incomplete game.
- **Key & MRC Validation Hardening**: Rejects HTTP error bodies (such as `403` or `500`) and numbers under 8 digits from being treated as manifest request codes; validates cached depot keys to be 64-hex non-placeholder AES keys; and added `DepotKeyManager.get_depot_key()` with strict key validation.
- **Manifest Pinning Safety**: Guards against pinning manifest GID `0` into `ManifestIds`.
- **User Launch Options Preservation**: Automatic DLC, Netsock, and AT0-M cleanup removes only entries carrying ASSella markers (`netsock.so`, `LD_AUDIT`, `#assella-bypass`), preserving user-configured flags (e.g. `-dx11`, `PROTON_*`).
- **Consistent Large DLC Handling**: Centralized `DLC_DATA_THRESHOLD = 64` across modules; DLC sets with 64+ entries consistently use `DlcData` instead of overflowing `AdditionalApps`.
- **Ghost DLC Pending Game Filtering**: `assella_pending.py` filters out child DLC AppIDs found in `DlcData`, plugin records, and `[DLC]` comments, stopping DLCs from appearing as uninstalled standalone base games.
- **Atomic ACF Writing & Linux Shape**: ACFs are written atomically via backup or PID-specific temp files; sets `include_depots=True` across all platforms so Linux/SteamOS ACFs include `InstalledDepots`.
- **SLSsteam Config & YAML Architecture Overhaul**:
  - `_atomic_write` and `batch_config_edit` preserve system file inodes for SLSsteam inotify watchers.
  - Normalizes empty flow sections (`AdditionalApps: {}`, `DlcData: {}`, etc.) and single-line flow collections (`AdditionalApps: [1, 2]`) to editable block style, fixing silent write drops.
  - Comment-safe value updates: inline comments survive boolean updates without mangling (`Plugins: yes # note`).
  - Strict duplicate-key validation rejecting invalid edits across all YAML mapping depths.
  - Multi-writer concurrency serialization via process-local `config_write_lock`.
  - Config writers return explicit `WriteOutcome` codes (`CHANGED`, `ALREADY_PRESENT`, `NOT_PRESENT`, `REFUSED`, `FAILED`).
  - Empty sections no longer tombstone the following key's line or child entries.
- **Tolerant Manifest & Zip Handling**: Hubcap zip reader tolerates CRC-32 mismatches on modified zip streams, and guards progress dialog lifetimes during file previews.
- **NixOS Launcher Resilience**: Defensive user resolution for NixOS PATH profile expansion and execution sentinel handling.
- **Library Detection & Double Nesting**: Fixed `is_path_in_steam_library` recognition of fresh/dual-boot libraries, and prevented double `steamapps/common` path nesting.
- **Standalone Lifecycle & Uninstall Safety**: Cancel cleanup snapshots created files and preserves user folders; standalone uninstallation refuses system/home ancestors.

### Changed
- Version bumped to **3.2.0beta1** (build 2026-11-22).

## [3.1.0] - 2026-11-09

### Added
- **Christmas(beta) Seasonal Theme**:
  - Multi-layer 60 FPS `SnowEngine` particle physics with sinusoidal drift, bokeh depth-of-field blur on foreground flakes, and automatic sleep on minimize.
  - Knitted Nordic sweater pattern wallpaper with subtle gradient transparency and vignette.
  - Vector candy-cane switches, festive checkboxes, and radio buttons.
  - Animated download progress bar featuring Santa Claus, flying reindeer, stardust trail, and snowy village chimneys.
  - Organic dripping snow contour along top edge of main and dialog titlebars.
  - Dynamic synchronization of titlebar version label color with the active accent color and control icons.
  - Seasonal auto-activation window (December 20–26, once per year).
- **ZSync2 Delta-Update Fallback**:
  - Bundled `zsync2` under `AppDir/bin/zsync2-root/` with dynamic RUNPATH and bundled OpenSSL 1.1/gcrypt runtime, resolving TLS-dead Ubuntu stock zsync failures.
  - Added `-u <download_url>` override in `app_update_manager.py` to bypass legacy `gh-releases-zsync` descriptors in control files.
  - Hardened launcher wrapper with `LD_LIBRARY_PATH` prepending to guarantee bundled libraries load first.
  - Titlebar pulse indicator for available updates triggering fast delta ZSync updates.
- **Katamari Plugin Architecture & Dedicated Tab**:
  - Dedicated **Plugins** tab in Settings (active when AT0-M is enabled) with real-time two-way sync for `~/.config/SLSsteam/katamari.conf.lua`.
  - Bundled full Katamari suite: SpaceBunny, Lobster, Styx, Bakeneko, Pineapple, and Lettuce (enabled by default).
  - Centralized foreign plugin collision detection with automatic backup (`.lua.bak`) and prompt to resolve conflicts.
- **Companions Management (Uran & Epsilon)**:
  - Settings -> Companions tab for monitoring and managing the Uran Decky plugin and Epsilon systemd user service.
  - Inode-preserving atomic config editing via `utils/companions.py`.
- **UI Modernization & Game Details Overhaul**:
  - Content-grouped Depot Selector for standard installs with dynamic height scaling.
  - Hero banner layout in Game Details with side metadata, SteamDB lockup logo, and ProtonDB badge parity.
  - Floating loading overlay during download and handoff actions.
  - Translucent frosted glass card styling for the Downloads -> Cached tab.
  - Native ACCELA-style desktop shortcut creation.
  - Custom launcher bypass binary picker and config injection.
- **Storage & Auto-Tuning**:
  - Real-world wire-speed adaptive auto-tuning with hill climbing.
  - Install library selection memory for both ASSella and AT0-M modes.

### Changed
- Promoted seasonal holiday theme to `Christmas(beta)` and cleaned up audio playback toggles.
- Retired legacy Hubcap interceptor in favor of modern Lettuce plugin.
- Decoupled Wirecutter proxy token (`X-Assella-Token`) from Katamari worker credentials.
- Streamlined Platform Mismatch dialog to clearly describe Steam Play compatibility requirements.
- Standardized external Hubcap API status caching to 5 minutes across Visor and Search Game tabs.

### Fixed
- **DLC Mode Persistence & Invariants**:
  - Symmetrical DLC mode memory: ASSella records `dlc_mode_source/{appid}` to distinguish between native Steam Play and AT0-M DLC configurations.
  - Strictly guarded base/parent AppIDs from entering `AdditionalApps` or `AdditionalDepots` in DLC-only mode.
  - Scrubbed stale base AppIDs automatically during library scans.
  - Resolved `DepotSelectionDialog` kwarg crashes and false native routing.
  - Filtered unreleased DLCs from depot selection to prevent broken installs.
- **Install & Verify Protections**:
  - Strictly bypassed remote verify checks for pinned builds to protect against upstream manifest clobbering.
  - Decoupled stale bundle freshness from rollback flag to prevent build ID and update cache poisoning.
  - Strictly enforced no-ACF invariant during handoff: ASSella delegates manifest creation natively to Steam and SLSsteam.
- **Performance & Stalls**:
  - Cached smoothly scaled wallpaper pixmap on resize (`_cached_scaled_bg`), completely eliminating the 4.95s GUI thread stall.
  - Lazy-loaded Settings tabs (`addLazyTab`) and asynchronous Game Details artwork/depots loading.
- **Code Quality & Error Handling**:
  - Comprehensive silent exception gate (`scripts/test_silent_exception_gate.py`): eliminated silent `except Exception: pass` swallows across all modules.
  - Fixed `DialogRaiser` eventFilter return value on PyQt6.

## [3.0.6] - 2026-10-28

### Added
- Native PassThrough high-DPI scaling policy for docked Steam Deck and Wayland displays.
- Modernized CLI: replaced legacy Urwid menus with Python Rich for depot/DLC selection, colorized status tables, and multi-column progress tracking.

### Fixed
- Fixed appimageupdatetool delta updates with -O in-place overwrite and explicit target paths.
- Fixed QByteArray decode error in image_fetcher for Last-Modified header validation.
- Dual-routed CLI messages in assfixer to persistent loggers while preserving terminal output.
- Manifest-driven companion plugin filtering and 0-byte corrupt stub protection.
- Guarded QThread lifecycle assertions in TaskRunner and single depot dialog on Qt 6.11.

### Changed
- Upgraded Python standalone AppImage runtime to 3.13.18.
- Upgraded PyQt6 to 6.11.0 / Qt 6.11.2 with fractional scaling protocol support.
- Updated dependencies: cryptography 50.0.2, psutil 7.2.2, wsproto 1.3.2, beautifulsoup4 4.15.0, capstone 5.0.9.

## [3.0.5] - 2026-10-27

### Added
- Dynamic titlebar theming with clean header for normal installs
- Async header fallback and disk color cache
- Dynamic theming with PS5 ambient drift effect
- Game thumbnail vibrant color extraction for ambient radial gradient background
- Redesigned header with click-to-copy AppID, symmetric pills, and smart single-depot routing
- Modernized edition catalog using IStoreBrowseService GetItems API
- DLC mode memory persistence and AT0-M DLC selection dialog
- Custom Byparr solver configuration and Extras plugins support
- AT0-M vs ACCELA mode selection with 64+ DlcData quality-of-life improvements for Steam games
- Missing/pending AT0-M depots displayed as tagged unclickable entries in game details
- Split config buttons for Lobster and Hubcap, AT0-M key sync, single-depot DLC check
- Plugin version display in UI
- Greyscaling of owned DLCs and resized AT0-M setup modal
- Refactored platform mismatch modal UX with eliminated duplicate DLC badges
- Manifest ground truth comparison and self-healing depot recovery
- Human-readable build dates and strict no-ACF invariant enforcement
- Selective DLC entitlement persistence with AdditionalDepots guarded against parent AppIDs
- Direct TLS fast-path for SteamDB racing with dual patchnotes parser and Byparr fallback
- Official SteamDB RSS feed parsing for rich patchnotes and build history
- RenderAppSection fast-path supporting up to 50 builds with Byparr background follow-up
- Bundled zsync fallback support
- Config templates for AT0-M migration
- Online multiplayer and proxy guide with screenshots

### Changed
- Standardized on prepacked spacebunny.lua (v1.8.2) instead of spacebunny1.5 across AT0-M settings and plugin manager, automatically archiving redundant spacebunny1.5.lua to .bak
- Default plugin switched to spacebunny; Lobster autodeployed with AT0-M; smallcrab disabled
- Added steamrun/opensteamtool MRC endpoints

### Fixed
- Safely exclude unkeyed content depots from AdditionalDepots during AT0-M migration with user warnings to prevent DepotWithoutKey failures
- Manifest fix choice modal for atom scope; scoped DLC AppTokens
- Seasonal accent mismatch in tests; aligned DLC mode badge test suites
- Byparr close exception logging and AppToken injection in AT0-M mode
- Pinned vdf git URL to @v4.0 to resolve pip dependency conflict with steam
- Audit findings across AT0-M migration, config permissions, key sync timestamps, and installer
- Lua config string escaping, Hubcap key validation, and plugin .bak preservation on undeploy
- Used get_plugin_status in morrenus tab; added alias in plugin manager
- Test button layout in downloads tab and sanitized wirecutter URL scheme
- Preserved Update All button styling during prep; omitted unconditional -validate
- Refined DLC-only edition selection, polished bottom bar, added ambient radial gradient
- Compact depot selection dialog dimensions; handled blacklisted bundle depots
- Unlinked destination symlink before mv to prevent ELOOP on older coreutils
- Guarded BASH_SOURCE check when executing via piped stdin
- Hardened desktop shortcuts, temp file tracking, download retries, and uninstaller parity
- Repaired broken ACFs in-place instead of deleting
- Removed redundant pre-flight gate from single-game migration engine
- StateFlags set to 6 in ACF during transfer; fixed install instead of deleting

### Build
- Bumped curl-cffi to 0.17.0 for modern browser TLS impersonation

### CI
- Added CI regression gate, guarded cleanup paths, and set StartupWMClass for installer

### Docs
- Added online multiplayer and proxy guide with screenshots

### Reverted
- Reverted UI animation and restored user accent color for buttons and selection

### Other
- AT0-M migration hardening with bundled zsync fallback and config templates (v3.0.4)
