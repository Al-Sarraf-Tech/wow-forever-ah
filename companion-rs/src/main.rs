//! Forever AH companion: command-line entry point.

use std::io::{IsTerminal, Write};
use std::path::PathBuf;
use std::time::Duration;

use clap::Parser;

use forever_ah_companion::config::{self, Overrides, CONFIG_NAME};
use forever_ah_companion::uploader::{log, Uploader, MAX_BACKOFF_SEC};

#[derive(Parser, Debug)]
#[command(
    name = "forever-ah-companion",
    version,
    about = "Uploads WoW Forever auction prices from SavedVariables to the Forever AH server.",
    long_about = "Watches your WoW Forever SavedVariables folder for ForeverAHScanner.lua, GoonbergShare.lua, \
Auctionator.lua and TradeSkillMaster.lua, reads prices only (Lua is never executed) and uploads new \
snapshots to POST {server}/api/v1/ingest. GoonbergTerminal.lua is never read.\n\n\
Settings come from companion.json (next to this program or in the current folder); CLI flags override it."
)]
struct Cli {
    /// Server base URL, e.g. https://forever-ah.appnest.cc
    #[arg(long, value_name = "URL")]
    server: Option<String>,

    /// Ingest API key (sent as the X-API-Key header)
    #[arg(long, value_name = "KEY")]
    api_key: Option<String>,

    /// Contributor name/id reported to the server (default: random anonymous id)
    #[arg(long, value_name = "NAME")]
    contributor: Option<String>,

    /// SavedVariables folder (or WoW folder, or a specific .lua file). Repeatable.
    #[arg(long = "saved-vars", value_name = "DIR", alias = "path")]
    saved_vars: Vec<PathBuf>,

    /// Seconds between checks (default 5)
    #[arg(long, value_name = "SECONDS")]
    interval: Option<f64>,

    /// Only use these sources (repeatable or comma-separated):
    /// forever_ah, goonberg_share, auctionator, tsm
    #[arg(long, value_name = "SOURCE")]
    source: Vec<String>,

    /// Check once and exit
    #[arg(long)]
    once: bool,

    /// Parse and report, but do not upload
    #[arg(long)]
    dry_run: bool,

    /// Create companion.json (asks for settings when run in a terminal)
    #[arg(long)]
    init: bool,

    /// Re-upload even if the parsed prices are unchanged
    #[arg(long)]
    force: bool,

    /// Print detected SavedVariables folders and exit
    #[arg(long)]
    list_paths: bool,

    /// Path to companion.json (auto-detected if omitted)
    #[arg(long, value_name = "FILE")]
    config: Option<PathBuf>,

    /// Print more detail, including dry-run payloads
    #[arg(short, long)]
    verbose: bool,
}

fn prompt(label: &str, default: &str, secret_keep: bool) -> String {
    let hint = if default.is_empty() {
        String::new()
    } else if secret_keep {
        " [keep current]".to_string()
    } else {
        format!(" [{}]", default)
    };
    print!("{}{}: ", label, hint);
    let _ = std::io::stdout().flush();
    let mut line = String::new();
    if std::io::stdin().read_line(&mut line).is_err() {
        return default.to_string();
    }
    let line = line.trim().to_string();
    if line.is_empty() {
        default.to_string()
    } else {
        line
    }
}

