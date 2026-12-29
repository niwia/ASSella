//! Read-only PICS (Steam product info) fetch over an anonymous CM session.
//!
//! Given a list of app ids, mint product-info access tokens, fetch each
//! app's binary KeyValue blob, decode it to JSON, and optionally follow
//! `depots.<depot>.depotfromapp` references one hop (apps that own depots
//! whose content belongs to another app).
//!
//! Divergence from the DepotDownloaderMod PICS shape: the steamroom wrapper
//! exposes only `app_id`/`change_number`/`kv_data` per app — the server's
//! `missing_token`, `sha`, and `size` fields are dropped before they reach
//! us. `_missing_token` is therefore derived from absence in the
//! granted-token map, while `_sha` is recomputed locally as the SHA-1 hex of `kv_data`
//! without its trailing NUL terminator and `_size` is the full buffer
//! length (both verified live against the server's own values for app 480).

use std::collections::{BTreeMap, HashMap, HashSet};
use std::time::{Duration, Instant};

use serde_json::{json, Map, Value};
use sha1::{Digest, Sha1};
use steamroom::apps::AccessToken;
use steamroom::depot::{AppId, PackageId};
use steamroom::types::{KeyValue, KvValue};
use tokio_util::sync::CancellationToken;

use crate::session::{validate_proxy_url, AnonymousCmSession, RpcOutcome};

/// Per-call overall deadline for each PICS RPC (tokens and product info).
const PICS_RPC_DEADLINE: Duration = Duration::from_secs(45);
/// Maximum number of `depotfromapp` follow-up apps fetched in the second hop.
const MAX_FOLLOWUP_APPS: usize = 16;
/// Maximum ids per PICS RPC (apps or packages): the server accepts at most
/// 50 product-info entries per request, so longer lists are split internally.
const PICS_CHUNK_SIZE: usize = 50;

#[derive(Debug, Clone)]
pub struct PicsOptions {
    pub proxy: Option<String>,
    pub cell_id: u32,
    pub login_id: Option<u32>,
    pub follow_depotfromapp: bool,
    pub cancel: CancellationToken,
}

/// Parse a comma-separated app-id list (`"480, 481"`), mirroring the CLI's
/// `parse_num` behavior: each part is trimmed and parsed as `u32`; an empty
/// input, an empty part (e.g. a trailing comma), or a non-numeric part is an
/// error. `0` parses successfully, exactly as `-app 0` does elsewhere.
pub fn parse_app_ids(input: &str) -> Result<Vec<u32>, String> {
    if input.trim().is_empty() {
        return Err("empty app id list".to_owned());
    }
    let mut ids = Vec::new();
    for part in input.split(',') {
        let part = part.trim();
        if part.is_empty() {
            return Err(format!("empty app id in list '{input}'"));
        }
        let id: u32 = part
            .parse()
            .map_err(|e| format!("invalid app id '{part}': {e}"))?;
        ids.push(id);
    }
    Ok(ids)
}

fn kv_value_to_json(v: &KvValue) -> Value {
    match v {
        KvValue::String(s) => Value::String(s.clone()),
        KvValue::Int32(n) | KvValue::Color(n) | KvValue::Pointer(n) => Value::from(i64::from(*n)),
        KvValue::UInt64(n) => Value::from(*n),
        KvValue::Int64(n) => Value::from(*n),
        KvValue::Float32(f) => serde_json::Number::from_f64(f64::from(*f))
            .map(Value::Number)
            .unwrap_or_else(|| json!(0)),
        KvValue::Children(map) => Value::Object(children_to_json(map)),
    }
}

fn children_to_json(map: &BTreeMap<String, KeyValue>) -> Map<String, Value> {
    map.iter()
        .map(|(k, v)| (k.clone(), kv_value_to_json(&v.value)))
        .collect()
}

