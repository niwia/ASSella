//! Steam CDN server discovery with TTL + network-fingerprinted directory cache.
//!
//! Primary source is Steam's public WebAPI directory
//! (`IContentServerDirectoryService/GetServersForSteamPipe`), which needs no
//! login and answers with servers appropriate for the caller's IP
//! geolocation when `cell_id=0`. Explicit server lists (LAN caches, tests)
//! bypass discovery entirely.

use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use serde::{Deserialize, Serialize};
use sha1::{Digest, Sha1};

use crate::error::{OmegaError, Result};

/// Detect a LAN cache: `lancache.steamcontent.com` resolving to a
/// private/loopback/link-local address.
pub fn lancache_detect() -> Option<std::net::IpAddr> {
    use std::net::ToSocketAddrs;
    let addrs = "lancache.steamcontent.com:80".to_socket_addrs().ok()?;
    for addr in addrs {
        let ip = addr.ip();
        let local = match ip {
            std::net::IpAddr::V4(v4) => v4.is_private() || v4.is_loopback() || v4.is_link_local(),
            std::net::IpAddr::V6(v6) => v6.is_loopback(),
        };
        if local {
            return Some(ip);
        }
    }
    None
}

/// Build the LAN-cache [`Server`] target for a resolved private/loopback IP.
pub fn lancache_server(ip: std::net::IpAddr) -> Server {
    Server {
        host: ip.to_string(),
        vhost: "lancache.steamcontent.com".to_owned(),
        port: 80,
        https: false,
        weighted_load: 0.0,
        allowed_app_ids: Vec::new(),
        kind: "lancache".to_owned(),
    }
}

pub const DIRECTORY_URL: &str =
    "https://api.steampowered.com/IContentServerDirectoryService/GetServersForSteamPipe/v1/";
const DIR_CACHE_TTL_SECS: u64 = 600;
const DIR_STALE_FALLBACK_SECS: u64 = 86_400;

/// One usable Steam content/cache server.
#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct Server {
    /// DNS name (or IP for explicit/LAN-cache servers) used for the URL.
    pub host: String,
    /// Virtual host sent as the HTTP `Host` header when it differs from `host`.
    pub vhost: String,
    pub port: u16,
    pub https: bool,
    /// Directory weighted-load metric; lower is preferred.
    pub weighted_load: f32,
    /// When non-empty, the server only serves these app ids.
    pub allowed_app_ids: Vec<u32>,
    /// Directory server type ("CDN" / "SteamCache"), or "explicit".
    pub kind: String,
}

impl Server {
    pub fn serves_app(&self, app_id: u32) -> bool {
        self.allowed_app_ids.is_empty() || self.allowed_app_ids.contains(&app_id)
    }

    /// Chunk URL in SteamKit's shape: `/depot/{depot}/chunk/{chunk_hex}`.
    /// `token_suffix` is a CDN auth token path suffix when one has been
    /// minted by a session layer (empty in tokenless mode).
    pub fn chunk_url(&self, depot_id: u32, chunk_hex: &str, token_suffix: &str) -> String {
        let scheme = if self.https { "https" } else { "http" };
        let host = if self.host.contains(':') && !self.host.starts_with('[') {
            format!("[{}]", self.host)
        } else {
            self.host.clone()
        };
        format!(
            "{scheme}://{host}:{}/depot/{depot_id}/chunk/{chunk_hex}{token_suffix}",
            self.port
        )
    }

