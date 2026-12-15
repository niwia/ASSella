use std::collections::HashMap;
use std::future::Future;
use std::path::PathBuf;
use std::pin::Pin;
use std::sync::Arc;
use std::time::Duration;

use tokio::sync::{mpsc, OnceCell};
use tokio_util::sync::CancellationToken;

use crate::cdn::{fetch_directory_cached_from, save_host_hints, HostHint, Server, DIRECTORY_URL};
use crate::error::{OmegaError, Result};
use crate::fetcher::{
    build_client, spawn_aimd_controller, Control, FetchError, LancacheFallback,
    LancacheFallbackResult, SmartFetcher,
};
use crate::session::{AnonymousTokenBroker, TokenBroker};

use super::types::{JobRequest, OmegaEvent, ServerSource};

/// Cadence for job-wide wire-byte snapshots while network chunks are in flight.
const WIRE_PROGRESS_INTERVAL_MS: u64 = 350;

#[derive(Clone, Debug, Default)]
pub(super) struct RouteState {
    pub(super) requested_route: &'static str,
    pub(super) effective_route: Option<&'static str>,
    pub(super) requested_cell_id: u32,
    pub(super) effective_cell_id: u32,
    pub(super) lancache_detected: Option<bool>,
    pub(super) fallback_occurred: bool,
    pub(super) fallback_reason: Option<&'static str>,
}

pub(super) fn route_kind(source: &ServerSource) -> &'static str {
    match source {
        ServerSource::Directory { .. } => "directory",
        ServerSource::Explicit(_) => "explicit",
        ServerSource::Lancache => "lancache",
    }
}

pub(super) fn requested_cell_for(req: &JobRequest) -> u32 {
    match &req.servers {
        ServerSource::Directory { cell_id } => *cell_id,
        ServerSource::Lancache => req.fallback_cell_id,
        ServerSource::Explicit(_) => 0,
    }
}

struct InitialServers {
    servers: Vec<Server>,
    hints: HashMap<String, HostHint>,
    effective_route: &'static str,
    effective_cell_id: u32,
    lancache_detected: Option<bool>,
    fallback_occurred: bool,
    fallback_reason: Option<&'static str>,
    attach_fallback_hook: bool,
}

struct ResolveCtx<'a> {
    client: &'a reqwest::Client,
    fallback_cell_id: u32,
    lancache_override: &'a Option<Option<Server>>,
    dir_base_url: &'a str,
    app_id: u32,
    proxy: Option<&'a str>,
    dir_cache_path: Option<&'a std::path::Path>,
}

async fn resolve_servers(ctx: &ResolveCtx<'_>, source: &ServerSource) -> Result<InitialServers> {
    let resolved = match source {
        ServerSource::Explicit(list) => InitialServers {
            servers: list.clone(),
            hints: HashMap::new(),
            effective_route: "explicit",
            effective_cell_id: 0,
            lancache_detected: None,
            fallback_occurred: false,
            fallback_reason: None,
            attach_fallback_hook: false,
        },
        ServerSource::Lancache => {
            if ctx.proxy.is_some() {
                return Err(OmegaError::Config(
                    "cannot use -use-lancache together with -proxy (local DNS probe would bypass proxy)"
                        .to_owned(),
                ));
            }
            let detected = match ctx.lancache_override {
                Some(over) => over.clone(),
                None => crate::cdn::lancache_detect().map(crate::cdn::lancache_server),
            };
            match detected {
                Some(cache_srv) => InitialServers {
                    servers: vec![cache_srv],
                    hints: HashMap::new(),
                    effective_route: "lancache",
                    effective_cell_id: 0,
                    lancache_detected: Some(true),
                    fallback_occurred: false,
                    fallback_reason: None,
                    attach_fallback_hook: true,
                },
                None => {
                    let (servers, hints) = fetch_directory_cached_from(
                        ctx.client,
                        ctx.dir_base_url,
                        ctx.fallback_cell_id,
                        ctx.proxy,
                        ctx.dir_cache_path,
                    )
                    .await?;
                    InitialServers {
                        servers,
                        hints,
                        effective_route: "directory",
                        effective_cell_id: ctx.fallback_cell_id,
                        lancache_detected: Some(false),
                        fallback_occurred: true,
                        fallback_reason: Some("no_cache"),
                        attach_fallback_hook: false,
                    }
                }
            }
        }
        ServerSource::Directory { cell_id } => {
            let (servers, hints) = fetch_directory_cached_from(
                ctx.client,
                ctx.dir_base_url,
                *cell_id,
                ctx.proxy,
                ctx.dir_cache_path,
            )
            .await?;
            InitialServers {
                servers,
                hints,
                effective_route: "directory",
                effective_cell_id: *cell_id,
                lancache_detected: None,
                fallback_occurred: false,
                fallback_reason: None,
                attach_fallback_hook: false,
            }
        }
    };
    let servers: Vec<Server> = resolved
        .servers
        .into_iter()
        .filter(|s| s.serves_app(ctx.app_id))
        .collect();
    if servers.is_empty() {
        return Err(OmegaError::NoServers);
    }
    Ok(InitialServers {
        servers,
        ..resolved
    })
}