/// Decode one app's KV blob. PICS product-info buffers are normally
/// *text* VDF (`"appinfo"\n{...}` with a trailing NUL, matching Python's
/// `vdf.loads(buffer[:-1].decode())`); binary KV (first byte is a tag,
/// usually 0x00) is also accepted defensively. `None` on undecodable data.
fn decode_kv_bytes(bytes: &[u8]) -> Option<Value> {
    let first = bytes.iter().find(|b| !b.is_ascii_whitespace())?;
    let kv = if *first == b'"' {
        let text = String::from_utf8_lossy(bytes);
        let text = text.trim_end_matches('\0').trim();
        KeyValue::from_text(text).ok()?
    } else {
        KeyValue::from_binary(bytes).ok()?
    };
    Some(app_object_from_kv(&kv))
}

/// Decode one app's KV root into its JSON object. The wire root is
/// usually `{"appinfo": {...actual app object...}}`; unwrap that one level
/// when present. A children root without `appinfo` is used as-is; any other
/// root shape (or undecodable data, handled by the caller) yields `{}`.
fn app_object_from_kv(kv: &KeyValue) -> Value {
    match &kv.value {
        KvValue::Children(map) => {
            if let Some(inner) = map.get("appinfo") {
                if let KvValue::Children(inner_map) = &inner.value {
                    return Value::Object(children_to_json(inner_map));
                }
            }
            Value::Object(children_to_json(map))
        }
        _ => json!({}),
    }
}

/// True when a KV children map looks like a package object itself (used as a
/// lenient fallback when the expected package-id child is absent).
fn looks_like_package_object(map: &BTreeMap<String, KeyValue>) -> bool {
    ["packageid", "appids", "depotids", "billingtype", "name"]
        .iter()
        .any(|key| map.contains_key(*key))
}

/// Decode one package's binary KV blob, mirroring Python's
/// `vdf.binary_loads(pkg.buffer[4:]).get(str(pkg.packageid), {})`: skip the
/// 4-byte prefix (try the whole buffer when shorter), select the child keyed
/// by the decimal package id, and fall back to the root children only when
/// they look like a package object. Undecodable/empty data yields `{}`.
fn decode_package_kv(bytes: &[u8], package_id: u32) -> Value {
    let body = if bytes.len() >= 4 { &bytes[4..] } else { bytes };
    let Ok(root) = KeyValue::from_binary(body) else {
        return json!({});
    };
    let KvValue::Children(map) = &root.value else {
        return json!({});
    };
    if let Some(child) = map.get(&package_id.to_string()) {
        return match &child.value {
            KvValue::Children(child_map) => Value::Object(children_to_json(child_map)),
            _ => json!({}),
        };
    }
    if looks_like_package_object(map) {
        Value::Object(children_to_json(map))
    } else {
        json!({})
    }
}

/// Attach PICS metadata keys (overwriting any decoded keys of the same name).
///
/// Divergence: steamroom's `AppInfo` drops the server's `missing_token`,
/// `sha`, and `size` fields, so `_missing_token` is derived by the caller
/// (app id absent from the granted-token map) and `_sha`/`_size` are
/// recomputed from `kv_data` by the caller.
fn with_metadata(
    obj: Value,
    missing_token: bool,
    change_number: u32,
    sha: &str,
    size: u64,
) -> Value {
    let mut map = match obj {
        Value::Object(m) => m,
        _ => Map::new(),
    };
    map.insert("_missing_token".to_owned(), Value::Bool(missing_token));
    map.insert("_change_number".to_owned(), Value::from(change_number));
    map.insert("_sha".to_owned(), Value::String(sha.to_owned()));
    map.insert("_size".to_owned(), Value::from(size));
    Value::Object(map)
}

/// Collect `depots.<depot>.depotfromapp` references from decoded app objects,
/// skipping ids already in `already` (and duplicates within the result),
/// stopping at `cap` collected ids. The reference is normally a numeric
/// string; a JSON number is also accepted defensively.
fn collect_depotfromapp_refs(
    apps: &Map<String, Value>,
    already: &HashSet<u32>,
    cap: usize,
) -> Vec<u32> {
    let mut out: Vec<u32> = Vec::new();
    for (_app_id, app) in apps.iter() {
        let Some(depots) = app.get("depots").and_then(|d| d.as_object()) else {
            continue;
        };
        for (_depot_id, depot) in depots.iter() {
            if out.len() >= cap {
                return out;
            }
            let parsed = match depot.get("depotfromapp") {
                Some(Value::String(s)) => s.trim().parse::<u32>().ok(),
                Some(Value::Number(n)) => n.as_u64().and_then(|v| u32::try_from(v).ok()),
                _ => None,
            };
            let Some(id) = parsed else { continue };
            if id == 0 || already.contains(&id) || out.contains(&id) {
                continue;
            }
            out.push(id);
        }
    }
    out
}

