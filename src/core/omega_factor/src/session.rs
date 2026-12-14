//! Optional Steam CM session layer for CDN auth-token minting.
//!
//! Tokenless CDN servers do not hit this module at all. When a server returns
//! `401`/`403`, [`SmartFetcher`] consults a [`TokenBroker`] to lazily open one
//! anonymous CM session, mint a `(depot, host)` CDN token, cache it until near
//! expiry, and retry the host once. When a proxy is configured, the CM
//! connection itself is tunneled through it (SOCKS5 / HTTP CONNECT, then
//! TLS + WebSocket inside the tunnel — modern Steam CM is WebSocket-only).

use std::collections::HashMap;
use std::future::Future;
use std::pin::Pin;
use std::time::{Duration, SystemTime};

use bytes::Bytes;
use futures_util::{SinkExt, StreamExt};
use serde::Deserialize;
use steamroom::client::{LoggedIn, SteamClient};
use steamroom::depot::{AppId, DepotId};
use steamroom::enums::EResultError;
use steamroom::error::{ConnectionError, Error as SteamError};
use steamroom::transport::Transport;
use steamroom_client::login::{LoginBuilder, PreparedLoginBuilder};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::TcpStream;
use tokio::sync::Mutex;
use tokio_tungstenite::tungstenite::Message;

pub type TokenFuture<'a> =
    Pin<Box<dyn Future<Output = std::result::Result<Option<String>, String>> + Send + 'a>>;

/// Pluggable CDN auth-token provider.
pub trait TokenBroker: Send + Sync {
    fn get_token(&self, app_id: u32, depot_id: u32, host: &str) -> TokenFuture<'_>;
}

#[derive(Clone, Debug)]
struct CachedToken {
    token_suffix: Option<String>,
    expires_at: Option<SystemTime>,
}

impl CachedToken {
    fn is_valid(&self) -> bool {
        match self.expires_at {
            Some(exp) => SystemTime::now() + Duration::from_secs(60) < exp,
            None => true,
        }
    }
}

/// How the broker must treat a `ServiceMethodFailed` EResult from
/// `get_cdn_auth_token`. The `TokenBroker` contract encodes this split as
/// `Ok(None)` (definitive negative — the fetcher may auth-mark the host)
/// versus `Err(..)` (transient — the fetcher must not, and the next fetch
/// retries the broker).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum ServiceFailureClass {
    /// Steam answered cleanly over a healthy session and issued no token
    /// for this `(depot, host)` (tokenless region/depot, SteamCache `Fail`,
    /// wrong depot). Safe to cache as a brief negative.
    DefinitiveNegative,
    /// The CM service/session is momentarily unable to answer (Busy,
    /// Timeout, ServiceUnavailable, rate-limited, unknown codes, ...).
    /// Must surface as `Err(..)` with the code preserved — never cached
    /// as a negative, or a temporary CM outage looks like a permanent
    /// auth denial for the negative-cache TTL.
    Transient,
    /// The session itself is dead or replaced (NotLoggedOn & friends):
    /// drop the client so the next token request reconnects, and surface
    /// as `Err(..)`.
    InvalidSession,
}

fn classify_service_failure(code: EResultError) -> ServiceFailureClass {
    match code {
        EResultError::Fail
        | EResultError::AccessDenied
        | EResultError::InsufficientPrivilege
        | EResultError::InvalidParam
        | EResultError::FileNotFound => ServiceFailureClass::DefinitiveNegative,
        EResultError::NotLoggedOn
        | EResultError::LogonSessionReplaced
        | EResultError::LoggedInElsewhere
        | EResultError::InvalidState
        | EResultError::EncryptionFailure => ServiceFailureClass::InvalidSession,
        // Busy, Timeout, ServiceUnavailable, NoConnection, LimitExceeded,
        // RateLimitExceeded, Pending, DuplicateRequest, and anything
        // unrecognized: an unknown code must not be misreported as a
        // clean negative, so it stays transient with its code preserved.
        _ => ServiceFailureClass::Transient,
    }
}

/// Normalize a Steam CDN token string into a URL query suffix (`?__token__=...`).
pub fn normalize_token_suffix(raw: &str) -> String {
    let t = raw.trim();
    if t.is_empty() {
        return String::new();
    }
    if t.starts_with('?') {
        t.to_owned()
    } else {
        format!("?{t}")
    }
}

