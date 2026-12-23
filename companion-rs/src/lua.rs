//! Safe, read-only recursive-descent parser for Lua SavedVariables files.
//!
//! Only data is parsed: tables, strings, numbers, booleans and nil. No Lua code
//! is ever executed and there is no embedded interpreter. Identifiers other than
//! `true`/`false`/`nil`, function calls, concatenation and other expressions are
//! rejected.
//!
//! The input is handled as raw bytes so binary data inside Lua strings (for
//! example Auctionator v360 CBOR parts) survives byte-for-byte.

use std::fmt;

/// Maximum table nesting depth accepted (guards against stack exhaustion).
const MAX_DEPTH: usize = 200;

#[derive(Debug, Clone, PartialEq)]
pub enum LuaValue {
    Nil,
    Bool(bool),
    Int(i64),
    Float(f64),
    /// Raw string bytes (Lua strings are byte strings).
    Str(Vec<u8>),
    Table(LuaTable),
}

#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub enum LuaKey {
    Int(i64),
    Str(Vec<u8>),
    Bool(bool),
    /// Float key, stored by bit pattern.
    Float(u64),
}

/// A Lua table that preserves insertion order.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct LuaTable {
    entries: Vec<(LuaKey, LuaValue)>,
}

impl LuaTable {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn len(&self) -> usize {
        self.entries.len()
    }

    pub fn is_empty(&self) -> bool {
        self.entries.is_empty()
    }

    pub fn iter(&self) -> impl Iterator<Item = (&LuaKey, &LuaValue)> {
        self.entries.iter().map(|(k, v)| (k, v))
    }

    pub fn keys(&self) -> impl Iterator<Item = &LuaKey> {
        self.entries.iter().map(|(k, _)| k)
    }

    fn position(&self, key: &LuaKey) -> Option<usize> {
        self.entries.iter().position(|(k, _)| k == key)
    }

    /// Sets a key. Existing keys keep their position (like Lua assignment).
    pub fn set(&mut self, key: LuaKey, value: LuaValue) {
        match self.position(&key) {
            Some(i) => self.entries[i].1 = value,
            None => self.entries.push((key, value)),
        }
    }

    pub fn get(&self, key: &LuaKey) -> Option<&LuaValue> {
        self.position(key).map(|i| &self.entries[i].1)
    }

    pub fn get_str(&self, key: &str) -> Option<&LuaValue> {
        self.get(&LuaKey::Str(key.as_bytes().to_vec()))
    }

    pub fn get_int(&self, key: i64) -> Option<&LuaValue> {
        self.get(&LuaKey::Int(key))
    }

    /// Array part: values at integer keys 1..n until the first hole.
    pub fn array(&self) -> Vec<&LuaValue> {
        let mut out = Vec::new();
        let mut i = 1i64;
        while let Some(v) = self.get_int(i) {
            out.push(v);
            i += 1;
        }
        out
    }

    pub fn as_table(&self) -> &LuaTable {
        self
    }
}

impl LuaValue {
    pub fn as_table(&self) -> Option<&LuaTable> {
        match self {
            LuaValue::Table(t) => Some(t),
            _ => None,
        }
    }

    pub fn as_bytes(&self) -> Option<&[u8]> {
        match self {
            LuaValue::Str(s) => Some(s),
            _ => None,
        }
    }

    /// String decoded as UTF-8 (lossy).
    pub fn as_text(&self) -> Option<String> {
        self.as_bytes()
            .map(|b| String::from_utf8_lossy(b).into_owned())
    }

    pub fn as_bool(&self) -> Option<bool> {
        match self {
            LuaValue::Bool(b) => Some(*b),
            _ => None,
        }
    }

    pub fn is_nil(&self) -> bool {
        matches!(self, LuaValue::Nil)
    }
}

impl LuaKey {
    /// Key rendered like Python's `str(key)`.
    pub fn to_py_string(&self) -> String {
        match self {
            LuaKey::Int(i) => i.to_string(),
            LuaKey::Str(s) => String::from_utf8_lossy(s).into_owned(),
            LuaKey::Bool(b) => {
                if *b {
                    "True".into()
                } else {
                    "False".into()
                }
            }
            LuaKey::Float(bits) => py_float_str(f64::from_bits(*bits)),
        }
    }

