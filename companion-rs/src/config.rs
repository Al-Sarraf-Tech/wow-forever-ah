//! \`companion.json\` loading, CLI overrides and SavedVariables auto-detection.

use std::path::{Path, PathBuf};

use serde::Deserialize;

use crate::parsers::Source;

pub const CONFIG_NAME: &str = "companion.json";
pub const DEFAULT_SERVER: &str = "https://auction.appnest.cc";
pub const DEFAULT_INTERVAL: f64 = 5.0;

/// A string or a list of strings.
#[derive(Debug, Clone, Deserialize, PartialEq)]
#[serde(untagged)]
pub enum OneOrMany {
    One(String),
    Many(Vec<String>),
}

impl OneOrMany {
    pub fn into_vec(self) -> Vec<String> {
        match self {
            OneOrMany::One(s) => vec![s],
            OneOrMany::Many(v) => v,
        }
    }
}

/// Contents of \`companion.json\`. Unknown fields are ignored.
#[derive(Debug, Clone, Default, Deserialize, PartialEq)]
pub struct FileConfig {
    pub server: Option<String>,
    pub api_key: Option<String>,
    /// Legacy Python companion name for the API key.
    pub token: Option<String>,
    pub contributor: Option<String>,
    pub saved_vars_dir: Option<OneOrMany>,
    /// Legacy Python companion name for the SavedVariables folder(s).
    pub paths: Option<OneOrMany>,
    pub interval: Option<serde_json::Value>,
    pub sources: Option<OneOrMany>,
}

impl FileConfig {
    pub fn interval_secs(&self) -> Option<f64> {
        match self.interval.as_ref()? {
            serde_json::Value::Number(n) => n.as_f64(),
            serde_json::Value::String(s) => s.trim().parse().ok(),
            _ => None,
        }
    }
}

/// Parse \`companion.json\` text (a UTF-8 BOM is tolerated).
pub fn parse_config(text: &str) -> Result<FileConfig, String> {
    let text = text.trim_start_matches('\u{feff}');
    if text.trim().is_empty() {
        return Ok(FileConfig::default());
    }
    let v: serde_json::Value = serde_json::from_str(text).map_err(|e| e.to_string())?;
    if !v.is_object() {
        return Ok(FileConfig::default());
    }
    serde_json::from_value(v).map_err(|e| e.to_string())
}

pub fn load_config(path: &Path) -> Result<FileConfig, String> {
    let text = std::fs::read_to_string(path).map_err(|e| format!("{}: {}", path.display(), e))?;
    parse_config(&text).map_err(|e| format!("{}: {}", path.display(), e))
}

/// CLI values that override \`companion.json\`.
#[derive(Debug, Clone, Default)]
pub struct Overrides {
    pub server: Option<String>,
    pub api_key: Option<String>,
    pub contributor: Option<String>,
    pub saved_vars: Vec<PathBuf>,
    pub interval: Option<f64>,
    pub sources: Vec<String>,
}

/// Fully resolved runtime settings.
#[derive(Debug, Clone)]
pub struct Settings {
    pub server: String,
    pub api_key: Option<String>,
    pub contributor: Option<String>,
    pub saved_vars: Vec<PathBuf>,
    pub interval: f64,
    pub sources: Vec<Source>,
    pub config_path: Option<PathBuf>,
}

pub fn home_dir() -> Option<PathBuf> {
    std::env::var_os("HOME")
        .filter(|h| !h.is_empty())
        .or_else(|| std::env::var_os("USERPROFILE").filter(|h| !h.is_empty()))
        .map(PathBuf::from)
}

pub fn expand_home(p: &str) -> PathBuf {
    if let Some(rest) = p.strip_prefix("~/").or_else(|| p.strip_prefix("~\\")) {
        if let Some(h) = home_dir() {
            return h.join(rest);
        }
    }
    if p == "~" {
        if let Some(h) = home_dir() {
            return h;
        }
    }
    PathBuf::from(p)
}

