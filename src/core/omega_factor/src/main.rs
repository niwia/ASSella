//! omega_factor stdio worker.
//!
//! Two faces, one binary:
//! - Human CLI (default): DepotDownloaderMod-compatible flags, progress on
//!   stderr, summary on stdout.
//! - Machine mode (`--machine`): NDJSON `OmegaEvent`s on stdout, JSON
//!   control commands (`pause`/`resume`/`cancel`/`set_concurrency`/
//!   `set_speed_limit`) on stdin. This is the embedding contract for UIs;
//!   there is intentionally **no daemon** — the caller owns job lifecycle.
//!
//! Exit codes: 0 = all depots ok, 2 = at least one depot failed,
//! 1 = usage/config/engine error.

use std::collections::HashMap;
use std::io::{BufRead, Read};
use std::path::PathBuf;
use std::process::ExitCode;
use std::sync::Arc;
use std::time::Duration;

use omega_factor::cdn::Server;
use omega_factor::engine::{DepotSpec, JobRequest, OmegaEvent, ServerSource, NON_ATOMIC_REJECTED};
use omega_factor::fetcher::Control;
use omega_factor::filter::FileFilter;
use omega_factor::inspect::{
    diff_manifests, plan_install, verify_install, verify_install_with_progress, VerifyProgress,
    VerifyReport,
};
use omega_factor::manifest_fetch::{fetch_manifests, ManifestDest, ManifestFetchOptions};
use omega_factor::pics::{fetch_pics_request, fetch_pics_with_session, parse_app_ids, PicsOptions};
use omega_factor::session::AnonymousCmSession;
use omega_factor::workshop::{fetch_workshop_info, parse_pubfile_ids, WorkshopOptions};
use omega_factor::{list_manifest, run_job};
use tokio_util::sync::CancellationToken;

const USAGE: &str = "\
omega_factor — modern Steam depot download engine

USAGE:
  omega_factor -app <id> -depot <id> [-depot <id> ...]
               -manifestfile <file> [-manifestfile <file> ...]
               -depotkeys <file> -dir <outdir> [options]
  omega_factor list -depot <id> -manifestfile <file> -depotkeys <file> [--json]
  omega_factor pics -app <id>[,<id> ...] [-package <id>[,<id> ...]] [--tokens-stdin] [-proxy <url>] [-cellid <n>] [-loginid <n>] [--machine] [--ignore-stdin-eof] [-no-depotfromapp]
  omega_factor pics-worker [-proxy <url>] [-cellid <n>] [-loginid <n>]
  omega_factor workshop-info -pubfile <id>[,<id> ...] [-pubfile <id> ...] [-proxy <url>] [-cellid <n>] [-loginid <n>] [--machine] [--ignore-stdin-eof]
  omega_factor manifest -app <id> -depot <id> -manifest <gid> [-depot <id> -manifest <gid> ...] [-out <path>|-dir <outdir>] [-depotkeys <file>|-depotkey <hex>] [-proxy <url>] [-cellid <n>] [-loginid <n>] [-branch <name>] [-cdn-server <addr> ...] [-use-lancache] [--machine] [--ignore-stdin-eof]
  omega_factor diff -old <file> -new <file> [-filelist <path>] [-depotkeys <file>|-depotkey <hex>]
  omega_factor plan -app <id> -depot <id> -manifestfile <file> [-manifestfile <file> ...] [-dir <outdir>] [-filelist <path>] [-depotkeys <file>|-depotkey <hex>] [-validate] [--machine] [--ignore-stdin-eof]
  omega_factor verify -app <id> -depot <id> -manifestfile <file> [-manifestfile <file> ...] [-dir <outdir>] [-filelist <path>] [-depotkeys <file>|-depotkey <hex>] [--check-only] [--progress] [--machine] [--ignore-stdin-eof]
  omega_factor servers [-cellid <n>]
  omega_factor resume -dir <outdir> [-depotkeys <file>|-depotkey <hex>] [-proxy <url>] [-validate] [-speed-limit <bytes/sec>] [-cdn-server <addr>] [--machine] [-intent <file>] [-expected-intent <id>] [-expected-job <id>] [-remaining-only] [--resume-manifest <depot>=<path> ...]
  omega_factor ack-finalized -dir <outdir> -intent <intent_id> -job <worker_job_id>
  omega_factor incomplete -dir <outdir>