/// Split requested ids into PICS request chunks of at most
/// [`PICS_CHUNK_SIZE`], preserving request order.
fn chunk_ids(ids: &[u32]) -> Vec<&[u32]> {
    ids.chunks(PICS_CHUNK_SIZE).collect()
}

/// Requested ids still needing a minted access token (no caller-supplied
/// token covers them).
fn ids_needing_tokens(ids: &[u32], supplied: &HashMap<u32, u64>) -> Vec<u32> {
    ids.iter()
        .copied()
        .filter(|id| !supplied.contains_key(id))
        .collect()
}

/// Merge server-minted access tokens with caller-supplied ones: supplied
/// tokens win and always count as granted. Returns the merged map plus the
/// ids still missing a token, in request order.
fn merge_token_view(
    ids: &[u32],
    minted: &HashMap<u32, u64>,
    supplied: &HashMap<u32, u64>,
) -> (HashMap<u32, u64>, Vec<u32>) {
    let mut granted = minted.clone();
    granted.extend(supplied.iter().map(|(id, token)| (*id, *token)));
    let missing = ids
        .iter()
        .copied()
        .filter(|id| !granted.contains_key(id))
        .collect();
    (granted, missing)
}

struct RoundOutcome {
    /// Decoded app objects (with metadata) keyed by stringified app id.
    apps: Map<String, Value>,
    /// Requested ids absent from the granted access-token map, in request order.
    missing_tokens: Vec<u32>,
    /// Requested ids present in the product-info response.
    returned_ids: HashSet<u32>,
}

/// One PICS round for at most [`PICS_CHUNK_SIZE`] ids: access tokens for
/// the ids not covered by `supplied`, then product info for every id
/// (granted/supplied token, or 0 for denied/free apps), decoded +
/// metadata-attached.
async fn fetch_round(
    session: &AnonymousCmSession,
    ids: &[u32],
    supplied: &HashMap<u32, u64>,
) -> Result<RoundOutcome, String> {
    let needing = ids_needing_tokens(ids, supplied);
    let minted: HashMap<u32, u64> = if needing.is_empty() {
        // Every id already has a caller-supplied token: no token RPC needed.
        HashMap::new()
    } else {
        let steam_ids: Vec<AppId> = needing.iter().map(|&id| AppId(id)).collect();
        let (tokens_outcome, _) = session
            .call_with_reconnect(
                "pics_get_access_tokens",
                Instant::now() + PICS_RPC_DEADLINE,
                "CM pics_get_access_tokens failed after bounded retries",
                None,
                |c| {
                    let req = steam_ids.clone();
                    Box::pin(async move { c.pics_get_access_tokens(&req).await })
                },
            )
            .await?;
        match tokens_outcome {
            RpcOutcome::Success(tokens) => {
                tokens.into_iter().map(|t| (t.app_id.0, t.token)).collect()
            }
            RpcOutcome::DefinitiveNegative => HashMap::new(),
        }
    };
    let (granted, missing_tokens) = merge_token_view(ids, &minted, supplied);

    let request_tokens: Vec<AccessToken> = ids
        .iter()
        .map(|&id| AccessToken {
            app_id: AppId(id),
            token: granted.get(&id).copied().unwrap_or(0),
        })
        .collect();
    let (info_outcome, _) = session
        .call_with_reconnect(
            "pics_get_product_info",
            Instant::now() + PICS_RPC_DEADLINE,
            "CM pics_get_product_info failed after bounded retries",
            None,
            |c| {
                let req = request_tokens.clone();
                Box::pin(async move { c.pics_get_product_info(&req).await })
            },
        )
        .await?;

    let mut apps = Map::new();
    let mut returned_ids = HashSet::new();
    let infos = match info_outcome {
        RpcOutcome::Success(infos) => infos,
        RpcOutcome::DefinitiveNegative => Vec::new(),
    };
    for info in &infos {
        let Some(app_id) = info.app_id else { continue };
        let id = app_id.0;
        let decoded = match &info.kv_data {
            None => json!({}),
            Some(bytes) if bytes.is_empty() => json!({}),
            Some(bytes) => decode_kv_bytes(bytes).unwrap_or_else(|| json!({})),
        };
        let (sha, size) = kv_sha_and_size(info.kv_data.as_deref());
        let obj = with_metadata(
            decoded,
            !granted.contains_key(&id),
            info.change_number.unwrap_or(0),
            &sha,
            size,
        );
        apps.insert(id.to_string(), obj);
        returned_ids.insert(id);
    }

    Ok(RoundOutcome {
        apps,
        missing_tokens,
        returned_ids,
    })
}

