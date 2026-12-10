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
use std::io::BufRead;
use std::path::PathBuf;
use std::process::ExitCode;
use std::sync::Arc;

use omega_factor::cdn::Server;
use omega_factor::engine::{DepotSpec, JobRequest, OmegaEvent, ServerSource};
use omega_factor::fetcher::Control;
use omega_factor::{list_manifest, run_job};

const USAGE: &str = "\
omega_factor — modern Steam depot download engine

USAGE:
  omega_factor -app <id> -depot <id> [-depot <id> ...]
               -manifestfile <file> [-manifestfile <file> ...]
               -depotkeys <file> -dir <outdir> [options]
  omega_factor list -depot <id> -manifestfile <file> -depotkeys <file> [--json]
  omega_factor servers [-cellid <n>]
  omega_factor resume -dir <outdir> [-depotkeys <file>] [-proxy <url>] [--machine]
  omega_factor incomplete -dir <outdir>

DOWNLOAD OPTIONS (DepotDownloaderMod-compatible names):
  -app <id>              App ID (required; used for CDN server filtering)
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
  -max-downloads <n>     Global concurrent chunk fetches (default 16, live-adjustable in --machine)
  -auto-downloads        Enable live AIMD concurrency auto-tuning (capped at -max-downloads)
  -non-atomic            Write directly in place instead of staging+rename (saves disk space)
  -cellid <n>            Steam cell ID for CDN directory (0 = auto by geolocation)
  -use-lancache          Route via detected LAN cache (ignored when -proxy is set)
  -cdn-server <addr>     Explicit CDN server http(s)://host[:port] (repeatable; overrides discovery)
  -proxy <url>           SOCKS5/HTTP proxy for CDN + directory traffic (use socks5h:// for remote DNS)
  -validate              Verify every chunk/file by SHA-1 on disk (bypasses journal size/mtime fast-skip)
  -filelist <path>       Only download files listed (supports `regex:` prefixes)
  -manifest-only         List manifest files instead of downloading (DDM format, or --json)
  --machine              NDJSON events on stdout; JSON commands on stdin:
                           {\"cmd\":\"pause\"|\"resume\"|\"cancel\"}
                           {\"cmd\":\"set_concurrency\",\"value\":N}
                           {\"cmd\":\"set_speed_limit\",\"value\":bytes_per_sec}
  --allow-direct-resume  Explicitly allow resuming a previously proxied job without a proxy
  --ignore-stdin-eof     Do not auto-cancel in --machine mode when stdin closes (EOF)
  --json                 JSON output for list/servers

EXAMPLE:
  omega_factor -app 480 -depot 481 -manifest 3183503801510301321 \\
    -manifestfile 481_3183503801510301321.manifest -depotkeys keys.txt -dir ./spacewar
";

#[derive(Default)]
struct Cli {
    subcommand: String,
    app: Option<u32>,
    depots: Vec<u32>,
    manifests: Vec<u64>,
    manifestfiles: Vec<PathBuf>,
    depotkeys_file: Option<PathBuf>,
    depotkey_single: Option<String>,
    dir: PathBuf,
    dir_set: bool,
    max_downloads: usize,
    auto_downloads: bool,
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
    json: bool,
    branch: Option<String>,
    loginid: Option<String>,
    ugc: Option<String>,
    help: bool,
    version: bool,
}

fn parse_num<T: std::str::FromStr>(s: &str, flag: &str) -> Result<T, String>
where
    T::Err: std::fmt::Display,
{
    s.parse::<T>()
        .map_err(|e| format!("invalid value for {flag}: '{s}' ({e})"))
}

fn parse_cli() -> Result<Cli, String> {
    let mut cli = Cli {
        dir: PathBuf::from("."),
        max_downloads: 16,
        ..Default::default()
    };
    let args: Vec<String> = std::env::args().skip(1).collect();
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
            "json" => cli.json = true,
            "use-lancache" | "lancache" => cli.use_lancache = true,
            "probe-cdn" => {} // scored EWMA pool probes candidates natively
            "auto-downloads" | "auto-tune" => cli.auto_downloads = true,
            "non-atomic" => cli.non_atomic = true,
            "validate" | "verify-all" | "verify" => cli.verify = true,
            "manifest-only" | "manifest_only" => cli.subcommand = "list".to_owned(),
            "app" => cli.app = Some(parse_num(&take_value(&mut i)?, "-app")?),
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
            "max-downloads" => {
                cli.max_downloads = parse_num(&take_value(&mut i)?, "-max-downloads")?
            }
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
    matches!(s, "download" | "list" | "servers" | "resume" | "incomplete")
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
            .or_else(|| cli.depotkey_single.clone())
            .ok_or_else(|| {
                format!("no depot key for depot {depot} (use -depotkeys file or -depotkey)")
            })?;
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
        Some((2, cli.max_downloads.max(2)))
    } else {
        None
    };
    req.verify = cli.verify;
    req.non_atomic = cli.non_atomic;
    req.filelist = cli.filelist.clone();
    req.servers = servers;
    req.proxy = cli.proxy.clone();

    execute_job(req, cli.machine, cli.ignore_stdin_eof).await
}

async fn execute_job(req: JobRequest, machine: bool, ignore_stdin_eof: bool) -> ExitCode {
    let control = Control::new(req.max_concurrency);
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

async fn cmd_resume(cli: Cli) -> ExitCode {
    let mut spec = match omega_factor::load_job_spec(&cli.dir) {
        Ok(s) => s,
        Err(e) => {
            eprintln!("error: {e}");
            return ExitCode::from(1);
        }
    };
    if spec.request.proxy_present && cli.proxy.is_none() {
        if !cli.allow_direct_resume {
            eprintln!("error: interrupted job used a proxy; pass -proxy <url> or explicitly opt in with -allow-direct-resume");
            return ExitCode::from(1);
        }
        spec.request.proxy_present = false;
        eprintln!("warning: resuming direct per explicit -allow-direct-resume consent");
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
    }
    if let Some(single) = &cli.depotkey_single {
        for d in &spec.request.depots {
            keys.entry(d.depot_id).or_insert_with(|| single.clone());
        }
    }
    match spec.into_request(&keys, cli.proxy.clone()) {
        Ok(mut req) => {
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
    match cli.subcommand.as_str() {
        "servers" => cmd_servers(&cli).await,
        "list" => cmd_list(&cli).await,
        "incomplete" => cmd_incomplete(&cli).await,
        "resume" => cmd_resume(cli).await,
        _ => cmd_download(cli).await,
    }
}