/// Candidate locations for \`companion.json\`: next to the executable, the
/// current directory, then \`companion-rs/\` parents.
pub fn config_candidates() -> Vec<PathBuf> {
    let mut out = Vec::new();
    if let Ok(exe) = std::env::current_exe() {
        if let Some(dir) = exe.parent() {
            out.push(dir.join(CONFIG_NAME));
        }
    }
    if let Ok(cwd) = std::env::current_dir() {
        out.push(cwd.join(CONFIG_NAME));
    }
    let mut seen = Vec::new();
    out.retain(|p| {
        if seen.contains(p) {
            false
        } else {
            seen.push(p.clone());
            true
        }
    });
    out
}

pub fn find_config(explicit: Option<&Path>) -> Option<PathBuf> {
    if let Some(p) = explicit {
        return p.is_file().then(|| p.to_path_buf());
    }
    if let Some(env) = std::env::var_os("FAH_CONFIG") {
        let p = expand_home(&env.to_string_lossy());
        return p.is_file().then_some(p);
    }
    config_candidates().into_iter().find(|p| p.is_file())
}

fn non_empty(s: Option<String>) -> Option<String> {
    s.map(|s| s.trim().to_string()).filter(|s| !s.is_empty())
}

/// Merge CLI overrides, \`companion.json\` and environment variables.
/// Priority: CLI > companion.json > environment > defaults.
pub fn resolve(
    file: &FileConfig,
    cfg_path: Option<PathBuf>,
    o: &Overrides,
) -> Result<Settings, String> {
    let env = |k: &str| non_empty(std::env::var(k).ok());
    let server = non_empty(o.server.clone())
        .or_else(|| non_empty(file.server.clone()))
        .or_else(|| env("FAH_SERVER"))
        .unwrap_or_else(|| DEFAULT_SERVER.to_string());
    let server = server.trim_end_matches('/').to_string();
    if !(server.starts_with("http://") || server.starts_with("https://")) {
        return Err(format!(
            "server URL must start with http:// or https:// (got '{}')",
            server
        ));
    }
    let api_key = non_empty(o.api_key.clone())
        .or_else(|| non_empty(file.api_key.clone()))
        .or_else(|| non_empty(file.token.clone()))
        .or_else(|| env("FAH_TOKEN"))
        .or_else(|| env("INGEST_API_KEY"));
    let contributor =
        non_empty(o.contributor.clone()).or_else(|| non_empty(file.contributor.clone()));
    if let Some(c) = &contributor {
        let ok = c.len() <= 64
            && c.chars()
                .all(|ch| ch.is_ascii_alphanumeric() || "_-:.".contains(ch));
        if !ok {
            return Err(
                "contributor must be 1-64 characters of letters, digits, '_', '-', ':' or '.'"
                    .into(),
            );
        }
    }
    let interval = o
        .interval
        .or_else(|| file.interval_secs())
        .unwrap_or(DEFAULT_INTERVAL);
    if !(interval.is_finite() && interval > 0.0) {
        return Err("interval must be a positive number of seconds".into());
    }
    let mut saved_vars: Vec<PathBuf> = o.saved_vars.clone();
    if saved_vars.is_empty() {
        let cfg_dirs = file
            .saved_vars_dir
            .clone()
            .or_else(|| file.paths.clone())
            .map(OneOrMany::into_vec)
            .unwrap_or_default();
        saved_vars = cfg_dirs
            .iter()
            .filter(|s| !s.trim().is_empty())
            .map(|s| expand_home(s.trim()))
            .collect();
    }
    let mut source_names: Vec<String> = o.sources.clone();
    if source_names.is_empty() {
        source_names = file
            .sources
            .clone()
            .map(OneOrMany::into_vec)
            .unwrap_or_default();
    }
    let mut sources = Vec::new();
    for n in source_names
        .iter()
        .flat_map(|s| s.split(','))
        .map(str::trim)
        .filter(|s| !s.is_empty())
    {
        let s = Source::parse_name(n).ok_or_else(|| {
            format!(
                "unknown source '{}' (use forever_ah, goonberg_share, auctionator, tsm)",
                n
            )
        })?;
        if !sources.contains(&s) {
            sources.push(s);
        }
    }
    if sources.is_empty() {
        sources = Source::ALL.to_vec();
    }
    Ok(Settings {
        server,
        api_key,
        contributor,
        saved_vars,
        interval,
        sources,
        config_path: cfg_path,
    })
}