    pub fn as_str_bytes(&self) -> Option<&[u8]> {
        match self {
            LuaKey::Str(s) => Some(s),
            _ => None,
        }
    }
}

fn py_float_str(f: f64) -> String {
    if f.fract() == 0.0 && f.abs() < 1e16 {
        format!("{:.1}", f)
    } else {
        format!("{}", f)
    }
}

#[derive(Debug, Clone, PartialEq)]
pub struct LuaParseError {
    pub message: String,
    pub line: usize,
}

impl fmt::Display for LuaParseError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{} at line {}", self.message, self.line)
    }
}

impl std::error::Error for LuaParseError {}

struct Parser<'a> {
    s: &'a [u8],
    i: usize,
    depth: usize,
}

fn is_space(c: u8) -> bool {
    matches!(c, b' ' | b'\t' | b'\r' | b'\n' | 0x0c | 0x0b)
}

fn is_name_start(c: u8) -> bool {
    c.is_ascii_alphabetic() || c == b'_'
}

fn is_name_char(c: u8) -> bool {
    c.is_ascii_alphanumeric() || c == b'_'
}

/// If `s[i..]` starts a long bracket `[=*[`, return (level, index after opener).
fn long_open(s: &[u8], i: usize) -> Option<(usize, usize)> {
    if s.get(i) != Some(&b'[') {
        return None;
    }
    let mut j = i + 1;
    while s.get(j) == Some(&b'=') {
        j += 1;
    }
    if s.get(j) == Some(&b'[') {
        Some((j - i - 1, j + 1))
    } else {
        None
    }
}

impl<'a> Parser<'a> {
    fn new(s: &'a [u8]) -> Self {
        Parser { s, i: 0, depth: 0 }
    }

    fn line(&self) -> usize {
        1 + self.s[..self.i.min(self.s.len())]
            .iter()
            .filter(|&&c| c == b'\n')
            .count()
    }

    fn err(&self, what: impl Into<String>) -> LuaParseError {
        LuaParseError {
            message: what.into(),
            line: self.line(),
        }
    }

    fn peek(&self) -> Option<u8> {
        self.s.get(self.i).copied()
    }

    fn skip(&mut self) {
        let s = self.s;
        loop {
            while self.i < s.len() && is_space(s[self.i]) {
                self.i += 1;
            }
            if s[self.i..].starts_with(b"--") {
                if let Some((level, after)) = long_open(s, self.i + 2) {
                    let close = long_close(level);
                    self.i = find(s, &close, after)
                        .map(|e| e + close.len())
                        .unwrap_or(s.len());
                } else {
                    self.i = find(s, b"\n", self.i).map(|e| e + 1).unwrap_or(s.len());
                }
            } else {
                return;
            }
        }
    }

    fn expect(&mut self, ch: u8) -> Result<(), LuaParseError> {
        self.skip();
        if self.peek() != Some(ch) {
            return Err(self.err(format!("expected '{}'", ch as char)));
        }
        self.i += 1;
        Ok(())
    }

    fn value(&mut self) -> Result<LuaValue, LuaParseError> {
        self.skip();
        let c = match self.peek() {
            Some(c) => c,
            None => return Err(self.err("unexpected end of input")),
        };
        if c == b'{' {
            return self.table();
        }
        if c == b'"' || c == b'\'' {
            return self.short_string().map(LuaValue::Str);
        }
        if c == b'[' && long_open(self.s, self.i).is_some() {
            return self.long_string().map(LuaValue::Str);
        }
        if c == b'-'
            || c.is_ascii_digit()
            || (c == b'.' && self.s.get(self.i + 1).is_some_and(u8::is_ascii_digit))
        {
            return self.number();
        }
        if is_name_start(c) {
            let start = self.i;
            while self.i < self.s.len() && is_name_char(self.s[self.i]) {
                self.i += 1;
            }
            let word = &self.s[start..self.i];
            return match word {
                b"true" => Ok(LuaValue::Bool(true)),
                b"false" => Ok(LuaValue::Bool(false)),
                b"nil" => Ok(LuaValue::Nil),
                _ => Err(self.err(format!(
                    "unsupported identifier '{}' (only data is allowed)",
                    String::from_utf8_lossy(word)
                ))),
            };
        }
        Err(self.err("unexpected character"))
    }