    /// Parse an explicit server address: `http://host[:port]`,
    /// `https://host[:port]`, or bare `host[:port]` (http).
    pub fn parse_explicit(address: &str) -> Result<Self> {
        let trimmed = address.trim();
        let (candidate, https) = if let Some(rest) = trimmed.strip_prefix("https://") {
            let _ = rest;
            (trimmed.to_owned(), true)
        } else if let Some(rest) = trimmed.strip_prefix("http://") {
            let _ = rest;
            (trimmed.to_owned(), false)
        } else if trimmed.contains("://") {
            return Err(OmegaError::Config(format!(
                "invalid CDN address '{address}'"
            )));
        } else {
            (format!("http://{trimmed}"), false)
        };
        let parsed = reqwest::Url::parse(&candidate)
            .map_err(|_| OmegaError::Config(format!("invalid CDN address '{address}'")))?;
        if !parsed.username().is_empty()
            || parsed.password().is_some()
            || parsed.query().is_some()
            || parsed.fragment().is_some()
            || !matches!(parsed.path(), "" | "/")
        {
            return Err(OmegaError::Config(format!(
                "invalid CDN address '{address}'"
            )));
        }
        let host = parsed
            .host_str()
            .filter(|h| !h.is_empty())
            .ok_or_else(|| OmegaError::Config(format!("invalid CDN address '{address}'")))?
            .to_owned();
        let default_port = if https { 443 } else { 80 };
        let port = parsed.port().unwrap_or(default_port);
        if port == 0 {
            return Err(OmegaError::Config(format!(
                "invalid port in CDN address '{address}'"
            )));
        }
        Ok(Self {
            vhost: host.clone(),
            host,
            port,
            https,
            weighted_load: 0.0,
            allowed_app_ids: Vec::new(),
            kind: "explicit".to_owned(),
        })
    }
}

/// Persisted per-host EWMA measurements seeded into subsequent jobs.
#[derive(Clone, Debug, Default, Serialize, Deserialize)]
pub struct HostHint {
    pub ewma_bps: f64,
    pub ewma_latency_ms: f64,
}

#[derive(Clone, Debug, Default, Serialize, Deserialize)]
struct DirCacheEntry {
    fetched_at: u64,
    servers: Vec<Server>,
    #[serde(default)]
    hints: HashMap<String, HostHint>,
}

#[derive(Clone, Debug, Default, Serialize, Deserialize)]
struct DirCacheFile {
    entries: HashMap<String, DirCacheEntry>,
}

pub fn default_dir_cache_path() -> Option<PathBuf> {
    if let Some(xdg) = std::env::var_os("XDG_CACHE_HOME") {
        let p = PathBuf::from(xdg);
        if !p.as_os_str().is_empty() {
            return Some(p.join("omega_factor").join("dir_cache.json"));
        }
    }
    std::env::var_os("HOME").map(|h| {
        PathBuf::from(h)
            .join(".cache")
            .join("omega_factor")
            .join("dir_cache.json")
    })
}

fn now_secs() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0)
}

/// Lightweight local network fingerprint so switching networks (e.g., Wi-Fi vs
/// VPN/hotspot) never reuses stale geolocation CDN edges.
pub fn network_fingerprint() -> String {
    #[cfg(target_os = "linux")]
    {
        if let Ok(route) = std::fs::read_to_string("/proc/net/route") {
            for line in route.lines().skip(1) {
                let cols: Vec<&str> = line.split_whitespace().collect();
                if cols.len() >= 3 && cols[1] == "00000000" {
                    let iface = cols[0];
                    let gw = cols[2];
                    let kind = if iface.starts_with("wl") {
                        "wifi"
                    } else if iface.starts_with("en") || iface.starts_with("eth") {
                        "eth"
                    } else if iface.starts_with("wg") || iface.starts_with("tun") {
                        "vpn"
                    } else {
                        iface
                    };
                    let mac_tail =
                        std::fs::read_to_string(format!("/sys/class/net/{iface}/address"))
                            .ok()
                            .map(|s| s.trim().chars().rev().take(5).collect::<String>())
                            .unwrap_or_default();
                    return format!("{kind}:{gw}:{mac_tail}");
                }
            }
        }
        "linux:default".to_owned()
    }
    #[cfg(not(target_os = "linux"))]
    {
        "default".to_owned()
    }
}

