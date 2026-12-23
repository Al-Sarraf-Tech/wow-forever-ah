//! Forever AH desktop companion library.
//!
//! Reads WoW SavedVariables files (never executing Lua), extracts auction
//! prices only, and uploads normalized snapshots to `POST /api/v1/ingest`.
//! `GoonbergTerminal.lua` is never read because it holds personal data.

pub mod config;
pub mod lua;
pub mod parsers;
pub mod uploader;

/// File name that must never be read (contains personal data).
pub const PRIVATE_FILE: &str = "goonbergterminal.lua";
