//! Upload loop: parse SavedVariables, skip unchanged snapshots, POST to
//! `{server}/api/v1/ingest` with the `X-API-Key` header.

use std::collections::HashMap;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use serde::Serialize;
use sha2::{Digest, Sha256};

use crate::config::{home_dir, Settings};
use crate::parsers::{self, Snapshot, Source};

pub const USER_AGENT: &str = concat!("forever-ah-companion-rs/", env!("CARGO_PKG_VERSION"));
pub const MAX_BACKOFF_SEC: f64 = 300.0;
/// Files above this size are skipped (SavedVariables are normally a few MB).
const MAX_FILE_BYTES: u64 = 256 * 1024 * 1024;
/// One JSON body stays under this so the public proxy accepts it. Larger scans are split.
pub const UPLOAD_CHUNK_BYTES: usize = 1024 * 1024;

/// One piece of a scan that was too big for a single POST.
#[derive(Debug, Clone, Serialize)]
pub struct ChunkMeta {
    pub index: usize,
    pub count: usize,
    #[serde(rename = "of")]
    pub of: String,
}

/// Body sent to `/api/v1/ingest` (same shape as the Python companion).
#[derive(Debug, Clone, Serialize)]
pub struct IngestPayload {
    pub source: String,
    pub contributor: String,
    pub built: Option<i64>,
    pub snapshot_hash: String,
    pub markets: std::collections::BTreeMap<String, parsers::Market>,
    /// Set only when this scan was split. Omitted for a single upload.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub chunk: Option<ChunkMeta>,
}

impl IngestPayload {
    pub fn new(snap: Snapshot, contributor: &str, snapshot_hash: String) -> Self {
        IngestPayload {
            source: snap.source,
            contributor: contributor.to_string(),
            built: snap.built,
            snapshot_hash,
            markets: snap.markets,
            chunk: None,
        }
    }

    pub fn to_json(&self) -> String {
        serde_json::to_string(self).expect("payload serializes")
    }

    /// Split a snapshot that is too big for one POST. A small snapshot is returned as-is.
    pub fn split(&self, max_bytes: usize) -> Vec<IngestPayload> {
        if self.to_json().len() <= max_bytes {
            return vec![self.clone()];
        }
        let mut rows: Vec<(String, bool, String, parsers::ItemEntry)> = Vec::new();
        for (market, body) in &self.markets {
            for (key, entry) in &body.items {
                rows.push((
                    market.clone(),
                    false,
                    key.clone(),
                    trim_history(entry, max_bytes),
                ));
            }
            if let Some(names) = &body.names {
                for (key, entry) in names {
                    rows.push((
                        market.clone(),
                        true,
                        key.clone(),
                        trim_history(entry, max_bytes),
                    ));
                }
            }
        }
        if rows.is_empty() {
            return vec![self.clone()];
        }
        let mut buckets: Vec<Vec<(String, bool, String, parsers::ItemEntry)>> = Vec::new();
        let mut cur: Vec<(String, bool, String, parsers::ItemEntry)> = Vec::new();
        let mut cur_size = 0usize;
        for row in rows {
            let size = serde_json::to_string(&row.3).map(|s| s.len()).unwrap_or(0)
                + row.0.len()
                + row.2.len()
                + 48;
            if !cur.is_empty() && cur_size + size > max_bytes {
                buckets.push(std::mem::take(&mut cur));
                cur_size = 0;
            }
            cur_size += size;
            cur.push(row);
        }
        if !cur.is_empty() {
            buckets.push(cur);
        }
        let count = buckets.len();
        let of = self.snapshot_hash.clone();
        buckets
            .into_iter()
            .enumerate()
            .map(|(index, bucket)| {
                let mut markets = std::collections::BTreeMap::new();
                for (market, named, key, entry) in bucket {
                    let slot = markets
                        .entry(market)
                        .or_insert_with(parsers::Market::default);
                    if named {
                        slot.names
                            .get_or_insert_with(Default::default)
                            .insert(key, entry);
                    } else {
                        slot.items.insert(key, entry);
                    }
                }
                let snapshot_hash = if count == 1 {
                    of.clone()
                } else {
                    sha256_hex(format!("{of}:{index}:{count}").as_bytes())
                };
                IngestPayload {
                    source: self.source.clone(),
                    contributor: self.contributor.clone(),
                    built: self.built,
                    snapshot_hash,
                    markets,
                    chunk: if count > 1 {
                        Some(ChunkMeta {
                            index,
                            count,
                            of: of.chars().take(128).collect(),
                        })
                    } else {
                        None
                    },
                }
            })
            .collect()
    }
}