// ------------------------------------------------------------------ discovery

fn list_dirs(p: &Path) -> Vec<PathBuf> {
    let mut v: Vec<PathBuf> = match std::fs::read_dir(p) {
        Ok(rd) => rd
            .filter_map(|e| e.ok())
            .map(|e| e.path())
            .filter(|p| p.is_dir())
            .collect(),
        Err(_) => Vec::new(),
    };
    v.sort();
    v
}

/// Expand a path pattern whose components may be \`*\` (single path segment).
fn glob_dirs(pattern: &Path) -> Vec<PathBuf> {
    let mut current = vec![PathBuf::new()];
    let mut saw_prefix = false;
    for comp in pattern.components() {
        use std::path::Component::*;
        match comp {
            Prefix(_) => {
                current = vec![PathBuf::from(comp.as_os_str())];
                saw_prefix = true;
            }
            RootDir => {
                if saw_prefix {
                    // `C:` then `\` must stay `C:\`. Replacing the prefix with `\`
                    // drops the drive and the search misses every Windows folder.
                    for base in &mut current {
                        let mut text = base.as_os_str().to_os_string();
                        text.push(std::path::MAIN_SEPARATOR.to_string());
                        *base = PathBuf::from(text);
                    }
                } else {
                    current = vec![PathBuf::from(comp.as_os_str())];
                }
            }
            Normal(c) if c == "*" => {
                let mut next = Vec::new();
                for base in &current {
                    let dir = if base.as_os_str().is_empty() {
                        Path::new(".")
                    } else {
                        base.as_path()
                    };
                    next.extend(list_dirs(dir));
                }
                current = next;
            }
            other => {
                for base in &mut current {
                    base.push(other.as_os_str());
                }
            }
        }
    }
    current.into_iter().filter(|p| p.is_dir()).collect()
}

fn join_all(base: &Path, parts: &[&str]) -> PathBuf {
    let mut p = base.to_path_buf();
    for s in parts {
        p.push(s);
    }
    p
}

/// WoW client folders that may hold SavedVariables. Forever is always first.
const WOW_VARIANTS: [&str; 5] = [
    "_forever_",
    "_classic_era_",
    "_classic_",
    "_anniversary_",
    "_retail_",
];