/// `(_sha, _size)` for one PICS buffer: SHA-1 hex without the trailing NUL
/// terminator (verified live against app 480) and the full buffer length
/// including it. Empty/absent data yields `("", 0)`.
fn kv_sha_and_size(bytes: Option<&[u8]>) -> (String, u64) {
    match bytes {
        Some(bytes) if !bytes.is_empty() => {
            let hashable = bytes.strip_suffix(&[0]).unwrap_or(bytes);
            (
                Sha1::digest(hashable)
                    .iter()
                    .map(|b| format!("{b:02x}"))
                    .collect::<String>(),
                bytes.len() as u64,
            )
        }
        _ => (String::new(), 0),
    }
}

/// Fetch app PICS info in bounded chunks over the shared session, merging
/// per-chunk results while preserving request order for the id lists.
async fn fetch_apps(
    session: &AnonymousCmSession,
    ids: &[u32],
    supplied: &HashMap<u32, u64>,
) -> Result<RoundOutcome, String> {
    let mut merged = RoundOutcome {
        apps: Map::new(),
        missing_tokens: Vec::new(),
        returned_ids: HashSet::new(),
    };
    for chunk in chunk_ids(ids) {
        let round = fetch_round(session, chunk, supplied).await?;
        merged.apps.extend(round.apps);
        merged.missing_tokens.extend(round.missing_tokens);
        merged.returned_ids.extend(round.returned_ids);
    }
    Ok(merged)
}

/// Fetch package PICS info in bounded chunks over the shared session.
///
/// NOTE: steamroom's `pics_get_package_info` hardcodes access token 0, so
/// minted package tokens cannot be sent with the info request (parity with
/// the Python caller, which also sends token 0). They are still requested so
/// `_missing_token` reflects the server's granted-token view.
async fn fetch_packages(
    session: &AnonymousCmSession,
    ids: &[u32],
) -> Result<Map<String, Value>, String> {
    let mut packages = Map::new();
    for chunk in chunk_ids(ids) {
        let steam_ids: Vec<PackageId> = chunk.iter().map(|&id| PackageId(id)).collect();
        let (tokens_outcome, _) = session
            .call_with_reconnect(
                "pics_get_package_access_tokens",
                Instant::now() + PICS_RPC_DEADLINE,
                "CM pics_get_package_access_tokens failed after bounded retries",
                None,
                |c| {
                    let req = steam_ids.clone();
                    Box::pin(async move { c.pics_get_package_access_tokens(&req).await })
                },
            )
            .await?;
        let granted: HashMap<u32, u64> = match tokens_outcome {
            RpcOutcome::Success(tokens) => tokens
                .into_iter()
                .map(|(package, token)| (package.0, token))
                .collect(),
            RpcOutcome::DefinitiveNegative => HashMap::new(),
        };
        let (info_outcome, _) = session
            .call_with_reconnect(
                "pics_get_package_info",
                Instant::now() + PICS_RPC_DEADLINE,
                "CM pics_get_package_info failed after bounded retries",
                None,
                |c| {
                    let req = steam_ids.clone();
                    Box::pin(async move { c.pics_get_package_info(&req).await })
                },
            )
            .await?;
        let infos = match info_outcome {
            RpcOutcome::Success(infos) => infos,
            RpcOutcome::DefinitiveNegative => Vec::new(),
        };
        for info in &infos {
            let Some(package_id) = info.package_id else {
                continue;
            };
            let pid = package_id.0;
            let bytes = info.kv_data.as_deref().unwrap_or(&[]);
            let (sha, size) = kv_sha_and_size(info.kv_data.as_deref());
            packages.insert(
                pid.to_string(),
                with_metadata(
                    decode_package_kv(bytes, pid),
                    !granted.contains_key(&pid),
                    info.change_number.unwrap_or(0),
                    &sha,
                    size,
                ),
            );
        }
    }
    Ok(packages)
}