fn cache_key(cell_id: u32, proxy: Option<&str>) -> String {
    match proxy {
        Some(p) => {
            let digest = Sha1::digest(p.as_bytes());
            let hex: String = digest.iter().map(|b| format!("{b:02x}")).collect();
            format!("{cell_id}:proxy:{hex}")
        }
        None => format!("{cell_id}:{}", network_fingerprint()),
    }
}

fn load_cache_file(path: &Path) -> DirCacheFile {
    std::fs::read_to_string(path)
        .ok()
        .and_then(|s| serde_json::from_str(&s).ok())
        .unwrap_or_default()
}

fn save_cache_file(path: &Path, cache: &DirCacheFile) {
    static TMP_SEQ: AtomicU64 = AtomicU64::new(0);
    if let Some(parent) = path.parent() {
        let _ = std::fs::create_dir_all(parent);
    }
    let Ok(json) = serde_json::to_string(cache) else {
        return;
    };
    let seq = TMP_SEQ.fetch_add(1, Ordering::Relaxed);
    let tmp = path.with_extension(format!("json.{}.{seq}.tmp", std::process::id()));
    if std::fs::write(&tmp, json).is_ok() {
        let _ = std::fs::rename(&tmp, path);
    }
}

/// Fetch servers using the directory cache (10-min TTL + stale-if-error),
/// returning both the server list and any persisted per-host EWMA hints.
pub async fn fetch_directory_cached(
    client: &reqwest::Client,
    cell_id: u32,
    proxy: Option<&str>,
    cache_path: Option<&Path>,
) -> Result<(Vec<Server>, HashMap<String, HostHint>)> {
    fetch_directory_cached_from(client, DIRECTORY_URL, cell_id, proxy, cache_path).await
}

/// Same as [`fetch_directory_cached`], querying `base_url` (used by tests to
/// point at a mock directory without touching live `api.steampowered.com`).
pub async fn fetch_directory_cached_from(
    client: &reqwest::Client,
    base_url: &str,
    cell_id: u32,
    proxy: Option<&str>,
    cache_path: Option<&Path>,
) -> Result<(Vec<Server>, HashMap<String, HostHint>)> {
    let key = cache_key(cell_id, proxy);
    let now = now_secs();
    let existing_entry = cache_path.and_then(|p| load_cache_file(p).entries.remove(&key));

    if let Some(ref entry) = existing_entry {
        if !entry.servers.is_empty() && now.saturating_sub(entry.fetched_at) < DIR_CACHE_TTL_SECS {
            return Ok((entry.servers.clone(), entry.hints.clone()));
        }
    }

    match fetch_directory_from(client, base_url, cell_id).await {
        Ok(servers) => {
            let hints = existing_entry
                .as_ref()
                .map(|e| e.hints.clone())
                .unwrap_or_default();
            if let Some(p) = cache_path {
                let mut file = load_cache_file(p);
                file.entries.insert(
                    key,
                    DirCacheEntry {
                        fetched_at: now,
                        servers: servers.clone(),
                        hints: hints.clone(),
                    },
                );
                save_cache_file(p, &file);
            }
            Ok((servers, hints))
        }
        Err(err) => {
            if let Some(entry) = existing_entry {
                if !entry.servers.is_empty()
                    && now.saturating_sub(entry.fetched_at) < DIR_STALE_FALLBACK_SECS
                {
                    return Ok((entry.servers, entry.hints));
                }
            }
            Err(err)
        }
    }
}

/// Persist updated per-host EWMA throughput/latency hints for the current network.
pub fn save_host_hints(
    cache_path: Option<&Path>,
    cell_id: u32,
    proxy: Option<&str>,
    hints: HashMap<String, HostHint>,
) {
    let Some(path) = cache_path else { return };
    if hints.is_empty() {
        return;
    }
    let key = cache_key(cell_id, proxy);
    let mut file = load_cache_file(path);
    if let Some(entry) = file.entries.get_mut(&key) {
        entry.hints = hints;
        save_cache_file(path, &file);
    }
}

