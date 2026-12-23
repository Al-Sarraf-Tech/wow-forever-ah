//! Prices-only parsers for the supported SavedVariables files.
//!
//! Every parser returns the same normalized snapshot used by the Python
//! companion and accepted by \`POST /api/v1/ingest\`:
//!
//! \`\`\`json
//! { "source": "forever_ah", "built": 1798000000,
//!   "markets": { "US PvP - Horde": { "items": {
//!       "2589": { "name": "Linen Cloth", "min": 95, "mkt": 110, "qty": 420,
//!                 "cnt": 31, "seen": 1798015662, "h": [[t, mkt, min, qty, cnt]] } } } } }
//! \`\`\`
//!
//! All prices are integer copper per unit.

use std::collections::{BTreeMap, HashMap};

use serde::Serialize;

use crate::lua::{get_global, parse_saved_variables, LuaKey, LuaTable, LuaValue};

#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct HistRow(
    pub i64,
    pub Option<i64>,
    pub Option<i64>,
    pub Option<i64>,
    pub Option<i64>,
);

#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct ItemEntry {
    pub name: Option<String>,
    pub min: Option<i64>,
    pub mkt: Option<i64>,
    pub qty: Option<i64>,
    pub cnt: Option<i64>,
    pub seen: Option<i64>,
    pub h: Vec<HistRow>,
}

impl ItemEntry {
    pub fn blank() -> Self {
        ItemEntry {
            name: None,
            min: None,
            mkt: None,
            qty: None,
            cnt: None,
            seen: None,
            h: Vec::new(),
        }
    }
}

#[derive(Debug, Clone, Default, PartialEq, Serialize)]
pub struct Market {
    pub items: BTreeMap<String, ItemEntry>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub names: Option<BTreeMap<String, ItemEntry>>,
}

#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Snapshot {
    pub source: String,
    pub built: Option<i64>,
    pub markets: BTreeMap<String, Market>,
}

impl Snapshot {
    /// Number of item price rows across all markets (items + names).
    pub fn count_items(&self) -> usize {
        self.markets
            .values()
            .map(|m| m.items.len() + m.names.as_ref().map_or(0, |n| n.len()))
            .sum()
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Source {
    ForeverAh,
    GoonbergShare,
    Auctionator,
    Tsm,
}

impl Source {
    pub const ALL: [Source; 4] = [
        Source::ForeverAh,
        Source::GoonbergShare,
        Source::Auctionator,
        Source::Tsm,
    ];

    pub fn name(self) -> &'static str {
        match self {
            Source::ForeverAh => "forever_ah",
            Source::GoonbergShare => "goonberg_share",
            Source::Auctionator => "auctionator",
            Source::Tsm => "tsm",
        }
    }

    pub fn filename(self) -> &'static str {
        match self {
            Source::ForeverAh => "ForeverAHScanner.lua",
            Source::GoonbergShare => "GoonbergShare.lua",
            Source::Auctionator => "Auctionator.lua",
            Source::Tsm => "TradeSkillMaster.lua",
        }
    }

    fn global(self) -> &'static str {
        match self {
            Source::ForeverAh => "ForeverAHScannerDB",
            Source::GoonbergShare => "GoonbergShareDB",
            Source::Auctionator => "AUCTIONATOR_PRICE_DATABASE",
            Source::Tsm => "TradeSkillMasterDB",
        }
    }

    /// Resolve a source by source name, file name or common alias (case-insensitive).
    pub fn parse_name(s: &str) -> Option<Source> {
        let s = s.trim().to_ascii_lowercase();
        Source::ALL
            .into_iter()
            .find(|src| {
                s == src.name()
                    || s == src.filename().to_ascii_lowercase()
                    || s == src.filename().trim_end_matches(".lua").to_ascii_lowercase()
            })
            .or(match s.as_str() {
                "goonberg" => Some(Source::GoonbergShare),
                "tradeskillmaster" => Some(Source::Tsm),
                "forever" | "foreverahscanner" => Some(Source::ForeverAh),
                _ => None,
            })
    }
}

/// Detect which parser handles a file. \`GoonbergTerminal.lua\` is never handled.
pub fn detect(filename: &str, data: &[u8]) -> Option<Source> {
    let lower = filename.to_ascii_lowercase();
    if lower == crate::PRIVATE_FILE {
        return None;
    }
    if let Some(s) = Source::ALL
        .into_iter()
        .find(|s| s.filename().eq_ignore_ascii_case(&lower))
    {
        return Some(s);
    }
    let head = &data[..data.len().min(2_000_000)];
    Source::ALL.into_iter().find(|s| {
        let g = s.global().as_bytes();
        contains(head, &[g, b" "].concat()) || contains(head, &[g, b"="].concat())
    })
}

fn contains(hay: &[u8], needle: &[u8]) -> bool {
    hay.windows(needle.len()).any(|w| w == needle)
}

/// Parse raw file bytes with the given source parser.
pub fn parse(source: Source, data: &[u8]) -> Result<Snapshot, String> {
    match source {
        Source::ForeverAh => parse_forever_ah(data),
        Source::GoonbergShare => parse_goonberg_share(data),
        Source::Auctionator => parse_auctionator(data),
        Source::Tsm => parse_tsm(data),
    }
}

// ------------------------------------------------------------------ helpers

/// Python-like \`as_int\`: numbers are rounded, numeric strings parsed, bools rejected.
pub fn as_int(v: &LuaValue) -> Option<i64> {
    match v {
        LuaValue::Int(i) => Some(*i),
        LuaValue::Float(f) => {
            if f.is_finite() {
                Some(py_round(*f))
            } else {
                None
            }
        }
        LuaValue::Str(s) => {
            let t = std::str::from_utf8(s).ok()?.trim();
            if t.is_empty() {
                return None;
            }
            if let Ok(i) = t.parse::<i64>() {
                return Some(i);
            }
            let f: f64 = t.parse().ok()?;
            if f.is_finite() {
                Some(py_round(f))
            } else {
                None
            }
        }
        _ => None,
    }
}

/// Python \`round()\` uses banker's rounding.
fn py_round(f: f64) -> i64 {
    let r = f.round();
    if (f - f.trunc()).abs() == 0.5 && r % 2.0 != 0.0 {
        (r - f.signum()) as i64
    } else {
        r as i64
    }
}

fn as_int_key(k: &LuaKey) -> Option<i64> {
    match k {
        LuaKey::Int(i) => Some(*i),
        LuaKey::Float(b) => {
            let f = f64::from_bits(*b);
            f.is_finite().then(|| py_round(f))
        }
        LuaKey::Str(s) => as_int(&LuaValue::Str(s.clone())),
        LuaKey::Bool(_) => None,
    }
}

pub fn norm_ts(v: Option<&LuaValue>) -> Option<i64> {
    let t = as_int(v?)?;
    if t <= 0 {
        return None;
    }
    Some(if t > 1_000_000_000_000 { t / 1000 } else { t })
}

fn lua_list(v: Option<&LuaValue>) -> Vec<&LuaValue> {
    match v {
        Some(LuaValue::Table(t)) => t.array(),
        _ => Vec::new(),
    }
}

fn key_text(k: &LuaKey) -> String {
    match k {
        LuaKey::Str(s) => String::from_utf8_lossy(s).into_owned(),
        other => other.to_py_string(),
    }
}

fn text(v: &LuaValue) -> Option<String> {
    v.as_bytes()
        .map(|b| String::from_utf8_lossy(b).into_owned())
}

fn global_table<'a>(globals: &'a [(String, LuaValue)], name: &str) -> Result<&'a LuaTable, String> {
    get_global(globals, name)
        .and_then(LuaValue::as_table)
        .ok_or_else(|| format!("{} not found", name))
}