/// Candidate SavedVariables path patterns for the current platform.
pub fn candidate_patterns() -> Vec<PathBuf> {
    let home = home_dir().unwrap_or_else(|| PathBuf::from("."));
    let mut pats = Vec::new();
    let sv = ["WTF", "Account", "*", "SavedVariables"];
    if cfg!(target_os = "windows") {
        let mut bases: Vec<PathBuf> = Vec::new();
        for var in ["ProgramFiles(x86)", "ProgramFiles"] {
            if let Some(b) = std::env::var_os(var) {
                bases.push(PathBuf::from(b));
            }
        }
        for d in ["C:/", "D:/", "E:/"] {
            bases.push(PathBuf::from(d));
        }
        for b in bases {
            for v in WOW_VARIANTS {
                for mid in [
                    vec!["World of Warcraft"],
                    vec!["Games", "World of Warcraft"],
                    vec!["Battle.net", "World of Warcraft"],
                ] {
                    let mut parts = mid.clone();
                    parts.push(v);
                    parts.extend(sv);
                    pats.push(join_all(&b, &parts));
                }
            }
        }
    } else if cfg!(target_os = "macos") {
        for v in WOW_VARIANTS {
            pats.push(join_all(
                Path::new("/Applications/World of Warcraft"),
                &[v, sv[0], sv[1], sv[2], sv[3]],
            ));
            pats.push(join_all(
                &home,
                &[
                    "Applications",
                    "World of Warcraft",
                    v,
                    sv[0],
                    sv[1],
                    sv[2],
                    sv[3],
                ],
            ));
            // CrossOver / Wine / Whisky / Sikarugir bottles
            for bottle in [
                vec![
                    "Library",
                    "Application Support",
                    "CrossOver",
                    "Bottles",
                    "*",
                ],
                vec![
                    "Library",
                    "Application Support",
                    "com.isaacmarovitz.Whisky",
                    "Bottles",
                    "*",
                ],
                vec![
                    "Library",
                    "Containers",
                    "com.isaacmarovitz.Whisky",
                    "Bottles",
                    "*",
                ],
            ] {
                let mut parts = bottle;
                parts.extend(["drive_c", "Program Files (x86)", "World of Warcraft", v]);
                parts.extend(sv);
                pats.push(join_all(&home, &parts));
            }
            pats.push(join_all(
                &home,
                &[
                    ".wine",
                    "drive_c",
                    "Program Files (x86)",
                    "World of Warcraft",
                    v,
                    sv[0],
                    sv[1],
                    sv[2],
                    sv[3],
                ],
            ));
        }
    }
    // Linux (native launchers, Lutris, Bottles, Steam Proton, generic Wine prefixes)
    // are also checked on macOS-like systems? Only on non-Windows unix.
    if cfg!(unix) {
        for v in WOW_VARIANTS {
            let tail = [
                "drive_c",
                "Program Files (x86)",
                "World of Warcraft",
                v,
                sv[0],
                sv[1],
                sv[2],
                sv[3],
            ];
            let prefixes: [Vec<&str>; 6] = [
                vec!["/mnt/*", "Games", "*"],
                vec!["/mnt/*", "*", "Games", "*"],
                vec!["Games", "*"],
                vec![".wine"],
                vec![
                    ".local",
                    "share",
                    "Steam",
                    "steamapps",
                    "compatdata",
                    "*",
                    "pfx",
                ],
                vec![".steam", "steam", "steamapps", "compatdata", "*", "pfx"],
            ];
            for pre in prefixes {
                let mut p = PathBuf::new();
                let absolute = pre[0].starts_with('/');
                for (i, c) in pre.iter().enumerate() {
                    if i == 0 && absolute {
                        p = PathBuf::from("/").join(c.trim_start_matches('/'));
                    } else {
                        p.push(c);
                    }
                }
                if !absolute {
                    p = home.join(p);
                }
                let mut full = p;
                for t in tail {
                    full.push(t);
                }
                pats.push(full);
            }
            // Lutris default with Battle.net: ~/Games/battlenet/... (covered by Games/*), plus Bottles
            let mut b = home.join(".var/app/com.usebottles.bottles/data/bottles/bottles/*");
            for t in tail {
                b.push(t);
            }
            pats.push(b);
            // Plain (non-Wine) installs such as /opt or ~/Games
            pats.push(join_all(
                Path::new("/opt/World of Warcraft"),
                &[v, sv[0], sv[1], sv[2], sv[3]],
            ));
        }
    }
    pats
}