/// Fetch usable servers from Steam's public directory for `cell_id`
/// (0 = let Steam pick by caller geolocation), sorted by weighted load.
/// Retries up to 3 times on transient network / 5xx errors.
pub async fn fetch_directory(client: &reqwest::Client, cell_id: u32) -> Result<Vec<Server>> {
    fetch_directory_from(client, DIRECTORY_URL, cell_id).await
}

/// Same as [`fetch_directory`], targeting an explicit directory endpoint URL.
pub async fn fetch_directory_from(
    client: &reqwest::Client,
    base_url: &str,
    cell_id: u32,
) -> Result<Vec<Server>> {
    let sep = if base_url.contains('?') { '&' } else { '?' };
    let url = format!("{base_url}{sep}cell_id={cell_id}");
    let mut last_err = None;
    for attempt in 0..3 {
        if attempt > 0 {
            tokio::time::sleep(std::time::Duration::from_millis(250 * (1 << attempt))).await;
        }
        // Per-request timeouts here (the shared client has no total timeout
        // so throttled chunk bodies can run long; see fetcher::build_client).
        let resp = match tokio::time::timeout(
            Duration::from_secs(15),
            client
                .get(&url)
                .header(reqwest::header::USER_AGENT, "omega_factor/0.1.0")
                .send(),
        )
        .await
        {
            Ok(Ok(r)) => r,
            Ok(Err(e)) => {
                last_err = Some(OmegaError::Cdn(format!(
                    "directory request failed: {}",
                    e.without_url()
                )));
                continue;
            }
            Err(_) => {
                last_err = Some(OmegaError::Cdn("directory request timed out".to_owned()));
                continue;
            }
        };
        if !resp.status().is_success() {
            let status = resp.status();
            let err = OmegaError::Cdn(format!("directory returned HTTP {status}"));
            if status.is_server_error() || status == reqwest::StatusCode::TOO_MANY_REQUESTS {
                last_err = Some(err);
                continue;
            }
            return Err(err);
        }
        let value: serde_json::Value = tokio::time::timeout(Duration::from_secs(15), resp.json())
            .await
            .map_err(|_| OmegaError::Cdn("directory body timed out".to_owned()))?
            .map_err(|e| {
                OmegaError::Cdn(format!("directory JSON decode failed: {}", e.without_url()))
            })?;
        return parse_directory_json(&value);
    }
    Err(last_err.unwrap_or_else(|| OmegaError::Cdn("directory request failed".to_owned())))
}

/// Parse a directory JSON payload into usable servers.
pub fn parse_directory_json(value: &serde_json::Value) -> Result<Vec<Server>> {
    let empty = Vec::new();
    let list = value
        .get("response")
        .and_then(|r| r.get("servers"))
        .and_then(|s| s.as_array())
        .unwrap_or(&empty);
    let mut servers: Vec<Server> = list.iter().filter_map(server_from_json).collect();
    servers.sort_by(|a, b| {
        a.weighted_load
            .partial_cmp(&b.weighted_load)
            .unwrap_or(std::cmp::Ordering::Equal)
    });
    if servers.is_empty() {
        return Err(OmegaError::NoServers);
    }
    Ok(servers)
}