// ------------------------------------------------------------------ ForeverAHScanner

pub fn parse_forever_ah(data: &[u8]) -> Result<Snapshot, String> {
    let globals = parse_saved_variables(data);
    let db = global_table(&globals, "ForeverAHScannerDB")?;
    let mut markets = BTreeMap::new();
    if let Some(realms) = db.get_str("realms").and_then(LuaValue::as_table) {
        for (market, m) in realms.iter() {
            let (LuaKey::Str(mk), Some(m)) = (market, m.as_table()) else {
                continue;
            };
            let mut items = BTreeMap::new();
            if let Some(items_in) = m.get_str("items").and_then(LuaValue::as_table) {
                for (iid, it) in items_in.iter() {
                    let Some(iid_i) = as_int_key(iid) else {
                        continue;
                    };
                    let Some(it) = it.as_table() else { continue };
                    let mut hist = Vec::new();
                    for row in clean_history(&lua_list(it.get_str("h"))) {
                        hist.push(row);
                    }
                    let seen = norm_ts(it.get_str("seen")).or_else(|| hist.last().map(|r| r.0));
                    let Some(seen) = seen else { continue };
                    items.insert(
                        iid_i.to_string(),
                        ItemEntry {
                            name: it.get_str("name").and_then(text),
                            min: it.get_str("min").and_then(as_int),
                            mkt: it.get_str("mkt").and_then(as_int),
                            qty: it.get_str("qty").and_then(as_int),
                            cnt: it.get_str("cnt").and_then(as_int),
                            seen: Some(seen),
                            h: hist,
                        },
                    );
                }
            }
            if !items.is_empty() {
                markets.insert(
                    String::from_utf8_lossy(mk).into_owned(),
                    Market { items, names: None },
                );
            }
        }
    }
    Ok(Snapshot {
        source: "forever_ah".into(),
        built: norm_ts(db.get_str("built")),
        markets,
    })
}

fn clean_history(rows: &[&LuaValue]) -> Vec<HistRow> {
    let mut out = Vec::new();
    for r in rows {
        let vals = lua_list(Some(r));
        if vals.len() < 2 {
            continue;
        }
        let Some(t) = norm_ts(Some(vals[0])) else {
            continue;
        };
        let g = |i: usize| vals.get(i).and_then(|v| as_int(v));
        out.push(HistRow(t, g(1), g(2), g(3), g(4)));
    }
    out.sort_by_key(|r| r.0);
    out
}

// ------------------------------------------------------------------ GoonbergShare

pub fn parse_goonberg_share(data: &[u8]) -> Result<Snapshot, String> {
    let globals = parse_saved_variables(data);
    let db = global_table(&globals, "GoonbergShareDB")?;
    let mut markets = BTreeMap::new();
    if let Some(realms) = db.get_str("realms").and_then(LuaValue::as_table) {
        for (market, m) in realms.iter() {
            let (LuaKey::Str(mk), Some(m)) = (market, m.as_table()) else {
                continue;
            };
            let mut items = BTreeMap::new();
            if let Some(items_in) = m.get_str("items").and_then(LuaValue::as_table) {
                for (iid, it) in items_in.iter() {
                    let Some(iid_i) = as_int_key(iid) else {
                        continue;
                    };
                    let h = match it.as_table().and_then(|t| t.get_str("h")) {
                        Some(h) => Some(h),
                        None => Some(it),
                    };
                    let mut rows: Vec<HistRow> = Vec::new();
                    for r in rows_from_history(h) {
                        let t = norm_ts(r.first().copied().flatten().map(LuaValue::Int).as_ref());
                        let price = r.get(1).copied().flatten();
                        let (Some(t), Some(price)) = (t, price) else {
                            continue;
                        };
                        if price <= 0 {
                            continue;
                        }
                        let qty = r.get(2).copied().flatten();
                        rows.push(HistRow(t, Some(price), Some(price), qty, None));
                    }
                    rows.sort_by_key(|r| r.0);
                    let Some(last) = rows.last().cloned() else {
                        continue;
                    };
                    items.insert(
                        iid_i.to_string(),
                        ItemEntry {
                            name: None,
                            min: last.2,
                            mkt: last.1,
                            qty: last.3,
                            cnt: None,
                            seen: Some(last.0),
                            h: rows,
                        },
                    );
                }
            }
            if !items.is_empty() {
                markets.insert(
                    String::from_utf8_lossy(mk).into_owned(),
                    Market { items, names: None },
                );
            }
        }
    }
    Ok(Snapshot {
        source: "goonberg_share".into(),
        built: norm_ts(db.get_str("built")),
        markets,
    })
}

/// Goonberg history: rows of arrays, or a flat repeating sequence t, price, qty, sold, ...
fn rows_from_history(h: Option<&LuaValue>) -> Vec<Vec<Option<i64>>> {
    let vals = lua_list(h);
    if vals.is_empty() {
        return Vec::new();
    }
    if vals.iter().all(|v| matches!(v, LuaValue::Table(_))) {
        let mut rows = Vec::new();
        for v in &vals {
            let r = lua_list(Some(v));
            if r.len() >= 2 {
                rows.push(r.iter().map(|x| as_int(x)).collect());
            }
        }
        return rows;
    }
    let nums: Vec<Option<i64>> = vals.iter().map(|v| as_int(v)).collect();
    for stride in [4usize, 5, 3] {
        if nums.len() % stride != 0 {
            continue;
        }
        let rows: Vec<Vec<Option<i64>>> = nums.chunks(stride).map(|c| c.to_vec()).collect();
        if !rows.is_empty()
            && rows
                .iter()
                .all(|r| matches!(r[0], Some(t) if t > 100_000_000))
        {
            return rows;
        }
    }
    let keep = nums.len() - nums.len() % 4;
    nums[..keep].chunks(4).map(|c| c.to_vec()).collect()
}

// ------------------------------------------------------------------ Auctionator

/// 2020-01-01 00:00 UTC (Auctionator SCAN_DAY_0).
const SCAN_DAY_0: i64 = 1_577_836_800;

/// Value stored in a decoded CBOR tree.
#[derive(Debug, Clone, PartialEq)]
enum Cbor {
    Null,
    Bool(bool),
    Int(i128),
    Float(f64),
    Bytes(Vec<u8>),
    Text(Vec<u8>),
    Array(Vec<Cbor>),
    Map(Vec<(Cbor, Cbor)>),
}

struct CborReader<'a> {
    b: &'a [u8],
    i: usize,
    depth: usize,
}

impl<'a> CborReader<'a> {
    fn byte(&mut self) -> Result<u8, String> {
        let v = *self.b.get(self.i).ok_or("truncated CBOR")?;
        self.i += 1;
        Ok(v)
    }