fn trim_history(entry: &parsers::ItemEntry, budget: usize) -> parsers::ItemEntry {
    let mut entry = entry.clone();
    while entry.h.len() > 1 {
        let size = serde_json::to_string(&entry).map(|s| s.len()).unwrap_or(0);
        if size <= budget / 2 {
            break;
        }
        entry.h.remove(0);
    }
    entry
}

pub fn sha256_hex(data: &[u8]) -> String {
    let mut h = Sha256::new();
    h.update(data);
    h.finalize().iter().map(|b| format!("{:02x}", b)).collect()
}

pub fn now_unix() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0)
}

/// Days since 1970-01-01 to (year, month, day).
fn civil_from_days(z: i64) -> (i64, u32, u32) {
    let z = z + 719468;
    let era = if z >= 0 { z } else { z - 146096 } / 146097;
    let doe = z - era * 146097;
    let yoe = (doe - doe / 1460 + doe / 36524 - doe / 146096) / 365;
    let y = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = (doy - (153 * mp + 2) / 5 + 1) as u32;
    let m = if mp < 10 { mp + 3 } else { mp - 9 } as u32;
    (if m <= 2 { y + 1 } else { y }, m, d)
}

/// Local UTC offset in seconds (from the `TZ` environment rules is not parsed;
/// `/etc/localtime` is read on Unix via the `date` command output).
fn local_utc_offset_secs() -> i64 {
    use std::sync::OnceLock;
    static OFFSET: OnceLock<i64> = OnceLock::new();
    *OFFSET.get_or_init(|| {
        std::process::Command::new("date")
            .arg("+%z")
            .output()
            .ok()
            .and_then(|o| String::from_utf8(o.stdout).ok())
            .and_then(|s| {
                let s = s.trim().to_string();
                if s.len() >= 5 && s.is_char_boundary(3) {
                    let sign = if s.starts_with('-') { -1 } else { 1 };
                    let h: i64 = s[1..3].parse().ok()?;
                    let m: i64 = s[3..5].parse().ok()?;
                    Some(sign * (h * 3600 + m * 60))
                } else {
                    None
                }
            })
            .unwrap_or(0)
    })
}

/// `YYYY-MM-DD HH:MM:SS` in local time.
pub fn timestamp() -> String {
    let t = now_unix() as i64 + local_utc_offset_secs();
    let days = t.div_euclid(86400);
    let rem = t.rem_euclid(86400);
    let (y, m, d) = civil_from_days(days);
    format!(
        "{:04}-{:02}-{:02} {:02}:{:02}:{:02}",
        y,
        m,
        d,
        rem / 3600,
        (rem % 3600) / 60,
        rem % 60
    )
}

pub fn log(msg: &str) {
    println!("{} {}", timestamp(), msg);
}

pub fn state_dir() -> PathBuf {
    if let Some(d) = std::env::var_os("FAH_STATE_DIR") {
        return PathBuf::from(d);
    }
    home_dir()
        .unwrap_or_else(|| PathBuf::from("."))
        .join(".forever-ah-companion")
}

fn random_hex(n: usize) -> String {
    let mut bytes = vec![0u8; n];
    let ok = std::fs::File::open("/dev/urandom")
        .and_then(|mut f| std::io::Read::read_exact(&mut f, &mut bytes))
        .is_ok();
    if !ok {
        let seed = format!("{:?}-{}-{}", SystemTime::now(), std::process::id(), n);
        bytes = Sha256::digest(seed.as_bytes())[..n].to_vec();
    }
    bytes.iter().map(|b| format!("{:02x}", b)).collect()
}