/// Auto-detect SavedVariables folders, Forever folders first.
pub fn detect_saved_vars() -> Vec<PathBuf> {
    let mut found: Vec<PathBuf> = Vec::new();
    for pat in candidate_patterns() {
        for hit in glob_dirs(&pat) {
            if !found.contains(&hit) {
                found.push(hit);
            }
        }
    }
    found.sort_by(|a, b| {
        let fa = !a.to_string_lossy().contains("_forever_");
        let fb = !b.to_string_lossy().contains("_forever_");
        fa.cmp(&fb).then_with(|| a.cmp(b))
    });
    found
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn loads_companion_json_fields() {
        let cfg = parse_config(
            r#"{"server": "https://auction.appnest.cc/", "api_key": "k123", "contributor": "jamal-pc",
                "saved_vars_dir": "/games/wow/_forever_/WTF/Account/X/SavedVariables", "interval": 10,
                "sources": ["forever_ah", "auctionator"]}"#,
        )
        .unwrap();
        let s = resolve(&cfg, None, &Overrides::default()).unwrap();
        assert_eq!(s.server, "https://auction.appnest.cc");
        assert_eq!(s.api_key.as_deref(), Some("k123"));
        assert_eq!(s.contributor.as_deref(), Some("jamal-pc"));
        assert_eq!(
            s.saved_vars,
            vec![PathBuf::from(
                "/games/wow/_forever_/WTF/Account/X/SavedVariables"
            )]
        );
        assert_eq!(s.interval, 10.0);
        assert_eq!(s.sources, vec![Source::ForeverAh, Source::Auctionator]);
    }

    #[test]
    fn defaults_and_bom_and_legacy_keys() {
        let cfg = parse_config(
            "\u{feff}{\"token\": \"legacy\", \"paths\": [\"/a\", \"/b\"], \"interval\": \"15\"}",
        )
        .unwrap();
        let s = resolve(&cfg, None, &Overrides::default()).unwrap();
        assert_eq!(s.api_key.as_deref(), Some("legacy"));
        assert_eq!(s.saved_vars.len(), 2);
        assert_eq!(s.interval, 15.0);
        assert_eq!(s.sources.len(), 4);
        let s = resolve(&FileConfig::default(), None, &Overrides::default()).unwrap();
        assert_eq!(s.interval, DEFAULT_INTERVAL);
    }

    #[test]
    fn cli_overrides_file() {
        let cfg =
            parse_config(r#"{"server": "http://a", "api_key": "file", "interval": 60}"#).unwrap();
        let o = Overrides {
            server: Some("http://b/".into()),
            api_key: Some("cli".into()),
            contributor: Some("c1".into()),
            saved_vars: vec![PathBuf::from("/cli")],
            interval: Some(5.0),
            sources: vec!["tsm".into()],
        };
        let s = resolve(&cfg, None, &o).unwrap();
        assert_eq!(s.server, "http://b");
        assert_eq!(s.api_key.as_deref(), Some("cli"));
        assert_eq!(s.contributor.as_deref(), Some("c1"));
        assert_eq!(s.saved_vars, vec![PathBuf::from("/cli")]);
        assert_eq!(s.interval, 5.0);
        assert_eq!(s.sources, vec![Source::Tsm]);
    }

    #[test]
    fn rejects_bad_values() {
        let cfg = parse_config(r#"{"server": "ftp://x"}"#).unwrap();
        assert!(resolve(&cfg, None, &Overrides::default()).is_err());
        let o = Overrides {
            interval: Some(0.0),
            ..Default::default()
        };
        assert!(resolve(&FileConfig::default(), None, &o).is_err());
        let o = Overrides {
            sources: vec!["nope".into()],
            ..Default::default()
        };
        assert!(resolve(&FileConfig::default(), None, &o).is_err());
        let o = Overrides {
            contributor: Some("bad name!".into()),
            ..Default::default()
        };
        assert!(resolve(&FileConfig::default(), None, &o).is_err());
        assert!(parse_config("{not json").is_err());
    }

    #[test]
    fn glob_matches_star_segments() {
        let root = std::env::temp_dir().join(format!("fah-glob-{}", std::process::id()));
        let sv = root.join("Games/battlenet/drive_c/Program Files (x86)/World of Warcraft/_forever_/WTF/Account/1234#1/SavedVariables");
        std::fs::create_dir_all(&sv).unwrap();
        let pat = root.join("Games/*/drive_c/Program Files (x86)/World of Warcraft/_forever_/WTF/Account/*/SavedVariables");
        assert_eq!(glob_dirs(&pat), vec![sv]);
        let _ = std::fs::remove_dir_all(&root);
    }
}