    fn take(&mut self, n: usize) -> Result<&'a [u8], String> {
        let end = self.i.checked_add(n).ok_or("truncated CBOR")?;
        if end > self.b.len() {
            return Err("truncated CBOR".into());
        }
        let s = &self.b[self.i..end];
        self.i = end;
        Ok(s)
    }

    fn arg(&mut self, ai: u8) -> Result<u64, String> {
        Ok(match ai {
            0..=23 => ai as u64,
            24 => self.byte()? as u64,
            25 => u16::from_be_bytes(self.take(2)?.try_into().unwrap()) as u64,
            26 => u32::from_be_bytes(self.take(4)?.try_into().unwrap()) as u64,
            27 => u64::from_be_bytes(self.take(8)?.try_into().unwrap()),
            _ => return Err(format!("invalid CBOR additional info {}", ai)),
        })
    }

    fn item(&mut self) -> Result<Cbor, String> {
        self.depth += 1;
        if self.depth > 64 {
            return Err("CBOR nesting too deep".into());
        }
        let r = self.item_inner();
        self.depth -= 1;
        r
    }

    fn item_inner(&mut self) -> Result<Cbor, String> {
        let ib = self.byte()?;
        let (mt, ai) = (ib >> 5, ib & 31);
        match mt {
            0 => Ok(Cbor::Int(self.arg(ai)? as i128)),
            1 => Ok(Cbor::Int(-1 - self.arg(ai)? as i128)),
            2 | 3 => {
                let mut chunks: Vec<u8> = Vec::new();
                if ai == 31 {
                    while self.b.get(self.i) != Some(&0xff) {
                        match self.item()? {
                            Cbor::Bytes(x) | Cbor::Text(x) => chunks.extend(x),
                            _ => return Err("bad indefinite CBOR string".into()),
                        }
                    }
                    self.i += 1;
                } else {
                    let n = self.arg(ai)? as usize;
                    chunks = self.take(n)?.to_vec();
                }
                Ok(if mt == 2 {
                    Cbor::Bytes(chunks)
                } else {
                    Cbor::Text(chunks)
                })
            }
            4 => {
                let mut out = Vec::new();
                if ai == 31 {
                    while self.b.get(self.i) != Some(&0xff) {
                        out.push(self.item()?);
                    }
                    self.i += 1;
                } else {
                    let n = self.arg(ai)?;
                    for _ in 0..n {
                        out.push(self.item()?);
                    }
                }
                Ok(Cbor::Array(out))
            }
            5 => {
                let mut out = Vec::new();
                if ai == 31 {
                    while self.b.get(self.i) != Some(&0xff) {
                        let k = self.item()?;
                        let v = self.item()?;
                        out.push((k, v));
                    }
                    self.i += 1;
                } else {
                    let n = self.arg(ai)?;
                    for _ in 0..n {
                        let k = self.item()?;
                        let v = self.item()?;
                        out.push((k, v));
                    }
                }
                Ok(Cbor::Map(out))
            }
            6 => {
                self.arg(ai)?;
                self.item()
            }
            _ => match ai {
                20 => Ok(Cbor::Bool(false)),
                21 => Ok(Cbor::Bool(true)),
                22 | 23 => Ok(Cbor::Null),
                25 => {
                    let h = u16::from_be_bytes(self.take(2)?.try_into().unwrap());
                    Ok(Cbor::Float(half_to_f64(h)))
                }
                26 => Ok(Cbor::Float(
                    f32::from_be_bytes(self.take(4)?.try_into().unwrap()) as f64,
                )),
                27 => Ok(Cbor::Float(f64::from_be_bytes(
                    self.take(8)?.try_into().unwrap(),
                ))),
                _ => Err(format!("unsupported CBOR byte 0x{:02x}", ib)),
            },
        }
    }
}

fn half_to_f64(h: u16) -> f64 {
    let sign = if h >> 15 == 1 { -1.0 } else { 1.0 };
    let exp = ((h >> 10) & 0x1f) as i32;
    let mant = (h & 0x3ff) as f64;
    sign * match exp {
        0 => mant * 2f64.powi(-24),
        31 => {
            if mant == 0.0 {
                f64::INFINITY
            } else {
                f64::NAN
            }
        }
        _ => (1.0 + mant / 1024.0) * 2f64.powi(exp - 15),
    }
}

/// Unified read-only view over Lua tables and decoded CBOR maps.
#[derive(Debug, Clone)]
enum Node {
    Lua(LuaValue),
    Cbor(Cbor),
}

type Pairs = Vec<(Node, Node)>;

impl Node {
    fn is_str(&self) -> bool {
        matches!(
            self,
            Node::Lua(LuaValue::Str(_)) | Node::Cbor(Cbor::Bytes(_)) | Node::Cbor(Cbor::Text(_))
        )
    }

    fn str_bytes(&self) -> Option<Vec<u8>> {
        match self {
            Node::Lua(LuaValue::Str(s)) => Some(s.clone()),
            Node::Cbor(Cbor::Bytes(s)) | Node::Cbor(Cbor::Text(s)) => Some(s.clone()),
            _ => None,
        }
    }

    fn is_table(&self) -> bool {
        matches!(
            self,
            Node::Lua(LuaValue::Table(_)) | Node::Cbor(Cbor::Map(_)) | Node::Cbor(Cbor::Array(_))
        )
    }

    fn as_bool(&self) -> Option<bool> {
        match self {
            Node::Lua(LuaValue::Bool(b)) | Node::Cbor(Cbor::Bool(b)) => Some(*b),
            _ => None,
        }
    }

    fn pairs(&self) -> Option<Pairs> {
        match self {
            Node::Lua(LuaValue::Table(t)) => Some(
                t.iter()
                    .map(|(k, v)| {
                        let kn = match k {
                            LuaKey::Int(i) => Node::Lua(LuaValue::Int(*i)),
                            LuaKey::Str(s) => Node::Lua(LuaValue::Str(s.clone())),
                            LuaKey::Bool(b) => Node::Lua(LuaValue::Bool(*b)),
                            LuaKey::Float(b) => Node::Lua(LuaValue::Float(f64::from_bits(*b))),
                        };
                        (kn, Node::Lua(v.clone()))
                    })
                    .collect(),
            ),
            Node::Cbor(Cbor::Map(m)) => Some(
                m.iter()
                    .map(|(k, v)| (Node::Cbor(k.clone()), Node::Cbor(v.clone())))
                    .collect(),
            ),
            Node::Cbor(Cbor::Array(a)) => Some(
                a.iter()
                    .enumerate()
                    .map(|(i, v)| (Node::Cbor(Cbor::Int(i as i128 + 1)), Node::Cbor(v.clone())))
                    .collect(),
            ),
            _ => None,
        }
    }

    fn array(&self) -> Vec<Node> {
        let Some(pairs) = self.pairs() else {
            return Vec::new();
        };
        let mut out = Vec::new();
        let mut i = 1i128;
        loop {
            let found = pairs.iter().find(|(k, _)| k.as_int_exact() == Some(i));
            match found {
                Some((_, v)) => out.push(v.clone()),
                None => break,
            }
            i += 1;
        }
        out
    }

    fn as_int_exact(&self) -> Option<i128> {
        match self {
            Node::Lua(LuaValue::Int(i)) => Some(*i as i128),
            Node::Cbor(Cbor::Int(i)) => Some(*i),
            _ => None,
        }
    }

    fn get_name(&self, name: &str) -> Option<Node> {
        self.pairs()?
            .into_iter()
            .find(|(k, _)| k.str_bytes().as_deref() == Some(name.as_bytes()))
            .map(|(_, v)| v)
    }

    /// Python \`as_int\` on this node.
    fn as_int(&self) -> Option<i64> {
        match self {
            Node::Lua(v) => as_int(v),
            Node::Cbor(c) => match c {
                Cbor::Int(i) => i64::try_from(*i).ok(),
                Cbor::Float(f) if f.is_finite() => Some(py_round(*f)),
                Cbor::Bytes(b) | Cbor::Text(b) => as_int(&LuaValue::Str(b.clone())),
                _ => None,
            },
        }
    }

    /// \`str(key)\`-like rendering used by the Python parser.
    fn py_str(&self) -> String {
        match self {
            Node::Lua(LuaValue::Str(s)) => String::from_utf8_lossy(s).into_owned(),
            Node::Lua(LuaValue::Int(i)) => i.to_string(),
            Node::Lua(LuaValue::Float(f)) => py_float_repr(*f),
            Node::Lua(LuaValue::Bool(b)) => {
                if *b {
                    "True".into()
                } else {
                    "False".into()
                }
            }
            Node::Lua(LuaValue::Nil) => "None".into(),
            Node::Lua(LuaValue::Table(_)) => "{}".into(),
            Node::Cbor(c) => match c {
                Cbor::Bytes(b) | Cbor::Text(b) => String::from_utf8_lossy(b).into_owned(),
                Cbor::Int(i) => i.to_string(),
                Cbor::Float(f) => py_float_repr(*f),
                Cbor::Bool(b) => {
                    if *b {
                        "True".into()
                    } else {
                        "False".into()
                    }
                }
                Cbor::Null => "None".into(),
                _ => String::new(),
            },
        }
    }
}