    fn number(&mut self) -> Result<LuaValue, LuaParseError> {
        let mut sign = 1f64;
        if self.peek() == Some(b'-') {
            sign = -1.0;
            self.i += 1;
            self.skip();
        }
        let s = self.s;
        let start = self.i;
        if s[self.i..].len() >= 2 && s[self.i] == b'0' && (s[self.i + 1] | 0x20) == b'x' {
            let mut j = self.i + 2;
            // hex float?
            let hstart = j;
            while j < s.len() && (s[j].is_ascii_hexdigit() || s[j] == b'.') {
                j += 1;
            }
            let digits = &s[hstart..j];
            let mut is_float = digits.contains(&b'.');
            if j < s.len() && (s[j] | 0x20) == b'p' {
                is_float = true;
                j += 1;
                if j < s.len() && (s[j] == b'+' || s[j] == b'-') {
                    j += 1;
                }
                while j < s.len() && s[j].is_ascii_digit() {
                    j += 1;
                }
            }
            if digits.iter().all(|&c| c == b'.') {
                return Err(self.err("bad number"));
            }
            self.i = j;
            if is_float {
                let v = parse_hex_float(&String::from_utf8_lossy(&s[start + 2..j]));
                return Ok(LuaValue::Float(sign * v));
            }
            let hex = String::from_utf8_lossy(digits);
            return match u64::from_str_radix(&hex, 16) {
                Ok(v) if v <= i64::MAX as u64 => Ok(LuaValue::Int(sign as i64 * v as i64)),
                Ok(v) => Ok(LuaValue::Float(sign * v as f64)),
                Err(_) => {
                    // very large hex literal
                    Ok(LuaValue::Float(
                        sign * u128::from_str_radix(&hex, 16)
                            .map(|v| v as f64)
                            .unwrap_or(f64::INFINITY),
                    ))
                }
            };
        }
        let mut j = self.i;
        let mut is_float = false;
        while j < s.len() && s[j].is_ascii_digit() {
            j += 1;
        }
        if j < s.len() && s[j] == b'.' {
            is_float = true;
            j += 1;
            while j < s.len() && s[j].is_ascii_digit() {
                j += 1;
            }
        }
        if j == start || (j == start + 1 && s[start] == b'.') {
            return Err(self.err("bad number"));
        }
        if j < s.len() && (s[j] | 0x20) == b'e' {
            let mut k = j + 1;
            if k < s.len() && (s[k] == b'+' || s[k] == b'-') {
                k += 1;
            }
            if k < s.len() && s[k].is_ascii_digit() {
                is_float = true;
                k += 1;
                while k < s.len() && s[k].is_ascii_digit() {
                    k += 1;
                }
                j = k;
            }
        }
        let raw = std::str::from_utf8(&s[start..j]).map_err(|_| self.err("bad number"))?;
        self.i = j;
        if !is_float {
            if let Ok(v) = raw.parse::<i64>() {
                return Ok(LuaValue::Int(if sign < 0.0 { v.wrapping_neg() } else { v }));
            }
        }
        let v: f64 = raw.parse().map_err(|_| self.err("bad number"))?;
        if v.is_nan() || v.is_infinite() {
            return Ok(LuaValue::Nil);
        }
        Ok(LuaValue::Float(sign * v))
    }