pub(super) fn validate_server_source(source: &ServerSource, has_proxy: bool) -> Result<()> {
    if matches!(source, ServerSource::Lancache) && has_proxy {
        return Err(OmegaError::Config(
            "cannot use -use-lancache together with -proxy (local DNS probe would bypass proxy)"
                .to_owned(),
        ));
    }
    Ok(())
}

struct EngineLancacheFallback {
    client: reqwest::Client,
    dir_base_url: String,
    cell_id: u32,
    app_id: u32,
    proxy: Option<String>,
    dir_cache_path: Option<PathBuf>,
    token_broker: Option<Arc<dyn TokenBroker>>,
    allow_anonymous_session: bool,
    control: Arc<Control>,
    events: mpsc::Sender<OmegaEvent>,
    route_state: Arc<std::sync::Mutex<RouteState>>,
    anon_broker: Arc<std::sync::Mutex<Option<Arc<AnonymousTokenBroker>>>>,
}

impl LancacheFallback for EngineLancacheFallback {
    fn resolve_directory(
        &self,
        reason_category: &'static str,
    ) -> Pin<
        Box<
            dyn Future<Output = std::result::Result<LancacheFallbackResult, FetchError>>
                + Send
                + '_,
        >,
    > {
        Box::pin(async move {
            let (servers, hints) = fetch_directory_cached_from(
                &self.client,
                &self.dir_base_url,
                self.cell_id,
                self.proxy.as_deref(),
                self.dir_cache_path.as_deref(),
            )
            .await
            .map_err(|e| FetchError::Transient(e.to_string()))?;
            let servers: Vec<Server> = servers
                .into_iter()
                .filter(|s| s.serves_app(self.app_id))
                .collect();
            if servers.is_empty() {
                return Err(FetchError::Transient(OmegaError::NoServers.to_string()));
            }
            let broker: Option<Arc<dyn TokenBroker>> = if let Some(ref b) = self.token_broker {
                Some(b.clone())
            } else if self.allow_anonymous_session {
                let anon = Arc::new(
                    AnonymousTokenBroker::new(self.cell_id, None)
                        .with_proxy(self.proxy.clone())
                        .with_cancel(self.control.cancel_token()),
                );
                if let Ok(mut slot) = self.anon_broker.lock() {
                    *slot = Some(anon.clone());
                }
                Some(anon)
            } else {
                None
            };
            let ev = {
                let mut st = self.route_state.lock().unwrap_or_else(|p| p.into_inner());
                st.effective_route = Some("directory");
                st.effective_cell_id = self.cell_id;
                st.fallback_occurred = true;
                st.fallback_reason = Some(reason_category);
                OmegaEvent::RouteResolved {
                    requested_route: st.requested_route,
                    effective_route: "directory",
                    requested_cell_id: st.effective_cell_id,
                    lancache_detected: st.lancache_detected,
                    fallback_occurred: true,
                    fallback_reason: Some(reason_category),
                    auth_needed: false,
                    auth_recovery_count: 0,
                }
            };
            let _ = self.events.send(ev).await;
            Ok(LancacheFallbackResult {
                servers,
                hints,
                token_broker: broker,
            })
        })
    }
}

pub(super) struct LazyFetcher {
    app_id: u32,
    source: ServerSource,
    fallback_cell_id: u32,
    lancache_override: Option<Option<Server>>,
    directory_url_override: Option<String>,
    proxy: Option<String>,
    dir_cache_path: Option<PathBuf>,
    token_broker: Option<Arc<dyn TokenBroker>>,
    allow_anonymous_session: bool,
    control: Arc<Control>,
    auto_concurrency: Option<(usize, usize)>,
    events: mpsc::Sender<OmegaEvent>,
    route_state: Arc<std::sync::Mutex<RouteState>>,
    anon_broker: Arc<std::sync::Mutex<Option<Arc<AnonymousTokenBroker>>>>,
    inner: OnceCell<Arc<SmartFetcher>>,
    aimd_stop: CancellationToken,
    aimd_handle: std::sync::Mutex<Option<tokio::task::JoinHandle<()>>>,
    wire_handle: std::sync::Mutex<Option<tokio::task::JoinHandle<()>>>,
}