// ---------------------------------------------------------------------------
// Proxy tunneling for CM connections (SOCKS5 + HTTP CONNECT)
//
// steamroom's transports connect directly; to route the CM session through
// a proxy (e.g. ASSella's local stealth SOCKS endpoint) we establish a
// tunnel to the CM server first, then drive steamroom's BYO-client path
// (connect → encrypt → prepare → PreparedLoginBuilder) over a custom
// Transport wrapping the tunneled TcpStream.
// ---------------------------------------------------------------------------

#[derive(Debug, Clone)]
struct ProxyAddr {
    socks: bool,
    host: String,
    port: u16,
    user: Option<String>,
    pass: Option<String>,
}

fn percent_decode(s: &str) -> String {
    let bytes = s.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'%' && i + 2 < bytes.len() {
            let hex = std::str::from_utf8(&bytes[i + 1..i + 3]).unwrap_or("");
            if let Ok(v) = u8::from_str_radix(hex, 16) {
                out.push(v);
                i += 3;
                continue;
            }
        }
        out.push(bytes[i]);
        i += 1;
    }
    String::from_utf8_lossy(&out).into_owned()
}

fn parse_proxy_url(url: &str) -> Result<ProxyAddr, String> {
    let (scheme, rest) = url
        .split_once("://")
        // Never echo the URL: it may embed credentials.
        .ok_or_else(|| "proxy URL missing scheme".to_owned())?;
    let (socks, default_port) = match scheme {
        "socks5" | "socks5h" => (true, 1080u16),
        "http" => (false, 8080u16),
        "https" => return Err("https:// proxies are not supported for CM tunneling".into()),
        other => return Err(format!("unsupported proxy scheme '{other}'")),
    };
    let (userinfo, hostport) = match rest.rsplit_once('@') {
        Some((u, h)) => (Some(u), h),
        None => (None, rest),
    };
    let (user, pass) = match userinfo {
        Some(u) => match u.split_once(':') {
            Some((usr, pwd)) => (Some(percent_decode(usr)), Some(percent_decode(pwd))),
            None => (Some(percent_decode(u)), None),
        },
        None => (None, None),
    };
    let (host, port) = if let Some(stripped) = hostport.strip_prefix('[') {
        // IPv6 literal [::1]:1080
        let (h, p) = stripped
            .split_once("]:")
            .ok_or_else(|| format!("bad proxy host: {hostport}"))?;
        (
            h.to_owned(),
            p.parse::<u16>()
                .map_err(|_| format!("bad proxy port: {hostport}"))?,
        )
    } else {
        match hostport.rsplit_once(':') {
            Some((h, p)) => (
                h.to_owned(),
                p.parse::<u16>()
                    .map_err(|_| format!("bad proxy port: {hostport}"))?,
            ),
            None => (hostport.to_owned(), default_port),
        }
    };
    if host.is_empty() {
        return Err("empty proxy host".into());
    }
    Ok(ProxyAddr {
        socks,
        host,
        port,
        user,
        pass,
    })
}

/// Open a TCP tunnel through `proxy_url` to `target_host:target_port`.
/// SOCKS5 always uses the domain-name address form (proxy resolves DNS,
/// matching `socks5h://` semantics). HTTP uses CONNECT.
pub async fn tunnel_connect(
    proxy_url: &str,
    target_host: &str,
    target_port: u16,
) -> Result<TcpStream, String> {
    let proxy = parse_proxy_url(proxy_url)?;
    let mut stream = tokio::time::timeout(
        Duration::from_secs(10),
        TcpStream::connect((proxy.host.as_str(), proxy.port)),
    )
    .await
    .map_err(|_| format!("proxy connect timed out: {}", proxy.host))?
    .map_err(|e| format!("proxy connect failed: {e}"))?;

    if proxy.socks {
        socks5_connect(&mut stream, &proxy, target_host, target_port).await?;
    } else {
        http_connect(&mut stream, &proxy, target_host, target_port).await?;
    }
    Ok(stream)
}

