//! Read-only Steam Workshop published-file lookup over an anonymous CM
//! session: one batched `PublishedFile.GetDetails#1` service-method call for
//! a list of published file ids, decoded and normalized to JSON items in
//! request order.

use std::collections::HashSet;
use std::time::{Duration, Instant};

use prost::Message as _;
use serde_json::{json, Value};
use steamroom::generated::{
    CPublishedFileGetDetailsRequest, CPublishedFileGetDetailsResponse, PublishedFileDetails,
};
use tokio_util::sync::CancellationToken;

use crate::session::{validate_proxy_url, AnonymousCmSession, RpcOutcome};

/// Overall deadline for the single batched GetDetails RPC.
const WORKSHOP_RPC_DEADLINE: Duration = Duration::from_secs(45);

#[derive(Debug, Clone)]
pub struct WorkshopOptions {
    pub proxy: Option<String>,
    pub cell_id: u32,
    pub login_id: Option<u32>,
    pub cancel: CancellationToken,
}

/// Parse a comma-separated published-file-id list (`"123, 456"`), mirroring
/// `pics::parse_app_ids`: each part is trimmed and parsed as `u64`; an empty
/// input, an empty part (e.g. a trailing comma), or a non-numeric part is an
/// error.
pub fn parse_pubfile_ids(input: &str) -> Result<Vec<u64>, String> {
    if input.trim().is_empty() {
        return Err("empty published file id list".to_owned());
    }
    let mut ids = Vec::new();
    for part in input.split(',') {
        let part = part.trim();
        if part.is_empty() {
            return Err(format!("empty published file id in list '{input}'"));
        }
        let id: u64 = part
            .parse()
            .map_err(|e| format!("invalid published file id '{part}': {e}"))?;
        ids.push(id);
    }
    Ok(ids)
}

/// Classify a published file from its GetDetails result fields:
/// `result != 1` -> `"error"`; a manifest content id -> `"modern_manifest"`
/// (resolvable via the manifest pipeline); a direct file URL ->
/// `"direct_url"`; otherwise the legacy UGC-only shape that needs an
/// authenticated session -> `"legacy_ugc_requires_account"`.
fn kind_for(result: u32, hcontent_file: u64, file_url: &str) -> &'static str {
    if result != 1 {
        "error"
    } else if hcontent_file != 0 {
        "modern_manifest"
    } else if !file_url.is_empty() {
        "direct_url"
    } else {
        "legacy_ugc_requires_account"
    }
}

fn item_from_detail(detail: &PublishedFileDetails) -> Value {
    let result = detail.result.unwrap_or(0);
    let hcontent_file = detail.hcontent_file.unwrap_or(0);
    let file_url = detail.file_url.clone().unwrap_or_default();
    json!({
        "publishedfileid": detail.publishedfileid.unwrap_or(0).to_string(),
        "result": result,
        "consumer_appid": detail.consumer_appid.unwrap_or(0),
        "creator_appid": detail.creator_appid.unwrap_or(0),
        "title": detail.title.clone().unwrap_or_default(),
        "filename": detail.filename.clone().unwrap_or_default(),
        "file_size": detail.file_size.unwrap_or(0),
        "file_url": file_url.clone(),
        "hcontent_file": hcontent_file.to_string(),
        "hcontent_preview": detail.hcontent_preview.unwrap_or(0).to_string(),
        "time_updated": detail.time_updated.unwrap_or(0),
        "kind": kind_for(result, hcontent_file, &file_url),
    })
}

fn default_item(id: u64) -> Value {
    json!({
        "publishedfileid": id.to_string(),
        "result": 0,
        "consumer_appid": 0,
        "creator_appid": 0,
        "title": "",
        "filename": "",
        "file_size": 0,
        "file_url": "",
        "hcontent_file": "0",
        "hcontent_preview": "0",
        "time_updated": 0,
        "kind": kind_for(0, 0, ""),
    })
}