/// Contributor id: the configured name, otherwise a random anonymous id persisted
/// in the state directory (never derived from account, character or machine names).
pub fn contributor_id(configured: Option<&str>) -> String {
    if let Some(c) = configured {
        return c.to_string();
    }
    let dir = state_dir();
    let f = dir.join("contributor_id");
    if let Ok(v) = std::fs::read_to_string(&f) {
        let v = v.trim().to_string();
        if !v.is_empty() {
            return v;
        }
    }
    let v = random_hex(16);
    let _ = std::fs::create_dir_all(&dir);
    let _ = std::fs::write(&f, &v);
    v
}

// ------------------------------------------------------------------ files

fn is_private(p: &Path) -> bool {
    p.file_name()
        .map(|n| n.to_string_lossy().to_lowercase() == crate::PRIVATE_FILE)
        .unwrap_or(false)
}

/// Find watched SavedVariables files under the given folders (or files).
/// `GoonbergTerminal.lua` is never returned.
pub fn find_files(paths: &[PathBuf], sources: &[Source]) -> Vec<PathBuf> {
    let mut out: Vec<PathBuf> = Vec::new();
    let wanted: Vec<&str> = sources.iter().map(|s| s.filename()).collect();
    for p in paths {
        if p.is_file() {
            if !is_private(p) && !out.contains(p) {
                out.push(p.clone());
            }
            continue;
        }
        let mut dirs = vec![p.clone()];
        collect_sv_dirs(p, 0, &mut dirs);
        for d in dirs {
            for name in &wanted {
                let f = d.join(name);
                if f.is_file() && !is_private(&f) && !out.contains(&f) {
                    out.push(f);
                }
            }
        }
    }
    out
}

fn collect_sv_dirs(p: &Path, depth: usize, out: &mut Vec<PathBuf>) {
    if depth > 6 || !p.is_dir() {
        return;
    }
    let Ok(rd) = std::fs::read_dir(p) else { return };
    let mut subs: Vec<PathBuf> = rd
        .filter_map(|e| e.ok())
        .map(|e| e.path())
        .filter(|p| p.is_dir())
        .collect();
    subs.sort();
    for s in subs {
        if s.file_name()
            .map(|n| n == "SavedVariables")
            .unwrap_or(false)
        {
            if !out.contains(&s) {
                out.push(s.clone());
            }
        } else {
            collect_sv_dirs(&s, depth + 1, out);
        }
    }
}

/// Read a file only when it is not being written (size + mtime stable).
fn stable_read(path: &Path) -> Option<Vec<u8>> {
    for _ in 0..5 {
        let s1 = std::fs::metadata(path).ok()?;
        let data = std::fs::read(path).ok()?;
        let s2 = std::fs::metadata(path).ok()?;
        if s1.len() == s2.len()
            && s1.modified().ok() == s2.modified().ok()
            && data.len() as u64 == s2.len()
        {
            return Some(data);
        }
        std::thread::sleep(Duration::from_millis(500));
    }
    None
}

// ------------------------------------------------------------------ HTTP

#[derive(Debug)]
pub enum UploadError {
    /// Retryable (network failure, 429, 5xx).
    Transient(String),
    /// Not retryable (4xx other than 429).
    Permanent(String),
}

impl std::fmt::Display for UploadError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            UploadError::Transient(s) | UploadError::Permanent(s) => write!(f, "{}", s),
        }
    }
}

fn gzip_bytes(body: &str) -> Vec<u8> {
    use flate2::write::GzEncoder;
    use flate2::Compression;
    let mut enc = GzEncoder::new(Vec::new(), Compression::fast());
    enc.write_all(body.as_bytes()).expect("gzip write");
    enc.finish().unwrap_or_else(|_| body.as_bytes().to_vec())
}