fn py_float_repr(f: f64) -> String {
    if f.fract() == 0.0 && f.abs() < 1e16 {
        format!("{:.1}", f)
    } else {
        format!("{}", f)
    }
}

/// Decode a CBOR string; nested serialization is unwrapped.
fn decode_cbor_maybe(v: &Node, depth: usize) -> Option<Node> {
    let raw = v.str_bytes()?;
    if depth > 4 {
        return None;
    }
    let mut r = CborReader {
        b: &raw,
        i: 0,
        depth: 0,
    };
    let d = r.item().ok()?;
    if matches!(d, Cbor::Bytes(_) | Cbor::Text(_)) {
        return decode_cbor_maybe(&Node::Cbor(d), depth + 1);
    }
    Some(Node::Cbor(d))
}

const AUCT_META_KEYS: [&str; 4] = ["serialized", "suffixes", "version", "pending"];

/// If \`t\` is a serialized parts container, return its parts.
fn parts_of(t: &Node) -> Option<Vec<Node>> {
    let pairs = t.pairs()?;
    let arr = t.array();
    if t.get_name("serialized").and_then(|v| v.as_bool()) == Some(true) {
        return Some(arr);
    }
    if !arr.is_empty()
        && pairs.iter().all(|(k, _)| k.as_int_exact().is_some())
        && arr.iter().all(Node::is_str)
    {
        return Some(arr);
    }
    None
}

fn decode_parts(parts: Vec<Node>, depth: usize) -> Vec<(Node, Node)> {
    let mut result: Vec<(Node, Node)> = Vec::new();
    if depth > 4 {
        return result;
    }
    for p in parts {
        let d = if p.is_table() {
            match parts_of(&p) {
                Some(inner) => Node::Cbor(Cbor::Map(
                    decode_parts(inner, depth + 1)
                        .into_iter()
                        .map(|(k, v)| (node_to_cbor(k), node_to_cbor(v)))
                        .collect(),
                )),
                None => p,
            }
        } else {
            let mut d = decode_cbor_maybe(&p, 0);
            if let Some(dd) = &d {
                if dd.is_table() {
                    if let Some(inner) = parts_of(dd) {
                        d = Some(Node::Cbor(Cbor::Map(
                            decode_parts(inner, depth + 1)
                                .into_iter()
                                .map(|(k, v)| (node_to_cbor(k), node_to_cbor(v)))
                                .collect(),
                        )));
                    }
                }
            }
            match d {
                Some(d) => d,
                None => continue,
            }
        };
        if let Some(pairs) = d.pairs() {
            // dict.update: overwrite existing keys in place, append new ones
            for (k, v) in pairs {
                match result.iter_mut().find(|(ek, _)| node_eq(ek, &k)) {
                    Some(slot) => slot.1 = v,
                    None => result.push((k, v)),
                }
            }
        }
    }
    result
}

fn node_to_cbor(n: Node) -> Cbor {
    match n {
        Node::Cbor(c) => c,
        Node::Lua(v) => lua_to_cbor(&v),
    }
}

fn lua_to_cbor(v: &LuaValue) -> Cbor {
    match v {
        LuaValue::Nil => Cbor::Null,
        LuaValue::Bool(b) => Cbor::Bool(*b),
        LuaValue::Int(i) => Cbor::Int(*i as i128),
        LuaValue::Float(f) => Cbor::Float(*f),
        LuaValue::Str(s) => Cbor::Bytes(s.clone()),
        LuaValue::Table(t) => Cbor::Map(
            Node::Lua(LuaValue::Table(t.clone()))
                .pairs()
                .unwrap_or_default()
                .into_iter()
                .map(|(k, v)| (node_to_cbor(k), node_to_cbor(v)))
                .collect(),
        ),
    }
}

fn node_eq(a: &Node, b: &Node) -> bool {
    match (a.as_int_exact(), b.as_int_exact()) {
        (Some(x), Some(y)) => return x == y,
        (Some(_), None) | (None, Some(_)) => {
            // Lua treats 1 and 1.0 as the same key; keep simple
        }
        _ => {}
    }
    match (a.str_bytes(), b.str_bytes()) {
        (Some(x), Some(y)) => x == y,
        _ => a.py_str() == b.py_str() && a.is_table() == b.is_table(),
    }
}

/// Return the realm's key -> record/price mapping (decoding CBOR parts).
fn decode_realm(entries: &Node) -> Option<Node> {
    if entries.is_str() {
        let d = decode_cbor_maybe(entries, 0)?;
        if d.is_table() {
            if let Some(parts) = parts_of(&d) {
                return Some(pairs_node(decode_parts(parts, 0)));
            }
            return Some(d);
        }
        return None;
    }
    if !entries.is_table() {
        return None;
    }
    if let Some(parts) = parts_of(entries) {
        return Some(pairs_node(decode_parts(parts, 0)));
    }
    Some(entries.clone())
}

fn pairs_node(p: Vec<(Node, Node)>) -> Node {
    Node::Cbor(Cbor::Map(
        p.into_iter()
            .map(|(k, v)| (node_to_cbor(k), node_to_cbor(v)))
            .collect(),
    ))
}

fn field(rec: &Node, name: &str) -> Option<Node> {
    rec.get_name(name)
}

fn is_record_db(realm: &Node) -> bool {
    let Some(pairs) = realm.pairs() else {
        return false;
    };
    let mut seen = 0;
    for (k, v) in pairs {
        if AUCT_META_KEYS.contains(&k.py_str().as_str()) {
            continue;
        }
        let mut v = v;
        if v.is_str() {
            if let Some(d) = decode_cbor_maybe(&v, 0) {
                v = d;
            }
        }
        if v.is_table() && field(&v, "m").is_some_and(|m| !is_none_like(&m)) {
            return true;
        }
        seen += 1;
        if seen >= 50 {
            break;
        }
    }
    false
}

fn is_none_like(n: &Node) -> bool {
    matches!(n, Node::Lua(LuaValue::Nil) | Node::Cbor(Cbor::Null))
}

fn day_map(v: Option<Node>) -> HashMap<i64, i64> {
    let mut out = HashMap::new();
    let Some(v) = v else { return out };
    if !matches!(v, Node::Lua(LuaValue::Table(_)) | Node::Cbor(Cbor::Map(_))) {
        return out; // empty Lua tables serialize as CBOR arrays ([])
    }
    for (dk, dv) in v.pairs().unwrap_or_default() {
        let Ok(day) = dk.py_str().trim().parse::<i64>() else {
            continue;
        };
        let Some(val) = dv.as_int() else { continue };
        out.insert(day, val);
    }
    out
}

