//! Error taxonomy for omega_factor.
//!
//! Deliberately coarse variants at this layer: per-chunk/per-server detail is
//! carried in messages, while the variant tells callers how to react
//! (retry the job, fix inputs, or give up).

use std::path::PathBuf;

pub type Result<T> = std::result::Result<T, OmegaError>;

#[derive(Debug, thiserror::Error)]
pub enum OmegaError {
    #[error(transparent)]
    Io(#[from] std::io::Error),

    #[error("config: {0}")]
    Config(String),

    #[error("invalid depot key: {0}")]
    InvalidKey(String),

    #[error("missing depot key for depot {depot_id}")]
    MissingKey { depot_id: u32 },

    #[error("manifest error: {0}")]
    Manifest(String),

    #[error("CDN directory: {0}")]
    Cdn(String),

    #[error("no usable CDN servers")]
    NoServers,

    #[error("network/proxy config: {0}")]
    NetConfig(String),

    #[error("job cancelled")]
    Cancelled,

    #[error("depot {depot_id} failed: {message}")]
    DepotFailed { depot_id: u32, message: String },

    #[error("cannot read {path}")]
    ReadFile { path: PathBuf },

    #[error(transparent)]
    Json(#[from] serde_json::Error),
}