fn send_ingest(
    url: &str,
    bytes: &[u8],
    encoding: Option<&str>,
    api_key: Option<&str>,
    timeout: Duration,
) -> Result<String, UploadError> {
    let mut req = ureq::post(url)
        .timeout(timeout)
        .set("Content-Type", "application/json")
        .set("User-Agent", USER_AGENT);
    if let Some(enc) = encoding {
        req = req.set("Content-Encoding", enc);
    }
    if let Some(k) = api_key {
        // Cloudflare forwards Authorization and drops X-API-Key on a large body,
        // which the edge reports as HTTP 502. Send both.
        req = req.set("Authorization", &format!("Bearer {k}"));
        req = req.set("X-API-Key", k);
    }
    match req.send_bytes(bytes) {
        Ok(resp) => Ok(resp.into_string().unwrap_or_default()),
        Err(ureq::Error::Status(code, resp)) => {
            let text: String = resp
                .into_string()
                .unwrap_or_default()
                .chars()
                .take(300)
                .collect();
            let msg = format!("HTTP {} {}", code, text);
            if code >= 500 || code == 429 {
                Err(UploadError::Transient(msg))
            } else {
                Err(UploadError::Permanent(msg))
            }
        }
        Err(e) => Err(UploadError::Transient(e.to_string())),
    }
}

pub fn post_ingest(
    server: &str,
    body: &str,
    api_key: Option<&str>,
    timeout: Duration,
) -> Result<String, UploadError> {
    let url = format!("{}/api/v1/ingest", server.trim_end_matches('/'));
    let gz = gzip_bytes(body);
    match send_ingest(&url, &gz, Some("gzip"), api_key, timeout) {
        // An older server that does not gunzip answers 400 or 415. Send plain JSON once.
        Err(UploadError::Permanent(m))
            if m.starts_with("HTTP 400") || m.starts_with("HTTP 415") =>
        {
            send_ingest(&url, body.as_bytes(), None, api_key, timeout)
        }
        other => other,
    }
}

/// POST with up to `attempts` tries and exponential backoff for transient errors.
pub fn post_with_retry(
    server: &str,
    body: &str,
    api_key: Option<&str>,
    attempts: u32,
    base_delay: Duration,
) -> Result<String, UploadError> {
    let mut delay = base_delay;
    let mut last = UploadError::Transient("no attempt".into());
    for i in 0..attempts.max(1) {
        match post_ingest(server, body, api_key, Duration::from_secs(30)) {
            Ok(r) => return Ok(r),
            Err(UploadError::Permanent(m)) => return Err(UploadError::Permanent(m)),
            Err(e) => {
                last = e;
                if i + 1 < attempts {
                    std::thread::sleep(delay);
                    delay = (delay * 2).min(Duration::from_secs(30));
                }
            }
        }
    }
    Err(last)
}

// ------------------------------------------------------------------ cycle

#[derive(Default, Debug)]
pub struct Stats {
    pub uploaded: usize,
    pub items: usize,
    pub unchanged: usize,
    pub errors: usize,
}

pub struct Uploader {
    pub settings: Settings,
    pub contributor: String,
    pub dry_run: bool,
    pub force: bool,
    pub verbose: bool,
    pub once: bool,
    /// path -> hash of the last successfully uploaded parsed payload
    hashes: HashMap<String, String>,
    /// path -> payload hash rejected with a permanent HTTP error (avoid retry storms)
    rejected: HashMap<String, String>,
}

impl Uploader {
    pub fn new(settings: Settings, dry_run: bool, force: bool, verbose: bool, once: bool) -> Self {
        let contributor = contributor_id(settings.contributor.as_deref());
        let hashes = if dry_run {
            HashMap::new()
        } else {
            load_state()
        };
        Uploader {
            settings,
            contributor,
            dry_run,
            force,
            verbose,
            once,
            hashes,
            rejected: HashMap::new(),
        }
    }