fn run_init(cli: &Cli) -> i32 {
    let path = cli.config.clone().unwrap_or_else(|| {
        std::env::current_exe()
            .ok()
            .and_then(|e| e.parent().map(|d| d.join(CONFIG_NAME)))
            .unwrap_or_else(|| PathBuf::from(CONFIG_NAME))
    });
    let existing: serde_json::Value = std::fs::read_to_string(&path)
        .ok()
        .and_then(|t| serde_json::from_str(t.trim_start_matches('\u{feff}')).ok())
        .unwrap_or_else(|| serde_json::json!({}));
    let get = |k: &str| {
        existing
            .get(k)
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string()
    };

    let detected = config::detect_saved_vars();
    let mut server = cli.server.clone().unwrap_or_else(|| {
        let s = get("server");
        if s.is_empty() {
            config::DEFAULT_SERVER.to_string()
        } else {
            s
        }
    });
    let mut api_key = cli.api_key.clone().unwrap_or_else(|| {
        let k = get("api_key");
        if k.is_empty() {
            get("token")
        } else {
            k
        }
    });
    let mut contributor = cli
        .contributor
        .clone()
        .unwrap_or_else(|| get("contributor"));
    let mut saved: Vec<String> = cli
        .saved_vars
        .iter()
        .map(|p| p.to_string_lossy().into_owned())
        .collect();
    if saved.is_empty() {
        if let Some(v) = existing.get("saved_vars_dir") {
            match v {
                serde_json::Value::String(s) if !s.is_empty() => saved.push(s.clone()),
                serde_json::Value::Array(a) => {
                    saved.extend(a.iter().filter_map(|x| x.as_str().map(String::from)))
                }
                _ => {}
            }
        }
    }
    let interval = cli.interval.unwrap_or_else(|| {
        existing
            .get("interval")
            .and_then(|v| v.as_f64())
            .unwrap_or(config::DEFAULT_INTERVAL)
    });

    if std::io::stdin().is_terminal() {
        println!("================================================================");
        println!("  FOREVER AH COMPANION - first-time setup");
        println!("================================================================");
        loop {
            server = prompt("Server URL", &server, false);
            if server.starts_with("http://") || server.starts_with("https://") {
                break;
            }
            println!("  Please enter a full URL starting with http:// or https://");
        }
        api_key = prompt("API key (optional, press Enter to skip)", &api_key, true);
        contributor = prompt("Contributor name (optional)", &contributor, true);
        if !detected.is_empty() {
            println!("Detected SavedVariables folders:");
            for (i, d) in detected.iter().enumerate() {
                println!("  {}) {}", i + 1, d.display());
            }
        }
        let default_sv = if saved.is_empty() {
            detected
                .first()
                .map(|d| d.to_string_lossy().into_owned())
                .unwrap_or_default()
        } else {
            saved.join(",")
        };
        let answer = prompt(
            "SavedVariables folder (blank = auto-detect every run)",
            &default_sv,
            false,
        );
        saved = answer
            .split(',')
            .map(|s| s.trim().to_string())
            .filter(|s| !s.is_empty())
            .collect();
    } else if saved.is_empty() {
        if let Some(d) = detected
            .iter()
            .find(|d| d.to_string_lossy().contains("_forever_"))
        {
            saved.push(d.to_string_lossy().into_owned());
        }
    }

    let mut obj = existing.as_object().cloned().unwrap_or_default();
    obj.insert(
        "server".into(),
        serde_json::json!(server.trim_end_matches('/')),
    );
    obj.insert("api_key".into(), serde_json::json!(api_key));
    if !contributor.is_empty() {
        obj.insert("contributor".into(), serde_json::json!(contributor));
    }
    let sv_value = match saved.len() {
        0 => serde_json::json!(""),
        1 => serde_json::json!(saved[0]),
        _ => serde_json::json!(saved),
    };
    obj.insert("saved_vars_dir".into(), sv_value);
    obj.insert("interval".into(), serde_json::json!(interval));
    obj.entry("sources".to_string()).or_insert_with(|| {
        serde_json::json!(["forever_ah", "goonberg_share", "auctionator", "tsm"])
    });

    if let Some(parent) = path.parent() {
        if !parent.as_os_str().is_empty() {
            let _ = std::fs::create_dir_all(parent);
        }
    }
    let text =
        serde_json::to_string_pretty(&serde_json::Value::Object(obj)).unwrap_or_default() + "\n";
    if let Err(e) = std::fs::write(&path, text) {
        eprintln!("error: could not write {}: {}", path.display(), e);
        return 1;
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let _ = std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o600));
        // may hold an API key
    }
    println!("Saved {}", path.display());
    0
}