async fn socks5_connect(
    stream: &mut TcpStream,
    proxy: &ProxyAddr,
    target_host: &str,
    target_port: u16,
) -> Result<(), String> {
    let methods: &[u8] = if proxy.user.is_some() {
        &[5, 2, 0, 2]
    } else {
        &[5, 1, 0]
    };
    stream
        .write_all(methods)
        .await
        .map_err(|e| format!("socks5 greeting: {e}"))?;
    let mut resp = [0u8; 2];
    stream
        .read_exact(&mut resp)
        .await
        .map_err(|e| format!("socks5 greeting reply: {e}"))?;
    if resp[0] != 5 {
        return Err("socks5: bad greeting version".into());
    }
    match resp[1] {
        0 => {}
        2 => {
            let user = proxy.user.as_deref().unwrap_or("");
            let pass = proxy.pass.as_deref().unwrap_or("");
            let mut auth = vec![1u8, user.len() as u8];
            auth.extend_from_slice(user.as_bytes());
            auth.push(pass.len() as u8);
            auth.extend_from_slice(pass.as_bytes());
            stream
                .write_all(&auth)
                .await
                .map_err(|e| format!("socks5 auth: {e}"))?;
            let mut arep = [0u8; 2];
            stream
                .read_exact(&mut arep)
                .await
                .map_err(|e| format!("socks5 auth reply: {e}"))?;
            if arep[1] != 0 {
                return Err("socks5: authentication failed".into());
            }
        }
        other => return Err(format!("socks5: unsupported auth method {other}")),
    }
    let host_bytes = target_host.as_bytes();
    if host_bytes.len() > 255 {
        return Err("socks5: target hostname too long".into());
    }
    let mut req = vec![5u8, 1, 0, 3, host_bytes.len() as u8];
    req.extend_from_slice(host_bytes);
    req.extend_from_slice(&target_port.to_be_bytes());
    stream
        .write_all(&req)
        .await
        .map_err(|e| format!("socks5 connect: {e}"))?;
    let mut head = [0u8; 4];
    stream
        .read_exact(&mut head)
        .await
        .map_err(|e| format!("socks5 connect reply: {e}"))?;
    if head[1] != 0 {
        return Err(format!("socks5: connect rejected (code {})", head[1]));
    }
    let addr_len = match head[3] {
        1 => 4,
        3 => {
            let mut l = [0u8; 1];
            stream
                .read_exact(&mut l)
                .await
                .map_err(|e| format!("socks5 reply addr: {e}"))?;
            l[0] as usize
        }
        4 => 16,
        other => return Err(format!("socks5: bad reply addr type {other}")),
    };
    let mut rest = vec![0u8; addr_len + 2];
    stream
        .read_exact(&mut rest)
        .await
        .map_err(|e| format!("socks5 reply addr: {e}"))?;
    Ok(())
}

/// Parse the numeric status code from a proxy CONNECT response status
/// line (`HTTP/1.1 200 …`). Only the code is ever used: the reason phrase
/// is proxy-controlled text that could echo credentials back into error
/// diagnostics (which the fetcher forwards verbatim), so it must never be
/// copied into an error string.
fn parse_http_connect_status(first_line: &str) -> Option<u16> {
    let mut parts = first_line.split_whitespace();
    let _version = parts.next()?;
    parts.next()?.parse().ok()
}

async fn http_connect(
    stream: &mut TcpStream,
    proxy: &ProxyAddr,
    target_host: &str,
    target_port: u16,
) -> Result<(), String> {
    use base64::Engine as _;
    let authority = format!("{target_host}:{target_port}");
    let mut req = format!("CONNECT {authority} HTTP/1.1\r\nHost: {authority}\r\n");
    if let Some(user) = &proxy.user {
        let creds = format!("{}:{}", user, proxy.pass.as_deref().unwrap_or(""));
        req.push_str(&format!(
            "Proxy-Authorization: Basic {}\r\n",
            base64::engine::general_purpose::STANDARD.encode(creds)
        ));
    }
    req.push_str("\r\n");
    stream
        .write_all(req.as_bytes())
        .await
        .map_err(|e| format!("http CONNECT: {e}"))?;
    // Read header block byte-wise until CRLFCRLF (bounded).
    let mut buf: Vec<u8> = Vec::with_capacity(512);
    let mut byte = [0u8; 1];
    while !buf.ends_with(b"\r\n\r\n") {
        if buf.len() >= 8192 {
            return Err("http CONNECT: response too large".into());
        }
        stream
            .read_exact(&mut byte)
            .await
            .map_err(|e| format!("http CONNECT reply: {e}"))?;
        buf.push(byte[0]);
    }
    let head = String::from_utf8_lossy(&buf);
    let first = head.lines().next().unwrap_or("");
    // Report only the numeric status (or a fixed malformed-response
    // diagnostic) — never the raw status line / reason phrase.
    match parse_http_connect_status(first) {
        Some(200) => Ok(()),
        Some(status) => Err(format!("http CONNECT rejected: HTTP {status}")),
        None => Err("http CONNECT rejected: malformed response".into()),
    }
}