/// Deduplicate ids preserving first-seen order.
fn dedup_ids(ids: &[u32]) -> Vec<u32> {
    let mut seen = HashSet::new();
    ids.iter().copied().filter(|id| seen.insert(*id)).collect()
}

/// Fetch PICS product info for `app_ids` over one anonymous CM session.
///
/// App-only convenience wrapper over [`fetch_pics_request`] (no packages,
/// no caller-supplied tokens), kept backward compatible for existing callers.
pub async fn fetch_pics(app_ids: &[u32], opts: &PicsOptions) -> Result<Value, String> {
    fetch_pics_request(app_ids, &[], &HashMap::new(), opts).await
}

/// Fetch PICS product info for `app_ids` and/or `package_ids` over one
/// anonymous CM session (single login; requests are chunked internally).
///
/// `supplied_app_tokens` (`appid -> token`) override minted anonymous tokens
/// for those app ids and are never reported in `missing_tokens`.
///
/// Returns `{"apps": {"<id>": {...}}, "packages": {"<id>": {...}},
/// "missing_tokens": [...], "unknown_apps": [...]}` where
/// `missing_tokens`/`unknown_apps` describe the original app request only
/// (`unknown_apps` = requested ids absent from the product-info response).
/// With `follow_depotfromapp`, depot-referencing apps are fetched one extra
/// hop (max 16) and merged into `apps`.
pub async fn fetch_pics_request(
    app_ids: &[u32],
    package_ids: &[u32],
    supplied_app_tokens: &HashMap<u32, u64>,
    opts: &PicsOptions,
) -> Result<Value, String> {
    // Validate proxy configuration before any network activity; the error
    // string passes through unchanged.
    if let Some(proxy_url) = &opts.proxy {
        validate_proxy_url(proxy_url, true)?;
    }

    let mut session = AnonymousCmSession::new(opts.cell_id, opts.login_id);
    session.with_proxy(opts.proxy.clone());
    session.with_cancel(opts.cancel.clone());
    fetch_pics_with_session(
        &session,
        app_ids,
        package_ids,
        supplied_app_tokens,
        opts.follow_depotfromapp,
    )
    .await
}