impl LazyFetcher {
    pub(super) fn new(
        req: &JobRequest,
        control: Arc<Control>,
        events: mpsc::Sender<OmegaEvent>,
    ) -> Self {
        let requested_route = route_kind(&req.servers);
        let req_cell = requested_cell_for(req);
        Self {
            app_id: req.app_id,
            source: req.servers.clone(),
            fallback_cell_id: req.fallback_cell_id,
            lancache_override: req.lancache_override.clone(),
            directory_url_override: req.directory_url_override.clone(),
            proxy: req.proxy.clone(),
            dir_cache_path: req.dir_cache_path.clone(),
            token_broker: req.token_broker.clone(),
            allow_anonymous_session: req.allow_anonymous_session,
            control,
            auto_concurrency: req.auto_concurrency,
            events,
            route_state: Arc::new(std::sync::Mutex::new(RouteState {
                requested_route,
                effective_route: None,
                requested_cell_id: req_cell,
                effective_cell_id: req_cell,
                lancache_detected: None,
                fallback_occurred: false,
                fallback_reason: None,
            })),
            anon_broker: Arc::new(std::sync::Mutex::new(None)),
            inner: OnceCell::new(),
            aimd_stop: CancellationToken::new(),
            aimd_handle: std::sync::Mutex::new(None),
            wire_handle: std::sync::Mutex::new(None),
        }
    }

    pub(super) async fn get(&self) -> std::result::Result<&Arc<SmartFetcher>, FetchError> {
        let initialize = self.inner.get_or_try_init(|| async {
            let http = build_client(self.proxy.as_deref())
                .map_err(|e| FetchError::NetConfig(e.to_string()))?;
            let dir_base = self
                .directory_url_override
                .as_deref()
                .unwrap_or(DIRECTORY_URL);
            let resolved = resolve_servers(
                &ResolveCtx {
                    client: &http,
                    fallback_cell_id: self.fallback_cell_id,
                    lancache_override: &self.lancache_override,
                    dir_base_url: dir_base,
                    app_id: self.app_id,
                    proxy: self.proxy.as_deref(),
                    dir_cache_path: self.dir_cache_path.as_deref(),
                },
                &self.source,
            )
            .await
            .map_err(|e| FetchError::Transient(e.to_string()))?;

            let broker: Option<Arc<dyn TokenBroker>> = if let Some(ref b) = self.token_broker {
                Some(b.clone())
            } else if self.allow_anonymous_session && resolved.effective_route == "directory" {
                let anon = Arc::new(
                    AnonymousTokenBroker::new(resolved.effective_cell_id, None)
                        .with_proxy(self.proxy.clone())
                        .with_cancel(self.control.cancel_token()),
                );
                if let Ok(mut slot) = self.anon_broker.lock() {
                    *slot = Some(anon.clone());
                }
                Some(anon)
            } else {
                None
            };

            let allow_hedging = self.proxy.is_none();
            let mut sf_val = SmartFetcher::new_configured(
                http.clone(),
                resolved.servers,
                self.app_id,
                self.control.clone(),
                resolved.hints,
                broker,
                allow_hedging,
            );
            if resolved.attach_fallback_hook {
                sf_val = sf_val.with_lancache_fallback(Arc::new(EngineLancacheFallback {
                    client: http,
                    dir_base_url: dir_base.to_owned(),
                    cell_id: self.fallback_cell_id,
                    app_id: self.app_id,
                    proxy: self.proxy.clone(),
                    dir_cache_path: self.dir_cache_path.clone(),
                    token_broker: self.token_broker.clone(),
                    allow_anonymous_session: self.allow_anonymous_session,
                    control: self.control.clone(),
                    events: self.events.clone(),
                    route_state: self.route_state.clone(),
                    anon_broker: self.anon_broker.clone(),
                }));
            }
            let sf = Arc::new(sf_val);
            if let Some((min_n, max_n)) = self.auto_concurrency {
                let h = spawn_aimd_controller(
                    sf.clone(),
                    self.control.clone(),
                    min_n,
                    max_n,
                    self.aimd_stop.clone(),
                );
                if let Ok(mut slot) = self.aimd_handle.lock() {
                    *slot = Some(h);
                }
            }
            {
                let sf_w = sf.clone();
                let events_w = self.events.clone();
                let stop_w = self.aimd_stop.clone();
                let cancel_w = self.control.cancel_token();
                let wh = tokio::spawn(async move {
                    let period = Duration::from_millis(WIRE_PROGRESS_INTERVAL_MS);
                    let mut tick =
                        tokio::time::interval_at(tokio::time::Instant::now() + period, period);
                    tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
                    let mut last_sent = 0u64;
                    loop {
                        tokio::select! {
                            biased;
                            _ = stop_w.cancelled() => break,
                            _ = cancel_w.cancelled() => break,
                            _ = tick.tick() => {
                                let cur = sf_w.wire_bytes();
                                if cur > last_sent && events_w.try_send(OmegaEvent::WireProgress {
                                    wire_bytes_total: cur,
                                }).is_ok() {
                                    last_sent = cur;
                                }
                            }
                        }
                    }
                });
                if let Ok(mut slot) = self.wire_handle.lock() {
                    *slot = Some(wh);
                }
            }

            {
                let mut st = self.route_state.lock().unwrap_or_else(|p| p.into_inner());
                st.effective_route = Some(resolved.effective_route);
                st.effective_cell_id = resolved.effective_cell_id;
                st.lancache_detected = resolved.lancache_detected;
                st.fallback_occurred = resolved.fallback_occurred;
                st.fallback_reason = resolved.fallback_reason;
            }
            let _ = self
                .events
                .send(OmegaEvent::RouteResolved {
                    requested_route: route_kind(&self.source),
                    effective_route: resolved.effective_route,
                    requested_cell_id: if resolved.effective_route == "directory" {
                        resolved.effective_cell_id
                    } else {
                        0
                    },
                    lancache_detected: resolved.lancache_detected,
                    fallback_occurred: resolved.fallback_occurred,
                    fallback_reason: resolved.fallback_reason,
                    auth_needed: false,
                    auth_recovery_count: 0,
                })
                .await;

            Ok(sf)
        });
        let cancel = self.control.cancel_token();
        tokio::select! {
            biased;
            _ = cancel.cancelled() => Err(FetchError::Cancelled),
            result = initialize => result,
        }
    }

