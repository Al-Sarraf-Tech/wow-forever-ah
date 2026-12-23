-- ForeverAHScanner.lua
-- MIT License. Copyright (c) 2026 Jamal.
--
-- Prices-only Auction House scanner for WoW Forever.
-- SavedVariables (ForeverAHScannerDB) contain ONLY prices, quantities, item ids/names,
-- timestamps and the market key "<region> <ruleset> - <faction>".
-- No character names, gold, account ids or other personal data are ever written.

local ADDON = "ForeverAHScanner"
local VERSION = "1.2.1"
local FULL_SCAN_COOLDOWN = 15 * 60      -- Blizzard: one full ("getAll") scan per 15 minutes per account
local PAGE_SIZE = 50
local MAX_HISTORY = 120                  -- rolling history points kept per item
local QUERY_TIMEOUT = 20                 -- seconds to wait for a watchlist page
local FULL_QUERY_TIMEOUT = 180           -- a full getAll scan on this client can take minutes
local TICK = 0.25

local resolveWatchNames, itemNameByID  -- forward declarations
local syncBroadcastScan, entryName     -- forward declarations
local PREFIX = "|cff33ff99ForeverAH|r: "

local function msg(text)
  if DEFAULT_CHAT_FRAME then DEFAULT_CHAT_FRAME:AddMessage(PREFIX .. tostring(text)) end
end

local function fmtDuration(sec)
  sec = math.max(0, math.floor(sec or 0))
  return string.format("%d:%02d", math.floor(sec / 60), sec % 60)
end

local function money(copper)
  copper = math.floor(tonumber(copper) or 0)
  local g = math.floor(copper / 10000)
  local s = math.floor((copper % 10000) / 100)
  local c = copper % 100
  if g > 0 then return string.format("%dg %02ds %02dc", g, s, c) end
  if s > 0 then return string.format("%ds %02dc", s, c) end
  return string.format("%dc", c)
end

--------------------------------------------------------------------------------
-- Database
--------------------------------------------------------------------------------
local db
local neutralOverride = false

local function initDB()
  if type(ForeverAHScannerDB) ~= "table" then ForeverAHScannerDB = {} end
  db = ForeverAHScannerDB
  local prev = db.v or 0
  db.built = db.built or 0
  if type(db.realms) ~= "table" then db.realms = {} end
  if type(db.watchlist) ~= "table" then db.watchlist = {} end
  if type(db.settings) ~= "table" then db.settings = {} end
  if db.settings.autoWatchOnOpen == nil then db.settings.autoWatchOnOpen = false end
  -- Opening the Auction House starts a full scan. v1 stored this as off and had no command for it.
  if db.settings.autoFullOnOpen == nil or prev < 2 then db.settings.autoFullOnOpen = true end
  if db.settings.guildSync == nil then db.settings.guildSync = true end
  if db.settings.neutral == nil then db.settings.neutral = false end
  neutralOverride = db.settings.neutral and true or false
  db.lastFullScan = db.lastFullScan or 0
  db.v = 2
end

--------------------------------------------------------------------------------
-- WoW Forever Phase 1 raid watchlist preset
-- Only items named in the verified WoW Forever Phase 1 manuals (build 1.60.1,
-- verified through Dec 22, 2026). Stored by NAME (no guessed item ids); the client
-- resolves ids while scanning. The manuals name no herbs, so none are included.
--------------------------------------------------------------------------------
local RAID_PRESET = {
  -- Natural Flasks (Forever-exclusive, Alchemy 320; only work in Mount Hyjal, Hyjal Summit, Barrow Deeps)
  "Flask of Natural Accuracy", "Flask of Natural Aggression",
  "Flask of Natural Precision", "Flask of Natural Swiftness",
  -- Classic flasks still best-in-slot for many
  "Flask of the Titans", "Flask of Supreme Power", "Flask of Distilled Wisdom",
  -- Elixirs
  "Elixir of the Phalanx", "Elixir of Greater Fortitude", "Elixir of Greater Defense",
  "Elixir of the Mongoose", "Elixir of the Owl", "Greater Mageblood Elixir",
  "Elixir of Wicked Regeneration", "Troll's Blood Elixir", "Greater Arcane Elixir",
  "Elixir of Shadow Power", "Elixir of Nature Power", "Elixir of Fire Power",
  "Elixir of Holy Power", "Elixir of Frost Power",
  -- Potions / anti-venom
  "Major Spellblasting Potion", "Major Frenzy Potion", "Major Mender's Potion",
  "Greater Fire Protection Potion", "Nature Protection Potion",
  "Potion of Poison Cleansing", "Powerful Anti-Venom",
  -- Well Fed foods (Clam Linguine / Savory Turtle Stew are the Stamina foods)
  "Clam Linguine", "Savory Turtle Stew", "Bear Bruscitti", "Steaming Stag Steak",
  "Lobster Stew", "Baked Salmon", "Sage's Tea", "Wicked Smoothie",
  "Soaring Pamplona", "Bat Hachee", "Dragonbreath Chili",
  -- Raid crafting materials
  "Arcanite Bar", "Greater Eternal Essence", "Malleable Essence of Nature",
  "Pitchblende",
}

--------------------------------------------------------------------------------
-- Market key: "<region> <ruleset> - <faction>"
--------------------------------------------------------------------------------
local REGIONS = { [1] = "US", [2] = "KR", [3] = "EU", [4] = "TW", [5] = "CN" }