fn record_entry(rec: &Node) -> Option<ItemEntry> {
    let decoded;
    let rec = if rec.is_str() {
        decoded = decode_cbor_maybe(rec, 0)?; // per-item CBOR format
        &decoded
    } else {
        rec
    };
    if !rec.is_table() {
        return None;
    }
    let mut m = field(rec, "m").and_then(|v| v.as_int());
    let lo = day_map(field(rec, "l"));
    let hi = day_map(field(rec, "h"));
    let av = day_map(field(rec, "a"));
    let mut days: Vec<i64> = lo
        .keys()
        .chain(hi.keys())
        .chain(av.keys())
        .copied()
        .collect();
    days.sort_unstable();
    days.dedup();
    let mut pts = Vec::new();
    for d in days {
        let low = lo.get(&d).copied();
        let high = hi.get(&d).copied();
        let mut mkt = match low {
            Some(l) if l > 0 => Some(l),
            _ => high,
        };
        if !matches!(mkt, Some(x) if x > 0) {
            if !matches!(high, Some(hh) if hh > 0) {
                continue;
            }
            mkt = high;
        }
        let mkt = mkt?;
        let mn = match low {
            Some(l) if l > 0 => l,
            _ => mkt,
        };
        let q = av.get(&d).copied().filter(|q| *q > 0);
        pts.push(HistRow(
            SCAN_DAY_0 + d * 86400,
            Some(mkt),
            Some(mn),
            q,
            None,
        ));
    }
    if !matches!(m, Some(x) if x > 0) && !pts.is_empty() {
        m = pts.last().and_then(|p| p.1);
    }
    let m = m.filter(|m| *m > 0)?;
    let seen = pts.last().map(|p| p.0);
    let qty = pts.last().and_then(|p| p.3);
    Some(ItemEntry {
        name: None,
        min: Some(m),
        mkt: Some(m),
        qty,
        cnt: None,
        seen,
        h: pts,
    })
}

/// \`^(\d+)(?:[:\-].*)?$\` -> captured id
fn id_prefix(k: &str) -> Option<&str> {
    let digits: String = k.chars().take_while(|c| c.is_ascii_digit()).collect();
    if digits.is_empty() {
        return None;
    }
    let rest = &k[digits.len()..];
    if rest.is_empty() || rest.starts_with(':') || rest.starts_with('-') {
        Some(&k[..digits.len()])
    } else {
        None
    }
}

/// \`^(gr|g):(\d+)(?::(.*))?$\` -> (base id, suffix)
fn gear_key(k: &str) -> Option<(String, String)> {
    let rest = k.strip_prefix("gr:").or_else(|| k.strip_prefix("g:"))?;
    let digits: String = rest.chars().take_while(|c| c.is_ascii_digit()).collect();
    if digits.is_empty() {
        return None;
    }
    let after = &rest[digits.len()..];
    let suffix = if after.is_empty() {
        String::new()
    } else {
        after.strip_prefix(':')?.to_string()
    };
    Some((digits, suffix))
}

fn records_market(realm: &Node) -> (Option<Market>, i64) {
    let mut items: BTreeMap<String, ItemEntry> = BTreeMap::new();
    let mut names: BTreeMap<String, ItemEntry> = BTreeMap::new();
    let mut variant_order: Vec<String> = Vec::new();
    let mut variants: HashMap<String, Vec<(String, ItemEntry)>> = HashMap::new();
    let mut latest = 0i64;
    for (key, rec) in realm.pairs().unwrap_or_default() {
        let k = key.py_str();
        if AUCT_META_KEYS.contains(&k.as_str()) {
            continue;
        }
        let Some(e) = record_entry(&rec) else {
            continue;
        };
        if let Some(s) = e.seen {
            latest = latest.max(s);
        }
        if !k.is_empty() && k.chars().all(|c| c.is_ascii_digit()) {
            items.insert(k, e);
        } else if let Some((base, _)) = gear_key(&k) {
            if !variants.contains_key(&base) {
                variant_order.push(base.clone());
            }
            variants.entry(base).or_default().push((k, e));
        } else if let Some(id) = id_prefix(&k) {
            items.insert(id.to_string(), e);
        } else {
            names.insert(k.clone(), ItemEntry { name: Some(k), ..e });
        }
    }
    // Gear with random suffixes ("gr:<id>:<suffix>") and item-level variants
    // ("g:<id>:<ilvl>"): the server only accepts plain numeric ids in "items", so each
    // variant is kept under "names" as "<id>:<suffix>". When the plain item id has no
    // entry of its own, summarise it with the cheapest variant.
    for base in &variant_order {
        let vs = &variants[base];
        for (k, e) in vs {
            let bits: Vec<&str> = k.splitn(3, ':').collect();
            let suffix = if bits.len() >= 3 { bits[2] } else { "" };
            let mut vk = if suffix.is_empty() {
                base.clone()
            } else {
                format!("{}:{}", base, suffix)
            };
            if vk == *base {
                vk = k.clone();
            }
            names.insert(
                vk.clone(),
                ItemEntry {
                    name: Some(vk),
                    ..e.clone()
                },
            );
        }
        if !items.contains_key(base) {
            let mut best = 0usize;
            for (i, (_, e)) in vs.iter().enumerate() {
                if e.mkt < vs[best].1.mkt {
                    best = i;
                }
            }
            let mut agg = vs[best].1.clone();
            let mut merged: BTreeMap<i64, HistRow> = BTreeMap::new();
            for (_, e) in vs {
                for row in &e.h {
                    match merged.get(&row.0) {
                        Some(cur) if cur.1 <= row.1 => {}
                        _ => {
                            merged.insert(row.0, row.clone());
                        }
                    }
                }
            }
            agg.h = merged.into_values().collect();
            if let Some(last) = agg.h.last() {
                agg.seen = Some(last.0);
            }
            items.insert(base.clone(), agg);
        }
    }
    for d in [&mut items, &mut names] {
        for v in d.values_mut() {
            if v.seen.is_none() {
                v.seen = if latest != 0 { Some(latest) } else { None };
            }
        }
    }
    if items.is_empty() && names.is_empty() {
        return (None, latest);
    }
    let mk = Market {
        items,
        names: if names.is_empty() { None } else { Some(names) },
    };
    (Some(mk), latest)
}

pub fn parse_auctionator(data: &[u8]) -> Result<Snapshot, String> {
    let globals = parse_saved_variables(data);
    let db = global_table(&globals, "AUCTIONATOR_PRICE_DATABASE")?;
    let hist_db = get_global(&globals, "AUCTIONATOR_PRICING_HISTORY").and_then(LuaValue::as_table);
    let mut markets = BTreeMap::new();
    let mut built: Option<i64> = None;
    for (market, entries) in db.iter() {
        let LuaKey::Str(mkb) = market else { continue };
        let market_name = String::from_utf8_lossy(mkb).into_owned();
        if market_name.starts_with("__") {
            continue;
        }
        let Some(realm) = decode_realm(&Node::Lua(entries.clone())) else {
            continue;
        };
        if is_record_db(&realm) {
            let (mk, latest) = records_market(&realm);
            if latest != 0 {
                built = Some(built.unwrap_or(0).max(latest));
            }
            if let Some(mk) = mk {
                markets.insert(market_name, mk);
            }
            continue;
        }
        let mut items: BTreeMap<String, ItemEntry> = BTreeMap::new();
        let mut names: BTreeMap<String, ItemEntry> = BTreeMap::new();
        for (key, price) in realm.pairs().unwrap_or_default() {
            let Some(p) = price.as_int() else { continue };
            if p <= 0 {
                continue;
            }
            let k = key.py_str();
            let e = ItemEntry {
                mkt: Some(p),
                ..ItemEntry::blank()
            };
            match id_prefix(&k) {
                Some(id) => {
                    items.insert(id.to_string(), e);
                }
                None => {
                    names.insert(k.clone(), ItemEntry { name: Some(k), ..e });
                }
            }
        }
        let mh = hist_db
            .and_then(|h| h.get_str(&market_name))
            .and_then(LuaValue::as_table);
        let mut latest = 0i64;
        if let Some(mh) = mh {
            for (key, rec) in mh.iter() {
                let pts = history_points(rec);
                if pts.is_empty() {
                    continue;
                }
                let k = key_text(key);
                let idm = id_prefix(&k).map(str::to_string);
                let exists = match &idm {
                    Some(id) => items.contains_key(id),
                    None => names.contains_key(&k),
                };
                if !exists {
                    let last = pts.last().unwrap();
                    let e = ItemEntry {
                        name: if idm.is_some() { None } else { Some(k.clone()) },
                        mkt: last.1,
                        ..ItemEntry::blank()
                    };
                    match &idm {
                        Some(id) => items.insert(id.clone(), e),
                        None => names.insert(k.clone(), e),
                    };
                }
                let tgt = match &idm {
                    Some(id) => items.get_mut(id).unwrap(),
                    None => names.get_mut(&k).unwrap(),
                };
                tgt.seen = pts.last().map(|p| p.0);
                latest = latest.max(tgt.seen.unwrap_or(0));
                tgt.h = pts;
            }
        }
        for d in [&mut items, &mut names] {
            for v in d.values_mut() {
                if v.seen.is_none() {
                    v.seen = if latest != 0 { Some(latest) } else { None };
                }
            }
        }
        if latest != 0 {
            built = Some(built.unwrap_or(0).max(latest));
        }
        if !items.is_empty() || !names.is_empty() {
            markets.insert(
                market_name,
                Market {
                    items,
                    names: if names.is_empty() { None } else { Some(names) },
                },
            );
        }
    }
    Ok(Snapshot {
        source: "auctionator".into(),
        built,
        markets,
    })
}