    pub(super) fn route_snapshot(&self) -> (RouteState, bool, u64) {
        let st = self
            .route_state
            .lock()
            .unwrap_or_else(|p| p.into_inner())
            .clone();
        let sf_auth = self.inner.get().map(|sf| sf.auth_needed()).unwrap_or(false);
        let anon_auth = self
            .anon_broker
            .lock()
            .ok()
            .and_then(|g| g.as_ref().map(|b| b.auth_needed()))
            .unwrap_or(false);
        let sf_rec = self
            .inner
            .get()
            .map(|sf| sf.auth_recovery_count())
            .unwrap_or(0);
        let anon_rec = self
            .anon_broker
            .lock()
            .ok()
            .and_then(|g| g.as_ref().map(|b| b.recovery_count()))
            .unwrap_or(0);
        (st, sf_auth || anon_auth, sf_rec.max(anon_rec))
    }

    pub(super) fn wire_bytes(&self) -> u64 {
        self.inner.get().map(|f| f.wire_bytes()).unwrap_or(0)
    }

    pub(super) fn fetched_chunks(&self) -> u64 {
        self.inner.get().map(|f| f.fetched_chunks()).unwrap_or(0)
    }

    pub(super) fn retries(&self) -> u64 {
        self.inner.get().map(|f| f.retries()).unwrap_or(0)
    }

    /// Configured speed cap currently in effect on the shared `Control`
    /// (0 = unlimited), for truthful `Progress` telemetry.
    pub(super) fn speed_limit(&self) -> u64 {
        self.control.speed_limit()
    }

    /// Live concurrency limit currently in effect on the shared
    /// `Control` (AIMD-adjusted), for truthful `Progress` telemetry.
    pub(super) fn current_concurrency(&self) -> usize {
        self.control.limit()
    }

    pub(super) async fn shutdown(&self) {
        self.aimd_stop.cancel();
        let h = self.aimd_handle.lock().ok().and_then(|mut s| s.take());
        if let Some(h) = h {
            let _ = h.await;
        }
        let wh = self.wire_handle.lock().ok().and_then(|mut s| s.take());
        if let Some(wh) = wh {
            let _ = wh.await;
        }
        let (eff_route, eff_cell) = {
            let st = self.route_state.lock().unwrap_or_else(|p| p.into_inner());
            (st.effective_route, st.effective_cell_id)
        };
        if let (Some(sf), Some("directory")) = (self.inner.get(), eff_route) {
            let hints = sf.export_hints().await;
            save_host_hints(
                self.dir_cache_path.as_deref(),
                eff_cell,
                self.proxy.as_deref(),
                hints,
            );
        }
    }
}

impl Drop for LazyFetcher {
    fn drop(&mut self) {
        self.aimd_stop.cancel();
    }
}
