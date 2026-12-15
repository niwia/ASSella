use std::sync::Arc;
use std::time::{Duration, Instant};

use tokio_util::sync::CancellationToken;

use super::control::Control;
use super::SmartFetcher;

// ---------------------------------------------------------------------------
// Live AIMD concurrency controller (optional)
// ---------------------------------------------------------------------------

pub fn spawn_aimd_controller(
    fetcher: Arc<SmartFetcher>,
    control: Arc<Control>,
    min_concurrency: usize,
    max_concurrency: usize,
    stop: CancellationToken,
) -> tokio::task::JoinHandle<()> {
    let min_n = min_concurrency.max(1);
    let max_n = max_concurrency.max(min_n);
    tokio::spawn(async move {
        let mut prev_bytes = fetcher.wire_bytes();
        let mut prev_retries = fetcher.retries();
        let mut prev_bps: Option<f64> = None;
        let mut last_tick = Instant::now();
        let tick = Duration::from_secs(3);

        let control_cancel = control.cancel_token();
        loop {
            tokio::select! {
                biased;
                _ = stop.cancelled() => break,
                _ = control_cancel.cancelled() => break,
                _ = tokio::time::sleep(tick) => {}
            }
            if control.is_paused() || control.speed_limit() > 0 {
                last_tick = Instant::now();
                prev_bytes = fetcher.wire_bytes();
                prev_retries = fetcher.retries();
                continue;
            }
            let now = Instant::now();
            let dt = now.duration_since(last_tick).as_secs_f64().max(0.5);
            last_tick = now;

            let cur_bytes = fetcher.wire_bytes();
            let cur_retries = fetcher.retries();
            let d_bytes = cur_bytes.saturating_sub(prev_bytes);
            let d_retries = cur_retries.saturating_sub(prev_retries);
            prev_bytes = cur_bytes;
            prev_retries = cur_retries;

            if d_bytes < 256 * 1024 && d_retries == 0 {
                continue;
            }
            let cur_bps = d_bytes as f64 / dt;
            let cur_n = control.limit();

            let next_n = if d_retries >= 4 {
                ((cur_n as f64 * 0.75).floor() as usize).clamp(min_n, max_n)
            } else if let Some(prev) = prev_bps {
                if cur_bps >= prev * 1.03 && d_retries == 0 {
                    (cur_n + 2).min(max_n)
                } else if cur_bps < prev * 0.85 {
                    ((cur_n as f64 * 0.85).floor() as usize).clamp(min_n, max_n)
                } else if d_retries == 0 && cur_n < max_n {
                    (cur_n + 1).min(max_n)
                } else {
                    cur_n
                }
            } else {
                (cur_n + 2).min(max_n)
            };

            prev_bps = Some(match prev_bps {
                Some(p) => p * 0.4 + cur_bps * 0.6,
                None => cur_bps,
            });
            if next_n != cur_n {
                control.set_limit(next_n);
            }
        }
    })
}