fn main() {
    let cli = Cli::parse();

    if cli.list_paths {
        let found = config::detect_saved_vars();
        if found.is_empty() {
            println!("No SavedVariables folders detected.");
        }
        for p in found {
            println!("{}", p.display());
        }
        return;
    }

    if cli.init {
        std::process::exit(run_init(&cli));
    }

    let cfg_path = config::find_config(cli.config.as_deref());
    if let Some(c) = &cli.config {
        if cfg_path.is_none() {
            eprintln!("error: config file {} not found", c.display());
            std::process::exit(2);
        }
    }
    let file_cfg = match cfg_path.as_deref().map(config::load_config) {
        Some(Ok(c)) => c,
        Some(Err(e)) => {
            eprintln!("warning: could not read config: {}", e);
            Default::default()
        }
        None => Default::default(),
    };
    let overrides = Overrides {
        server: cli.server.clone(),
        api_key: cli.api_key.clone(),
        contributor: cli.contributor.clone(),
        saved_vars: cli
            .saved_vars
            .iter()
            .map(|p| config::expand_home(&p.to_string_lossy()))
            .collect(),
        interval: cli.interval,
        sources: cli.source.clone(),
    };
    let settings = match config::resolve(&file_cfg, cfg_path.clone(), &overrides) {
        Ok(s) => s,
        Err(e) => {
            eprintln!("error: {}", e);
            std::process::exit(2);
        }
    };

    let mut paths = settings.saved_vars.clone();
    let auto = paths.is_empty();
    if auto {
        paths = config::detect_saved_vars();
    }
    if paths.is_empty() {
        log(&format!(
            "No SavedVariables folder found. Pass --saved-vars <WoW>/_forever_/WTF/Account/<account>/SavedVariables \
             or set \"saved_vars_dir\" in {}, or run --init.",
            CONFIG_NAME
        ));
        std::process::exit(2);
    }

    println!("Forever AH companion v{}", env!("CARGO_PKG_VERSION"));
    println!(
        "  Config      : {}",
        cfg_path
            .as_ref()
            .map(|p| p.display().to_string())
            .unwrap_or_else(|| "(none - defaults / CLI flags)".into())
    );
    println!(
        "  Server      : {}{}",
        settings.server,
        if cli.dry_run {
            "   (DRY RUN - nothing is uploaded)"
        } else {
            ""
        }
    );
    println!(
        "  API key     : {}",
        if settings.api_key.is_some() {
            "set"
        } else {
            "none"
        }
    );
    println!(
        "  Sources     : {}",
        settings
            .sources
            .iter()
            .map(|s| s.name())
            .collect::<Vec<_>>()
            .join(", ")
    );
    if !cli.once {
        println!("  Check every : {}s   (Ctrl+C to stop)", settings.interval);
    }
    for p in &paths {
        let tag = if p.to_string_lossy().contains("_forever_") {
            " [_forever_]"
        } else {
            ""
        };
        println!(
            "  Watching    : {}{}{}",
            p.display(),
            tag,
            if auto { " (auto-detected)" } else { "" }
        );
    }

    let mut up = Uploader::new(
        settings.clone(),
        cli.dry_run,
        cli.force,
        cli.verbose,
        cli.once,
    );
    println!("  Contributor : {}", up.contributor);

    let mut failures = 0u32;
    loop {
        let (stats, net_error) = up.run_cycle(&paths);
        if cli.verbose || cli.once {
            log(&format!(
                "check done: {} uploaded ({} item rows), {} unchanged, {} error(s)",
                stats.uploaded, stats.items, stats.unchanged, stats.errors
            ));
        }
        let wait = if net_error {
            failures += 1;
            let w = (settings.interval.max(5.0) * 2f64.powi((failures - 1).min(16) as i32))
                .min(MAX_BACKOFF_SEC);
            log(&format!(
                "network error: retrying in {}s (attempt {})",
                w, failures
            ));
            w
        } else {
            failures = 0;
            settings.interval.max(1.0)
        };
        if cli.once {
            std::process::exit(if stats.errors > 0 && stats.uploaded == 0 {
                1
            } else {
                0
            });
        }
        std::thread::sleep(Duration::from_secs_f64(wait));
    }
}