fn day_to_ts(day: &str) -> Option<i64> {
    let day = day.trim();
    if day.is_empty() || !day.chars().all(|c| c.is_ascii_digit()) {
        return None;
    }
    if day.len() == 8 {
        let y: i64 = day[0..4].parse().ok()?;
        let m: u32 = day[4..6].parse().ok()?;
        let d: u32 = day[6..8].parse().ok()?;
        if !(1..=12).contains(&m) || !(1..=31).contains(&d) {
            return None;
        }
        return Some(days_from_civil(y, m, d) * 86400);
    }
    let n: i64 = day.parse().ok()?;
    Some(if n > 100_000_000 { n } else { n * 86400 })
}

/// Days since 1970-01-01 (Howard Hinnant's algorithm).
fn days_from_civil(y: i64, m: u32, d: u32) -> i64 {
    let y = if m <= 2 { y - 1 } else { y };
    let era = if y >= 0 { y } else { y - 399 } / 400;
    let yoe = y - era * 400;
    let mp = (m as i64 + 9) % 12;
    let doy = (153 * mp + 2) / 5 + d as i64 - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146097 + doe - 719468
}

fn history_points(rec: &LuaValue) -> Vec<HistRow> {
    let mut pts = Vec::new();
    if let Some(t) = rec.as_table() {
        match t.get_str("is") {
            Some(LuaValue::Str(s)) => {
                let s = String::from_utf8_lossy(s);
                for part in s.split(';') {
                    let bits: Vec<&str> = part.split(':').collect();
                    if bits.len() >= 2 {
                        let ts = day_to_ts(bits[0]);
                        let price = as_int(&LuaValue::Str(bits[1].as_bytes().to_vec()));
                        let qty = if bits.len() > 2 {
                            as_int(&LuaValue::Str(bits[2].as_bytes().to_vec()))
                        } else {
                            None
                        };
                        if let (Some(ts), Some(price)) = (ts, price) {
                            if ts != 0 && price > 0 {
                                pts.push(HistRow(ts, Some(price), Some(price), qty, None));
                            }
                        }
                    }
                }
            }
            _ => {
                for row in t.array() {
                    let r = lua_list(Some(row));
                    if r.len() >= 2 {
                        let ts = norm_ts(Some(r[0]));
                        let price = as_int(r[1]);
                        if let (Some(ts), Some(price)) = (ts, price) {
                            if ts != 0 && price != 0 {
                                pts.push(HistRow(
                                    ts,
                                    Some(price),
                                    Some(price),
                                    r.get(2).and_then(|v| as_int(v)),
                                    None,
                                ));
                            }
                        }
                    }
                }
            }
        }
    }
    pts.sort_by_key(|p| p.0);
    pts
}

// ------------------------------------------------------------------ TradeSkillMaster

const TSM_SCAN_KEYS: [&str; 3] = ["csvauctiondbscan", "auctiondbscan", "scandata"];
const TSM_REGION_KEYS: [&str; 4] = [
    "regionmarketvalue",
    "csvregionmarketvalue",
    "regionmv",
    "csvregionmv",
];
const TSM_PRIVATE_HINTS: [&str; 14] = [
    "csvsales",
    "csvbuys",
    "csvincome",
    "csvexpense",
    "csvexpired",
    "csvcancelled",
    "gold",
    "mail",
    "bag",
    "inventory",
    "guild",
    "auctionmessages",
    "auctionprices",
    "character",
];
const TSM_PRIVATE_HINTS2: [&str; 3] = ["ledger", "money", "player"];
const TSM_PRICE_FIELDS: [&str; 6] = [
    "minbuyout",
    "marketvalue",
    "marketvaluerecent",
    "regionmarketvalue",
    "quantity",
    "numauctions",
];

fn tsm_private(kl: &str) -> bool {
    TSM_PRIVATE_HINTS
        .iter()
        .chain(TSM_PRIVATE_HINTS2.iter())
        .any(|h| kl.contains(h))
}

/// \`^(?:i:)?(\d+)(?::.*)?$\` with id > 0
fn tsm_item_id_str(s: &str) -> Option<String> {
    let t = s.trim();
    let t = t.strip_prefix("i:").unwrap_or(t);
    let digits: String = t.chars().take_while(|c| c.is_ascii_digit()).collect();
    if digits.is_empty() {
        return None;
    }
    let rest = &t[digits.len()..];
    if !(rest.is_empty() || rest.starts_with(':')) {
        return None;
    }
    let id: u64 = digits.parse().ok()?;
    (id > 0).then(|| id.to_string())
}

fn tsm_item_id_key(k: &LuaKey) -> Option<String> {
    match k {
        LuaKey::Str(s) => tsm_item_id_str(&String::from_utf8_lossy(s)),
        LuaKey::Int(i) => (*i > 0).then(|| i.to_string()),
        LuaKey::Float(b) => {
            let f = f64::from_bits(*b);
            (f > 0.0).then(|| (f as i64).to_string())
        }
        LuaKey::Bool(_) => None,
    }
}

fn tsm_item_id_val(v: &LuaValue) -> Option<String> {
    match v {
        LuaValue::Str(s) => tsm_item_id_str(&String::from_utf8_lossy(s)),
        LuaValue::Int(i) => (*i > 0).then(|| i.to_string()),
        LuaValue::Float(f) => (*f > 0.0).then(|| (*f as i64).to_string()),
        _ => None,
    }
}

/// \`^(?:i:)?\d+:.+\`
fn tsm_is_variant(raw: Option<&LuaValue>) -> bool {
    let Some(LuaValue::Str(s)) = raw else {
        return false;
    };
    let t = String::from_utf8_lossy(s);
    let t = t.trim();
    let t = t.strip_prefix("i:").unwrap_or(t);
    let digits = t.chars().take_while(|c| c.is_ascii_digit()).count();
    digits > 0 && t[digits..].starts_with(':') && t[digits..].chars().count() > 1
}

fn split_scope(k: &LuaKey) -> Option<(String, String, String)> {
    let LuaKey::Str(s) = k else { return None };
    let s = String::from_utf8_lossy(s);
    let parts: Vec<&str> = s.split('@').collect();
    if parts.len() < 3 || parts[0].chars().count() != 1 {
        return None;
    }
    Some((
        parts[0].to_string(),
        parts[1].trim().to_string(),
        parts[parts.len() - 1].to_string(),
    ))
}