    fn short_string(&mut self) -> Result<Vec<u8>, LuaParseError> {
        let quote = self.s[self.i];
        self.i += 1;
        let s = self.s;
        let mut out = Vec::new();
        while self.i < s.len() {
            let c = s[self.i];
            if c == quote {
                self.i += 1;
                return Ok(out);
            }
            if c == b'\n' {
                return Err(self.err("newline in string"));
            }
            if c == b'\\' {
                self.i += 1;
                if self.i >= s.len() {
                    break;
                }
                let e = s[self.i];
                match e {
                    b'a' => out.push(0x07),
                    b'b' => out.push(0x08),
                    b'f' => out.push(0x0c),
                    b'n' => out.push(b'\n'),
                    b'r' => out.push(b'\r'),
                    b't' => out.push(b'\t'),
                    b'v' => out.push(0x0b),
                    b'\\' | b'"' | b'\'' => out.push(e),
                    b'\n' => out.push(b'\n'),
                    b'\r' => {
                        if s.get(self.i + 1) == Some(&b'\n') {
                            self.i += 1;
                        }
                        out.push(b'\n');
                    }
                    b'0'..=b'9' => {
                        let mut j = self.i;
                        let mut v: u32 = 0;
                        while j < s.len() && j < self.i + 3 && s[j].is_ascii_digit() {
                            v = v * 10 + (s[j] - b'0') as u32;
                            j += 1;
                        }
                        out.push((v & 0xff) as u8);
                        self.i = j;
                        continue;
                    }
                    b'x' => {
                        let h = s.get(self.i + 1..self.i + 3).and_then(|h| {
                            std::str::from_utf8(h)
                                .ok()
                                .and_then(|h| u8::from_str_radix(h, 16).ok())
                        });
                        match h {
                            Some(v) => out.push(v),
                            None => return Err(self.err("invalid hex escape")),
                        }
                        self.i += 3;
                        continue;
                    }
                    b'z' => {
                        self.i += 1;
                        while self.i < s.len() && is_space(s[self.i]) {
                            self.i += 1;
                        }
                        continue;
                    }
                    b'u' if s.get(self.i + 1) == Some(&b'{') => {
                        let end = find(s, b"}", self.i + 2)
                            .ok_or_else(|| self.err("invalid unicode escape"))?;
                        let hex = std::str::from_utf8(&s[self.i + 2..end])
                            .map_err(|_| self.err("invalid unicode escape"))?;
                        let cp = u32::from_str_radix(hex, 16)
                            .map_err(|_| self.err("invalid unicode escape"))?;
                        if cp < 0x80 {
                            out.push(cp as u8);
                        } else {
                            // encode as UTF-8 (Lua 5.3 utf8.char semantics for BMP/astral)
                            let mut buf = [0u8; 4];
                            if let Some(ch) = char::from_u32(cp) {
                                out.extend_from_slice(ch.encode_utf8(&mut buf).as_bytes());
                            }
                        }
                        self.i = end + 1;
                        continue;
                    }
                    other => out.push(other),
                }
                self.i += 1;
                continue;
            }
            out.push(c);
            self.i += 1;
        }
        Err(self.err("unterminated string"))
    }

    fn long_string(&mut self) -> Result<Vec<u8>, LuaParseError> {
        let (level, mut start) =
            long_open(self.s, self.i).ok_or_else(|| self.err("bad long string"))?;
        let close = long_close(level);
        if self.s[start..].starts_with(b"\r\n") {
            start += 2;
        } else if self.s.get(start) == Some(&b'\n') || self.s.get(start) == Some(&b'\r') {
            start += 1;
        }
        let end =
            find(self.s, &close, start).ok_or_else(|| self.err("unterminated long string"))?;
        self.i = end + close.len();
        Ok(self.s[start..end].to_vec())
    }

    fn table(&mut self) -> Result<LuaValue, LuaParseError> {
        self.depth += 1;
        if self.depth > MAX_DEPTH {
            return Err(self.err("table nesting too deep"));
        }
        self.i += 1; // '{'
        let mut t = LuaTable::new();
        let mut idx = 1i64;
        loop {
            self.skip();
            let c = match self.peek() {
                Some(c) => c,
                None => return Err(self.err("unterminated table")),
            };
            if c == b'}' {
                self.i += 1;
                break;
            }
            if c == b'[' && long_open(self.s, self.i).is_none() {
                self.i += 1;
                let key = self.value()?;
                self.expect(b']')?;
                self.expect(b'=')?;
                let val = self.value()?;
                if let Some(k) = to_key(key) {
                    t.set(k, val);
                }
                self.separator();
                continue;
            }
            if is_name_start(c) {
                let save = self.i;
                let mut j = self.i;
                while j < self.s.len() && is_name_char(self.s[j]) {
                    j += 1;
                }
                let name = self.s[self.i..j].to_vec();
                self.i = j;
                self.skip();
                if self.peek() == Some(b'=') && self.s.get(self.i + 1) != Some(&b'=') {
                    self.i += 1;
                    let val = self.value()?;
                    t.set(LuaKey::Str(name), val);
                    self.separator();
                    continue;
                }
                self.i = save; // bare identifier value (true/false/nil): positional
            }
            let val = self.value()?;
            t.set(LuaKey::Int(idx), val);
            idx += 1;
            self.separator();
        }
        self.depth -= 1;
        Ok(LuaValue::Table(t))
    }