/// Fetch PICS product info over an already-created anonymous CM session.
/// The caller owns session lifetime and reuse across requests.
pub async fn fetch_pics_with_session(
    session: &AnonymousCmSession,
    app_ids: &[u32],
    package_ids: &[u32],
    supplied_app_tokens: &HashMap<u32, u64>,
    follow_depotfromapp: bool,
) -> Result<Value, String> {
    let requested = dedup_ids(app_ids);
    let requested_packages = dedup_ids(package_ids);
    if requested.is_empty() && requested_packages.is_empty() {
        return Ok(json!({
            "apps": {},
            "packages": {},
            "missing_tokens": [],
            "unknown_apps": [],
        }));
    }

    let mut apps = Map::new();
    let mut missing_tokens = Vec::new();
    let mut unknown_apps = Vec::new();
    if !requested.is_empty() {
        let round1 = fetch_apps(session, &requested, supplied_app_tokens).await?;
        missing_tokens = round1.missing_tokens;
        unknown_apps = requested
            .iter()
            .copied()
            .filter(|id| !round1.returned_ids.contains(id))
            .collect();
        apps = round1.apps;

        if follow_depotfromapp {
            let mut already: HashSet<u32> = requested.iter().copied().collect();
            already.extend(round1.returned_ids.iter().copied());
            let refs = collect_depotfromapp_refs(&apps, &already, MAX_FOLLOWUP_APPS);
            if !refs.is_empty() {
                // One hop only: refs found in follow-up apps are not chased.
                let round2 = fetch_apps(session, &refs, supplied_app_tokens).await?;
                for (id, obj) in round2.apps {
                    apps.entry(id).or_insert(obj);
                }
            }
        }
    }

    let packages = if requested_packages.is_empty() {
        Map::new()
    } else {
        fetch_packages(session, &requested_packages).await?
    };

    Ok(json!({
        "apps": apps,
        "packages": packages,
        "missing_tokens": missing_tokens,
        "unknown_apps": unknown_apps,
    }))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn kv(key: &str, value: KvValue) -> KeyValue {
        KeyValue {
            key: key.to_owned(),
            value,
        }
    }

    fn children(pairs: Vec<(&str, KvValue)>) -> KvValue {
        KvValue::Children(
            pairs
                .into_iter()
                .map(|(k, v)| (k.to_owned(), kv(k, v)))
                .collect(),
        )
    }

    #[test]
    fn converts_all_scalar_variants() {
        assert_eq!(kv_value_to_json(&KvValue::String("hi".into())), json!("hi"));
        assert_eq!(kv_value_to_json(&KvValue::Int32(-7)), json!(-7));
        assert_eq!(kv_value_to_json(&KvValue::Color(0x1020_3040u32 as i32)), {
            // as i64 sign-extended from the i32 value, whatever its sign.
            json!(0x1020_3040u32 as i32 as i64)
        });
        assert_eq!(kv_value_to_json(&KvValue::Pointer(12)), json!(12));
        assert_eq!(
            kv_value_to_json(&KvValue::UInt64(u64::MAX)),
            json!(u64::MAX)
        );
        assert_eq!(kv_value_to_json(&KvValue::Int64(-9)), json!(-9));
        assert_eq!(kv_value_to_json(&KvValue::Float32(1.5)), json!(1.5));
        // NaN/inf have no JSON number representation: fall back to 0.
        assert_eq!(kv_value_to_json(&KvValue::Float32(f32::NAN)), json!(0));
        assert_eq!(kv_value_to_json(&KvValue::Float32(f32::INFINITY)), json!(0));
    }

    #[test]
    fn decodes_text_vdf_appinfo_buffer() {
        // PICS product-info buffers are text VDF with a trailing NUL.
        let bytes = b"\"appinfo\"\n{\n\t\"appid\"\t\"480\"\n\t\"common\"\n\t{\n\t\t\"name\"\t\"Spacewar\"\n\t}\n\t\"depots\"\n\t{\n\t\t\"481\"\n\t\t{\n\t\t\t\"config\"\n\t\t\t{\n\t\t\t\t\"oslist\"\t\"windows\"\n\t\t\t}\n\t\t}\n\t}\n}\0";
        let v = decode_kv_bytes(bytes).expect("text VDF must decode");
        assert_eq!(v["appid"], json!("480"));
        assert_eq!(v["common"]["name"], json!("Spacewar"));
        assert_eq!(v["depots"]["481"]["config"]["oslist"], json!("windows"));
    }

    #[test]
    fn converts_nested_children() {
        let v = children(vec![
            ("name", KvValue::String("Spacewar".into())),
            (
                "depots",
                children(vec![(
                    "481",
                    children(vec![(
                        "config",
                        children(vec![("oslist", KvValue::String("windows".into()))]),
                    )]),
                )]),
            ),
        ]);
        assert_eq!(
            kv_value_to_json(&v),
            json!({
                "name": "Spacewar",
                "depots": {"481": {"config": {"oslist": "windows"}}}
            })
        );
    }

    #[test]
    fn unwraps_appinfo_root() {
        let root = kv(
            "",
            children(vec![(
                "appinfo",
                children(vec![
                    ("appid", KvValue::Int32(480)),
                    (
                        "common",
                        children(vec![("name", KvValue::String("Spacewar".into()))]),
                    ),
                ]),
            )]),
        );
        assert_eq!(
            app_object_from_kv(&root),
            json!({"appid": 480, "common": {"name": "Spacewar"}})
        );
    }

    #[test]
    fn children_root_without_appinfo_used_as_is() {
        let root = kv("", children(vec![("appid", KvValue::Int32(480))]));
        assert_eq!(app_object_from_kv(&root), json!({"appid": 480}));
    }

    #[test]
    fn non_children_root_yields_empty_object() {
        assert_eq!(
            app_object_from_kv(&kv("appid", KvValue::Int32(480))),
            json!({})
        );
        assert_eq!(
            app_object_from_kv(&kv("x", KvValue::String("y".into()))),
            json!({})
        );
    }

    #[test]
    fn metadata_overwrites_and_fills() {
        let obj =
            json!({"appid": 480, "_sha": "real-looking", "_size": 123, "_missing_token": false});
        let out = with_metadata(obj, true, 42, "abc", 7);
        assert_eq!(
            out,
            json!({
                "appid": 480,
                "_missing_token": true,
                "_change_number": 42,
                "_sha": "abc",
                "_size": 7,
            })
        );
        // Non-object inputs degrade to metadata-only objects.
        assert_eq!(
            with_metadata(json!("nope"), false, 0, "", 0),
            json!({"_missing_token": false, "_change_number": 0, "_sha": "", "_size": 0})
        );
    }

    #[test]
    fn collects_depotfromapp_refs_string_and_number() {
        let apps = match json!({
            "480": {"depots": {
                "481": {"depotfromapp": "228980"},
                "482": {"depotfromapp": 730},
                "483": {"name": "no ref here"},
            }},
            "730": {"depots": {"731": {"depotfromapp": "730"}}},
        }) {
            Value::Object(m) => m,
            other => panic!("expected object, got {other:?}"),
        };
        let already: HashSet<u32> = HashSet::new();
        assert_eq!(
            collect_depotfromapp_refs(&apps, &already, 16),
            vec![228980, 730]
        );
        // Already-seen ids are skipped (730 appears in both forms/positions).
        let already = HashSet::from([730]);
        assert_eq!(collect_depotfromapp_refs(&apps, &already, 16), vec![228980]);
        // Cap is honored.
        assert_eq!(
            collect_depotfromapp_refs(&apps, &HashSet::new(), 1),
            vec![228980]
        );
        assert!(collect_depotfromapp_refs(&apps, &HashSet::new(), 0).is_empty());
    }

    #[test]
    fn parses_app_ids_forms() {
        assert_eq!(parse_app_ids("480").unwrap(), vec![480]);
        assert_eq!(parse_app_ids("480,481").unwrap(), vec![480, 481]);
        assert_eq!(parse_app_ids(" 480 , 481 ").unwrap(), vec![480, 481]);
        // Parity with parse_num: 0 is a valid u32 parse.
        assert_eq!(parse_app_ids("0").unwrap(), vec![0]);
    }

    #[test]
    fn parses_app_ids_errors() {
        for bad in [
            "", "   ", "480,", ",480", "480,,481", "abc", "480,xyz", "-1", "480.5",
        ] {
            assert!(parse_app_ids(bad).is_err(), "expected Err for {bad:?}");
        }
    }

    #[test]
    fn chunks_split_at_most_50_and_preserve_order() {
        let ids: Vec<u32> = (1..=120).collect();
        let chunks = chunk_ids(&ids);
        assert_eq!(chunks.len(), 3);
        assert!(chunks.iter().all(|c| c.len() <= PICS_CHUNK_SIZE));
        assert_eq!(chunks[0].len(), 50);
        assert_eq!(chunks[1].len(), 50);
        assert_eq!(chunks[2].len(), 20);
        let flat: Vec<u32> = chunks.iter().flat_map(|c| c.iter().copied()).collect();
        assert_eq!(flat, ids);
        // Exactly 50 stays one chunk; nothing yields no chunks.
        assert_eq!(chunk_ids(&ids[..50]).len(), 1);
        assert!(chunk_ids(&[]).is_empty());
    }

    #[test]
    fn supplied_tokens_overlay_and_missing_order() {
        let ids = [5, 6, 7, 8];
        let supplied = HashMap::from([(6, 60), (8, 80)]);
        assert_eq!(ids_needing_tokens(&ids, &supplied), vec![5, 7]);
        // Supplied ids skip minting entirely when every id is covered.
        assert!(ids_needing_tokens(&[6], &supplied).is_empty());

        let minted = HashMap::from([(5, 50)]);
        let (granted, missing) = merge_token_view(&ids, &minted, &supplied);
        assert_eq!(granted, HashMap::from([(5, 50), (6, 60), (8, 80)]));
        assert_eq!(missing, vec![7]);

        // Supplied tokens win over minted ones and count as granted.
        let (granted, missing) =
            merge_token_view(&[6], &HashMap::from([(6, 1)]), &HashMap::from([(6, 2)]));
        assert_eq!(granted[&6], 2);
        assert!(missing.is_empty());

        // No tokens at all: everything missing, in request order.
        let (_, missing) = merge_token_view(&ids, &HashMap::new(), &HashMap::new());
        assert_eq!(missing, ids.to_vec());
    }

    /// Append one binary KV node (tag, cstring key, value/children, end).
    fn push_binary_kv(out: &mut Vec<u8>, key: &str, value: &KvValue) {
        match value {
            KvValue::Children(map) => {
                out.push(0);
                out.extend_from_slice(key.as_bytes());
                out.push(0);
                for (child_key, child) in map {
                    push_binary_kv(out, child_key, &child.value);
                }
                out.push(8);
            }
            KvValue::String(s) => {
                out.push(1);
                out.extend_from_slice(key.as_bytes());
                out.push(0);
                out.extend_from_slice(s.as_bytes());
                out.push(0);
            }
            KvValue::Int32(n) => {
                out.push(2);
                out.extend_from_slice(key.as_bytes());
                out.push(0);
                out.extend_from_slice(&n.to_le_bytes());
            }
            other => panic!("unsupported test KV value {other:?}"),
        }
    }

    /// A PICS package buffer: 4-byte prefix + binary KV root with `children`.
    fn package_buffer(children_pairs: Vec<(&str, KvValue)>) -> Vec<u8> {
        let map: BTreeMap<String, KeyValue> = children_pairs
            .into_iter()
            .map(|(k, v)| (k.to_owned(), kv(k, v)))
            .collect();
        let mut out = vec![0u8; 4];
        push_binary_kv(&mut out, "root", &KvValue::Children(map));
        out
    }

    #[test]
    fn decodes_package_buffer_with_prefix_and_id_child() {
        let buf = package_buffer(vec![(
            "1001",
            children(vec![
                ("packageid", KvValue::Int32(1001)),
                ("name", KvValue::String("Test Package".into())),
                ("appids", children(vec![("0", KvValue::Int32(480))])),
                ("depotids", children(vec![("0", KvValue::Int32(481))])),
            ]),
        )]);
        assert_eq!(
            decode_package_kv(&buf, 1001),
            json!({
                "packageid": 1001,
                "name": "Test Package",
                "appids": {"0": 480},
                "depotids": {"0": 481},
            })
        );
        // Another requested id: no matching child and the root does not
        // look like a package object.
        assert_eq!(decode_package_kv(&buf, 9999), json!({}));
    }

    #[test]
    fn decodes_package_buffer_root_fallback_only_when_package_shaped() {
        let buf = package_buffer(vec![
            ("packageid", KvValue::Int32(1001)),
            ("name", KvValue::String("Root Shaped".into())),
        ]);
        assert_eq!(
            decode_package_kv(&buf, 1001),
            json!({"packageid": 1001, "name": "Root Shaped"})
        );
        let not_package = package_buffer(vec![("something", KvValue::String("else".into()))]);
        assert_eq!(decode_package_kv(&not_package, 1001), json!({}));
    }

    #[test]
    fn package_decode_failures_yield_empty_object() {
        assert_eq!(decode_package_kv(&[], 1001), json!({}));
        // Shorter than the 4-byte prefix: the whole buffer is tried.
        assert_eq!(decode_package_kv(&[0, 1], 1001), json!({}));
        // Malformed body after the prefix.
        assert_eq!(decode_package_kv(&[0, 0, 0, 0, 0xFF], 1001), json!({}));
    }
}