local function regionName()
  local ok, r = pcall(function() return GetCurrentRegion and GetCurrentRegion() end)
  if ok and r and REGIONS[r] then return REGIONS[r] end
  local ok2, portal = pcall(function() return GetCVar and GetCVar("portal") end)
  if ok2 and type(portal) == "string" and portal ~= "" then return string.upper(portal) end
  return "US"
end

local function rulesetName()
  -- Optional user override: /fah ruleset <name>
  if db.settings.ruleset and db.settings.ruleset ~= "" then return db.settings.ruleset end
  local ok, pvp = pcall(function()
    if C_RealmInfo and C_RealmInfo.GetRealmInfo then
      local info = C_RealmInfo.GetRealmInfo()
      if info and info.isPVP ~= nil then return info.isPVP end
    end
    return nil
  end)
  if ok and pvp ~= nil then return pvp and "PvP" or "PvE" end
  -- Fallback: GetRealmName() never returns a character name, only the realm's name.
  local ok2, realm = pcall(GetRealmName)
  if ok2 and type(realm) == "string" then
    local low = string.lower(realm)
    if string.find(low, "rp", 1, true) and string.find(low, "pvp", 1, true) then return "RP-PvP" end
    if string.find(low, "pvp", 1, true) then return "PvP" end
    if string.find(low, "pve", 1, true) or string.find(low, "normal", 1, true) then return "PvE" end
    if string.find(low, "rp", 1, true) then return "RP" end
  end
  return "PvP"
end

local function factionName()
  if neutralOverride then return "Neutral AH" end
  local f = UnitFactionGroup and UnitFactionGroup("player") or nil
  if f == "Alliance" or f == "Horde" then return f end
  return "Neutral AH"
end

local function marketKey()
  return string.format("%s %s - %s", regionName(), rulesetName(), factionName())
end

--------------------------------------------------------------------------------
-- Price math
--------------------------------------------------------------------------------
-- listings: array of { unit = <copper per unit>, count = <stack size> }
-- min  = lowest unit buyout
-- mkt  = weighted average unit price of the cheapest 15% of units (at least 1 unit)
local function computeStats(listings)
  table.sort(listings, function(a, b) return a.unit < b.unit end)
  local qty, cnt, minUnit = 0, 0, nil
  for _, l in ipairs(listings) do
    qty = qty + l.count
    cnt = cnt + 1
    if not minUnit or l.unit < minUnit then minUnit = l.unit end
  end
  if qty == 0 then return nil end
  local target = math.max(1, math.floor(qty * 0.15 + 0.5))
  local taken, total = 0, 0
  for _, l in ipairs(listings) do
    if taken >= target then break end
    local take = math.min(l.count, target - taken)
    total = total + take * l.unit
    taken = taken + take
  end
  local mkt = taken > 0 and math.floor(total / taken + 0.5) or minUnit
  return { min = math.floor(minUnit + 0.5), mkt = mkt, qty = qty, cnt = cnt }
end

local function recordItem(market, itemID, name, stats, now)
  local m = db.realms[market]
  if not m then m = { items = {} }; db.realms[market] = m end
  if type(m.items) ~= "table" then m.items = {} end
  local it = m.items[itemID]
  if not it then it = { h = {} }; m.items[itemID] = it end
  if name and name ~= "" then it.name = name end
  it.min, it.mkt, it.qty, it.cnt, it.seen = stats.min, stats.mkt, stats.qty, stats.cnt, now
  if type(it.h) ~= "table" then it.h = {} end
  table.insert(it.h, { now, stats.mkt, stats.min, stats.qty, stats.cnt })
  while #it.h > MAX_HISTORY do table.remove(it.h, 1) end
  db.built = now
end

--------------------------------------------------------------------------------
-- Reading auction results (classic API with a C_AuctionHouse fallback)
--------------------------------------------------------------------------------
local function readListings()
  local byItem = {}
  local n = 0
  if GetNumAuctionItems then
    n = GetNumAuctionItems("list") or 0
  end
  -- This client's full scan is 0-based (same as Auctionator). Index n is past the end.
  for i = 0, n - 1 do
    local okInfo, name, count, buyout, itemId = pcall(function()
      local gotName, _, gotCount, _, _, _, _, _, _, gotBuyout, _, _, _, _, _, _, gotId = GetAuctionItemInfo("list", i)
      return gotName, gotCount, gotBuyout, gotId
    end)
    if okInfo then
    if (not itemId or itemId == 0) and type(GetAuctionItemLink) == "function" then
      local okLink, link = pcall(GetAuctionItemLink, "list", i)
      if okLink and type(link) == "string" then
        itemId = tonumber(string.match(link, "item:(%d+)"))
      end
    end
    count = tonumber(count) or 0
    buyout = tonumber(buyout) or 0
    if itemId and itemId > 0 and count > 0 and buyout > 0 then
      local list = byItem[itemId]
      if not list then list = { name = name, listings = {} }; byItem[itemId] = list end
      table.insert(list.listings, { unit = buyout / count, count = count })
    end
    end
  end
  return byItem, n
end

--------------------------------------------------------------------------------
-- Scan engine (state machine driven by a throttled OnUpdate ticker)
--------------------------------------------------------------------------------
local scan = {
  active = false,
  mode = nil,          -- "full" | "watch"
  queue = {},          -- watchlist names still to query
  current = nil,
  page = 0,
  pages = 1,
  waiting = false,
  sentAt = 0,
  results = {},        -- itemID -> { name, listings = {} }
  wanted = nil,        -- for watch scans: set of lowercase names / ids we care about
  started = 0,
  items = 0,
}

local ahOpen = false