    fn separator(&mut self) {
        self.skip();
        if matches!(self.peek(), Some(b',') | Some(b';')) {
            self.i += 1;
        }
    }
}

fn to_key(v: LuaValue) -> Option<LuaKey> {
    match v {
        LuaValue::Int(i) => Some(LuaKey::Int(i)),
        LuaValue::Float(f) if f.fract() == 0.0 && f.abs() < 9.2e18 => Some(LuaKey::Int(f as i64)),
        LuaValue::Float(f) => Some(LuaKey::Float(f.to_bits())),
        LuaValue::Str(s) => Some(LuaKey::Str(s)),
        LuaValue::Bool(b) => Some(LuaKey::Bool(b)),
        _ => None,
    }
}

fn long_close(level: usize) -> Vec<u8> {
    let mut v = Vec::with_capacity(level + 2);
    v.push(b']');
    v.extend(std::iter::repeat(b'=').take(level));
    v.push(b']');
    v
}

fn find(s: &[u8], needle: &[u8], from: usize) -> Option<usize> {
    if from > s.len() {
        return None;
    }
    s[from..]
        .windows(needle.len())
        .position(|w| w == needle)
        .map(|p| p + from)
}

fn parse_hex_float(s: &str) -> f64 {
    let (mant, exp) = match s.find(['p', 'P']) {
        Some(p) => (&s[..p], s[p + 1..].parse::<i32>().unwrap_or(0)),
        None => (s, 0),
    };
    let (int_part, frac_part) = match mant.find('.') {
        Some(p) => (&mant[..p], &mant[p + 1..]),
        None => (mant, ""),
    };
    let mut v = 0f64;
    for c in int_part.chars() {
        v = v * 16.0 + c.to_digit(16).unwrap_or(0) as f64;
    }
    let mut scale = 1.0 / 16.0;
    for c in frac_part.chars() {
        v += c.to_digit(16).unwrap_or(0) as f64 * scale;
        scale /= 16.0;
    }
    v * 2f64.powi(exp)
}

/// Parse a single Lua value.
pub fn parse_lua_value(text: &[u8]) -> Result<LuaValue, LuaParseError> {
    Parser::new(text).value()
}

/// Return every top-level `Name = value` assignment as `(name, value)`.
/// Assignments whose value fails to parse are skipped, like the Python companion.
pub fn parse_saved_variables(text: &[u8]) -> Vec<(String, LuaValue)> {
    let mut out: Vec<(String, LuaValue)> = Vec::new();
    let n = text.len();
    let mut line_start = 0usize;
    while line_start <= n {
        let line_end = find(text, b"\n", line_start).unwrap_or(n);
        let mut j = line_start;
        while j < line_end && (text[j] == b' ' || text[j] == b'\t') {
            j += 1;
        }
        if j < line_end && is_name_start(text[j]) {
            let name_start = j;
            while j < line_end && is_name_char(text[j]) {
                j += 1;
            }
            let name_end = j;
            while j < line_end && (text[j] == b' ' || text[j] == b'\t') {
                j += 1;
            }
            if j < line_end && text[j] == b'=' && text.get(j + 1) != Some(&b'=') {
                let mut p = Parser::new(text);
                p.i = j + 1;
                if let Ok(v) = p.value() {
                    let name = String::from_utf8_lossy(&text[name_start..name_end]).into_owned();
                    match out.iter_mut().find(|(k, _)| *k == name) {
                        Some(slot) => slot.1 = v,
                        None => out.push((name, v)),
                    }
                }
            }
        }
        if line_end == n {
            break;
        }
        line_start = line_end + 1;
    }
    out
}