fn server_from_json(v: &serde_json::Value) -> Option<Server> {
    let kind = v.get("type")?.as_str()?;
    if kind != "CDN" && kind != "SteamCache" {
        return None;
    }
    if v.get("steam_china_only").and_then(|b| b.as_bool()) == Some(true) {
        return None;
    }
    let host = v.get("host")?.as_str()?;
    if host.is_empty() {
        return None;
    }
    let vhost = v
        .get("vhost")
        .and_then(|s| s.as_str())
        .filter(|s| !s.is_empty())
        .unwrap_or(host)
        .to_owned();
    let https_support = v
        .get("https_support")
        .and_then(|s| s.as_str())
        .unwrap_or("");
    let https = https_support == "mandatory" || https_support.starts_with("prefer");
    let weighted_load = v
        .get("weighted_load")
        .and_then(|n| n.as_f64())
        .unwrap_or(f64::MAX) as f32;
    let allowed_app_ids = v
        .get("allowed_app_ids")
        .and_then(|a| a.as_array())
        .map(|a| {
            a.iter()
                .filter_map(|n| n.as_u64().map(|n| n as u32))
                .collect()
        })
        .unwrap_or_default();
    let (parsed_host, parsed_port) = if let Some((h, p)) = host.rsplit_once(':') {
        if !h.contains(':') || h.starts_with('[') {
            if let Ok(port) = p.parse::<u16>() {
                if port != 0 {
                    (h.trim_matches(['[', ']']).to_owned(), port)
                } else {
                    return None;
                }
            } else {
                (host.to_owned(), if https { 443 } else { 80 })
            }
        } else {
            (host.to_owned(), if https { 443 } else { 80 })
        }
    } else {
        (host.to_owned(), if https { 443 } else { 80 })
    };
    Some(Server {
        host: parsed_host,
        vhost,
        port: parsed_port,
        https,
        weighted_load,
        allowed_app_ids,
        kind: kind.to_owned(),
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_and_filters_directory() {
        let v: serde_json::Value = serde_json::json!({
            "response": {"servers": [
                {"type":"CM","host":"cm.example","vhost":"cm.example","https_support":"mandatory","weighted_load":1},
                {"type":"CDN","host":"b.example","vhost":"vb.example","https_support":"mandatory","weighted_load":5},
                {"type":"SteamCache","host":"a.example","vhost":"a.example","https_support":"unavailable","weighted_load":2},
                {"type":"CDN","host":"china.example","vhost":"china.example","https_support":"mandatory","weighted_load":0,"steam_china_only":true}
            ]}
        });
        let servers = parse_directory_json(&v).unwrap();
        assert_eq!(servers.len(), 2);
        assert_eq!(servers[0].host, "a.example");
        assert!(!servers[0].https);
        assert_eq!(servers[1].vhost, "vb.example");
        assert!(servers[1].https);
        assert_eq!(servers[1].port, 443);
    }

    #[test]
    fn explicit_address_parsing() {
        let s = Server::parse_explicit("http://127.0.0.1:8080").unwrap();
        assert_eq!(s.port, 8080);
        assert!(!s.https);
        let s = Server::parse_explicit("cache.example").unwrap();
        assert_eq!(s.port, 80);
        let s = Server::parse_explicit("https://cache.example").unwrap();
        assert!(s.https);
        assert_eq!(s.port, 443);
        assert_eq!(
            s.chunk_url(731, "00ab", ""),
            "https://cache.example:443/depot/731/chunk/00ab"
        );
    }

    #[test]
    fn host_hints_persist_and_reload() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("dir_cache.json");
        let key = cache_key(0, None);
        let mut cf = DirCacheFile::default();
        cf.entries.insert(
            key,
            DirCacheEntry {
                fetched_at: now_secs(),
                servers: vec![Server::parse_explicit("http://cdn1.example:80").unwrap()],
                hints: HashMap::new(),
            },
        );
        save_cache_file(&path, &cf);

        let mut hints = HashMap::new();
        hints.insert(
            "cdn1.example".to_owned(),
            HostHint {
                ewma_bps: 42_000_000.0,
                ewma_latency_ms: 35.0,
            },
        );
        save_host_hints(Some(&path), 0, None, hints);

        let loaded = load_cache_file(&path);
        let entry = loaded.entries.get(&cache_key(0, None)).unwrap();
        assert_eq!(entry.hints["cdn1.example"].ewma_bps, 42_000_000.0);
        assert_eq!(entry.hints["cdn1.example"].ewma_latency_ms, 35.0);

        // Proxy credentials must never appear verbatim in cache keys.
        let pkey = cache_key(0, Some("socks5h://alice:secret@127.0.0.1:1080"));
        assert!(!pkey.contains("alice") && !pkey.contains("secret"));
    }
}