/// steamroom `Transport` over a WebSocket established *inside* a proxy
/// tunnel: proxy CONNECT to the CM host, then TLS, then the WS handshake
/// (`/cmsocket/`). Modern Steam CM is WebSocket-only (the CM list today
/// contains no raw-TCP entries), so this mirrors steamroom's own
/// WebSocketTransport semantics over our tunneled stream.
type TunneledWsStream =
    tokio_tungstenite::WebSocketStream<tokio_rustls::client::TlsStream<Box<TcpStream>>>;

struct TunneledWebSocketTransport {
    sink: Mutex<futures_util::stream::SplitSink<TunneledWsStream, Message>>,
    stream: Mutex<futures_util::stream::SplitStream<TunneledWsStream>>,
}

impl TunneledWebSocketTransport {
    async fn connect(stream: TcpStream, host: &str, port: u16) -> Result<Self, String> {
        #[allow(deprecated)] // ring provider, as elsewhere in this crate
        let _ = rustls::crypto::ring::default_provider().install_default();
        let mut roots = rustls::RootCertStore::empty();
        for cert in rustls_native_certs::load_native_certs().certs {
            let _ = roots.add(cert);
        }
        let config = rustls::ClientConfig::builder()
            .with_root_certificates(roots)
            .with_no_client_auth();
        let connector = tokio_rustls::TlsConnector::from(std::sync::Arc::new(config));
        let server_name = rustls::pki_types::ServerName::try_from(host.to_owned())
            .map_err(|e| format!("bad CM server name {host}: {e}"))?;
        let tls = connector
            .connect(server_name, Box::new(stream))
            .await
            .map_err(|e| format!("TLS to CM server {host}:{port} failed: {e}"))?;
        let url = format!("wss://{host}:{port}/cmsocket/");
        let (ws, _resp) = tokio_tungstenite::client_async(&url, tls)
            .await
            .map_err(|e| format!("WebSocket handshake with {url} failed: {e}"))?;
        let (sink, stream) = ws.split();
        Ok(Self {
            sink: Mutex::new(sink),
            stream: Mutex::new(stream),
        })
    }
}

impl Transport for TunneledWebSocketTransport {
    fn send(
        &self,
        payload: &[u8],
    ) -> Pin<Box<dyn Future<Output = Result<(), SteamError>> + Send + '_>> {
        let msg = Message::Binary(payload.to_vec().into());
        Box::pin(async move {
            self.sink.lock().await.send(msg).await.map_err(|e| {
                SteamError::from(ConnectionError::Io(std::io::Error::new(
                    std::io::ErrorKind::BrokenPipe,
                    e,
                )))
            })?;
            Ok(())
        })
    }

    fn recv(&self) -> Pin<Box<dyn Future<Output = Result<Bytes, SteamError>> + Send + '_>> {
        Box::pin(async move {
            loop {
                let msg = self
                    .stream
                    .lock()
                    .await
                    .next()
                    .await
                    .ok_or_else(|| SteamError::from(ConnectionError::Disconnected))?
                    .map_err(|e| {
                        SteamError::from(ConnectionError::Io(std::io::Error::new(
                            std::io::ErrorKind::BrokenPipe,
                            e,
                        )))
                    })?;
                match msg {
                    Message::Binary(data) => return Ok(Bytes::from(data.to_vec())),
                    Message::Close(_) => {
                        return Err(SteamError::from(ConnectionError::Disconnected))
                    }
                    _ => continue, // skip ping/pong/text
                }
            }
        })
    }
}

/// Lazy, single-flight anonymous CM token broker backed by `steamroom`.
///
/// Serializes CM RPC calls under a single `Mutex` because `steamroom`'s
/// `call_service_method` drives `recv_raw()` directly without a background
/// demultiplexer task.
pub struct AnonymousTokenBroker {
    cell_id: u32,
    login_id: Option<u32>,
    /// Optional proxy URL (socks5/http) for the CM connection itself.
    /// `https://` proxies are unsupported (direct CM tunnel only).
    proxy: Option<String>,
    client: Mutex<Option<SteamClient<LoggedIn>>>,
    cache: Mutex<HashMap<(u32, String), CachedToken>>,
}