local function mergeResults(byItem)
  for itemID, data in pairs(byItem) do
    local dst = scan.results[itemID]
    if not dst then dst = { name = data.name, listings = {} }; scan.results[itemID] = dst end
    for _, l in ipairs(data.listings) do table.insert(dst.listings, l) end
  end
end

local function finishScan(reason)
  local now = time()
  local market = marketKey()
  local saved = 0
  local savedIDs = {}
  for itemID, data in pairs(scan.results) do
    local keep = true
    if scan.mode == "watch" and scan.wanted then
      keep = scan.wanted[itemID] or (data.name and scan.wanted[string.lower(data.name)]) or false
    end
    if keep then
      local stats = computeStats(data.listings)
      if stats then
        recordItem(market, itemID, data.name, stats, now)
        saved = saved + 1
        table.insert(savedIDs, itemID)
      end
    end
  end
  local mode = scan.mode
  scan.active, scan.mode, scan.waiting, scan.queue, scan.results, scan.wanted = false, nil, false, {}, {}, nil
  scan.current = nil
  syncBroadcastScan(market, savedIDs)
  msg(string.format("%s scan %s: %d items saved to market '%s'. Type /reload or log out to write ForeverAHScanner.lua.",
    mode == "full" and "Full" or "Watchlist", reason or "done", saved, market))
end

local function abortScan(reason)
  if not scan.active then return end
  -- Keep whatever partial results we already have (they are real prices).
  finishScan("stopped (" .. tostring(reason) .. ")")
end

local function canQuery(needAll)
  if not CanSendAuctionQuery then return true, true end
  local canQuery_, canQueryAll = CanSendAuctionQuery()
  if needAll then return canQueryAll and true or false, canQueryAll end
  return canQuery_ and true or false, canQueryAll
end

local function fullCooldownLeft()
  local left = FULL_SCAN_COOLDOWN - (time() - (db.lastFullScan or 0))
  return math.max(0, left)
end

local function sendFull()
  if type(QueryAuctionItems) ~= "function" then error("QueryAuctionItems is not available") end
  -- name, minLevel, maxLevel, page, usable, rarity, getAll, exactMatch, filterData
  QueryAuctionItems("", nil, nil, 0, nil, nil, true, false, nil)
  db.lastFullScan = time()
  scan.waiting, scan.sentAt = true, GetTime()
end

local function sendPage(name, page, exact)
  if type(QueryAuctionItems) ~= "function" then return false end
  local ok, err = pcall(QueryAuctionItems, name or "", nil, nil, page or 0, nil, nil, false, exact and true or false, nil)
  if not ok then
    msg("Query failed: " .. tostring(err))
    return false
  end
  scan.waiting, scan.sentAt = true, GetTime()
  return true
end

-- mode "auto" waits quietly until the house can take a full query.
-- returns "started", "cooldown", "wait", "busy", or "closed".
local function startFull(mode)
  local auto = mode == "auto"
  if scan.active then
    if not auto then msg("A scan is already running.") end
    return "busy"
  end
  if not ahOpen then
    if not auto then msg("Open the Auction House first.") end
    return "closed"
  end
  local left = fullCooldownLeft()
  if left > 0 then
    if not auto then
      msg("Full scan is on cooldown for " .. fmtDuration(left) .. ". Use /fah watch for watchlist scans.")
    end
    return "cooldown"
  end
  local ok = canQuery(true)
  if not ok then
    if not auto then msg("The server is not ready for a full scan yet; try again in a moment.") end
    return "wait"
  end
  scan.active, scan.mode, scan.results, scan.started = true, "full", {}, time()
  scan.wantFull = false
  msg("Starting full Auction House scan...")
  local sent, err = pcall(sendFull)
  if not sent then
    scan.active = false
    msg("Full scan failed: " .. tostring(err))
    return "wait"
  end
  return "started"
end

local function watchlistNames()
  local names = {}
  for _, entry in ipairs(db.watchlist) do
    if type(entry) == "table" then
      if entry.name and entry.name ~= "" then table.insert(names, entry.name) end
    elseif type(entry) == "string" then
      if not tonumber(entry) then table.insert(names, entry) end
    end
  end
  return names
end

