//! omega_factor — modern Steam depot download engine.
//!
//! Library-first core replacing DepotDownloaderMod's download pipeline:
//! caller-supplied manifests + depot keys in, verified files out, with a
//! scored CDN pool, job-global chunk deduplication, bounded open-file
//! pipelining, live pause/cancel/concurrency/speed/AIMD control, an
//! append-only CRC journal, and typed progress events. The `omega_factor`
//! binary is a thin stdio worker over this library (see README.md).
//!
//! Manifest parsing, chunk decryption/decompression, install state, and
//! filtering are omega-owned (`manifest`, `chunk`, `depot_config`,
//! `filter` modules). The one remaining steamroom dependency is the CM
//! session layer (anonymous login + CDN token minting in `session.rs`),
//! isolated behind the `TokenBroker` trait.

pub mod cdn;
pub mod chunk;
pub mod depot_config;
pub mod engine;
pub mod error;
pub mod fetcher;
pub mod filter;
pub mod inspect;
mod install_plan;
mod install_root;
pub mod jobspec;
pub mod journal;
pub mod manifest;
pub mod manifest_fetch;
pub mod pics;
pub mod planner;
pub mod session;
pub mod types;
pub mod workshop;

pub use engine::{
    list_manifest, parse_depot_key, run_job, DepotReport, DepotSpec, FileInfo, JobReport,
    JobRequest, OmegaEvent, ServerSource,
};
pub use error::{OmegaError, Result};
pub use fetcher::{spawn_aimd_controller, Control, FetchError};
pub use inspect::{
    diff_manifests, plan_install, verify_install, verify_install_with_progress, DiffReport,
    PlanDepotReport, PlanReport, VerifyProgress, VerifyReport,
};
pub use jobspec::{
    ack_finalized, find_incomplete_jobs, load_job_spec, load_staged_intent_file, save_job_spec,
    IncompleteDepot, InstallIntent, JobSpecFile,
};
pub use manifest_fetch::{fetch_manifests, ManifestDest, ManifestFetchOptions};
pub use pics::{fetch_pics, fetch_pics_request, PicsOptions};
pub use session::{AnonymousTokenBroker, TokenBroker};
pub use workshop::{fetch_workshop_info, WorkshopOptions};

pub const VERSION: &str = env!("CARGO_PKG_VERSION");