fn decode_details(body: &[u8]) -> Result<Vec<PublishedFileDetails>, String> {
    let resp = CPublishedFileGetDetailsResponse::decode(body)
        .map_err(|e| format!("workshop_get_details decode failed: {e}"))?;
    Ok(resp.publishedfiledetails)
}

/// Fetch workshop published-file details for `ids` over one anonymous CM
/// session. Returns `{"items": [...]}` with one item per requested id, in
/// request order; ids the response omits (or a definitive-negative response)
/// yield default items with `result: 0` / `kind: "error"`.
pub async fn fetch_workshop_info(ids: &[u64], opts: &WorkshopOptions) -> Result<Value, String> {
    // Validate proxy configuration before any network activity; the error
    // string passes through unchanged.
    if let Some(proxy_url) = &opts.proxy {
        validate_proxy_url(proxy_url, true)?;
    }

    // Dedup ids preserving order.
    let mut requested: Vec<u64> = Vec::new();
    let mut seen: HashSet<u64> = HashSet::new();
    for &id in ids {
        if seen.insert(id) {
            requested.push(id);
        }
    }
    if requested.is_empty() {
        return Ok(json!({"items": []}));
    }

    let mut session = AnonymousCmSession::new(opts.cell_id, opts.login_id);
    session.with_proxy(opts.proxy.clone());
    session.with_cancel(opts.cancel.clone());

    let (outcome, _) = session
        .call_with_reconnect(
            "workshop_get_details",
            Instant::now() + WORKSHOP_RPC_DEADLINE,
            "CM workshop_get_details failed after bounded retries",
            None,
            |c| {
                let req_ids = requested.clone();
                Box::pin(async move {
                    let req = CPublishedFileGetDetailsRequest {
                        publishedfileids: req_ids,
                        ..Default::default()
                    };
                    c.call_service_method("PublishedFile.GetDetails#1", &req.encode_to_vec())
                        .await
                })
            },
        )
        .await?;

    let details = match outcome {
        RpcOutcome::Success(resp) => decode_details(&resp.body)?,
        RpcOutcome::DefinitiveNegative => Vec::new(),
    };

    let items: Vec<Value> = requested
        .iter()
        .map(
            |&id| match details.iter().find(|d| d.publishedfileid == Some(id)) {
                Some(detail) => item_from_detail(detail),
                None => default_item(id),
            },
        )
        .collect();

    Ok(json!({"items": items}))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn kind_for_all_branches() {
        assert_eq!(kind_for(2, 123, "http://x/f.bin"), "error");
        assert_eq!(kind_for(0, 0, ""), "error");
        assert_eq!(kind_for(1, 123, ""), "modern_manifest");
        assert_eq!(kind_for(1, 123, "http://x/f.bin"), "modern_manifest");
        assert_eq!(kind_for(1, 0, "http://x/f.bin"), "direct_url");
        assert_eq!(kind_for(1, 0, ""), "legacy_ugc_requires_account");
    }

    #[test]
    fn item_from_detail_defaults_for_none_fields() {
        let detail = PublishedFileDetails {
            publishedfileid: Some(4242),
            ..Default::default()
        };
        assert_eq!(
            item_from_detail(&detail),
            json!({
                "publishedfileid": "4242",
                "result": 0,
                "consumer_appid": 0,
                "creator_appid": 0,
                "title": "",
                "filename": "",
                "file_size": 0,
                "file_url": "",
                "hcontent_file": "0",
                "hcontent_preview": "0",
                "time_updated": 0,
                "kind": "error",
            })
        );
    }

    #[test]
    fn item_from_detail_populated_and_error_precedence() {
        let detail = PublishedFileDetails {
            result: Some(1),
            publishedfileid: Some(730),
            creator_appid: Some(480),
            consumer_appid: Some(730),
            filename: Some("mod.vpk".into()),
            file_size: Some(9_999),
            file_url: Some("https://cdn.example/mod.vpk".into()),
            hcontent_file: Some(18_446_744_073_709_551_615),
            hcontent_preview: Some(42),
            title: Some("Cool Mod".into()),
            time_updated: Some(1_700_000_000),
            ..Default::default()
        };
        let item = item_from_detail(&detail);
        assert_eq!(item["publishedfileid"], json!("730"));
        assert_eq!(item["result"], json!(1));
        assert_eq!(item["consumer_appid"], json!(730));
        assert_eq!(item["creator_appid"], json!(480));
        assert_eq!(item["title"], json!("Cool Mod"));
        assert_eq!(item["filename"], json!("mod.vpk"));
        assert_eq!(item["file_size"], json!(9_999u64));
        assert_eq!(item["file_url"], json!("https://cdn.example/mod.vpk"));
        // hcontent ids stringify as decimal (u64::MAX does not fit JSON int safely).
        assert_eq!(item["hcontent_file"], json!("18446744073709551615"));
        assert_eq!(item["hcontent_preview"], json!("42"));
        assert_eq!(item["time_updated"], json!(1_700_000_000u32));
        assert_eq!(item["kind"], json!("modern_manifest"));

        // result != 1 wins over hcontent/url presence.
        let err_detail = PublishedFileDetails {
            result: Some(2),
            hcontent_file: Some(5),
            file_url: Some("http://x".into()),
            ..Default::default()
        };
        assert_eq!(item_from_detail(&err_detail)["kind"], json!("error"));
    }

    #[test]
    fn default_item_shape() {
        assert_eq!(
            default_item(99),
            json!({
                "publishedfileid": "99",
                "result": 0,
                "consumer_appid": 0,
                "creator_appid": 0,
                "title": "",
                "filename": "",
                "file_size": 0,
                "file_url": "",
                "hcontent_file": "0",
                "hcontent_preview": "0",
                "time_updated": 0,
                "kind": "error",
            })
        );
    }

    #[test]
    fn decode_details_round_trip() {
        let resp = CPublishedFileGetDetailsResponse {
            publishedfiledetails: vec![
                PublishedFileDetails {
                    result: Some(1),
                    publishedfileid: Some(111),
                    title: Some("One".into()),
                    hcontent_file: Some(222),
                    ..Default::default()
                },
                PublishedFileDetails {
                    result: Some(2),
                    publishedfileid: Some(333),
                    ..Default::default()
                },
            ],
        };
        let bytes = resp.encode_to_vec();
        let decoded = decode_details(&bytes).expect("round-trip decode");
        assert_eq!(decoded.len(), 2);
        assert_eq!(decoded[0].publishedfileid, Some(111));
        assert_eq!(decoded[0].title.as_deref(), Some("One"));
        assert_eq!(decoded[0].hcontent_file, Some(222));
        assert_eq!(decoded[1].publishedfileid, Some(333));
        assert_eq!(decoded[1].result, Some(2));
        // Empty body decodes to an empty response; garbage errors.
        assert!(decode_details(&[]).unwrap().is_empty());
        assert!(decode_details(&[0xff, 0xff, 0xff]).is_err());
    }

    #[test]
    fn parses_pubfile_ids_forms() {
        assert_eq!(parse_pubfile_ids("4242").unwrap(), vec![4242]);
        assert_eq!(parse_pubfile_ids("1,2,3").unwrap(), vec![1, 2, 3]);
        assert_eq!(
            parse_pubfile_ids(" 18446744073709551615 ").unwrap(),
            vec![u64::MAX]
        );
    }

    #[test]
    fn parses_pubfile_ids_errors() {
        for bad in ["", "   ", "1,", ",1", "1,,2", "abc", "1,xyz", "-1", "1.5"] {
            assert!(parse_pubfile_ids(bad).is_err(), "expected Err for {bad:?}");
        }
    }
}