local function startWatch()
  if scan.active then msg("A scan is already running."); return end
  if not ahOpen then msg("Open the Auction House first."); return end
  resolveWatchNames()
  local names = watchlistNames()
  if #names == 0 then msg("Watchlist is empty. Add items with /fah add <item name>. (Item IDs need a name to search.)"); return end
  scan.active, scan.mode, scan.results, scan.started = true, "watch", {}, time()
  scan.queue = names
  scan.wanted = {}
  for _, entry in ipairs(db.watchlist) do
    if type(entry) == "table" then
      if entry.id then scan.wanted[entry.id] = true end
      if entry.name then scan.wanted[string.lower(entry.name)] = true end
    elseif type(entry) == "string" then
      local id = tonumber(entry)
      if id then scan.wanted[id] = true else scan.wanted[string.lower(entry)] = true end
    end
  end
  scan.current, scan.page, scan.pages = nil, 0, 1
  scan.watchTotal, scan.watchDone = #names, 0
  msg(string.format("Starting watchlist scan of %d items...", #names))
end

local function onResults()
  if not scan.active or not scan.waiting then return end
  scan.waiting = false
  local byItem, n = readListings()
  mergeResults(byItem)
  if scan.mode == "full" then
    if n == 0 then
      scan.waiting = true
      return
    end
    finishScan("done")
    return
  end
  -- watch mode: paginate the current item if the server reports more pages
  local total = 0
  if GetNumAuctionItems then
    local _, totalAll = GetNumAuctionItems("list")
    total = tonumber(totalAll) or n
  end
  scan.pages = math.max(1, math.ceil(total / PAGE_SIZE))
  if scan.page + 1 < scan.pages and n >= PAGE_SIZE then
    scan.page = scan.page + 1
    return -- ticker sends the next page
  end
  scan.current = nil
  scan.watchDone = (scan.watchDone or 0) + 1
end

local ticker = CreateFrame("Frame")
local acc = 0
ticker:SetScript("OnUpdate", function(_, elapsed)
  if not scan.active then return end
  acc = acc + (elapsed or 0)
  if acc < TICK then return end
  acc = 0
  if not ahOpen then abortScan("Auction House closed"); return end
  if scan.waiting then
    local limit = scan.mode == "full" and FULL_QUERY_TIMEOUT or QUERY_TIMEOUT
    if GetTime() - scan.sentAt > limit then
      scan.waiting = false
      if scan.mode == "full" then abortScan("timeout") else
        if scan.current then scan.watchDone = (scan.watchDone or 0) + 1 end
        scan.current = nil
      end
    end
    return
  end
  if scan.mode == "watch" then
    if scan.current then
      -- next page of current item
      if canQuery(false) then sendPage(scan.current, scan.page, true) end
      return
    end
    local nextName = table.remove(scan.queue, 1)
    if not nextName then finishScan("done"); return end
    if canQuery(false) then
      scan.current, scan.page, scan.pages = nextName, 0, 1
      sendPage(nextName, 0, true)
    else
      table.insert(scan.queue, 1, nextName) -- throttled: retry on a later tick
    end
  end
end)


--------------------------------------------------------------------------------
-- Guild sync (prefix "FAHSync", GUILD addon channel, prices only)
-- Wire format (all numbers, plus the market key which is region/ruleset/faction only):
--   H|<market>                              batch header: which market follows
--   D|<itemID>,<mkt>,<min>,<qty>,<cnt>,<ts>  one item snapshot (copper per unit)
--   R                                       request: "anyone scanned this market recently?"
-- No character names, gold or personal data are ever put in a message. The sender name that
-- the game attaches to CHAT_MSG_ADDON is used only in memory to ignore our own messages.
--------------------------------------------------------------------------------
local SYNC_PREFIX = "FAHSync"
local SYNC_SEND_GAP = 0.6          -- seconds between our outgoing addon messages
local SYNC_MAX_QUEUE = 600         -- cap on queued outgoing messages
local SYNC_FRESH_SEC = 30 * 60     -- only share snapshots seen within the last 30 minutes
local SYNC_MAX_AGE = 6 * 3600      -- ignore received snapshots older than 6 hours
local SYNC_REQUEST_GAP = 120       -- at most one request every 2 minutes
local SYNC_REPLY_GAP = 60         -- at most one reply to requests per minute
local SYNC_REPLY_DELAY = 3        -- wait a bit before replying so several guildmates don't all answer

local sync = { queue = {}, lastSend = 0, rxMarket = {}, rxMarketAt = {}, lastRequest = 0,
               lastReply = 0, replyAt = nil, registered = false, sent = 0, received = 0 }

local function syncEnabled()
  return db and db.settings and db.settings.guildSync ~= false
end

local function inGuild()
  local ok, v = pcall(function() return IsInGuild and IsInGuild() end)
  return ok and v and true or false
end

local function syncQueue(text)
  if #sync.queue >= SYNC_MAX_QUEUE then return end
  table.insert(sync.queue, text)
end

local function queueMarketSnapshots(market, onlyFresh)
  local m = db.realms[market]
  if not m or type(m.items) ~= "table" then return 0 end
  local now = time()
  local ids = {}
  for id, it in pairs(m.items) do
    if type(id) == "number" and type(it) == "table" and it.seen
       and (not onlyFresh or now - it.seen <= SYNC_FRESH_SEC) then
      table.insert(ids, id)
    end
  end
  if #ids == 0 then return 0 end
  table.sort(ids)
  syncQueue("H|" .. market)
  for _, id in ipairs(ids) do
    local it = m.items[id]
    syncQueue(string.format("D|%d,%d,%d,%d,%d,%d", id, math.floor(it.mkt or 0), math.floor(it.min or 0),
      math.floor(it.qty or 0), math.floor(it.cnt or 0), math.floor(it.seen)))
  end
  return #ids
end

-- Share the items saved by our own scan (fresh snapshots only).
function syncBroadcastScan(market, ids)
  if not syncEnabled() or not inGuild() or not ids or #ids == 0 then return end
  table.sort(ids)
  local m = db.realms[market]
  if not m then return end
  syncQueue("H|" .. market)
  for _, id in ipairs(ids) do
    local it = m.items[id]
    if it and it.seen then
      syncQueue(string.format("D|%d,%d,%d,%d,%d,%d", id, math.floor(it.mkt or 0), math.floor(it.min or 0),
        math.floor(it.qty or 0), math.floor(it.cnt or 0), math.floor(it.seen)))
    end
  end
end

local function syncRequest()
  if not syncEnabled() or not inGuild() then return end
  local now = GetTime()
  if now - sync.lastRequest < SYNC_REQUEST_GAP then return end
  sync.lastRequest = now
  syncQueue("R")
end

local function syncApply(market, id, mkt, min, qty, cnt, ts)
  local now = time()
  if ts > now + 300 or now - ts > SYNC_MAX_AGE then return false end
  if mkt <= 0 and min <= 0 then return false end
  local m = db.realms[market]
  if not m then m = { items = {} }; db.realms[market] = m end
  if type(m.items) ~= "table" then m.items = {} end
  local it = m.items[id]
  if it and (it.seen or 0) >= ts then return false end -- we already have the same or newer data
  if not it then it = { h = {} }; m.items[id] = it end
  it.min, it.mkt, it.qty, it.cnt, it.seen = min, mkt, qty, cnt, ts
  if type(it.h) ~= "table" then it.h = {} end
  table.insert(it.h, { ts, mkt, min, qty, cnt })
  table.sort(it.h, function(a, b) return (a[1] or 0) < (b[1] or 0) end)
  while #it.h > MAX_HISTORY do table.remove(it.h, 1) end
  if ts > (db.built or 0) then db.built = ts end
  return true
end

local function validMarketKey(market)
  -- "<region> <ruleset> - <faction>" e.g. "US PvP - Horde"; reject anything odd.
  if type(market) ~= "string" or #market > 40 then return false end
  return string.match(market, "^[%w%-]+ [%w%- ]+ %- [%w ]+$") ~= nil
end

local function onSyncMessage(prefix, text, channel, sender)
  if prefix ~= SYNC_PREFIX or channel ~= "GUILD" then return end
  if not syncEnabled() or type(text) ~= "string" or #text > 255 then return end
  if sender and UnitName then
    local me = UnitName("player")
    if me and (sender == me or string.match(sender, "^[^-]+") == me) then return end
  end
  local kind, rest = string.match(text, "^(%a)|?(.*)$")
  if kind == "H" then
    if validMarketKey(rest) then
      sync.rxMarket[sender or "?"] = rest
    else
      sync.rxMarket[sender or "?"] = nil
    end
    sync.rxMarketAt[sender or "?"] = GetTime()
  elseif kind == "D" then
    local market = sync.rxMarket[sender or "?"]
    if not market or GetTime() - (sync.rxMarketAt[sender or "?"] or 0) > 120 then return end
    local id, mkt, min, qty, cnt, ts = string.match(rest, "^(%d+),(%d+),(%d+),(%d+),(%d+),(%d+)$")
    if not id then return end
    if syncApply(market, tonumber(id), tonumber(mkt), tonumber(min), tonumber(qty), tonumber(cnt), tonumber(ts)) then
      sync.received = sync.received + 1
    end
  elseif kind == "R" then
    if syncEnabled() and GetTime() - sync.lastReply >= SYNC_REPLY_GAP and not sync.replyAt then
      sync.replyAt = GetTime() + SYNC_REPLY_DELAY
    end
  end
end

local function syncPump()
  local now = GetTime()
  if sync.replyAt and now >= sync.replyAt then
    sync.replyAt = nil
    if syncEnabled() and inGuild() then
      sync.lastReply = now
      queueMarketSnapshots(marketKey(), true)
    end
  end
  if #sync.queue == 0 then return end
  if not syncEnabled() or not inGuild() then sync.queue = {}; return end
  if now - sync.lastSend < SYNC_SEND_GAP then return end
  local text = table.remove(sync.queue, 1)
  sync.lastSend = now
  local ok = pcall(function() C_ChatInfo.SendAddonMessage(SYNC_PREFIX, text, "GUILD") end)
  if ok then sync.sent = sync.sent + 1 end
end

local function registerSync()
  if sync.registered then return end
  if C_ChatInfo and C_ChatInfo.RegisterAddonMessagePrefix then
    local ok = pcall(C_ChatInfo.RegisterAddonMessagePrefix, SYNC_PREFIX)
    sync.registered = ok and true or false
  end
end

--------------------------------------------------------------------------------
-- Auction House frame bar
--------------------------------------------------------------------------------
local ui = { bar = nil }

local function makeButton(parent, label, width)
  local b = CreateFrame("Button", nil, parent, "UIPanelButtonTemplate")
  b:SetSize(width, 22)
  b:SetText(label)
  return b
end

local function loadRaidPreset(quiet)
  local have = {}
  for _, e in ipairs(db.watchlist) do have[string.lower(entryName(e))] = true end
  local added = 0
  for _, name in ipairs(RAID_PRESET) do
    if not have[string.lower(name)] then
      table.insert(db.watchlist, { name = name })
      have[string.lower(name)] = true
      added = added + 1
    end
  end
  if not quiet then
    msg(string.format("Raid preset: added %d WoW Forever Phase 1 raid items (%d already on the list). Watchlist now has %d items. Use /fah watch to scan.",
      added, #RAID_PRESET - added, #db.watchlist))
  end
  return added
end

local function createBar()
  if ui.bar then return ui.bar end
  local parent = AuctionFrame or AuctionHouseFrame
  if not parent then return nil end
  local bar = CreateFrame("Frame", "ForeverAHScannerBar", parent, BackdropTemplateMixin and "BackdropTemplate" or nil)
  bar:SetSize(640, 30)
  bar:SetPoint("TOPLEFT", parent, "BOTTOMLEFT", 0, 2)
  bar:SetFrameStrata(parent.GetFrameStrata and parent:GetFrameStrata() or "HIGH")
  if bar.SetBackdrop then
    bar:SetBackdrop({
      bgFile = "Interface\\Tooltips\\UI-Tooltip-Background",
      edgeFile = "Interface\\Tooltips\\UI-Tooltip-Border",
      tile = true, tileSize = 16, edgeSize = 12,
      insets = { left = 3, right = 3, top = 3, bottom = 3 },
    })
    bar:SetBackdropColor(0, 0, 0, 0.85)
    bar:SetBackdropBorderColor(0.2, 1, 0.6, 0.9)
  end

  local title = bar:CreateFontString(nil, "OVERLAY", "GameFontNormalSmall")
  title:SetPoint("LEFT", bar, "LEFT", 10, 0)
  title:SetText("|cff33ff99ForeverAH|r")

  local full = makeButton(bar, "Full Scan", 80)
  full:SetPoint("LEFT", title, "RIGHT", 8, 0)
  full:SetScript("OnClick", function() startFull() end)
  full:SetScript("OnEnter", function(self)
    GameTooltip:SetOwner(self, "ANCHOR_TOP")
    GameTooltip:SetText("Full Auction House scan")
    GameTooltip:AddLine("Blizzard allows one full scan per 15 minutes per account.", 1, 1, 1, true)
    GameTooltip:Show()
  end)
  full:SetScript("OnLeave", function() GameTooltip:Hide() end)

  local cd = bar:CreateFontString(nil, "OVERLAY", "GameFontHighlightSmall")
  cd:SetPoint("LEFT", full, "RIGHT", 6, 0)
  cd:SetWidth(70)
  cd:SetJustifyH("LEFT")

  local watch = makeButton(bar, "Watchlist Scan", 110)
  watch:SetPoint("LEFT", cd, "RIGHT", 4, 0)
  watch:SetScript("OnClick", function() startWatch() end)

  local prog = bar:CreateFontString(nil, "OVERLAY", "GameFontHighlightSmall")
  prog:SetPoint("LEFT", watch, "RIGHT", 6, 0)
  prog:SetWidth(110)
  prog:SetJustifyH("LEFT")

  local preset = makeButton(bar, "Load Raid Preset", 120)
  preset:SetPoint("LEFT", prog, "RIGHT", 4, 0)
  preset:SetScript("OnClick", function() loadRaidPreset(false) end)
  preset:SetScript("OnEnter", function(self)
    GameTooltip:SetOwner(self, "ANCHOR_TOP")
    GameTooltip:SetText("Load WoW Forever Phase 1 raid watchlist")
    GameTooltip:AddLine(#RAID_PRESET .. " verified raid flasks, elixirs, potions, foods and crafting materials. Existing watchlist items are kept.", 1, 1, 1, true)
    GameTooltip:Show()
  end)
  preset:SetScript("OnLeave", function() GameTooltip:Hide() end)

  ui.bar, ui.full, ui.cd, ui.watch, ui.prog, ui.preset = bar, full, cd, watch, prog, preset
  bar:Hide()
  return bar
end

local function updateBar()
  local bar = ui.bar
  if not bar or not bar:IsShown() or not db then return end
  local left = fullCooldownLeft()
  local serverReady = true
  if CanSendAuctionQuery then
    local _, canAll = CanSendAuctionQuery()
    if canAll == false then serverReady = false end
  end
  if scan.active then
    ui.full:Disable(); ui.watch:Disable()
  else
    ui.watch:Enable()
    if left > 0 or not serverReady then ui.full:Disable() else ui.full:Enable() end
  end
  if left > 0 then
    ui.cd:SetText("|cffff5555" .. fmtDuration(left) .. "|r")
  elseif not serverReady then
    ui.cd:SetText("|cffffaa00wait|r")
  else
    ui.cd:SetText("|cff55ff55ready|r")
  end
  if scan.active and scan.mode == "watch" then
    local total = scan.watchTotal or 0
    local done = math.min(total, (scan.watchDone or 0) + (scan.current and 1 or 0))
    ui.prog:SetText(string.format("Scanning %d/%d...", math.max(1, done), total))
  elseif scan.active and scan.mode == "full" then
    ui.prog:SetText("Full scan...")
  else
    ui.prog:SetText(#db.watchlist .. " watched")
  end
end

local function showBar()
  local bar = createBar()
  if bar then bar:Show(); updateBar() end
end

local function hideBar()
  if ui.bar then ui.bar:Hide() end
end

--------------------------------------------------------------------------------
-- Watchlist helpers
--------------------------------------------------------------------------------
function itemNameByID(id)
  local n
  if C_Item and C_Item.GetItemNameByID then
    local ok, v = pcall(C_Item.GetItemNameByID, id)
    if ok then n = v end
  end
  if not n and GetItemInfo then
    local ok, v = pcall(GetItemInfo, id)
    if ok then n = v end
  end
  return n
end

-- Fill in missing names for id-only watchlist entries (and remember names seen in scans).
function resolveWatchNames()
  for _, e in ipairs(db.watchlist) do
    if type(e) == "table" and e.id and (not e.name or e.name == "") then
      local n = itemNameByID(e.id)
      if not n then
        for _, m in pairs(db.realms) do
          local it = m.items and m.items[e.id]
          if it and it.name then n = it.name; break end
        end
      end
      if n then e.name = n end
    end
  end
end

function entryName(entry)
  if type(entry) == "table" then return entry.name or tostring(entry.id) end
  return tostring(entry)
end

-- Shift-click link, numeric id, or a plain name.
-- Link shape: |cffffffff|Hitem:12345:...|h[Name]|h|r
local function parseItemArg(text)
  text = (text or ""):gsub("^%s+", ""):gsub("%s+$", "")
  if text == "" then return nil, nil end
  local id = tonumber(string.match(text, "item:(%d+)"))
  local name = string.match(text, "%[(.-)%]")
  if not name or name == "" then
    name = text:gsub("|c%x%x%x%x%x%x%x%x", ""):gsub("|r", "")
    name = name:gsub("^%s+", ""):gsub("%s+$", "")
    if name == "" or string.find(name, "|", 1, true) or string.match(name, "^item:%d+$") then name = nil end
  end
  if not id then
    local numeric = name or text
    if string.match(numeric, "^%d+$") then
      id = tonumber(numeric)
      name = nil
    end
  end
  return id, name
end

local function watchMatch(entry, id, name)
  local eid = nil
  if type(entry) == "table" then eid = tonumber(entry.id)
  elseif type(entry) == "string" then eid = tonumber(entry) end
  if id and eid and eid == tonumber(id) then return true end
  if name and name ~= "" then
    local want = string.lower(name)
    if type(entry) == "table" and type(entry.name) == "string" and string.lower(entry.name) == want then
      return true
    end
    if string.lower(entryName(entry)) == want then return true end
  end
  if id and string.lower(entryName(entry)) == tostring(id) then return true end
  return false
end

local function addWatch(text)
  local id, name = parseItemArg(text)
  if not id and (not name or name == "") then
    msg("Usage: /fah add <item name, item id, or item link>")
    return
  end
  local storedName = name
  if id and (not storedName or storedName == "") then storedName = itemNameByID(id) end
  local entry = id and { id = id, name = storedName } or { name = name }
  for _, e in ipairs(db.watchlist) do
    if watchMatch(e, entry.id, entry.name) then
      msg("Already on watchlist: " .. entryName(e))
      return
    end
  end
  table.insert(db.watchlist, entry)
  msg("Added to watchlist: " .. entryName(entry) .. (id and not entry.name and " (name unknown yet; open AH or cache the item)" or ""))
end

local function removeWatch(text)
  local id, name = parseItemArg(text)
  if not id and (not name or name == "") then
    msg("Usage: /fah remove <item name, item id, or item link>")
    return
  end
  for i, e in ipairs(db.watchlist) do
    if watchMatch(e, id, name) then
      table.remove(db.watchlist, i)
      msg("Removed from watchlist: " .. entryName(e))
      return
    end
  end
  msg("Not on watchlist: " .. (name or tostring(id)))
end

local function listWatch()
  local n = #db.watchlist
  if n == 0 then msg("Watchlist is empty."); return end
  msg("Watchlist (" .. n .. "):")
  local shown = math.min(15, n)
  for i = 1, shown do
    local e = db.watchlist[i]
    local extra = type(e) == "table" and e.id and (" [id " .. e.id .. "]") or ""
    msg("  " .. i .. ". " .. entryName(e) .. extra)
  end
  if n > shown then msg("and " .. (n - shown) .. " more") end
end

local function status()
  local market = marketKey()
  local m = db.realms[market]
  local items, newest = 0, 0
  if m and m.items then
    for _, it in pairs(m.items) do
      items = items + 1
      if (it.seen or 0) > newest then newest = it.seen end
    end
  end
  msg("v" .. VERSION .. " | market: " .. market .. " | AH open: " .. tostring(ahOpen))
  msg(string.format("items in this market: %d | last scan: %s | full scan cooldown: %s | watchlist: %d | scanning: %s",
    items, newest > 0 and (fmtDuration(time() - newest) .. " ago") or "never",
    fullCooldownLeft() > 0 and fmtDuration(fullCooldownLeft()) or "ready", #db.watchlist,
    scan.active and tostring(scan.mode) or "no"))
  msg(string.format("guild sync: %s | in guild: %s | queued: %d | sent: %d | received from guild: %d",
    syncEnabled() and "on" or "off", tostring(inGuild()), #sync.queue, sync.sent, sync.received))
  local markets = {}
  for k in pairs(db.realms) do table.insert(markets, k) end
  table.sort(markets)
  if #markets > 0 then msg("known markets: " .. table.concat(markets, ", ")) end
end

local function clearData()
  db.realms = {}
  db.built = 0
  msg("Cleared all saved price data (watchlist kept).")
end

--------------------------------------------------------------------------------
-- Slash commands
--------------------------------------------------------------------------------
local function help()
  msg("commands:")
  msg("  /fah scan            - full Auction House scan (15 min cooldown)")
  msg("  /fah watch           - scan every item on the watchlist (targeted queries)")
  msg("  /fah add <item>      - add a name, id, or shift-click item link")
  msg("  /fah remove <item>   - remove by name, id, or shift-click link")
  msg("  /fah list            - show the watchlist (ids included)")
  msg("  /fah status          - show market, cooldown and data status")
  msg("  /fah clear           - delete saved price data")
  msg("  /fah neutral [on|off] - show or set Neutral AH mode (saved)")
  msg("  /fah ruleset [name]  - set or clear the ruleset in the market key")
  msg("  /fah auto on|off     - full scan when the Auction House opens (default on)")
  msg("  /fah auto watch on|off - watchlist scan when the Auction House opens")
  msg("  /fah preset          - add the WoW Forever Phase 1 raid watchlist preset")
  msg("  /fah sync [on|off]   - show or set guild price sharing")
  msg("  aliases: help ?, full, ls, st, rm, rem, del, delete, raid")
end

SLASH_FOREVERAHSCANNER1 = "/fah"
SLASH_FOREVERAHSCANNER2 = "/foreverah"
SlashCmdList["FOREVERAHSCANNER"] = function(input)
  local ok, err = pcall(function()
    if db == nil then
      msg("Forever AH is still loading. Try again in a second.")
      return
    end
    input = input or ""
    local cmd, rest = string.match(input, "^%s*(%S*)%s*(.-)%s*$")
    cmd = string.lower(cmd or "")
    if cmd == "" or cmd == "help" or cmd == "?" then help()
    elseif cmd == "scan" or cmd == "full" then startFull()
    elseif cmd == "watch" then startWatch()
    elseif cmd == "add" then addWatch(rest)
    elseif cmd == "remove" or cmd == "rem" or cmd == "rm" or cmd == "del" or cmd == "delete" then removeWatch(rest)
    elseif cmd == "list" or cmd == "ls" then listWatch()
    elseif cmd == "status" or cmd == "st" then status()
    elseif cmd == "clear" then clearData()
    elseif cmd == "neutral" then
      local v = string.lower(rest or "")
      if v == "" then
        msg("Neutral AH mode: " .. (neutralOverride and "on" or "off") .. " (market: " .. marketKey() .. ")")
      elseif v == "on" or v == "off" then
        neutralOverride = v == "on"
        db.settings.neutral = neutralOverride
        msg("Neutral AH mode: " .. (neutralOverride and "on" or "off") .. " (market: " .. marketKey() .. ")")
      else
        msg("Usage: /fah neutral [on|off]")
      end
    elseif cmd == "ruleset" then
      if rest == "" then db.settings.ruleset = nil else db.settings.ruleset = rest end
      msg("Market: " .. marketKey())
    elseif cmd == "auto" then
      local v = string.lower(rest or "")
      if v == "" then
        msg("Auto full scan when the Auction House opens: " .. (db.settings.autoFullOnOpen and "on" or "off"))
        msg("Auto watchlist scan when the Auction House opens: " .. (db.settings.autoWatchOnOpen and "on" or "off"))
      elseif v == "on" or v == "full" or v == "full on" then
        db.settings.autoFullOnOpen = true
        msg("Auto full scan when the Auction House opens: on")
      elseif v == "off" or v == "full off" then
        db.settings.autoFullOnOpen = false
        scan.wantFull = false
        msg("Auto full scan when the Auction House opens: off")
      elseif v == "watch" or v == "watch on" then
        db.settings.autoWatchOnOpen = true
        msg("Auto watchlist scan when the Auction House opens: on")
      elseif v == "watch off" then
        db.settings.autoWatchOnOpen = false
        msg("Auto watchlist scan when the Auction House opens: off")
      else
        msg("Use /fah auto on, /fah auto off, or /fah auto watch on|off")
      end
    elseif cmd == "preset" or cmd == "raid" then
      loadRaidPreset(false)
    elseif cmd == "sync" then
      local v = string.lower(rest or "")
      if v == "" then
        msg(string.format("Guild sync: %s | in guild: %s | queued: %d",
          syncEnabled() and "on" or "off", tostring(inGuild()), #sync.queue))
      elseif v == "on" or v == "off" then
        if v == "on" then db.settings.guildSync = true
        else db.settings.guildSync = false; sync.queue = {}; sync.replyAt = nil end
        msg("Guild sync: " .. (syncEnabled() and "on" or "off") .. (inGuild() and "" or " (you are not in a guild)"))
      else
        msg("Usage: /fah sync [on|off]")
      end
    else help() end
  end)
  if not ok then msg(err) end
end

--------------------------------------------------------------------------------
-- Events
--------------------------------------------------------------------------------
local f = CreateFrame("Frame")
f:RegisterEvent("ADDON_LOADED")
f:RegisterEvent("AUCTION_HOUSE_SHOW")
f:RegisterEvent("AUCTION_HOUSE_CLOSED")
f:RegisterEvent("AUCTION_ITEM_LIST_UPDATE")
f:RegisterEvent("CHAT_MSG_ADDON")
f:SetScript("OnEvent", function(_, event, arg1, arg2, arg3, arg4)
  if event == "ADDON_LOADED" then
    if arg1 == ADDON then
      initDB()
      registerSync()
      msg("loaded. Opening the Auction House starts a full scan. /fah for commands.")
      local shown = (AuctionFrame and AuctionFrame:IsShown()) or (AuctionHouseFrame and AuctionHouseFrame:IsShown())
      if shown then
        ahOpen = true
        showBar()
        if db.settings.autoFullOnOpen and not scan.active then scan.wantFull = true end
      end
    end
  elseif event == "AUCTION_HOUSE_SHOW" then
    ahOpen = true
    showBar()
    syncRequest()
    if db and not scan.active then
      if db.settings.autoFullOnOpen then
        scan.wantFull = true
        scan.fullWait = 0
      elseif db.settings.autoWatchOnOpen then
        startWatch()
      end
    end
  elseif event == "AUCTION_HOUSE_CLOSED" then
    ahOpen = false
    scan.wantFull = false
    hideBar()
    if scan.active then abortScan("Auction House closed") end
  elseif event == "AUCTION_ITEM_LIST_UPDATE" then
    onResults()
  elseif event == "CHAT_MSG_ADDON" then
    if db then onSyncMessage(arg1, arg2, arg3, arg4) end
  end
end)

-- UI + guild-send pump (runs even when no scan is active)
local uiTicker = CreateFrame("Frame")
local uiAcc = 0
uiTicker:SetScript("OnUpdate", function(_, elapsed)
  if not db then return end
  uiAcc = uiAcc + (elapsed or 0)
  if uiAcc < TICK then return end
  uiAcc = 0
  syncPump()
  if scan.wantFull and ahOpen and not scan.active then
    local result = startFull("auto")
    if result == "wait" then
      scan.fullWait = (scan.fullWait or 0) + TICK
      if scan.fullWait > 8 then
        scan.wantFull = false
        msg("The Auction House is not accepting a full scan yet. Another addon may be using the 15 minute query. Open the house again after that finishes.")
      end
    elseif result == "cooldown" then
      scan.wantFull = false
      msg("Auction House open. Next full scan in " .. fmtDuration(fullCooldownLeft()) .. ".")
    else
      scan.wantFull = false
    end
  end
  if ahOpen then updateBar() end
end)
