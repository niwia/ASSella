//! Steam CDN server discovery.
//!
//! Primary source is Steam's public WebAPI directory
//! (`IContentServerDirectoryService/GetServersForSteamPipe`), which needs no
//! login and answers with servers appropriate for the caller's IP
//! geolocation when `cell_id=0`. Explicit server lists (LAN caches, tests)
//! bypass discovery entirely.

use serde::Serialize;

use crate::error::{OmegaError, Result};

const DIRECTORY_URL: &str =
    "https://api.steampowered.com/IContentServerDirectoryService/GetServersForSteamPipe/v1/";

/// One usable Steam content/cache server.
#[derive(Clone, Debug, Serialize)]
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
    /// minted by a session layer (empty in tokenless mod mode).
    pub fn chunk_url(&self, depot_id: u32, chunk_hex: &str, token_suffix: &str) -> String {
        let scheme = if self.https { "https" } else { "http" };
        format!(
            "{scheme}://{}:{}/depot/{depot_id}/chunk/{chunk_hex}{token_suffix}",
            self.host, self.port
        )
    }

    /// Parse an explicit server address: `http://host[:port]`,
    /// `https://host[:port]`, or bare `host[:port]` (http).
    pub fn parse_explicit(address: &str) -> Result<Self> {
        let (https, rest) = if let Some(r) = address.strip_prefix("https://") {
            (true, r)
        } else if let Some(r) = address.strip_prefix("http://") {
            (false, r)
        } else {
            (false, address)
        };
        let rest = rest.trim_end_matches('/');
        let default_port = if https { 443 } else { 80 };
        let (host, port) = match rest.rsplit_once(':') {
            Some((h, p)) if !h.contains(':') => {
                let port: u16 = p.parse().map_err(|_| {
                    OmegaError::Config(format!("invalid port in CDN address '{address}'"))
                })?;
                (h.to_owned(), port)
            }
            _ => (rest.to_owned(), default_port),
        };
        if host.is_empty() {
            return Err(OmegaError::Config(format!(
                "invalid CDN address '{address}'"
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

/// Fetch usable servers from Steam's public directory for `cell_id`
/// (0 = let Steam pick by caller geolocation), sorted by weighted load.
/// Retries up to 3 times on transient network / 5xx errors.
pub async fn fetch_directory(client: &reqwest::Client, cell_id: u32) -> Result<Vec<Server>> {
    let url = format!("{DIRECTORY_URL}?cell_id={cell_id}");
    let mut last_err = None;
    for attempt in 0..3 {
        if attempt > 0 {
            tokio::time::sleep(std::time::Duration::from_millis(250 * (1 << attempt))).await;
        }
        let resp = match client
            .get(&url)
            .header(reqwest::header::USER_AGENT, "omega_factor/0.1.0")
            .send()
            .await
        {
            Ok(r) => r,
            Err(e) => {
                last_err = Some(OmegaError::Cdn(format!("directory request failed: {e}")));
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
        let value: serde_json::Value = resp
            .json()
            .await
            .map_err(|e| OmegaError::Cdn(format!("directory JSON decode failed: {e}")))?;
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
    // https_support: "mandatory" must use TLS; be liberal about spellings
    // across API generations ("prefer"/"preferred").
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
    Some(Server {
        host: host.to_owned(),
        vhost,
        port: if https { 443 } else { 80 },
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
}
