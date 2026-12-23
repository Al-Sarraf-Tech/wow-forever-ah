//! Parser tests against the shared SavedVariables fixtures. The expected JSON
//! files were produced by the Python companion parsers for the same inputs.

use std::path::PathBuf;

use forever_ah_companion::parsers::{detect, parse, Source};

fn fixture(name: &str) -> Vec<u8> {
    let p = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("tests/fixtures")
        .join(name);
    std::fs::read(p).unwrap()
}

fn expected(name: &str) -> serde_json::Value {
    let p = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("tests/fixtures")
        .join(format!("expected_{}.json", name));
    serde_json::from_str(&std::fs::read_to_string(p).unwrap()).unwrap()
}

fn check(file: &str, source: Source) {
    let data = fixture(file);
    assert_eq!(detect(file, &data), Some(source), "detection for {}", file);
    let snap = parse(source, &data).unwrap();
    let got = serde_json::to_value(&snap).unwrap();
    let want = expected(file);
    assert_eq!(got, want, "snapshot mismatch for {}", file);
}

#[test]
fn forever_ah_fixture() {
    check("ForeverAHScanner.lua", Source::ForeverAh);
    let snap = parse(Source::ForeverAh, &fixture("ForeverAHScanner.lua")).unwrap();
    let it = &snap.markets["US PvP - Horde"].items["2589"];
    assert_eq!(it.name.as_deref(), Some("Linen Cloth"));
    assert_eq!(
        (it.min, it.mkt, it.qty, it.cnt),
        (Some(95), Some(110), Some(420), Some(31))
    );
    assert_eq!(it.h.len(), 3);
}

#[test]
fn goonberg_share_fixture() {
    check("GoonbergShare.lua", Source::GoonbergShare);
    let snap = parse(Source::GoonbergShare, &fixture("GoonbergShare.lua")).unwrap();
    // flat history t, price, qty, sold, ...
    assert_eq!(snap.markets["US PvP - Horde"].items["2589"].h.len(), 2);
    // rows of arrays
    assert_eq!(
        snap.markets["US PvP - Neutral AH"].items["13468"].mkt,
        Some(450000)
    );
}

#[test]
fn goonberg_terminal_is_never_parsed() {
    let data = fixture("GoonbergTerminal.lua");
    assert_eq!(detect("GoonbergTerminal.lua", &data), None);
    assert_eq!(detect("goonbergterminal.LUA", &data), None);
}

#[test]
fn auctionator_legacy_fixture() {
    check("Auctionator.lua", Source::Auctionator);
    let snap = parse(Source::Auctionator, &fixture("Auctionator.lua")).unwrap();
    let m = &snap.markets["ForeverRealm - Alliance"];
    assert_eq!(m.items["2589"].h.len(), 2);
    assert!(m.names.as_ref().unwrap().contains_key("Peacebloom"));
    assert!(!snap.markets.contains_key("__dbversion"));
}

#[test]
fn auctionator_v360_cbor_fixture() {
    check("Auctionator_v360.lua", Source::Auctionator);
}

#[test]
fn auctionator_dbversion6_records() {
    let src = br#"
AUCTIONATOR_PRICE_DATABASE = {
  ["__dbversion"] = 6,
  ["RealmX"] = {
    ["2589"] = { ["m"] = 120, ["l"] = { [2540] = 110 }, ["h"] = { [2540] = 125, [2541] = 120 }, ["a"] = { [2541] = 300 } },
  },
}
"#;
    let snap = parse(Source::Auctionator, src).unwrap();
    let it = &snap.markets["RealmX"].items["2589"];
    assert_eq!(it.mkt, Some(120));
    assert_eq!(it.h.len(), 2);
    assert_eq!(it.h[0].0, 1_577_836_800 + 2540 * 86400);
    assert_eq!(it.qty, Some(300));
}

#[test]
fn tsm_fixture() {
    check("TradeSkillMaster.lua", Source::Tsm);
    let snap = parse(Source::Tsm, &fixture("TradeSkillMaster.lua")).unwrap();
    // character scope and accounting data are never emitted
    let json = serde_json::to_string(&snap).unwrap();
    assert!(!json.contains("99999"));
    assert!(!json.contains("Secretchar"));
    assert!(!json.contains("Buyername"));
    assert!(snap.markets.contains_key("ForeverRealm - Horde"));
    assert!(snap.markets.contains_key("TSM Region"));
}

#[test]
fn missing_global_is_an_error() {
    assert!(parse(Source::ForeverAh, b"Other = {}").is_err());
    assert!(parse(Source::Tsm, b"").is_err());
}

#[test]
fn source_names() {
    assert_eq!(Source::parse_name("TSM"), Some(Source::Tsm));
    assert_eq!(
        Source::parse_name("Auctionator.lua"),
        Some(Source::Auctionator)
    );
    assert_eq!(Source::parse_name("goonberg"), Some(Source::GoonbergShare));
    assert_eq!(Source::parse_name("nope"), None);
}