/// Look up a top-level global by name.
pub fn get_global<'a>(globals: &'a [(String, LuaValue)], name: &str) -> Option<&'a LuaValue> {
    globals.iter().find(|(k, _)| k == name).map(|(_, v)| v)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn t(v: LuaValue) -> LuaTable {
        match v {
            LuaValue::Table(t) => t,
            other => panic!("not a table: {:?}", other),
        }
    }

    #[test]
    fn parses_basic_table() {
        let v = parse_lua_value(br#"{ ["a"] = 1, b = "two", 3.5, true, false, nil, -7, 0x10 }"#)
            .unwrap();
        let tb = t(v);
        assert_eq!(tb.get_str("a"), Some(&LuaValue::Int(1)));
        assert_eq!(tb.get_str("b").unwrap().as_bytes(), Some(&b"two"[..]));
        assert_eq!(tb.get_int(1), Some(&LuaValue::Float(3.5)));
        assert_eq!(tb.get_int(2), Some(&LuaValue::Bool(true)));
        assert_eq!(tb.get_int(3), Some(&LuaValue::Bool(false)));
        assert_eq!(tb.get_int(4), Some(&LuaValue::Nil));
        assert_eq!(tb.get_int(5), Some(&LuaValue::Int(-7)));
        assert_eq!(tb.get_int(6), Some(&LuaValue::Int(16)));
        assert_eq!(tb.array().len(), 6);
    }

    #[test]
    fn parses_strings_and_escapes() {
        let v = parse_lua_value(br#""a\nb\t\"q\"\\ \065\x42\255\226\130\172""#).unwrap();
        let b = v.as_bytes().unwrap();
        assert_eq!(&b[..8], b"a\nb\t\"q\"\\"[..8].get(..8).unwrap());
        assert!(b.windows(3).any(|w| w == [0xff, 0xe2, 0x82]));
        assert!(b.ends_with(&[0xac]));
        let v = parse_lua_value(b"'single \\''").unwrap();
        assert_eq!(v.as_bytes(), Some(&b"single '"[..]));
        let v = parse_lua_value(b"[==[long [=[ x ]==]").unwrap();
        assert_eq!(v.as_bytes(), Some(&b"long [=[ x "[..]));
        let v = parse_lua_value(b"[[\nskipped first newline]]").unwrap();
        assert_eq!(v.as_bytes(), Some(&b"skipped first newline"[..]));
    }

    #[test]
    fn skips_comments() {
        let src = b"{\n -- line comment {\n --[[ long\n comment ]]\n [1] = 5, --[=[ x ]=]\n}";
        let tb = t(parse_lua_value(src).unwrap());
        assert_eq!(tb.get_int(1), Some(&LuaValue::Int(5)));
        assert_eq!(tb.len(), 1);
    }

    #[test]
    fn rejects_code() {
        assert!(parse_lua_value(b"os.execute('x')").is_err());
        assert!(parse_lua_value(b"{ loadstring }").is_err());
        assert!(parse_lua_value(b"1 + 2").is_ok()); // trailing tokens ignored like Python
        assert!(parse_lua_value(b"{ [1] = ").is_err());
        assert!(parse_lua_value(b"\"unterminated").is_err());
    }

    #[test]
    fn nesting_limit() {
        let deep = "{".repeat(300) + &"}".repeat(300);
        assert!(parse_lua_value(deep.as_bytes()).is_err());
    }

    #[test]
    fn saved_variables_globals() {
        let src = b"\nFooDB = {\n\t[\"x\"] = 1,\n}\n-- BarDB = { 2 }\nBazDB = \"s\"\nlocal x = 3\nFooDB = { [\"y\"] = 2 }\nBroken = { [\n";
        let g = parse_saved_variables(src);
        let names: Vec<&str> = g.iter().map(|(k, _)| k.as_str()).collect();
        assert_eq!(names, vec!["FooDB", "BazDB"]);
        let foo = get_global(&g, "FooDB").unwrap().as_table().unwrap();
        assert_eq!(foo.get_str("y"), Some(&LuaValue::Int(2)));
        assert!(get_global(&g, "BarDB").is_none());
        assert_eq!(get_global(&g, "BazDB").unwrap().as_bytes(), Some(&b"s"[..]));
    }

    #[test]
    fn numeric_keys_normalized() {
        let tb = t(parse_lua_value(b"{ [2589] = 1, [2.0] = 2, [-3] = 3 }").unwrap());
        assert_eq!(tb.get_int(2589), Some(&LuaValue::Int(1)));
        assert_eq!(tb.get_int(2), Some(&LuaValue::Int(2)));
        assert_eq!(tb.get_int(-3), Some(&LuaValue::Int(3)));
        assert_eq!(LuaKey::Int(2589).to_py_string(), "2589");
    }
}