    /// Run one check of all watched files. Returns (stats, network_error).
    pub fn run_cycle(&mut self, paths: &[PathBuf]) -> (Stats, bool) {
        let mut stats = Stats::default();
        let mut net_error = false;
        let files = find_files(paths, &self.settings.sources);
        if self.verbose {
            log(&format!("found {} file(s)", files.len()));
        }
        if files.is_empty() {
            log("no SavedVariables files found yet (open the Auction House in game, then /reload or log out)");
        }
        for f in files {
            let fname = f
                .file_name()
                .map(|n| n.to_string_lossy().into_owned())
                .unwrap_or_default();
            if is_private(&f) {
                continue;
            }
            let Some(data) = stable_read(&f) else {
                log(&format!(
                    "skip (unreadable or still being written): {}",
                    fname
                ));
                continue;
            };
            if data.len() as u64 > MAX_FILE_BYTES {
                log(&format!("skip (too large): {}", fname));
                continue;
            }
            let Some(source) = parsers::detect(&fname, &data) else {
                if self.verbose {
                    log(&format!("skip (unsupported file): {}", fname));
                }
                continue;
            };
            if !self.settings.sources.contains(&source) {
                continue;
            }
            let snap = match parsers::parse(source, &data) {
                Ok(s) => s,
                Err(e) => {
                    log(&format!("parse error in {}: {}", fname, e));
                    stats.errors += 1;
                    continue;
                }
            };
            let key = std::fs::canonicalize(&f)
                .unwrap_or_else(|_| f.clone())
                .to_string_lossy()
                .into_owned();
            let n = snap.count_items();
            let markets: Vec<String> = snap.markets.keys().cloned().collect();
            let payload_json = serde_json::to_string(&snap).unwrap_or_default();
            let payload_hash = sha256_hex(payload_json.as_bytes());
            if n == 0 {
                if self.verbose {
                    log(&format!("{}: no price data yet", fname));
                }
                continue;
            }
            if !self.force && self.hashes.get(&key) == Some(&payload_hash) {
                stats.unchanged += 1;
                if self.verbose {
                    log(&format!(
                        "{} ({}): unchanged, nothing to upload",
                        fname,
                        source.name()
                    ));
                }
                continue;
            }
            if !self.force && self.rejected.get(&key) == Some(&payload_hash) {
                continue;
            }
            let payload = IngestPayload::new(snap, &self.contributor, sha256_hex(&data));
            let parts = payload.split(UPLOAD_CHUNK_BYTES);
            let piece_note = if parts.len() > 1 {
                format!(" in {} parts", parts.len())
            } else {
                String::new()
            };
            if self.dry_run {
                log(&format!(
                    "[dry-run] {} ({}): {} items across [{}]{} -> not uploaded",
                    fname,
                    source.name(),
                    n,
                    markets.join(", "),
                    piece_note
                ));
                if self.verbose {
                    println!(
                        "{}",
                        serde_json::to_string_pretty(&parts[0]).unwrap_or_default()
                    );
                }
                self.hashes.insert(key, payload_hash);
                stats.uploaded += 1;
                stats.items += n;
                continue;
            }
            let attempts = if self.once { 3 } else { 2 };
            let mut failed: Option<UploadError> = None;
            let mut last_ok = String::new();
            for part in &parts {
                match post_with_retry(
                    &self.settings.server,
                    &part.to_json(),
                    self.settings.api_key.as_deref(),
                    attempts,
                    Duration::from_secs(2),
                ) {
                    Ok(res) => last_ok = res,
                    Err(e) => {
                        failed = Some(e);
                        break;
                    }
                }
            }
            match failed {
                None => {
                    log(&format!(
                        "uploaded {} ({}): {} items [{}]{} -> {}",
                        fname,
                        source.name(),
                        n,
                        markets.join(", "),
                        piece_note,
                        last_ok.chars().take(300).collect::<String>()
                    ));
                    self.hashes.insert(key.clone(), payload_hash);
                    self.rejected.remove(&key);
                    stats.uploaded += 1;
                    stats.items += n;
                    save_state(&self.hashes);
                }
                Some(UploadError::Transient(e)) => {
                    log(&format!("upload failed {}: {}", fname, e));
                    stats.errors += 1;
                    net_error = true;
                }
                Some(UploadError::Permanent(e)) => {
                    log(&format!("upload rejected {}: {}", fname, e));
                    stats.errors += 1;
                    self.rejected.insert(key, payload_hash);
                }
            }
        }
        (stats, net_error)
    }
}

fn state_file() -> PathBuf {
    state_dir().join("rust-state.json")
}