fn tsm_market_name(scope: &str, name: &str) -> String {
    if scope == "g" || name.is_empty() {
        return "TSM Region".into();
    }
    let lower = name.to_ascii_lowercase();
    for f in ["alliance", "horde", "neutral"] {
        if let Some(rest) = lower.strip_prefix(f) {
            let rest_trim = rest.trim_start();
            if let Some(realm) = rest_trim.strip_prefix('-') {
                let realm = realm.trim();
                if !realm.is_empty() {
                    let orig_realm = &name[name.len() - realm.len()..];
                    let mut fac = f.to_string();
                    fac[..1].make_ascii_uppercase();
                    return format!("{} - {}", orig_realm.trim(), fac);
                }
            }
        }
    }
    name.to_string()
}

fn iter_scoped<'a>(
    node: &'a LuaTable,
    depth: usize,
    out: &mut Vec<(String, String, String, &'a LuaValue)>,
) {
    if depth > 3 {
        return;
    }
    for (k, v) in node.iter() {
        if let Some((scope, name, key)) = split_scope(k) {
            out.push((scope, name, key, v));
        } else if let (LuaValue::Table(t), LuaKey::Str(ks)) = (v, k) {
            if !tsm_private(&String::from_utf8_lossy(ks).to_lowercase()) {
                iter_scoped(t, depth + 1, out);
            }
        }
    }
}

#[derive(Default, Clone)]
struct TsmItem {
    min: Option<i64>,
    mkt: Option<i64>,
    qty: Option<i64>,
    cnt: Option<i64>,
    seen: Option<i64>,
    h: Vec<HistRow>,
    base: bool,
}

type TsmItems = Vec<(String, TsmItem)>;

fn tsm_get<'a>(items: &'a mut TsmItems, iid: &str) -> Option<&'a mut TsmItem> {
    items.iter_mut().find(|(k, _)| k == iid).map(|(_, v)| v)
}

fn num(v: Option<&LuaValue>) -> Option<i64> {
    as_int(v?).filter(|n| *n > 0)
}

fn tsm_put(
    items: &mut TsmItems,
    iid: &str,
    min_: Option<i64>,
    mkt: Option<i64>,
    qty: Option<i64>,
    cnt: Option<i64>,
    seen: Option<i64>,
) {
    if min_.is_none() && mkt.is_none() {
        return;
    }
    if tsm_get(items, iid).is_none() {
        items.push((iid.to_string(), TsmItem::default()));
    }
    let cur = tsm_get(items, iid).unwrap();
    if min_.is_some() {
        cur.min = min_;
    }
    if mkt.is_some() {
        cur.mkt = mkt;
    }
    if qty.is_some() {
        cur.qty = qty;
    }
    if cnt.is_some() {
        cur.cnt = cnt;
    }
    if let Some(seen) = seen {
        if matches!(cur.seen, Some(s) if seen < s) {
            return;
        }
        cur.seen = Some(seen);
        let row = HistRow(seen, cur.mkt, cur.min, cur.qty, cur.cnt);
        if !cur.h.contains(&row) {
            cur.h.push(row);
            cur.h.sort_by_key(|r| r.0);
        }
    }
}

type Row = HashMap<String, LuaValue>;

fn row_str<'a>(r: &'a Row, k: &str) -> Option<&'a LuaValue> {
    r.get(k)
}

fn csv_records(text: &str) -> Vec<Vec<String>> {
    // Minimal RFC 4180 reader matching Python's csv module defaults.
    let mut rows = Vec::new();
    let mut row = Vec::new();
    let mut field = String::new();
    let mut in_quotes = false;
    let mut chars = text.chars().peekable();
    let mut any = false;
    while let Some(c) = chars.next() {
        any = true;
        if in_quotes {
            if c == '"' {
                if chars.peek() == Some(&'"') {
                    chars.next();
                    field.push('"');
                } else {
                    in_quotes = false;
                }
            } else {
                field.push(c);
            }
            continue;
        }
        match c {
            '"' if field.is_empty() => in_quotes = true,
            ',' => {
                row.push(std::mem::take(&mut field));
            }
            '\n' => {
                row.push(std::mem::take(&mut field));
                rows.push(std::mem::take(&mut row));
                any = false;
            }
            '\r' => {}
            _ => field.push(c),
        }
    }
    if any || !field.is_empty() || !row.is_empty() {
        row.push(field);
        rows.push(row);
    }
    rows
}

fn is_numberish(h: &str) -> bool {
    let h = h.trim();
    if h.is_empty() {
        return false;
    }
    let mut dot = false;
    let mut digits = 0;
    let numeric = h.chars().all(|c| {
        if c == '.' && !dot {
            dot = true;
            true
        } else if c.is_ascii_digit() {
            digits += 1;
            true
        } else {
            false
        }
    }) && digits > 0;
    let hl = h.to_lowercase();
    numeric || tsm_item_id_str(h).is_some() || hl.starts_with("i:") || hl.starts_with("p:")
}

fn parse_csv_scan(text: &str) -> (Vec<Row>, Option<i64>) {
    let mut lines: Vec<&str> = text.split('\n').filter(|l| !l.trim().is_empty()).collect();
    let mut download = None;
    if lines.is_empty() {
        return (Vec::new(), None);
    }
    let first_trim = lines[0].trim();
    let stripped = {
        let l = first_trim.to_ascii_lowercase();
        if let Some(rest) = l.strip_prefix("downloadtime") {
            let rest = rest.trim_start();
            rest.strip_prefix('=')
                .or_else(|| rest.strip_prefix(':'))
                .map(|r| r.trim_start().to_string())
        } else {
            None
        }
    };
    let candidate = stripped.clone().unwrap_or_else(|| first_trim.to_string());
    if (9..=13).contains(&candidate.len()) && candidate.chars().all(|c| c.is_ascii_digit()) {
        download = norm_ts(Some(&LuaValue::Str(candidate.into_bytes())));
        lines.remove(0);
        if lines.is_empty() {
            return (Vec::new(), download);
        }
    }
    let first: Vec<String> = csv_records(lines[0])
        .into_iter()
        .next()
        .unwrap_or_default()
        .iter()
        .map(|h| h.trim().to_string())
        .collect();
    let (header, body): (Vec<String>, &[&str]) =
        if !first.is_empty() && first.iter().all(|h| is_numberish(h)) {
            let n = first.len();
            let header: Vec<&str> =
                if n >= 6 && first[0].chars().all(|c| c.is_ascii_digit()) && first[0].len() >= 9 {
                    vec![
                        "downloadtime",
                        "itemstring",
                        "minbuyout",
                        "marketvalue",
                        "numauctions",
                        "quantity",
                    ]
                } else if n >= 5 {
                    vec![
                        "itemstring",
                        "minbuyout",
                        "marketvalue",
                        "numauctions",
                        "quantity",
                    ]
                } else if n == 4 {
                    vec!["itemstring", "minbuyout", "marketvalue", "numauctions"]
                } else if n == 3 {
                    vec!["itemstring", "minbuyout", "marketvalue"]
                } else {
                    vec!["itemstring", "marketvalue"]
                };
            (header.into_iter().map(String::from).collect(), &lines[..])
        } else {
            (
                first.iter().map(|h| h.to_lowercase()).collect(),
                &lines[1..],
            )
        };
    let mut rows = Vec::new();
    let joined = body.join("\n");
    for rec in csv_records(&joined) {
        if rec.is_empty() || (rec.len() == 1 && rec[0].is_empty() && joined.is_empty()) {
            continue;
        }
        let mut r = Row::new();
        for (i, h) in header.iter().enumerate() {
            if i < rec.len() {
                r.insert(h.clone(), LuaValue::Str(rec[i].trim().as_bytes().to_vec()));
            }
        }
        rows.push(r);
    }
    (rows, download)
}