impl AnonymousTokenBroker {
    pub fn new(cell_id: u32, login_id: Option<u32>) -> Self {
        Self {
            cell_id,
            login_id,
            proxy: None,
            client: Mutex::new(None),
            cache: Mutex::new(HashMap::new()),
        }
    }

    pub fn with_proxy(mut self, proxy: Option<String>) -> Self {
        self.proxy = proxy;
        self
    }

    async fn connect_anonymous(&self) -> std::result::Result<SteamClient<LoggedIn>, String> {
        // Bounded: callers hold the single-flight client lock across this
        // call, so an unbounded login stall would wedge every token waiter.
        tokio::time::timeout(Duration::from_secs(30), self.connect_inner())
            .await
            .map_err(|_| "anonymous CM login timed out".to_owned())?
    }

    async fn connect_inner(&self) -> std::result::Result<SteamClient<LoggedIn>, String> {
        if let Some(proxy_url) = &self.proxy {
            // BYO-client path: fetch the CM directory over the proxy too
            // (so no DNS/HTTPS request leaks outside the tunnel), tunnel to
            // a WebSocket CM server, then TLS + WS handshake inside the tunnel
            // (modern Steam CM is WebSocket-only) -> connect_ws -> prepare -> login.
            let (host, port) = fetch_ws_cm_server_via_proxy(proxy_url, self.cell_id).await?;
            let stream = tunnel_connect(proxy_url, &host, port).await?;
            let transport = TunneledWebSocketTransport::connect(stream, &host, port).await?;
            let (client, _rx) = SteamClient::connect_ws(transport)
                .await
                .map_err(|e| format!("CM connect_ws (tunneled) failed: {e}"))?;
            let client = client
                .prepare()
                .await
                .map_err(|e| format!("CM prepare failed: {e}"))?;
            let mut builder = PreparedLoginBuilder::new(client).cell_id(self.cell_id);
            if let Some(lid) = self.login_id {
                builder = builder.login_id(lid);
            }
            return builder
                .anonymous()
                .login()
                .await
                .map_err(|e| format!("anonymous CM login (tunneled) failed: {e}"));
        }
        let mut builder = LoginBuilder::new().cell_id(self.cell_id);
        if let Some(lid) = self.login_id {
            builder = builder.login_id(lid);
        }
        builder
            .anonymous()
            .login()
            .await
            .map_err(|e| format!("anonymous CM login failed: {e}"))
    }

    /// Cache a negative answer (`None`) briefly: Steam answered cleanly but
    /// issued no token for this `(depot, host)` (tokenless region/depot, or
    /// a SteamCache `Fail`). Re-asking per chunk would be an RPC per chunk.
    async fn remember_negative(&self, cache_key: (u32, String)) {
        self.cache.lock().await.insert(
            cache_key,
            CachedToken {
                token_suffix: None,
                expires_at: Some(SystemTime::now() + Duration::from_secs(180)),
            },
        );
    }
}

#[derive(Deserialize)]
struct CmListResponse {
    response: CmListResponseInner,
}

#[derive(Deserialize)]
struct CmListResponseInner {
    #[serde(default)]
    serverlist: Vec<CmServerEntry>,
}

#[derive(Deserialize)]
struct CmServerEntry {
    endpoint: String,
    #[serde(default)]
    r#type: String,
}

fn parse_ws_cm_list(body: &str) -> std::result::Result<(String, u16), String> {
    let parsed: CmListResponse =
        serde_json::from_str(body).map_err(|e| format!("CM directory parse failed: {e}"))?;
    for entry in parsed.response.serverlist {
        if entry.r#type == "websockets" {
            if let Some((host, port_str)) = entry.endpoint.rsplit_once(':') {
                if let Ok(port) = port_str.parse::<u16>() {
                    return Ok((host.to_owned(), port));
                }
            }
        }
    }
    Err("no WebSocket CM servers listed".to_owned())
}

async fn fetch_ws_cm_server_via_proxy(
    proxy_url: &str,
    cell_id: u32,
) -> std::result::Result<(String, u16), String> {
    let client = crate::fetcher::build_client(Some(proxy_url))
        .map_err(|e| format!("proxied CM directory client failed: {e}"))?;
    let url = format!(
        "https://api.steampowered.com/ISteamDirectory/GetCMListForConnect/v1/?cellid={cell_id}"
    );
    let resp = tokio::time::timeout(Duration::from_secs(15), client.get(&url).send())
        .await
        .map_err(|_| "CM server list timed out".to_owned())?
        .map_err(|e| format!("CM server list failed: {}", e.without_url()))?;
    if !resp.status().is_success() {
        return Err(format!("CM server list HTTP {}", resp.status()));
    }
    let body = tokio::time::timeout(Duration::from_secs(10), resp.text())
        .await
        .map_err(|_| "CM server list body timed out".to_owned())?
        .map_err(|e| format!("CM server list read failed: {}", e.without_url()))?;
    parse_ws_cm_list(&body)
}