fn load_state() -> HashMap<String, String> {
    std::fs::read_to_string(state_file())
        .ok()
        .and_then(|s| serde_json::from_str(&s).ok())
        .unwrap_or_default()
}

fn save_state(h: &HashMap<String, String>) {
    let _ = std::fs::create_dir_all(state_dir());
    if let Ok(s) = serde_json::to_string_pretty(h) {
        let _ = std::fs::write(state_file(), s);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn payload_serialization_matches_python_shape() {
        let data = std::fs::read(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/tests/fixtures/ForeverAHScanner.lua"
        ))
        .unwrap();
        let snap = parsers::parse(Source::ForeverAh, &data).unwrap();
        let p = IngestPayload::new(snap, "abc123", sha256_hex(&data));
        let v: serde_json::Value = serde_json::from_str(&p.to_json()).unwrap();
        let keys: Vec<&str> = v.as_object().unwrap().keys().map(String::as_str).collect();
        assert_eq!(
            keys,
            vec!["source", "contributor", "built", "snapshot_hash", "markets"]
        );
        assert_eq!(v["source"], "forever_ah");
        assert_eq!(v["contributor"], "abc123");
        assert_eq!(v["built"], 1798015662i64);
        assert_eq!(v["snapshot_hash"].as_str().unwrap().len(), 64);
        let item = &v["markets"]["US PvP - Horde"]["items"]["2589"];
        let ikeys: Vec<&str> = item
            .as_object()
            .unwrap()
            .keys()
            .map(String::as_str)
            .collect();
        assert_eq!(ikeys, vec!["name", "min", "mkt", "qty", "cnt", "seen", "h"]);
        assert_eq!(
            item["h"][0],
            serde_json::json!([1798012122i64, 100, 90, 380, 28])
        );
    }

    #[test]
    fn civil_dates() {
        assert_eq!(civil_from_days(0), (1970, 1, 1));
        assert_eq!(civil_from_days(20810), (2026, 12, 23));
    }

    #[test]
    fn large_snapshot_splits_under_the_proxy_limit() {
        let mut items = std::collections::BTreeMap::new();
        for i in 0..5000 {
            let mut entry = parsers::ItemEntry::blank();
            entry.mkt = Some(1000 + i);
            entry.h =
                vec![
                    parsers::HistRow(1_700_000_000 + i, Some(1), Some(1), Some(1), Some(1));
                    40
                ];
            items.insert(i.to_string(), entry);
        }
        let mut markets = std::collections::BTreeMap::new();
        markets.insert(
            "US PvP - Alliance".into(),
            parsers::Market { items, names: None },
        );
        let payload = IngestPayload {
            source: "auctionator".into(),
            contributor: "suite".into(),
            built: Some(1),
            snapshot_hash: "abc".into(),
            markets,
            chunk: None,
        };
        assert!(payload.to_json().len() > UPLOAD_CHUNK_BYTES);
        let parts = payload.split(UPLOAD_CHUNK_BYTES);
        assert!(parts.len() > 1);
        for (i, part) in parts.iter().enumerate() {
            assert!(part.to_json().len() <= UPLOAD_CHUNK_BYTES + 4096);
            let meta = part.chunk.as_ref().unwrap();
            assert_eq!(meta.index, i);
            assert_eq!(meta.count, parts.len());
            assert_eq!(meta.of, "abc");
        }
    }

    #[test]
    fn never_lists_goonberg_terminal() {
        let dir = std::env::temp_dir().join(format!("fah-files-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(dir.join("GoonbergTerminal.lua"), b"secret").unwrap();
        std::fs::write(dir.join("ForeverAHScanner.lua"), b"x").unwrap();
        let files = find_files(std::slice::from_ref(&dir), &Source::ALL);
        assert_eq!(files.len(), 1);
        let files = find_files(&[dir.join("GoonbergTerminal.lua")], &Source::ALL);
        assert!(files.is_empty());
        assert!(parsers::detect("GoonbergTerminal.lua", b"GoonbergShareDB = {}").is_none());
        let _ = std::fs::remove_dir_all(&dir);
    }
}