DOWNLOAD OPTIONS (DepotDownloaderMod-compatible names):
  -app <id>              App ID (required; used for CDN server filtering; comma-separated list allowed, `pics` fetches every listed app)
  -depot <id>            Depot ID (repeatable/comma-separated)
  -manifest <gid>        Manifest GID per depot, in -depot order
                         (optional when the manifest filename is <depot>_<gid>.manifest)
  -manifestfile <path>   Local .manifest file per depot (repeatable), or a
                         directory containing <depot>_<gid>.manifest files
  -depotkeys <file>      Key file, one `depot_id;<64hex key>` per line
  -depotkey <hex>        Single key applied to a single-depot job
  -ugc <id>              Workshop item: depot defaults to -app (key is the
                         depot key for depot=<app>; manifest via -manifestfile)
  -dir <path>            Output directory (default .)
  -out <path>            `manifest` only: output file (single target) or directory (multiple targets / existing directory)
  -max-downloads <n>     Global concurrent chunk fetches (default 16, live-adjustable in --machine)
  -auto-downloads        Enable live AIMD concurrency auto-tuning (capped at -max-downloads; the internal default range is 2..16 starting at 16)
  -speed-limit <bytes/sec> Global download speed cap in bytes/sec, applied before the first chunk read (0 = unlimited, default 0; live-adjustable in --machine via set_speed_limit; on resume an explicit value overrides the saved cap and 0 clears it, omitting the flag preserves it)
  -non-atomic            REJECTED (unsafe with moved-chunk reuse; retry atomically - kept only to fail loudly)
  -cellid <n>            Steam cell ID for CDN directory (0 = auto by geolocation)
  -use-lancache          Route via detected LAN cache (ignored when -proxy is set)
  -cdn-server <addr>     Explicit CDN server http(s)://host[:port] (repeatable; overrides discovery)
  -proxy <url>           SOCKS5/HTTP proxy for CDN + directory traffic (use socks5h:// for remote DNS)
  -validate              Verify every chunk/file by SHA-1 on disk (bypasses journal size/mtime fast-skip)
  -no-depotfromapp       `pics` only: do not follow depots' depotfromapp refs (one hop, max 16 follow-ups, otherwise on)
  -package <id>          `pics` only: package ID(s) to fetch (repeatable/comma-separated)
  --tokens-stdin         `pics` only: read supplied app access tokens from stdin as
                         {\"apps\":{\"<appid>\":<token>}} JSON (package tokens are not
                         supported). Consumes stdin, so the --machine stdin cancel
                         watcher is not started for that invocation
  -pubfile <id>          Published file ID for workshop-info (repeatable/comma-separated)
  -filelist <path>       Only download files listed (supports `regex:` prefixes)
  -manifest-only         List manifest files instead of downloading (DDM format, or --json)
  --machine              NDJSON events on stdout; JSON commands on stdin:
                           {\"cmd\":\"pause\"|\"resume\"|\"cancel\"}
                           {\"cmd\":\"set_concurrency\",\"value\":N}
                           {\"cmd\":\"set_speed_limit\",\"value\":bytes_per_sec}
  --allow-direct-resume  Explicitly allow resuming a previously proxied job without a proxy (per-attempt only; the saved proxy requirement stays sticky)
  -intent <file>         Staged whole-installation intent JSON outside the install dir (strict allowlist incl. intent_id + worker_job_id; persisted under .omega/install-intent.json bound to the generated worker job_id)
  -expected-intent <id>  Resume only: caller intent_id expected under the install lease (stale dispatches are refused untouched)
  -expected-job <id>     Resume only: previous Rust job_id expected under the install lease
  -remaining-only        Resume only: execute only depots lacking a durable completion for the previous job+manifest; completed siblings stay in the reported/persisted scope (plain resume/-validate still validates everything)
  --resume-manifest depot=path  Resume only (repeatable): read that depot's manifest from this existing local file instead of the saved (possibly deleted temp) path; the file's own depot/GID must match the saved spec
  --ignore-stdin-eof     Do not auto-cancel in --machine mode when stdin closes (EOF)
  --progress             `verify` only: stream NDJSON progress on stdout (throttled
                         `verify_progress` objects, then one `verify_result` object
                         carrying the unchanged report)
  --json                 JSON output for list/servers

EXAMPLE:
  omega_factor -app 480 -depot 481 -manifest 3183503801510301321 \\
    -manifestfile 481_3183503801510301321.manifest -depotkeys keys.txt -dir ./spacewar
";

#[derive(Default)]
struct Cli {
    subcommand: String,
    app: Option<u32>,
    /// Every parsed `-app` id (comma-separated lists split); `pics` fetches
    /// all of them, download keeps using the single `app` above.
    apps: Vec<u32>,
    no_depotfromapp: bool,
    /// Every parsed `-package` id (repeatable/comma-separated) for `pics`.
    packages: Vec<u32>,
    /// `pics --tokens-stdin`: supplied app access tokens are read from stdin.
    tokens_stdin: bool,
    /// Every parsed `-pubfile` id (repeatable/comma-separated) for
    /// `workshop-info`.
    pubfiles: Vec<u64>,
    depots: Vec<u32>,
    manifests: Vec<u64>,
    manifestfiles: Vec<PathBuf>,
    depotkeys_file: Option<PathBuf>,
    depotkey_single: Option<String>,
    dir: PathBuf,
    dir_set: bool,
    /// `manifest` subcommand output override (`-out`): a file path for a
    /// single target, a directory otherwise.
    out: Option<PathBuf>,
    /// `diff` subcommand inputs (`-old`/`-new` manifest files).
    old_manifest: Option<PathBuf>,
    new_manifest: Option<PathBuf>,
    /// `verify` subcommand: accepted for explicitness; verify is always
    /// check-only (no downloads), so this is currently a no-op.
    check_only: bool,
    /// `verify` subcommand: stream NDJSON progress events on stdout
    /// (`verify_progress` lines, then one `verify_result` line).
    progress: bool,
    max_downloads: usize,
    auto_downloads: bool,
    /// Initial global speed cap in bytes/sec (0 = unlimited). Suppliedness
    /// on `resume` is tracked separately via `supplied` so an explicit 0
    /// can clear a saved cap while a missing flag preserves it.
    speed_limit: u64,
    non_atomic: bool,
    cell_id: u32,
    use_lancache: bool,
    proxy: Option<String>,
    verify: bool,
    filelist: Option<PathBuf>,
    cdn_servers: Vec<String>,
    machine: bool,
    ignore_stdin_eof: bool,
    allow_direct_resume: bool,
    /// Staged intent file for download; on `resume`, an optional restaged
    /// intent; on `ack-finalized`, the intent_id string itself (ack shares
    /// the `-intent` spelling, parsed as a path here and read back lossily
    /// by that command).
    intent_file: Option<PathBuf>,
    expected_intent: Option<String>,
    expected_job: Option<String>,
    remaining_only: bool,
    manifest_only: bool,
    /// Worker job id for `ack-finalized` (`-job`).
    job: Option<String>,
    /// Resume-only manifest input overrides, repeatable `depot=path`.
    /// Only the saved input pathname is replaced; depot/GID/fingerprints
    /// from the saved spec stay authoritative. The override file is read
    /// once and its bytes bound into the request; the engine verifies
    /// their depot/GID identity under the install lease before
    /// persisting the replacement path or doing content work.
    resume_manifests: Vec<String>,
    json: bool,
    branch: Option<String>,
    loginid: Option<String>,
    ugc: Option<String>,
    help: bool,
    version: bool,
    /// Every flag name actually supplied on the command line (canonical
    /// spelling as given, without dashes/`=value`). Lets `resume`
    /// distinguish an explicit override from a parser default and reject
    /// supplied flags the saved spec does not accept as overrides.
    supplied: Vec<String>,
}

fn parse_num<T: std::str::FromStr>(s: &str, flag: &str) -> Result<T, String>
where
    T::Err: std::fmt::Display,
{
    s.parse::<T>()
        .map_err(|e| format!("invalid value for {flag}: '{s}' ({e})"))
}

/// Parse the `--tokens-stdin` payload: one JSON object
/// `{"apps": {"<appid>": <token>}}` where `<appid>` is a decimal u32 string
/// and `<token>` a JSON integer (u64) or decimal string. Unknown top-level
/// keys are ignored; a missing/empty `"apps"` means no supplied tokens.
/// Errors never echo token values.
fn parse_app_tokens(input: &str) -> Result<HashMap<u32, u64>, String> {
    let value: serde_json::Value =
        serde_json::from_str(input).map_err(|e| format!("invalid --tokens-stdin JSON: {e}"))?;
    if !value.is_object() {
        return Err("invalid --tokens-stdin: expected a JSON object".to_owned());
    }
    let Some(apps) = value.get("apps") else {
        return Ok(HashMap::new());
    };
    let Some(apps) = apps.as_object() else {
        return Err("invalid --tokens-stdin: \"apps\" must be a JSON object".to_owned());
    };
    let mut tokens = HashMap::new();
    for (app_id, token) in apps {
        let id: u32 = app_id.parse().map_err(|_| {
            "invalid --tokens-stdin: app ids must be decimal u32 strings".to_owned()
        })?;
        let parsed = match token {
            serde_json::Value::Number(n) => n.as_u64(),
            serde_json::Value::String(s) => s.trim().parse::<u64>().ok(),
            _ => None,
        }
        .ok_or_else(|| {
            format!(
                "invalid --tokens-stdin: token for app {id} must be a non-negative integer or decimal string"
            )
        })?;
        tokens.insert(id, parsed);
    }
    Ok(tokens)
}

/// Read all of stdin (to EOF) as the `--tokens-stdin` JSON payload.
fn read_app_tokens_stdin() -> Result<HashMap<u32, u64>, String> {
    let mut input = String::new();
    std::io::stdin()
        .read_to_string(&mut input)
        .map_err(|e| format!("cannot read --tokens-stdin from stdin: {e}"))?;
    parse_app_tokens(&input)
}

fn parse_cli() -> Result<Cli, String> {
    parse_cli_from(std::env::args().skip(1).collect())
}

/// Parse CLI arguments (without the program name); split from [`parse_cli`]
/// so tests can exercise flag parsing without touching the process env.
fn parse_cli_from(args: Vec<String>) -> Result<Cli, String> {
    let mut cli = Cli {
        dir: PathBuf::from("."),
        max_downloads: 16,
        ..Default::default()
    };
    let mut i = 0usize;
    while i < args.len() {
        let raw = &args[i];
        if is_subcommand(raw) && cli.subcommand.is_empty() && !raw.starts_with('-') {
            cli.subcommand = raw.clone();
            i += 1;
            continue;
        }
        if !raw.starts_with('-') {
            return Err(format!("unexpected argument '{raw}'"));
        }
        let body = raw.trim_start_matches('-');
        let (name, inline_val): (&str, Option<String>) = match body.split_once('=') {
            Some((n, v)) => (n, Some(v.to_owned())),
            None => (body, None),
        };
        cli.supplied.push(name.to_owned());
        // Boolean switches never accept an attached `=value`: silently
        // ignoring it would turn `--allow-direct-resume=false` (or
        // `-validate=false`) into consent/enablement. Reject loudly;
        // omitting the flag is how a boolean stays off.
        const BOOL_FLAGS: &[&str] = &[
            "help",
            "h",
            "version",
            "V",
            "machine",
            "ignore-stdin-eof",
            "allow-direct-resume",
            "remaining-only",
            "recover-incomplete",
            "json",
            "use-lancache",
            "lancache",
            "probe-cdn",
            "auto-downloads",
            "auto-tune",
            "non-atomic",
            "validate",
            "verify-all",
            "verify",
            "manifest-only",
            "manifest_only",
            "no-depotfromapp",
            "tokens-stdin",
            "check-only",
            "progress",
        ];
        if BOOL_FLAGS.contains(&name) {
            if let Some(v) = &inline_val {
                return Err(format!(
                    "flag -{name} does not take a value (got '{v}'); pass -{name} bare to enable it, or omit it entirely to leave it off"
                ));
            }
        }
        let take_value = |i: &mut usize| -> Result<String, String> {
            if let Some(v) = &inline_val {
                Ok(v.clone())
            } else {
                *i += 1;
                args.get(*i)
                    .cloned()
                    .ok_or_else(|| format!("flag -{name} requires a value"))
            }
        };
        match name {
            "help" | "h" => cli.help = true,
            "version" | "V" => cli.version = true,
            "machine" => cli.machine = true,
            "ignore-stdin-eof" => cli.ignore_stdin_eof = true,
            "allow-direct-resume" => cli.allow_direct_resume = true,
            "remaining-only" | "recover-incomplete" => cli.remaining_only = true,
            "intent" | "install-intent" => {
                cli.intent_file = Some(PathBuf::from(take_value(&mut i)?))
            }
            "expected-intent" | "expected-intent-id" => {
                cli.expected_intent = Some(take_value(&mut i)?)
            }
            "expected-job" | "expected-job-id" => cli.expected_job = Some(take_value(&mut i)?),
            "job" => cli.job = Some(take_value(&mut i)?),
            "resume-manifest" => cli.resume_manifests.push(take_value(&mut i)?),
            "json" => cli.json = true,
            "use-lancache" | "lancache" => cli.use_lancache = true,
            "probe-cdn" => {} // scored EWMA pool probes candidates natively
            "auto-downloads" | "auto-tune" => cli.auto_downloads = true,
            "non-atomic" => cli.non_atomic = true,
            "validate" | "verify-all" | "verify" => cli.verify = true,
            // Only imply `list` when no explicit subcommand was given: an
            // explicit `resume` stays authoritative so the resume allowlist
            // in cmd_resume rejects this flag there instead of the parse
            // silently switching the command to `list`.
            "manifest-only" | "manifest_only" => {
                cli.manifest_only = true;
                if cli.subcommand.is_empty() {
                    cli.subcommand = "list".to_owned()
                }
            }
            "no-depotfromapp" => cli.no_depotfromapp = true,
            "tokens-stdin" => cli.tokens_stdin = true,
            "check-only" => cli.check_only = true,
            "progress" => cli.progress = true,
            "old" => cli.old_manifest = Some(PathBuf::from(take_value(&mut i)?)),
            "new" => cli.new_manifest = Some(PathBuf::from(take_value(&mut i)?)),
            "app" => {
                let parsed = parse_app_ids(&take_value(&mut i)?)?;
                cli.app = parsed.first().copied();
                cli.apps.extend(parsed);
            }
            "package" => cli.packages.extend(parse_app_ids(&take_value(&mut i)?)?),
            "pubfile" => cli
                .pubfiles
                .extend(parse_pubfile_ids(&take_value(&mut i)?)?),
            "depot" => {
                let v = take_value(&mut i)?;
                for part in v.split(',') {
                    cli.depots.push(parse_num(part.trim(), "-depot")?);
                }
            }
            "manifest" => {
                let v = take_value(&mut i)?;
                for part in v.split(',') {
                    cli.manifests.push(parse_num(part.trim(), "-manifest")?);
                }
            }
            "manifestfile" => cli.manifestfiles.push(PathBuf::from(take_value(&mut i)?)),
            "depotkeys" => cli.depotkeys_file = Some(PathBuf::from(take_value(&mut i)?)),
            "depotkey" => cli.depotkey_single = Some(take_value(&mut i)?),
            "dir" => {
                cli.dir = PathBuf::from(take_value(&mut i)?);
                cli.dir_set = true;
            }
            "out" => cli.out = Some(PathBuf::from(take_value(&mut i)?)),
            "max-downloads" => {
                cli.max_downloads = parse_num(&take_value(&mut i)?, "-max-downloads")?
            }
            "speed-limit" => cli.speed_limit = parse_num(&take_value(&mut i)?, "-speed-limit")?,
            "cellid" => cli.cell_id = parse_num(&take_value(&mut i)?, "-cellid")?,
            "proxy" => cli.proxy = Some(take_value(&mut i)?),
            "filelist" => cli.filelist = Some(PathBuf::from(take_value(&mut i)?)),
            "cdn-server" => cli.cdn_servers.push(take_value(&mut i)?),
            "ugc" => cli.ugc = Some(take_value(&mut i)?),
            "branch" => cli.branch = Some(take_value(&mut i)?),
            "loginid" => cli.loginid = Some(take_value(&mut i)?),
            other => return Err(format!("unknown flag -{other} (see --help)")),
        }
        i += 1;
    }
    if cli.subcommand.is_empty() {
        cli.subcommand = "download".to_owned();
    }
    Ok(cli)
}

fn is_subcommand(s: &str) -> bool {
    matches!(
        s,
        "download"
            | "list"
            | "servers"
            | "pics"
            | "pics-worker"
            | "workshop-info"
            | "manifest"
            | "diff"
            | "plan"
            | "verify"
            | "resume"
            | "incomplete"
            | "ack-finalized"
    )
}

fn parse_keys_file(path: &std::path::Path) -> Result<HashMap<u32, String>, String> {
    let text = std::fs::read_to_string(path)
        .map_err(|e| format!("cannot read depotkeys {}: {e}", path.display()))?;
    let mut map = HashMap::new();
    for line in text.lines() {
        let line = line.trim();
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        let parts: Vec<&str> = line
            .split(|c: char| c == ';' || c == ',' || c.is_whitespace())
            .filter(|s| !s.is_empty())
            .collect();
        if parts.len() >= 2 {
            if let Ok(id) = parts[0].parse::<u32>() {
                map.insert(id, parts[1].to_owned());
            }
        }
    }
    Ok(map)
}

fn gid_from_manifest_name(path: &std::path::Path) -> Option<u64> {
    let stem = path.file_stem()?.to_str()?;
    let (_, gid) = stem.split_once('_')?;
    gid.parse().ok()
}

/// GID from the manifest's own metadata section (workshop manifests and
/// arbitrarily-named files don't follow `<depot>_<gid>.manifest`).
fn gid_from_manifest_metadata(path: &std::path::Path) -> Option<u64> {
    let bytes = std::fs::read(path).ok()?;
    omega_factor::manifest::DepotManifest::parse(&bytes)
        .ok()
        .and_then(|m| m.manifest_id.map(|id| id.0))
}

fn build_specs(cli: &Cli) -> Result<Vec<DepotSpec>, String> {
    build_specs_inner(cli, true)
}

/// Read-only inspection (`plan`/`verify`) spec resolution: identical to
/// `build_specs` except depot keys are optional (`key_hex` stays empty
/// when no key source supplies one; encrypted manifests then error at
/// load time in the inspect layer, naming the depot).
fn build_inspect_specs(cli: &Cli) -> Result<Vec<DepotSpec>, String> {
    build_specs_inner(cli, false)
}

fn build_specs_inner(cli: &Cli, require_keys: bool) -> Result<Vec<DepotSpec>, String> {
    // Workshop input spec (mirrors ASSella's DownloadWorkshopTask -> DDM
    // `-ugc` invocation): the provider resolves consumer app + hcontent
    // GID + manifest file + depot key for depot == consumer app, and
    // passes them via -app/-manifestfile/-depotkeys. `-ugc <id>` therefore
    // only implies "depot defaults to -app" here; no UGC resolution is
    // done by omega itself.
    let depots: Vec<u32> = if cli.depots.is_empty() {
        match (cli.ugc.is_some(), cli.app) {
            (true, Some(app)) => vec![app],
            _ => return Err("at least one -depot is required (or -ugc with -app)".to_owned()),
        }
    } else {
        cli.depots.clone()
    };
    if cli.manifestfiles.is_empty() {
        return Err("at least one -manifestfile is required".to_owned());
    }
    let mut keys = HashMap::new();
    if let Some(path) = &cli.depotkeys_file {
        keys = parse_keys_file(path)?;
    }

    // Resolve manifest file per depot.
    let mut files: Vec<PathBuf> = Vec::new();
    if cli.manifestfiles.len() == 1 && cli.manifestfiles[0].is_dir() {
        let dir = &cli.manifestfiles[0];
        for (idx, depot) in depots.iter().enumerate() {
            let gid = cli.manifests.get(idx).copied();
            let found = gid
                .map(|g| dir.join(format!("{depot}_{g}.manifest")))
                .filter(|p| p.exists())
                .or_else(|| {
                    // Fall back to the unique <depot>_*.manifest in the dir.
                    let mut hits: Vec<PathBuf> = std::fs::read_dir(dir)
                        .ok()?
                        .filter_map(|e| e.ok().map(|e| e.path()))
                        .filter(|p| {
                            p.file_name()
                                .and_then(|n| n.to_str())
                                .map(|n| {
                                    n.starts_with(&format!("{depot}_")) && n.ends_with(".manifest")
                                })
                                .unwrap_or(false)
                        })
                        .collect();
                    hits.sort();
                    hits.pop()
                });
            match found {
                Some(p) => files.push(p),
                None => {
                    return Err(format!(
                        "no manifest for depot {depot} in {} (pass -manifest <gid> or a <depot>_<gid>.manifest file)",
                        dir.display()
                    ))
                }
            }
        }
    } else if cli.manifestfiles.len() == depots.len() {
        files = cli.manifestfiles.clone();
    } else {
        return Err(format!(
            "-manifestfile count ({}) must match -depot count ({}) or be a directory",
            cli.manifestfiles.len(),
            depots.len()
        ));
    }

    if !cli.manifests.is_empty() && cli.manifests.len() != depots.len() {
        return Err(format!(
            "-manifest count ({}) must match -depot count ({}) (pass 0 to infer from filename/metadata)",
            cli.manifests.len(),
            depots.len()
        ));
    }

    let mut specs = Vec::new();
    for (idx, depot) in depots.iter().enumerate() {
        let gid = cli
            .manifests
            .get(idx)
            .copied()
            .filter(|&g| g != 0)
            .or_else(|| gid_from_manifest_name(&files[idx]))
            .or_else(|| gid_from_manifest_metadata(&files[idx]));
        let gid = gid.ok_or_else(|| {
            format!("cannot determine manifest GID for depot {depot} (pass -manifest)")
        })?;
        let key = keys
            .get(depot)
            .cloned()
            .or_else(|| cli.depotkey_single.clone());
        let key = match key {
            Some(key) => key,
            None if require_keys => {
                return Err(format!(
                    "no depot key for depot {depot} (use -depotkeys file or -depotkey)"
                ));
            }
            None => String::new(),
        };
        specs.push(DepotSpec {
            depot_id: *depot,
            manifest_id: gid,
            manifest_path: files[idx].clone(),
            key_hex: key,
        });
    }
    Ok(specs)
}

fn warn_unsupported(cli: &Cli) {
    if cli.branch.is_some() {
        eprintln!(
            "warning: -branch is not resolved by omega_factor's tokenless core; \
             pass the branch's manifest via -manifest/-manifestfile"
        );
    }
    if cli.loginid.is_some() {
        eprintln!(
            "warning: -loginid ignored (no CM session in tokenless mode; \
             a session layer would use it for login isolation)"
        );
    }
}

async fn cmd_servers(cli: &Cli) -> ExitCode {
    let client = match omega_factor::fetcher::build_client(cli.proxy.as_deref()) {
        Ok(c) => c,
        Err(e) => {
            eprintln!("error: {e}");
            return ExitCode::from(1);
        }
    };
    match omega_factor::cdn::fetch_directory(&client, cli.cell_id).await {
        Ok(servers) => {
            println!(
                "{}",
                serde_json::to_string_pretty(&servers).unwrap_or_else(|_| "[]".into())
            );
            ExitCode::SUCCESS
        }
        Err(e) => {
            eprintln!("error: {e}");
            ExitCode::from(1)
        }
    }
}

async fn cmd_list(cli: &Cli) -> ExitCode {
    let specs = match build_specs(cli) {
        Ok(s) => s,
        Err(e) => {
            eprintln!("error: {e}");
            return ExitCode::from(1);
        }
    };
    let mut all = Vec::new();
    for spec in &specs {
        match list_manifest(&spec.manifest_path, &spec.key_hex).await {
            Ok(files) => {
                if cli.json || cli.machine {
                    all.extend(files);
                } else {
                    if let Err(e) = std::fs::create_dir_all(&cli.dir) {
                        eprintln!("error creating {}: {e}", cli.dir.display());
                        return ExitCode::from(1);
                    }
                    let out = cli.dir.join(format!(
                        "manifest_{}_{}.txt",
                        spec.depot_id, spec.manifest_id
                    ));
                    let mut text = String::from("Size Chunks File SHA Flags Name\n");
                    let zero_sha = "0000000000000000000000000000000000000000";
                    for f in &files {
                        let sha = f.sha1.as_deref().unwrap_or(zero_sha);
                        text.push_str(&format!(
                            "{} {} {} {} {}\n",
                            f.size, f.chunks, sha, f.flags, f.filename
                        ));
                    }
                    match std::fs::write(&out, text) {
                        Ok(()) => eprintln!(
                            "depot {}: {} files -> {}",
                            spec.depot_id,
                            files.len(),
                            out.display()
                        ),
                        Err(e) => {
                            eprintln!("error writing {}: {e}", out.display());
                            return ExitCode::from(1);
                        }
                    }
                }
            }
            Err(e) => {
                eprintln!("error: depot {}: {e}", spec.depot_id);
                return ExitCode::from(1);
            }
        }
    }
    if cli.json || cli.machine {
        println!(
            "{}",
            serde_json::to_string_pretty(&all).unwrap_or_else(|_| "[]".into())
        );
    }
    ExitCode::SUCCESS
}

/// Cancellation token for read-only CM fetches (`pics`, `workshop-info`).
/// In `--machine` mode a stdin thread watches for `{"cmd":"cancel"}` (always
/// cancels) and EOF (cancels unless `--ignore-stdin-eof`); without `--machine`
/// the token is never cancelled and the fetch runs to completion.
fn machine_cancel_token(cli: &Cli) -> CancellationToken {
    if cli.machine {
        let token = CancellationToken::new();
        let stdin_token = token.clone();
        let ignore_eof = cli.ignore_stdin_eof;
        std::thread::spawn(move || {
            let stdin = std::io::stdin();
            for line in stdin.lock().lines() {
                let Ok(line) = line else { break };
                let value: serde_json::Value = match serde_json::from_str(line.trim()) {
                    Ok(v) => v,
                    Err(_) => continue,
                };
                if value.get("cmd").and_then(|v| v.as_str()) == Some("cancel") {
                    stdin_token.cancel();
                }
            }
            // EOF / read error: the embedding app went away; cancel cleanly
            // (unless --ignore-stdin-eof keeps explicit commands authoritative).
            if !ignore_eof {
                stdin_token.cancel();
            }
        });
        token
    } else {
        CancellationToken::new()
    }
}

async fn cmd_pics(cli: &Cli) -> ExitCode {
    if cli.apps.is_empty() && cli.packages.is_empty() {
        eprintln!(
            "error: pics requires -app <id> or -package <id> (comma-separated ids allowed)"
        );
        return ExitCode::from(1);
    }
    let login_id = match &cli.loginid {
        Some(s) => match s.parse::<u32>() {
            Ok(v) => Some(v),
            Err(e) => {
                eprintln!("error: invalid value for -loginid: '{s}' ({e})");
                return ExitCode::from(1);
            }
        },
        None => None,
    };
    // --tokens-stdin consumes stdin, so the --machine cancel watcher (which
    // reads stdin lines and cancels on EOF) must not be spawned for this
    // invocation; read the tokens before building PicsOptions/network work.
    let (cancel, app_tokens) = if cli.tokens_stdin {
        match read_app_tokens_stdin() {
            Ok(tokens) => (CancellationToken::new(), tokens),
            Err(e) => {
                eprintln!("error: {e}");
                return ExitCode::from(1);
            }
        }
    } else {
        (machine_cancel_token(cli), HashMap::new())
    };
    let opts = PicsOptions {
        proxy: cli.proxy.clone(),
        cell_id: cli.cell_id,
        login_id,
        follow_depotfromapp: !cli.no_depotfromapp,
        cancel,
    };
    match fetch_pics_request(&cli.apps, &cli.packages, &app_tokens, &opts).await {
        Ok(v) => {
            println!("{}", serde_json::to_string(&v).unwrap());
            ExitCode::SUCCESS
        }
        Err(e) => {
            eprintln!("error: {e}");
            ExitCode::from(1)
        }
    }
}

#[derive(serde::Deserialize)]
struct PicsWorkerRequest {
    #[serde(default)]
    id: Option<u64>,
    #[serde(default)]
    app_ids: Vec<u32>,
    #[serde(default)]
    package_ids: Vec<u32>,
    #[serde(default)]
    app_tokens: HashMap<u32, u64>,
    #[serde(default = "default_follow_depotfromapp")]
    follow_depotfromapp: bool,
}

fn default_follow_depotfromapp() -> bool {
    true
}

fn parse_pics_worker_request(line: &str) -> Result<PicsWorkerRequest, String> {
    serde_json::from_str(line).map_err(|e| format!("invalid pics-worker request: {e}"))
}

/// Persistent PICS worker: one anonymous CM session serves sequential NDJSON
/// requests from stdin until EOF, idle timeout, or parent cancellation.
async fn cmd_pics_worker(cli: &Cli) -> ExitCode {
    use std::io::Write;
    use tokio::io::AsyncBufReadExt;

    let login_id = match &cli.loginid {
        Some(s) => match s.parse::<u32>() {
            Ok(v) => Some(v),
            Err(e) => {
                eprintln!("error: invalid value for -loginid: '{s}' ({e})");
                return ExitCode::from(1);
            }
        },
        None => None,
    };
    let (tx, mut rx) = tokio::sync::mpsc::channel::<String>(8);
    let cancel = CancellationToken::new();
    let reader_cancel = cancel.clone();
    tokio::spawn(async move {
        let mut lines = tokio::io::BufReader::new(tokio::io::stdin()).lines();
        loop {
            match lines.next_line().await {
                Ok(Some(line)) => {
                    if tx.send(line).await.is_err() {
                        break;
                    }
                }
                _ => {
                    reader_cancel.cancel();
                    break;
                }
            }
        }
    });
    let mut session = AnonymousCmSession::new(cli.cell_id, login_id);
    session.with_proxy(cli.proxy.clone());
    session.with_cancel(cancel.clone());
    let mut out = std::io::stdout().lock();
    loop {
        let line = match tokio::time::timeout(Duration::from_secs(300), rx.recv()).await {
            Ok(Some(line)) => line,
            Ok(None) => break,
            Err(_) => break,
        };
        if line.trim().is_empty() {
            continue;
        }
        let request = match parse_pics_worker_request(line.trim()) {
            Ok(request) => request,
            Err(error) => {
                let response = serde_json::json!({
                    "id": null,
                    "ok": false,
                    "error": error,
                });
                if writeln!(out, "{response}").is_err() || out.flush().is_err() {
                    break;
                }
                continue;
            }
        };
        let id = request.id;
        let result = fetch_pics_with_session(
            &session,
            &request.app_ids,
            &request.package_ids,
            &request.app_tokens,
            request.follow_depotfromapp,
        )
        .await;
        let response = match result {
            Ok(value) => serde_json::json!({"id": id, "ok": true, "result": value}),
            Err(error) => serde_json::json!({"id": id, "ok": false, "error": error}),
        };
        if writeln!(out, "{response}").is_err() || out.flush().is_err() {
            break;
        }
        if cancel.is_cancelled() {
            break;
        }
    }
    ExitCode::SUCCESS
}

async fn cmd_workshop_info(cli: &Cli) -> ExitCode {
    if cli.pubfiles.is_empty() {
        eprintln!("error: workshop-info requires -pubfile <id> (comma-separated ids allowed)");
        return ExitCode::from(1);
    }
    let login_id = match &cli.loginid {
        Some(s) => match s.parse::<u32>() {
            Ok(v) => Some(v),
            Err(e) => {
                eprintln!("error: invalid value for -loginid: '{s}' ({e})");
                return ExitCode::from(1);
            }
        },
        None => None,
    };
    let opts = WorkshopOptions {
        proxy: cli.proxy.clone(),
        cell_id: cli.cell_id,
        login_id,
        cancel: machine_cancel_token(cli),
    };
    match fetch_workshop_info(&cli.pubfiles, &opts).await {
        Ok(v) => {
            println!("{}", serde_json::to_string(&v).unwrap());
            ExitCode::SUCCESS
        }
        Err(e) => {
            eprintln!("error: {e}");
            ExitCode::from(1)
        }
    }
}

/// `-use-lancache` probes local DNS for `lancache.steamcontent.com`; combined
/// with `-proxy` that probe would bypass the proxy (and leak the lookup), so
/// the combination is rejected before any network activity.
fn lancache_proxy_conflict(use_lancache: bool, proxy: &Option<String>) -> bool {
    use_lancache && proxy.is_some()
}

async fn cmd_manifest(cli: &Cli) -> ExitCode {
    if lancache_proxy_conflict(cli.use_lancache, &cli.proxy) {
        eprintln!(
            "error: cannot use -use-lancache together with -proxy (local DNS probe would bypass proxy)"
        );
        return ExitCode::from(1);
    }
    let Some(app_id) = cli.app else {
        eprintln!("error: manifest requires -app <id>");
        return ExitCode::from(1);
    };
    if cli.depots.is_empty() || cli.manifests.len() != cli.depots.len() {
        eprintln!(
            "error: manifest requires exactly one -manifest <gid> per -depot ({} depots, {} manifests)",
            cli.depots.len(),
            cli.manifests.len()
        );
        return ExitCode::from(1);
    }
    let mut keys: HashMap<u32, String> = HashMap::new();
    if let Some(path) = &cli.depotkeys_file {
        match parse_keys_file(path) {
            Ok(m) => keys = m,
            Err(e) => {
                eprintln!("error: {e}");
                return ExitCode::from(1);
            }
        }
    } else if let Some(hex) = &cli.depotkey_single {
        if cli.depots.len() != 1 {
            eprintln!("error: -depotkey requires exactly one -depot target");
            return ExitCode::from(1);
        }
        keys.insert(cli.depots[0], hex.clone());
    }
    let login_id = match &cli.loginid {
        Some(s) => match s.parse::<u32>() {
            Ok(v) => Some(v),
            Err(e) => {
                eprintln!("error: invalid value for -loginid: '{s}' ({e})");
                return ExitCode::from(1);
            }
        },
        None => None,
    };
    let targets: Vec<(u32, u64)> = cli
        .depots
        .iter()
        .copied()
        .zip(cli.manifests.iter().copied())
        .collect();
    let dest = if let Some(out) = &cli.out {
        if targets.len() > 1 || out.is_dir() {
            ManifestDest::Directory(out.clone())
        } else {
            ManifestDest::SingleFile(out.clone())
        }
    } else {
        ManifestDest::Directory(cli.dir.clone())
    };
    let opts = ManifestFetchOptions {
        proxy: cli.proxy.clone(),
        cell_id: cli.cell_id,
        login_id,
        branch: cli.branch.clone(),
        use_lancache: cli.use_lancache,
        cdn_servers: cli.cdn_servers.clone(),
        cancel: machine_cancel_token(cli),
    };
    match fetch_manifests(app_id, &targets, &opts, &dest, &keys).await {
        Ok(v) => {
            println!("{}", serde_json::to_string(&v).unwrap());
            ExitCode::SUCCESS
        }
        Err(e) => {
            eprintln!("error: {e}");
            ExitCode::from(1)
        }
    }
}

/// Optional `-filelist` filter for read-only inspection commands, mirroring
/// the engine's line handling (trim; skip empty/`#` lines).
fn inspect_filter(cli: &Cli) -> Result<Option<FileFilter>, String> {
    match &cli.filelist {
        None => Ok(None),
        Some(path) => {
            let text = std::fs::read_to_string(path)
                .map_err(|e| format!("cannot read filelist {}: {e}", path.display()))?;
            let lines: Vec<String> = text
                .lines()
                .map(|l| l.trim().to_owned())
                .filter(|l| !l.is_empty() && !l.starts_with('#'))
                .collect();
            FileFilter::from_filelist(&lines)
                .map(Some)
                .map_err(|e| format!("invalid filelist: {e}"))
        }
    }
}

fn load_inspect_keys(cli: &Cli) -> Result<HashMap<u32, String>, String> {
    match &cli.depotkeys_file {
        Some(path) => parse_keys_file(path),
        None => Ok(HashMap::new()),
    }
}

fn diff_side_key(
    cli: &Cli,
    keys: &HashMap<u32, String>,
    bytes: &[u8],
) -> Result<Option<omega_factor::types::DepotKey>, String> {
    let depot_id = omega_factor::manifest::DepotManifest::parse(bytes)
        .ok()
        .and_then(|m| m.depot_id.map(|d| d.0));
    let hex = depot_id
        .and_then(|id| keys.get(&id).cloned())
        .or_else(|| cli.depotkey_single.clone());
    match hex {
        Some(hex) => omega_factor::parse_depot_key(&hex)
            .map(Some)
            .map_err(|e| e.to_string()),
        None => Ok(None),
    }
}

async fn cmd_diff(cli: &Cli) -> ExitCode {
    let (Some(old_path), Some(new_path)) = (&cli.old_manifest, &cli.new_manifest) else {
        eprintln!("error: diff requires -old <file> -new <file>");
        return ExitCode::from(1);
    };
    let old_bytes = match std::fs::read(old_path) {
        Ok(b) => b,
        Err(e) => {
            eprintln!("error: cannot read {}: {e}", old_path.display());
            return ExitCode::from(1);
        }
    };
    let new_bytes = match std::fs::read(new_path) {
        Ok(b) => b,
        Err(e) => {
            eprintln!("error: cannot read {}: {e}", new_path.display());
            return ExitCode::from(1);
        }
    };
    let keys = match load_inspect_keys(cli) {
        Ok(k) => k,
        Err(e) => {
            eprintln!("error: {e}");
            return ExitCode::from(1);
        }
    };
    let old_key = match diff_side_key(cli, &keys, &old_bytes) {
        Ok(k) => k,
        Err(e) => {
            eprintln!("error: {e}");
            return ExitCode::from(1);
        }
    };
    let new_key = match diff_side_key(cli, &keys, &new_bytes) {
        Ok(k) => k,
        Err(e) => {
            eprintln!("error: {e}");
            return ExitCode::from(1);
        }
    };
    let filter = match inspect_filter(cli) {
        Ok(f) => f,
        Err(e) => {
            eprintln!("error: {e}");
            return ExitCode::from(1);
        }
    };
    match diff_manifests(
        &old_bytes,
        old_key.as_ref(),
        &new_bytes,
        new_key.as_ref(),
        filter.as_ref(),
    ) {
        Ok(report) => {
            println!("{}", serde_json::to_string(&report).unwrap());
            ExitCode::SUCCESS
        }
        Err(e) => {
            eprintln!("error: {e}");
            ExitCode::from(1)
        }
    }
}

async fn cmd_plan(cli: &Cli) -> ExitCode {
    let specs = match build_inspect_specs(cli) {
        Ok(s) => s,
        Err(e) => {
            eprintln!("error: {e}");
            return ExitCode::from(1);
        }
    };
    let filter = match inspect_filter(cli) {
        Ok(f) => f,
        Err(e) => {
            eprintln!("error: {e}");
            return ExitCode::from(1);
        }
    };
    match plan_install(
        &cli.dir,
        &specs,
        filter.as_ref(),
        cli.verify,
        machine_cancel_token(cli),
    )
    .await
    {
        Ok(report) => {
            println!("{}", serde_json::to_string(&report).unwrap());
            ExitCode::SUCCESS
        }
        Err(e) => {
            eprintln!("error: {e}");
            ExitCode::from(1)
        }
    }
}

/// NDJSON line shapes for `verify --progress`.
#[derive(serde::Serialize)]
struct VerifyProgressEvent<'a> {
    event: &'static str,
    #[serde(flatten)]
    progress: &'a VerifyProgress,
}

#[derive(serde::Serialize)]
struct VerifyResultEvent<'a> {
    event: &'static str,
    report: &'a VerifyReport,
}

/// Print one NDJSON object and flush immediately: --progress consumers read
/// stdout line by line, so a buffered line would look like a stalled verify.
fn write_json_line<T: serde::Serialize>(value: &T) {
    println!(
        "{}",
        serde_json::to_string(value).unwrap_or_else(|_| "{}".to_owned())
    );
    let _ = std::io::Write::flush(&mut std::io::stdout());
}

async fn cmd_verify(cli: &Cli) -> ExitCode {
    // Verify is always check-only (hashes and reports; never downloads or
    // writes), so `--check-only` is accepted as a no-op and `-validate`
    // is ignored — hashing is unconditional here.
    let _ = cli.check_only;
    let specs = match build_inspect_specs(cli) {
        Ok(s) => s,
        Err(e) => {
            eprintln!("error: {e}");
            return ExitCode::from(1);
        }
    };
    let filter = match inspect_filter(cli) {
        Ok(f) => f,
        Err(e) => {
            eprintln!("error: {e}");
            return ExitCode::from(1);
        }
    };
    let cancel = machine_cancel_token(cli);
    if cli.progress {
        let progress = |p: VerifyProgress| {
            write_json_line(&VerifyProgressEvent {
                event: "verify_progress",
                progress: &p,
            });
        };
        let progress_cb: &(dyn Fn(VerifyProgress) + Send + Sync) = &progress;
        return match verify_install_with_progress(
            &cli.dir,
            &specs,
            filter.as_ref(),
            cancel,
            Some(progress_cb),
        )
        .await
        {
            Ok(report) => {
                write_json_line(&VerifyResultEvent {
                    event: "verify_result",
                    report: &report,
                });
                ExitCode::SUCCESS
            }
            Err(e) => {
                eprintln!("error: {e}");
                ExitCode::from(1)
            }
        };
    }
    match verify_install(&cli.dir, &specs, filter.as_ref(), cancel).await {
        Ok(report) => {
            println!("{}", serde_json::to_string(&report).unwrap());
            ExitCode::SUCCESS
        }
        Err(e) => {
            eprintln!("error: {e}");
            ExitCode::from(1)
        }
    }
}

fn spawn_stdin_commands(control: Arc<Control>, ignore_eof: bool) {
    std::thread::spawn(move || {
        let stdin = std::io::stdin();
        for line in stdin.lock().lines() {
            let Ok(line) = line else { break };
            let line = line.trim();
            if line.is_empty() {
                continue;
            }
            let value: serde_json::Value = match serde_json::from_str(line) {
                Ok(v) => v,
                Err(_) => continue,
            };
            let cmd = value.get("cmd").and_then(|v| v.as_str()).unwrap_or("");
            let num = value.get("value").and_then(|v| v.as_u64());
            match cmd {
                "pause" => control.set_paused(true),
                "resume" => control.set_paused(false),
                "cancel" => control.cancel(),
                "set_concurrency" => {
                    if let Some(n) = num {
                        control.set_limit(n as usize);
                    }
                }
                "set_speed_limit" => {
                    if let Some(n) = num {
                        control.set_speed_limit(n);
                    }
                }
                _ => {}
            }
        }
        if !ignore_eof {
            // EOF / read error: the embedding app went away (or closed the
            // pipe). Cancel cleanly so staging + journal stay resumable
            // instead of orphaning a still-running worker.
            control.cancel();
            eprintln!("omega_factor: stdin closed; cancelling job (staging preserved for resume)");
        }
    });
}

async fn cmd_download(cli: Cli) -> ExitCode {
    warn_unsupported(&cli);
    if cli.non_atomic {
        eprintln!("error: {NON_ATOMIC_REJECTED}");
        return ExitCode::from(1);
    }
    let app_id = match cli.app {
        Some(a) => a,
        None => {
            eprintln!("error: -app <id> is required for download");
            return ExitCode::from(1);
        }
    };
    let specs = match build_specs(&cli) {
        Ok(s) => s,
        Err(e) => {
            eprintln!("error: {e}");
            return ExitCode::from(1);
        }
    };

    let servers = if !cli.cdn_servers.is_empty() {
        let mut list = Vec::new();
        for raw in &cli.cdn_servers {
            match Server::parse_explicit(raw) {
                Ok(s) => list.push(s),
                Err(e) => {
                    eprintln!("error: {e}");
                    return ExitCode::from(1);
                }
            }
        }
        ServerSource::Explicit(list)
    } else if cli.use_lancache && cli.proxy.is_some() {
        eprintln!("warning: -use-lancache ignored because -proxy is set (prevents local DNS leak)");
        ServerSource::Directory {
            cell_id: cli.cell_id,
        }
    } else if cli.use_lancache {
        ServerSource::Lancache
    } else {
        ServerSource::Directory {
            cell_id: cli.cell_id,
        }
    };

    let mut req = JobRequest::new(app_id, cli.dir.clone());
    req.depots = specs;
    req.max_concurrency = cli.max_downloads;
    req.auto_concurrency = if cli.auto_downloads {
        Some(auto_concurrency_range(cli.max_downloads))
    } else {
        None
    };
    req.speed_limit_bps = Some(cli.speed_limit);
    req.verify = cli.verify;
    req.non_atomic = cli.non_atomic;
    req.filelist = cli.filelist.clone();
    req.servers = servers;
    req.fallback_cell_id = cli.cell_id;
    req.proxy = cli.proxy.clone();
    // Explicit per-attempt consent (prep-fallback under a sticky intent):
    // the saved requirement stays sticky in the spec; consent only lets
    // this attempt run direct.
    req.allow_direct_resume = cli.allow_direct_resume;
    // Staged whole-installation intent (outside the install): validated
    // strictly here, then bound under the install lease by run_job before
    // any content work. A malformed/smuggled intent fails the launch
    // before the install is touched.
    if let Some(path) = &cli.intent_file {
        match omega_factor::load_staged_intent_file(path) {
            Ok(intent) => req.install_intent = Some(intent),
            Err(e) => {
                eprintln!("error: {e}");
                return ExitCode::from(1);
            }
        }
    }

    execute_job(req, cli.machine, cli.ignore_stdin_eof).await
}

/// AIMD range for `-auto-downloads`: the worker's own smart default is
/// range (2, 16) starting from the `-max-downloads` value (default 16)
/// when the caller supplies no external cap. The ceiling is honored
/// exactly, including the cap=1 boundary: max 1 yields range (1, 1),
/// never a silently widened (2, 2).
fn auto_concurrency_range(max_downloads: usize) -> (usize, usize) {
    let max_n = max_downloads.max(1);
    (2.min(max_n), max_n)
}

/// Resume provenance for `-speed-limit`: `Some(v)` only when the flag
/// was explicitly supplied (an explicit 0 clears the saved cap to
/// unlimited); `None` when the flag is missing, meaning the saved
/// request value restored from the spec stands untouched.
fn resume_speed_limit_override(cli: &Cli) -> Option<u64> {
    if cli.supplied.iter().any(|f| f == "speed-limit") {
        Some(cli.speed_limit)
    } else {
        None
    }
}

async fn execute_job(req: JobRequest, machine: bool, ignore_stdin_eof: bool) -> ExitCode {
    // The initial cap is initialized exactly once HERE — on an
    // initialized Control — BEFORE the stdin command thread spawns and
    // before run_job touches the network. The engine therefore treats
    // the Control as authoritative and never reapplies the request cap
    // over it: a set_speed_limit queued on stdin from the very start
    // (including 0) is the effective cap persisted/reported, never
    // reset by engine startup.
    let control =
        Control::new_with_speed_limit(req.max_concurrency, req.speed_limit_bps.unwrap_or(0));
    if machine {
        spawn_stdin_commands(control.clone(), ignore_stdin_eof);
    }

    let (tx, mut rx) = tokio::sync::mpsc::channel::<OmegaEvent>(4096);
    let printer = tokio::spawn(async move {
        let mut last_pct: HashMap<u32, i64> = HashMap::new();
        while let Some(ev) = rx.recv().await {
            if machine {
                if let Ok(line) = serde_json::to_string(&ev) {
                    println!("{line}");
                }
            } else {
                match &ev {
                    OmegaEvent::JobStarted { depots, .. } => {
                        eprintln!("omega_factor: job started ({depots} depots)");
                    }
                    OmegaEvent::Progress {
                        depot_id,
                        completed_bytes,
                        total_bytes,
                        ..
                    } => {
                        if *total_bytes > 0 {
                            let pct =
                                ((*completed_bytes as f64 / *total_bytes as f64) * 100.0) as i64;
                            let last = last_pct.get(depot_id).copied().unwrap_or(-1);
                            if pct >= last + 5 || (pct == 100 && last != 100) {
                                last_pct.insert(*depot_id, pct);
                                eprintln!(
                                    "depot {depot_id}: {pct}% ({completed_bytes}/{total_bytes} bytes)"
                                );
                            }
                        }
                    }
                    OmegaEvent::ChunkFailed { depot_id, message } => {
                        eprintln!("depot {depot_id}: chunk failed: {message}");
                    }
                    OmegaEvent::DepotFinished {
                        depot_id,
                        files_completed,
                        bytes_downloaded,
                        ..
                    } => {
                        eprintln!(
                            "depot {depot_id}: done ({files_completed} files, {bytes_downloaded} bytes downloaded)"
                        );
                    }
                    OmegaEvent::DepotFailed { depot_id, message } => {
                        eprintln!("depot {depot_id}: FAILED: {message}");
                    }
                    _ => {}
                }
            }
        }
    });

    let result = run_job(req, control.clone(), tx.clone()).await;
    drop(tx);
    let _ = printer.await;

    match result {
        Ok(report) => {
            if machine {
                eprintln!(
                    "omega_factor: success={} wire_bytes={} chunks={} retries={}",
                    report.success(),
                    report.wire_bytes,
                    report.chunks_fetched,
                    report.retries
                );
            } else {
                println!(
                    "omega_factor: {} (wire {} bytes, {} chunks fetched, {} retries)",
                    if report.success() {
                        "download complete"
                    } else {
                        "completed with depot failures"
                    },
                    report.wire_bytes,
                    report.chunks_fetched,
                    report.retries
                );
            }
            if report.has_failures() {
                ExitCode::from(2)
            } else {
                ExitCode::SUCCESS
            }
        }
        Err(e) => {
            eprintln!("error: {e}");
            ExitCode::from(1)
        }
    }
}

async fn cmd_incomplete(cli: &Cli) -> ExitCode {
    let jobs = omega_factor::find_incomplete_jobs(&cli.dir);
    println!(
        "{}",
        serde_json::to_string_pretty(&jobs).unwrap_or_else(|_| "[]".into())
    );
    ExitCode::SUCCESS
}

/// Flags `resume` accepts as overrides of the saved request. Everything
/// else the download parser knows must come from the saved spec: supplying
/// it on `resume` is an error, never silently ignored (and a parser default
/// must never overwrite a saved setting). `-validate` is the one boolean
/// override: it is OR-ed onto the saved request in [`cmd_resume`].
fn unsupported_resume_flags(cli: &Cli) -> Vec<String> {
    const ALLOWED: &[&str] = &[
        "dir",
        "depotkeys",
        "depotkey",
        "proxy",
        "cdn-server",
        "machine",
        "ignore-stdin-eof",
        "allow-direct-resume",
        "speed-limit",
        "validate",
        "verify-all",
        "verify",
        "intent",
        "install-intent",
        "expected-intent",
        "expected-intent-id",
        "expected-job",
        "expected-job-id",
        "remaining-only",
        "recover-incomplete",
        "resume-manifest",
        "help",
        "h",
        "version",
        "V",
    ];
    let mut unsupported: Vec<String> = Vec::new();
    for flag in &cli.supplied {
        if !ALLOWED.contains(&flag.as_str()) && !unsupported.contains(flag) {
            unsupported.push(flag.clone());
        }
    }
    unsupported
}

async fn cmd_resume(cli: Cli) -> ExitCode {
    let unsupported = unsupported_resume_flags(&cli);
    if !unsupported.is_empty() {
        let list = unsupported
            .iter()
            .map(|f| format!("-{f}"))
            .collect::<Vec<_>>()
            .join(", ");
        if cli.non_atomic {
            eprintln!(
                "error: unsupported resume flag(s): {list} - {NON_ATOMIC_REJECTED}; retry the resume without -non-atomic so it runs atomically (a saved non-atomic spec must be restarted as a new atomic job)"
            );
        } else {
            eprintln!(
                "error: unsupported resume flag(s): {list} - resume accepts only -dir, -depotkeys/-depotkey, -proxy, -cdn-server, -validate, -speed-limit, -intent, -expected-intent, -expected-job, -remaining-only, --resume-manifest, --machine, --ignore-stdin-eof and --allow-direct-resume; all other settings come from the saved job spec (start a new job to change them)"
            );
        }
        return ExitCode::from(1);
    }
    let spec = match omega_factor::load_job_spec(&cli.dir) {
        Ok(s) => s,
        Err(e) => {
            eprintln!("error: {e}");
            return ExitCode::from(1);
        }
    };
    // Snapshot binding: this resume is ALWAYS bound to the job/intent
    // loaded here, even when the caller omitted -expected-job/
    // -expected-intent. The binding is carried into the request (below)
    // and re-checked authoritatively under the install lease in run_job,
    // so if another attempt replaces the saved spec between this load
    // and the lease, this dispatch refuses untouched instead of executing
    // the stale snapshot over the replacement.
    let snapshot_job_id = spec.job_id.clone();
    let snapshot_intent_id = spec
        .install_intent
        .as_ref()
        .map(|intent| intent.intent_id.clone());
    // Unbindable spec: with BOTH ids absent there is nothing to bind this
    // resume to (both expected-* would copy None and the engine's
    // lease-time checks would skip, executing a snapshot that another
    // attempt may already have replaced). Refuse here — before keys,
    // replacement-manifest reads, or any engine/network work — with an
    // actionable retry. A spec carrying either id binds on that id.
    if snapshot_job_id.as_deref().is_none_or(|id| id.is_empty())
        && snapshot_intent_id.as_deref().is_none_or(|id| id.is_empty())
    {
        eprintln!(
            "error: cannot resume job in {}: the saved spec is unbindable (it binds neither a job_id nor an install intent, so this resume cannot be bound to the loaded snapshot); start a fresh download instead of resume",
            cli.dir.display()
        );
        return ExitCode::from(1);
    }
    // Fail-fast stale-dispatch precheck (the authoritative check runs
    // again under the install lease in run_job): a dispatch bound to a
    // different predecessor attempt is refused before keys, manifest
    // parsing, or any network/content work.
    if let Some(expected) = &cli.expected_job {
        let current = spec.job_id.as_deref();
        if current != Some(expected.as_str()) {
            eprintln!(
                "error: stale resume dispatch: expected previous job '{expected}' but the saved spec is '{}'",
                current.unwrap_or("<none>")
            );
            return ExitCode::from(1);
        }
    }
    if let Some(expected) = &cli.expected_intent {
        let current = spec
            .install_intent
            .as_ref()
            .map(|intent| intent.intent_id.as_str());
        if current != Some(expected.as_str()) {
            eprintln!(
                "error: stale resume dispatch: expected intent '{expected}' but the saved spec binds '{}'",
                current.unwrap_or("<none>")
            );
            return ExitCode::from(1);
        }
    }
    // The proxy guard itself lives in the spec conversion below: it
    // considers proxy_present, the sticky proxy_required, and the bound
    // intent together, and per-attempt consent never downgrades the
    // saved requirement. Mutating proxy_present here would erase the
    // last-attempt record and still miss intent-only requirements.
    let mut keys: HashMap<u32, String> = HashMap::new();
    if let Some(path) = &cli.depotkeys_file {
        match parse_keys_file(path) {
            Ok(m) => keys = m,
            Err(e) => {
                eprintln!("error: {e}");
                return ExitCode::from(1);
            }
        }
    }
    if let Some(single) = &cli.depotkey_single {
        for d in &spec.request.depots {
            keys.entry(d.depot_id).or_insert_with(|| single.clone());
        }
    }
    match spec.into_request_with_direct_resume(&keys, cli.proxy.clone(), cli.allow_direct_resume) {
        Ok(mut req) => {
            if req.proxy_required && req.proxy.is_none() {
                eprintln!("warning: resuming direct per explicit -allow-direct-resume consent");
            }
            // `-validate` on resume is an explicit override, OR-ed onto the
            // saved request: saved `verify=true` is preserved when the flag
            // is absent, and a supplied flag can only turn validation on.
            req.verify |= cli.verify;
            // `-speed-limit` on resume is likewise an explicit override,
            // but with provenance: a missing flag preserves the saved cap
            // restored into the request above, while a supplied flag
            // replaces it wholesale — including 0, which clears the saved
            // cap to unlimited for this and future resumes (the resolved
            // replacement is persisted with the running spec).
            if let Some(v) = resume_speed_limit_override(&cli) {
                req.speed_limit_bps = Some(v);
            }
            // Attempt binding for the lease-time stale-dispatch checks and
            // recovery-only execution scope (see engine::run_job): ALWAYS
            // the loaded snapshot above, never merely the optional CLI
            // flags (explicit flags were pre-checked against the same
            // snapshot, so they agree when present).
            req.expected_job_id = snapshot_job_id;
            req.expected_intent_id = snapshot_intent_id;
            req.recover_incomplete = cli.remaining_only;
            // Resume manifest inputs: --resume-manifest replaces only the
            // saved input pathname for the named depot. This layer owns
            // CLI syntax (duplicates/unknown depots) and reading each
            // input file exactly ONCE into `req.resume_manifest_bytes`;
            // the engine — sole identity-check owner — consumes those
            // bound bytes under the install lease and validates their
            // depot/GID identity (present + equal) before persisting the
            // replacement request, so there is no check-then-reopen TOCTOU
            // and a bad replacement never reaches the durable spec.
            {
                let mut override_map: std::collections::HashMap<u32, std::path::PathBuf> =
                    std::collections::HashMap::new();
                let mut override_err: Option<String> = None;
                for raw in &cli.resume_manifests {
                    let Some((did_s, path_s)) = raw.split_once('=') else {
                        override_err = Some(format!(
                            "invalid --resume-manifest '{raw}' (expected depot=path)"
                        ));
                        break;
                    };
                    let Ok(did) = did_s.trim().parse::<u32>() else {
                        override_err = Some(format!(
                            "invalid --resume-manifest depot '{did_s}' (expected numeric depot id)"
                        ));
                        break;
                    };
                    if override_map.contains_key(&did) {
                        override_err = Some(format!("duplicate --resume-manifest for depot {did}"));
                        break;
                    }
                    if !req.depots.iter().any(|d| d.depot_id == did) {
                        override_err = Some(format!(
                            "--resume-manifest depot {did} is not in the saved job"
                        ));
                        break;
                    }
                    override_map.insert(did, std::path::PathBuf::from(path_s.trim()));
                }
                if override_err.is_none() {
                    for depot in req.depots.iter_mut() {
                        let is_override = override_map.contains_key(&depot.depot_id);
                        if let Some(path) = override_map.get(&depot.depot_id) {
                            depot.manifest_path = path.clone();
                        }
                        // Read each consumed input exactly once and bind
                        // the bytes into the request. No identity parsing
                        // here: run_job validates the bound bytes under
                        // the lease before persisting the replacement
                        // path, and consumes those same bytes.
                        match std::fs::read(&depot.manifest_path) {
                            Ok(bytes) => {
                                req.resume_manifest_bytes.insert(depot.depot_id, bytes);
                            }
                            Err(e) => {
                                override_err = Some(if is_override {
                                    format!(
                                        "resume manifest override for depot {} is unavailable at {}: {e}",
                                        depot.depot_id,
                                        depot.manifest_path.display()
                                    )
                                } else {
                                    format!(
                                        "saved manifest for depot {} is unavailable at {}: {e} (pass --resume-manifest {}=<existing local file>)",
                                        depot.depot_id,
                                        depot.manifest_path.display(),
                                        depot.depot_id
                                    )
                                });
                                break;
                            }
                        }
                    }
                }
                if let Some(err) = override_err {
                    eprintln!("error: {err}");
                    return ExitCode::from(1);
                }
            }
            // An optionally restaged intent replaces the spec-bound one in
            // the request; run_job refuses a mismatched id while the saved
            // job is unfinished, so a stale restage cannot hijack it.
            if let Some(path) = &cli.intent_file {
                match omega_factor::load_staged_intent_file(path) {
                    Ok(intent) => req.install_intent = Some(intent),
                    Err(e) => {
                        eprintln!("error: {e}");
                        return ExitCode::from(1);
                    }
                }
            }
            if req.non_atomic {
                eprintln!(
                    "error: {NON_ATOMIC_REJECTED} (the saved job spec requested it); start a new job without -non-atomic to retry atomically - the saved destination was not touched"
                );
                return ExitCode::from(1);
            }
            if matches!(req.servers, ServerSource::Lancache) && req.proxy.is_some() {
                eprintln!(
                    "warning: -use-lancache ignored because -proxy is set (prevents local DNS leak)"
                );
                req.servers = ServerSource::Directory {
                    cell_id: req.fallback_cell_id,
                };
            }
            // Explicit servers can be overridden on resume (e.g. the LAN
            // cache from the interrupted run is gone).
            if !cli.cdn_servers.is_empty() {
                let mut list = Vec::new();
                for raw in &cli.cdn_servers {
                    match Server::parse_explicit(raw) {
                        Ok(s) => list.push(s),
                        Err(e) => {
                            eprintln!("error: {e}");
                            return ExitCode::from(1);
                        }
                    }
                }
                req.servers = ServerSource::Explicit(list);
            }
            execute_job(req, cli.machine, cli.ignore_stdin_eof).await
        }
        Err(e) => {
            eprintln!("error: {e}");
            ExitCode::from(1)
        }
    }
}

/// Record ASSella's finalization acknowledgement under the install lease:
/// writes `.omega/finalization-done.json` for the exact (intent_id,
/// worker_job_id) the saved spec binds. Wrong/missing pairs are refused
/// before anything is written; a repeated ack for the same pair is
/// idempotent.
async fn cmd_ack_finalized(cli: &Cli) -> ExitCode {
    let (Some(intent_path), Some(job_id)) = (&cli.intent_file, &cli.job) else {
        eprintln!("error: ack-finalized requires -intent <intent_id> and -job <worker_job_id>");
        return ExitCode::from(1);
    };
    let intent_id = intent_path.to_string_lossy().into_owned();
    match omega_factor::ack_finalized(&cli.dir, &intent_id, job_id) {
        Ok(()) => ExitCode::SUCCESS,
        Err(e) => {
            eprintln!("error: {e}");
            ExitCode::from(1)
        }
    }
}

#[tokio::main(flavor = "multi_thread")]
async fn main() -> ExitCode {
    let cli = match parse_cli() {
        Ok(c) => c,
        Err(e) => {
            eprintln!("error: {e}\n");
            eprint!("{USAGE}");
            return ExitCode::from(1);
        }
    };
    if cli.help {
        print!("{USAGE}");
        return ExitCode::SUCCESS;
    }
    if cli.version {
        println!("omega_factor {}", omega_factor::VERSION);
        return ExitCode::SUCCESS;
    }
    if cli.manifest_only
        && cli.subcommand != "resume"
        && !matches!(cli.subcommand.as_str(), "diff" | "plan" | "verify")
    {
        // Explicit `download -manifest-only` preserves the legacy listing
        // behavior instead of silently executing a download; on `resume`
        // the flag is rejected by the resume allowlist (untouched install).
        return cmd_list(&cli).await;
    }
    match cli.subcommand.as_str() {
        "servers" => cmd_servers(&cli).await,
        "pics" => cmd_pics(&cli).await,
        "pics-worker" => cmd_pics_worker(&cli).await,
        "workshop-info" => cmd_workshop_info(&cli).await,
        "manifest" => cmd_manifest(&cli).await,
        "diff" => cmd_diff(&cli).await,
        "plan" => cmd_plan(&cli).await,
        "verify" => cmd_verify(&cli).await,
        "list" => cmd_list(&cli).await,
        "incomplete" => cmd_incomplete(&cli).await,
        "ack-finalized" => cmd_ack_finalized(&cli).await,
        "resume" => cmd_resume(cli).await,
        _ => cmd_download(cli).await,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn cli_with_supplied(supplied: &[&str]) -> Cli {
        let mut cli = Cli {
            dir: PathBuf::from("."),
            max_downloads: 16,
            ..Default::default()
        };
        cli.supplied = supplied.iter().map(|s| s.to_string()).collect();
        cli
    }

    #[test]
    fn lancache_proxy_conflict_truth_table() {
        assert!(lancache_proxy_conflict(
            true,
            &Some("http://127.0.0.1:8080".into())
        ));
        assert!(!lancache_proxy_conflict(true, &None));
        assert!(!lancache_proxy_conflict(
            false,
            &Some("http://127.0.0.1:8080".into())
        ));
        assert!(!lancache_proxy_conflict(false, &None));
    }

    #[test]
    fn inspect_subcommands_are_recognized() {
        assert!(is_subcommand("diff"));
        assert!(is_subcommand("plan"));
        assert!(is_subcommand("verify"));
        assert!(!is_subcommand("diffx"));
    }

    #[test]
    fn build_inspect_specs_without_keys_uses_filename_gid() {
        let dir = tempfile::tempdir().unwrap();
        let manifest_path = dir.path().join("481_222.manifest");
        // Spec resolution reads the GID from the filename; contents are
        // only parsed later by the inspect layer.
        std::fs::write(&manifest_path, b"placeholder").unwrap();
        let cli = Cli {
            depots: vec![481],
            manifestfiles: vec![manifest_path],
            ..Default::default()
        };
        let specs = build_inspect_specs(&cli).unwrap();
        assert_eq!(specs.len(), 1);
        assert_eq!(specs[0].depot_id, 481);
        assert_eq!(specs[0].manifest_id, 222);
        assert_eq!(specs[0].key_hex, "");
        // Download/list resolution still requires a key for the same input.
        let err = build_specs(&cli).unwrap_err();
        assert!(err.contains("no depot key"), "{err}");

        let cli = Cli {
            depots: vec![481],
            manifestfiles: vec![specs[0].manifest_path.clone()],
            depotkey_single: Some("ab".repeat(32)),
            ..Default::default()
        };
        let specs = build_inspect_specs(&cli).unwrap();
        assert_eq!(specs[0].key_hex, "ab".repeat(32));
    }

    #[tokio::test]
    async fn cmd_diff_requires_old_and_new() {
        let cli = Cli {
            subcommand: "diff".into(),
            ..Default::default()
        };
        assert_eq!(cmd_diff(&cli).await, ExitCode::from(1));
        let dir = tempfile::tempdir().unwrap();
        let cli = Cli {
            subcommand: "diff".into(),
            old_manifest: Some(dir.path().join("old.manifest")),
            ..Default::default()
        };
        assert_eq!(cmd_diff(&cli).await, ExitCode::from(1));
    }

    #[test]
    fn usage_documents_canonical_speed_limit_flag() {
        assert!(
            USAGE.contains("-speed-limit <bytes/sec>"),
            "canonical -speed-limit must be documented in help"
        );
        assert!(
            USAGE.contains("0 = unlimited"),
            "the 0 = unlimited sentinel must be documented in help"
        );
    }

    #[test]
    fn auto_concurrency_range_keeps_default16_cap_and_cap1_boundary() {
        // Internal smart default, independent of any caller-side cap:
        // default worker max 16 with AIMD range (2, 16).
        assert_eq!(auto_concurrency_range(16), (2, 16));
        assert_eq!(auto_concurrency_range(32), (2, 32));
        assert_eq!(auto_concurrency_range(2), (2, 2));
        // The cap=1 boundary must stay exactly 1 (never silently widened
        // to 2 by a `.max(2)` on the ceiling).
        assert_eq!(auto_concurrency_range(1), (1, 1));
        assert_eq!(auto_concurrency_range(0), (1, 1));
    }

    #[test]
    fn resume_speed_limit_missing_flag_preserves_saved_explicit_zero_clears() {
        // Provenance: only an explicitly supplied -speed-limit yields an
        // override (explicit 0 clears to unlimited); a missing flag
        // yields None, leaving the saved request value untouched.
        let cli = cli_with_supplied(&[]);
        assert_eq!(resume_speed_limit_override(&cli), None);

        let mut cli = cli_with_supplied(&["speed-limit"]);
        cli.speed_limit = 0;
        assert_eq!(resume_speed_limit_override(&cli), Some(0));

        let mut cli = cli_with_supplied(&["speed-limit"]);
        cli.speed_limit = 999_999;
        assert_eq!(resume_speed_limit_override(&cli), Some(999_999));
    }

    #[test]
    fn resume_allowlist_accepts_speed_limit_override() {
        let cli = cli_with_supplied(&["speed-limit", "dir", "machine"]);
        assert!(
            unsupported_resume_flags(&cli).is_empty(),
            "-speed-limit must be an allowed resume override, got {:?}",
            unsupported_resume_flags(&cli)
        );
    }

    #[test]
    fn verify_progress_event_serializes_flat() {
        let progress = VerifyProgress {
            files_checked: 1,
            files_total: 2,
            bytes_checked: 3,
            bytes_total: 4,
            hashed_bytes: 5,
            missing: 6,
            corrupt: 7,
            elapsed_ms: 8,
        };
        let line = serde_json::to_value(VerifyProgressEvent {
            event: "verify_progress",
            progress: &progress,
        })
        .unwrap();
        assert_eq!(line["event"], "verify_progress");
        assert_eq!(line["files_checked"], 1);
        assert_eq!(line["bytes_total"], 4);
        assert_eq!(line["hashed_bytes"], 5);
        assert_eq!(line["missing"], 6);
        assert_eq!(line["corrupt"], 7);
        assert_eq!(line["elapsed_ms"], 8);
        assert!(line.get("progress").is_none(), "progress must flatten flat");
    }

    #[test]
    fn parses_app_tokens_stdin_payload() {
        let tokens = parse_app_tokens(r#"{"apps": {"480": 111, "730": "222"}}"#).unwrap();
        assert_eq!(tokens, HashMap::from([(480, 111), (730, 222)]));
        // Missing/empty apps and unknown top-level keys are fine.
        assert!(parse_app_tokens("{}").unwrap().is_empty());
        assert!(parse_app_tokens(r#"{"apps": {}, "other": 1}"#)
            .unwrap()
            .is_empty());
        // String tokens are trimmed before parsing.
        assert_eq!(
            parse_app_tokens(r#"{"apps": {"480": " 7 "}}"#).unwrap(),
            HashMap::from([(480, 7)])
        );
    }

    #[test]
    fn rejects_bad_app_tokens_without_echoing_values() {
        for bad in [
            "{",
            "[]",
            r#"{"apps": []}"#,
            r#"{"apps": {"480": "secret-token"}}"#,
            r#"{"apps": {"480": -1}}"#,
            r#"{"apps": {"480": 1.5}}"#,
            r#"{"apps": {"480": true}}"#,
            r#"{"apps": {"not-an-id": 1}}"#,
        ] {
            let err = parse_app_tokens(bad).unwrap_err();
            assert!(!err.contains("secret-token"), "token leaked: {err}");
        }
    }

    #[test]
    fn parses_pics_worker_subcommand_and_request() {
        let cli = parse_cli_from(vec![
            "pics-worker".to_owned(),
            "-proxy".to_owned(),
            "socks5h://127.0.0.1:1080".to_owned(),
        ])
        .expect("pics-worker flags must parse");
        assert_eq!(cli.subcommand, "pics-worker");
        let request =
            parse_pics_worker_request(r#"{"id":7,"app_ids":[480],"app_tokens":{"480":9}}"#)
                .unwrap();
        assert_eq!(request.id, Some(7));
        assert_eq!(request.app_ids, vec![480]);
        assert_eq!(request.app_tokens, HashMap::from([(480, 9)]));
        assert!(request.follow_depotfromapp);
        let request =
            parse_pics_worker_request(r#"{"package_ids":[1001],"follow_depotfromapp":false}"#)
                .unwrap();
        assert!(request.id.is_none());
        assert!(!request.follow_depotfromapp);
        assert!(parse_pics_worker_request("{").is_err());
    }

    #[test]
    fn parses_pics_package_and_tokens_stdin_flags() {
        let cli = parse_cli_from(vec![
            "pics".to_owned(),
            "-app".to_owned(),
            "480,481".to_owned(),
            "-package".to_owned(),
            "1001, 1002".to_owned(),
            "--tokens-stdin".to_owned(),
        ])
        .expect("flags must parse");
        assert_eq!(cli.subcommand, "pics");
        assert_eq!(cli.apps, vec![480, 481]);
        assert_eq!(cli.app, Some(480));
        assert_eq!(cli.packages, vec![1001, 1002]);
        assert!(cli.tokens_stdin);
        // -package is repeatable like -app.
        let cli = parse_cli_from(vec![
            "pics".to_owned(),
            "-package".to_owned(),
            "1".to_owned(),
            "-package".to_owned(),
            "2".to_owned(),
        ])
        .unwrap();
        assert_eq!(cli.packages, vec![1, 2]);
    }

    #[test]
    fn package_flag_rejects_bad_ids_like_app_flag() {
        for bad in ["", "1001,", "abc"] {
            assert!(
                parse_cli_from(vec![
                    "pics".to_owned(),
                    "-package".to_owned(),
                    bad.to_owned()
                ])
                .is_err(),
                "expected Err for {bad:?}"
            );
        }
    }
}