impl TokenBroker for AnonymousTokenBroker {
    fn get_token(&self, app_id: u32, depot_id: u32, host: &str) -> TokenFuture<'_> {
        let host_owned = host.to_owned();
        Box::pin(async move {
            let cache_key = (depot_id, host_owned.clone());
            {
                let cache = self.cache.lock().await;
                if let Some(entry) = cache.get(&cache_key) {
                    if entry.is_valid() {
                        return Ok(entry.token_suffix.clone());
                    }
                }
            }

            let mut client_guard = self.client.lock().await;
            // Re-check cache after acquiring the single-flight lock.
            {
                let cache = self.cache.lock().await;
                if let Some(entry) = cache.get(&cache_key) {
                    if entry.is_valid() {
                        return Ok(entry.token_suffix.clone());
                    }
                }
            }

            if client_guard.is_none() {
                *client_guard = Some(self.connect_anonymous().await?);
            }

            let res = {
                let c = client_guard.as_ref().expect("just connected");
                tokio::time::timeout(
                    Duration::from_secs(15),
                    c.get_cdn_auth_token(AppId(app_id), DepotId(depot_id), &host_owned),
                )
                .await
            };

            let auth = match res {
                Ok(Ok(tok)) => tok,
                Ok(Err(SteamError::Connection(ConnectionError::ServiceMethodFailed(code)))) => {
                    // Steam answered cleanly over a healthy socket, but not
                    // every failure is a clean negative: only definitive
                    // codes (e.g. SteamCache hosts or unowned depots don't
                    // issue tokens) cache negative. Transient codes keep
                    // their diagnostic as `Err`; invalid-session codes drop
                    // the client so the next request reconnects.
                    match classify_service_failure(code) {
                        ServiceFailureClass::DefinitiveNegative => {
                            self.remember_negative(cache_key).await;
                            return Ok(None);
                        }
                        ServiceFailureClass::InvalidSession => {
                            *client_guard = None;
                            return Err(format!(
                                "CM session invalid (service result {code}); will reconnect on next token request"
                            ));
                        }
                        ServiceFailureClass::Transient => {
                            return Err(format!(
                                "CM get_cdn_auth_token failed: service method failed: {code}"
                            ));
                        }
                    }
                }
                Ok(Err(_)) | Err(_) => {
                    // Drop potentially dead socket and try one fresh reconnect.
                    *client_guard = Some(self.connect_anonymous().await?);
                    let c = client_guard.as_ref().expect("reconnected");
                    match tokio::time::timeout(
                        Duration::from_secs(15),
                        c.get_cdn_auth_token(AppId(app_id), DepotId(depot_id), &host_owned),
                    )
                    .await
                    {
                        Ok(Ok(tok)) => tok,
                        Ok(Err(SteamError::Connection(ConnectionError::ServiceMethodFailed(
                            code,
                        )))) => match classify_service_failure(code) {
                            ServiceFailureClass::DefinitiveNegative => {
                                self.remember_negative(cache_key).await;
                                return Ok(None);
                            }
                            ServiceFailureClass::InvalidSession => {
                                *client_guard = None;
                                return Err(format!(
                                        "CM session invalid (service result {code}); will reconnect on next token request"
                                    ));
                            }
                            ServiceFailureClass::Transient => {
                                return Err(format!(
                                    "CM get_cdn_auth_token failed: service method failed: {code}"
                                ));
                            }
                        },
                        Ok(Err(e)) => return Err(format!("CM get_cdn_auth_token failed: {e}")),
                        Err(_) => return Err("CM get_cdn_auth_token timed out".to_owned()),
                    }
                }
            };

            let raw_tok = auth.token.unwrap_or_default();
            let suffix = normalize_token_suffix(&raw_tok);
            // Real responses carry an expiry; if one is ever omitted, fall
            // back to a bounded TTL instead of caching the token forever
            // (a stale token self-heals via one 403 + remint, but bounded
            // is strictly better).
            let expires_at = auth
                .expiration_time
                .map(|ts| SystemTime::UNIX_EPOCH + Duration::from_secs(ts as u64))
                .or_else(|| Some(SystemTime::now() + Duration::from_secs(300)));

            if suffix.is_empty() {
                self.remember_negative(cache_key).await;
                return Ok(None);
            }

            self.cache.lock().await.insert(
                cache_key,
                CachedToken {
                    token_suffix: Some(suffix.clone()),
                    expires_at,
                },
            );
            Ok(Some(suffix))
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn normalizes_token_suffix() {
        assert_eq!(normalize_token_suffix("?__token__=abc"), "?__token__=abc");
        assert_eq!(normalize_token_suffix("__token__=abc"), "?__token__=abc");
        assert_eq!(normalize_token_suffix("  "), "");
    }

    #[test]
    fn classifies_service_failures() {
        // Definitive negatives: clean refusal for this (depot, host).
        for code in [
            EResultError::Fail,
            EResultError::AccessDenied,
            EResultError::InsufficientPrivilege,
            EResultError::InvalidParam,
            EResultError::FileNotFound,
        ] {
            assert_eq!(
                classify_service_failure(code),
                ServiceFailureClass::DefinitiveNegative,
                "{code:?}"
            );
        }
        // Transient service results must never become cached negatives.
        for code in [
            EResultError::Busy,
            EResultError::Timeout,
            EResultError::ServiceUnavailable,
            EResultError::NoConnection,
            EResultError::LimitExceeded,
            EResultError::RateLimitExceeded,
            EResultError::Pending,
            EResultError::Unknown(999),
        ] {
            assert_eq!(
                classify_service_failure(code),
                ServiceFailureClass::Transient,
                "{code:?}"
            );
        }
        // Dead/replaced session: drop the client and reconnect next time.
        for code in [
            EResultError::NotLoggedOn,
            EResultError::LogonSessionReplaced,
            EResultError::LoggedInElsewhere,
            EResultError::InvalidState,
            EResultError::EncryptionFailure,
        ] {
            assert_eq!(
                classify_service_failure(code),
                ServiceFailureClass::InvalidSession,
                "{code:?}"
            );
        }
    }

    #[test]
    fn parses_proxy_urls() {
        let p = parse_proxy_url("socks5://user:p%40ss@127.0.0.1:1080").unwrap();
        assert!(p.socks);
        assert_eq!(p.user.as_deref(), Some("user"));
        assert_eq!(p.pass.as_deref(), Some("p@ss"));
        assert_eq!(p.port, 1080);

        let p = parse_proxy_url("http://proxy.local").unwrap();
        assert!(!p.socks);
        assert_eq!(p.port, 8080);

        assert!(parse_proxy_url("https://proxy.local:8443").is_err());
        assert!(parse_proxy_url("ftp://x:21").is_err());
    }

    #[test]
    fn parses_ws_cm_list_filtering_protocol() {
        let body = r#"{
            "response": {
                "serverlist": [
                    {"endpoint": "1.2.3.4:27017", "type": "netfilter"},
                    {"endpoint": "ext1-iad1.steamserver.net:27019", "type": "websockets"},
                    {"endpoint": "ext2-iad1.steamserver.net:443", "type": "websockets"}
                ]
            }
        }"#;
        let parsed = parse_ws_cm_list(body).unwrap();
        assert_eq!(parsed.0, "ext1-iad1.steamserver.net");
        assert_eq!(parsed.1, 27019);
        assert!(parse_ws_cm_list(r#"{"response":{"serverlist":[]}}"#).is_err());
    }

    #[tokio::test]
    async fn socks5_tunnel_handshake() {
        use tokio::io::{AsyncReadExt, AsyncWriteExt};
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let port = listener.local_addr().unwrap().port();
        let server = tokio::spawn(async move {
            let (mut sock, _) = listener.accept().await.unwrap();
            let mut head = [0u8; 2];
            sock.read_exact(&mut head).await.unwrap();
            assert_eq!(head[0], 5);
            let mut methods = vec![0u8; head[1] as usize];
            sock.read_exact(&mut methods).await.unwrap();
            sock.write_all(&[5, 0]).await.unwrap();
            let mut req = [0u8; 4];
            sock.read_exact(&mut req).await.unwrap();
            assert_eq!(&req, &[5, 1, 0, 3]);
            let mut lenb = [0u8; 1];
            sock.read_exact(&mut lenb).await.unwrap();
            let mut rest = vec![0u8; lenb[0] as usize + 2];
            sock.read_exact(&mut rest).await.unwrap();
            assert_eq!(&rest[..lenb[0] as usize], b"example.com");
            assert_eq!(&rest[lenb[0] as usize..], &[0x69, 0x89]); // 27017 BE
            sock.write_all(&[5, 0, 0, 1, 127, 0, 0, 1, 0, 80])
                .await
                .unwrap();
            let mut ping = [0u8; 4];
            sock.read_exact(&mut ping).await.unwrap();
            assert_eq!(&ping, b"ping");
        });
        let proxy = format!("socks5://127.0.0.1:{port}");
        let mut stream = tunnel_connect(&proxy, "example.com", 27017)
            .await
            .expect("socks5 tunnel establishes");
        stream.write_all(b"ping").await.unwrap();
        server.await.unwrap();
    }

    #[tokio::test]
    async fn http_connect_tunnel_handshake() {
        use tokio::io::{AsyncReadExt, AsyncWriteExt};
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let port = listener.local_addr().unwrap().port();
        let server = tokio::spawn(async move {
            let (mut sock, _) = listener.accept().await.unwrap();
            let mut buf = Vec::new();
            let mut byte = [0u8; 1];
            while !buf.ends_with(b"\r\n\r\n") {
                sock.read_exact(&mut byte).await.unwrap();
                buf.push(byte[0]);
            }
            let text = String::from_utf8_lossy(&buf);
            assert!(
                text.starts_with("CONNECT example.com:27017 HTTP/1.1"),
                "{text}"
            );
            assert!(
                text.contains("Proxy-Authorization: Basic "),
                "expected auth header: {text}"
            );
            sock.write_all(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                .await
                .unwrap();
        });
        let proxy = format!("http://user:pass@127.0.0.1:{port}");
        let _stream = tunnel_connect(&proxy, "example.com", 27017)
            .await
            .expect("http CONNECT tunnel establishes");
        server.await.unwrap();
    }

    #[test]
    fn parses_http_connect_status_code_only() {
        assert_eq!(
            parse_http_connect_status("HTTP/1.1 200 Connection Established"),
            Some(200)
        );
        assert_eq!(
            parse_http_connect_status("HTTP/1.1 407 Proxy Authentication Required"),
            Some(407)
        );
        // Malformed lines yield no code (caller reports a fixed
        // malformed-response diagnostic, never the raw line).
        assert_eq!(parse_http_connect_status("garbage SECRET-MARKER"), None);
        assert_eq!(parse_http_connect_status("HTTP/1.1"), None);
        assert_eq!(parse_http_connect_status("HTTP/1.1 SECRET-MARKER"), None);
        assert_eq!(parse_http_connect_status(""), None);
    }

    #[tokio::test]
    async fn http_connect_rejection_never_echoes_proxy_status_line() {
        // Regression: the broker error from a failed CONNECT tunnel is
        // forwarded into fetcher diagnostics. The proxy-controlled status
        // line (reason phrase / echoed secrets) must never appear in it —
        // only the numeric status.
        use tokio::io::{AsyncReadExt, AsyncWriteExt};
        const SECRET: &str = "SECRET-MARKER-xyz";
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let port = listener.local_addr().unwrap().port();
        let server = tokio::spawn(async move {
            let (mut sock, _) = listener.accept().await.unwrap();
            let mut buf = Vec::new();
            let mut byte = [0u8; 1];
            while !buf.ends_with(b"\r\n\r\n") {
                sock.read_exact(&mut byte).await.unwrap();
                buf.push(byte[0]);
            }
            sock.write_all(
                format!(
                    "HTTP/1.1 407 {SECRET} Required\r\nProxy-Authenticate: Basic realm=\"{SECRET}\"\r\n\r\n"
                )
                .as_bytes(),
            )
            .await
            .unwrap();
        });
        let proxy = format!("http://127.0.0.1:{port}");
        let err = tunnel_connect(&proxy, "example.com", 27017)
            .await
            .expect_err("CONNECT must be rejected with 407");
        server.await.unwrap();
        assert!(
            err.contains("407"),
            "numeric status should be reported, got: {err}"
        );
        assert!(
            !err.contains(SECRET),
            "proxy-controlled secret must never be echoed, got: {err}"
        );
    }
}