fn rows_into(items: &mut TsmItems, rows: &[Row], download: Option<i64>, region: bool) {
    for r in rows {
        let raw = row_str(r, "itemstring")
            .or_else(|| row_str(r, "itemid"))
            .or_else(|| row_str(r, "item"));
        let Some(iid) = raw.and_then(tsm_item_id_val) else {
            continue;
        };
        let variant = tsm_is_variant(raw);
        if variant && tsm_get(items, &iid).is_some_and(|c| c.base) {
            continue; // keep the plain item's price over suffix/variant rows
        }
        let seen = norm_ts(row_str(r, "downloadtime"))
            .or_else(|| norm_ts(row_str(r, "time")))
            .or_else(|| norm_ts(row_str(r, "lastscan")))
            .or(download);
        if region {
            let mkt =
                num(row_str(r, "regionmarketvalue")).or_else(|| num(row_str(r, "marketvalue")));
            tsm_put(items, &iid, None, mkt, None, None, seen);
            continue;
        }
        let min_ = num(row_str(r, "minbuyout"));
        let mut mkt =
            num(row_str(r, "marketvalue")).or_else(|| num(row_str(r, "marketvaluerecent")));
        if mkt.is_none() && min_.is_none() {
            mkt = num(row_str(r, "regionmarketvalue"));
        }
        let cnt = row_str(r, "numauctions").and_then(as_int);
        tsm_put(
            items,
            &iid,
            min_,
            mkt,
            num(row_str(r, "quantity")),
            cnt.filter(|c| *c >= 0),
            seen,
        );
        if !variant {
            if let Some(c) = tsm_get(items, &iid) {
                c.base = true;
            }
        }
    }
}

fn lower_keys(t: &LuaTable) -> Row {
    let mut r = Row::new();
    for (k, v) in t.iter() {
        r.insert(key_text(k).to_lowercase(), v.clone());
    }
    r
}

fn table_into(items: &mut TsmItems, tbl: &LuaTable, download: Option<i64>, region: bool) {
    for (k, v) in tbl.iter() {
        let Some(iid) = tsm_item_id_key(k) else {
            continue;
        };
        if let Some(vt) = v.as_table() {
            let mut low = lower_keys(vt);
            let seen = norm_ts(low.get("downloadtime"))
                .or_else(|| norm_ts(low.get("time")))
                .or_else(|| norm_ts(low.get("lastscan")))
                .or(download);
            low.insert("itemstring".into(), LuaValue::Str(iid.clone().into_bytes()));
            if let Some(s) = seen {
                low.insert("downloadtime".into(), LuaValue::Int(s));
            }
            rows_into(items, &[low], download, region);
        } else {
            tsm_put(items, &iid, None, num(Some(v)), None, None, download);
        }
    }
}

fn looks_price_table(tbl: &LuaTable) -> bool {
    for (k, v) in tbl.iter() {
        if tsm_item_id_key(k).is_none() {
            continue;
        }
        if let Some(vt) = v.as_table() {
            if vt
                .keys()
                .any(|kk| TSM_PRICE_FIELDS.contains(&key_text(kk).to_lowercase().as_str()))
            {
                return true;
            }
        } else if matches!(v, LuaValue::Int(_) | LuaValue::Float(_)) {
            return true;
        }
    }
    false
}

fn tsm_consume(items: &mut TsmItems, val: &LuaValue, download: Option<i64>, region: bool) {
    if let LuaValue::Str(s) = val {
        let s = String::from_utf8_lossy(s);
        if s.contains(',') {
            let (rows, dl) = parse_csv_scan(&s);
            rows_into(items, &rows, dl.or(download), region);
        }
        return;
    }
    let Some(vt) = val.as_table() else { return };
    let low = lower_keys(vt);
    let dl = norm_ts(low.get("downloadtime")).or(download);
    let inner = low.get("data").or_else(|| low.get("items"));
    let target = match inner {
        Some(i) if matches!(i, LuaValue::Table(_) | LuaValue::Str(_)) => i,
        _ => val,
    };
    if let LuaValue::Str(s) = target {
        let s = String::from_utf8_lossy(s);
        if s.contains(',') {
            let (rows, dl2) = parse_csv_scan(&s);
            rows_into(items, &rows, dl2.or(dl), region);
        }
        return;
    }
    let Some(tt) = target.as_table() else { return };
    let arr = tt.array();
    if !arr.is_empty() && arr.iter().all(|x| matches!(x, LuaValue::Table(_))) {
        let rows: Vec<Row> = arr
            .iter()
            .map(|x| lower_keys(x.as_table().unwrap()))
            .collect();
        rows_into(items, &rows, dl, region);
    } else if looks_price_table(tt) {
        table_into(items, tt, dl, region);
    }
}

pub fn parse_tsm(data: &[u8]) -> Result<Snapshot, String> {
    let globals = parse_saved_variables(data);
    let db = global_table(&globals, "TradeSkillMasterDB")?;
    let mut entries = Vec::new();
    iter_scoped(db, 0, &mut entries);

    let mut scan_times: HashMap<(String, String), i64> = HashMap::new();
    for (scope, sname, key, val) in &entries {
        if scope == "c" {
            continue;
        }
        if ["lastcompletescan", "lastauctiondbscan", "lastscan"]
            .contains(&key.to_lowercase().as_str())
        {
            if let Some(t) = norm_ts(Some(val)) {
                scan_times.insert((scope.clone(), sname.clone()), t);
            }
        }
    }

    let mut market_order: Vec<String> = Vec::new();
    let mut markets: HashMap<String, TsmItems> = HashMap::new();
    for (scope, sname, key, val) in &entries {
        if scope == "c" {
            continue;
        }
        let kl = key.to_lowercase();
        if tsm_private(&kl) {
            continue;
        }
        let is_region = TSM_REGION_KEYS.contains(&kl.as_str())
            || (scope == "g" && kl.contains("region") && kl.contains("market"));
        let is_scan = TSM_SCAN_KEYS.contains(&kl.as_str())
            || (kl.contains("auctiondb") && kl.contains("scan"));
        if !(is_region || is_scan) {
            continue;
        }
        let market = if is_region {
            if sname.is_empty() {
                "TSM Region".to_string()
            } else {
                format!("TSM Region ({})", sname)
            }
        } else {
            tsm_market_name(scope, sname)
        };
        let download = scan_times.get(&(scope.clone(), sname.clone())).copied();
        if !markets.contains_key(&market) {
            market_order.push(market.clone());
        }
        let items = markets.entry(market).or_default();
        tsm_consume(items, val, download, is_region);
    }

    let mut built: Option<i64> = scan_times.values().copied().max();
    let mut out = BTreeMap::new();
    for mk in market_order {
        let items = &markets[&mk];
        let mut kept = BTreeMap::new();
        for (k, v) in items {
            if v.min.is_none() && v.mkt.is_none() {
                continue;
            }
            kept.insert(
                k.clone(),
                ItemEntry {
                    name: None,
                    min: v.min,
                    mkt: v.mkt,
                    qty: v.qty,
                    cnt: v.cnt,
                    seen: v.seen,
                    h: v.h.clone(),
                },
            );
        }
        if kept.is_empty() {
            continue;
        }
        for v in kept.values() {
            if let Some(s) = v.seen {
                built = Some(built.unwrap_or(0).max(s));
            }
        }
        out.insert(
            mk,
            Market {
                items: kept,
                names: None,
            },
        );
    }
    Ok(Snapshot {
        source: "tsm".into(),
        built,
        markets: out,
    })
}
