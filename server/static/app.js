/* FOREVER AH TERMINAL — live dashboard client.
 * Zero dependencies. Talks to:
 *   GET  /api/v1/markets
 *   GET  /api/v1/ticker?market=&limit=
 *   GET  /api/v1/ticker/stream?market=&limit=&interval=   (SSE, event "ticker")
 *   GET  /api/v1/items/{id}?market=&hours=
 *   GET  /api/v1/watchlist?market=
 *   POST /api/v1/watchlist   {market, items, replace}
 *   GET  /api/v1/movers?market=        (optional; falls back to client-side calc)
 *   GET  /download/*.zip               (optional)
 *   GET  /health
 */
(function () {
  "use strict";

  var $ = function (id) { return document.getElementById(id); };
  var ORIGIN = window.location.origin;
  var LS = {
    get: function (k, d) { try { var v = localStorage.getItem("fah." + k); return v === null ? d : JSON.parse(v); } catch (e) { return d; } },
    set: function (k, v) { try { localStorage.setItem("fah." + k, JSON.stringify(v)); } catch (e) {} }
  };

  var INTERVALS = [5, 10, 15, 30, 45, 60, 120, 300, 600, 900, 1800, 3600, 7200, 14400, 21600, 28800, 43200, 86400];
  function normInterval(v) {
    v = parseInt(v, 10);
    return INTERVALS.indexOf(v) >= 0 ? v : 10;
  }
  function intervalLabel(v) {
    if (v === 3600) return "HOURLY";
    if (v === 86400) return "1D";
    if (v >= 3600 && v % 3600 === 0) return (v / 3600) + "h";
    if (v >= 60 && v % 60 === 0) return (v / 60) + "m";
    return v + "s";
  }

  var state = {
    markets: [],
    market: LS.get("market", ""),
    interval: normInterval(LS.get("interval", 10)),
    tab: LS.get("tab", "all"),
    search: "",
    limit: LS.get("limit", 300),
    sortKey: LS.get("sortKey", "name"),
    sortDir: LS.get("sortDir", 1),
    ticker: null,          // latest ticker payload for state.market
    allTickers: {},        // market -> ticker payload (for spreads)
    watch: {},             // item_key -> name
    watchCustom: false,
    localWatch: LS.get("localWatch", {}), // market -> {item_key: name}
    prevMkt: {},
    es: null,
    esFails: 0,
    pollTimer: null,
    selected: null,        // item_key
    selectedName: "",
    detail: null,
    hours: LS.get("hours", 168),
    moversServer: null,    // null = unknown, false = unavailable, object = data
    health: null,
    receivedAt: 0
  };

  /* ---------------- helpers ---------------- */
  function esc(t) {
    return String(t === null || t === undefined ? "" : t).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }
  function money(c, opts) {
    if (c === null || c === undefined || isNaN(c)) return '<span class="flat">—</span>';
    c = Math.round(c);
    var neg = c < 0; c = Math.abs(c);
    var g = Math.floor(c / 10000), s = Math.floor((c % 10000) / 100), k = c % 100, out = "";
    var full = opts && opts.full;
    if (g || full) out += '<span class="g">' + g.toLocaleString() + "g</span> ";
    if (g || s || full) out += '<span class="s">' + ((g || full) ? String(s).padStart(2, "0") : s) + "s</span> ";
    out += '<span class="c">' + ((g || s || full) ? String(k).padStart(2, "0") : k) + "c</span>";
    return '<span class="money">' + (neg ? "-" : "") + out.trim() + "</span>";
  }
  function age(s) {
    if (s === null || s === undefined) return "—";
    s = Math.max(0, Math.round(s));
    if (s < 90) return s + "s";
    if (s < 5400) return Math.round(s / 60) + "m";
    if (s < 172800) return (s / 3600).toFixed(1) + "h";
    return Math.round(s / 86400) + "d";
  }
  function ageCls(s) { return s === null || s === undefined ? "" : (s < 900 ? "agefresh" : (s < 7200 ? "ageok" : "agestale")); }
  function deltaHtml(d) {
    if (d === null || d === undefined || isNaN(d)) return '<span class="flat">—</span>';
    var cls = d > 0.05 ? "up" : (d < -0.05 ? "down" : "flat");
    var arrow = d > 0.05 ? "▲" : (d < -0.05 ? "▼" : "■");
    return '<span class="delta ' + cls + '">' + arrow + " " + (d > 0 ? "+" : "") + Number(d).toFixed(2) + "%</span>";
  }
  var SRC_LABEL = {
    forever_ah: "ForeverAH", goonberg_share: "Goonberg", goonberg: "Goonberg", auctionator: "Auctionator",
    tsm: "TSM", tradeskillmaster: "TSM", blizzard_api: "Blizzard", custom: "Custom"
  };
  function srcBadge(s) {
    var key = String(s || "custom").toLowerCase();
    var cls = SRC_LABEL[key] ? key : "other";
    if (key.indexOf("tsm") === 0) cls = "tsm";
    return '<span class="src-badge src-' + esc(cls) + '">' + esc(SRC_LABEL[key] || (key.indexOf("tsm") === 0 ? "TSM" : s || "—")) + "</span>";
  }
  function itemName(it) {
    return it.name || (String(it.item_key || "").indexOf("name:") === 0 ? it.item_key.slice(5) : "Item " + (it.item_id || it.item_key));
  }
  function num(v) { return v === null || v === undefined ? "—" : Number(v).toLocaleString(); }
  // The server can return transient 500s when several requests hit it at once
  // (shared SQLite connection), so GET requests are queued and retried.
  var getChain = Promise.resolve();
  function rawFetch(path, opts) {
    return fetch(path, opts).then(function (r) {
      return r.text().then(function (t) {
        var j = null; try { j = t ? JSON.parse(t) : null; } catch (e) {}
        return { ok: r.ok, status: r.status, json: j };
      });
    });
  }
  function api(path, opts, attempt) {
    var isGet = !opts || !opts.method || opts.method === "GET";
    if (!isGet) return rawFetch(path, opts);
    attempt = attempt || 0;
    var run = function () {
      return rawFetch(path, opts).then(function (r) {
        if (r.status >= 500 && attempt < 3) {
          return new Promise(function (res) { setTimeout(res, 250 * (attempt + 1)); }).then(function () { return api(path, opts, attempt + 1); });
        }
        return r;
      }, function (e) {
        if (attempt < 2) {
          return new Promise(function (res) { setTimeout(res, 400); }).then(function () { return api(path, opts, attempt + 1); });
        }
        throw e;
      });
    };
    var p = getChain.then(run, run);
    getChain = p.then(function () {}, function () {});
    return p;
  }
  var toastTimer = null;
  function toast(msg, err) {
    var t = $("toast"); t.textContent = msg; t.className = "toast" + (err ? " err" : ""); t.hidden = false;
    clearTimeout(toastTimer); toastTimer = setTimeout(function () { t.hidden = true; }, 3500);
  }
  function mq(market) { return market ? "market=" + encodeURIComponent(market) : ""; }

  /* ---------------- connection badge ---------------- */
  function setConn(mode) {
    var b = $("conn");
    var il = intervalLabel(state.interval);
    if (mode === "live") { b.className = "live-badge live"; b.innerHTML = '<span class="dot"></span>LIVE · ' + il; }
    else if (mode === "poll") { b.className = "live-badge live"; b.innerHTML = '<span class="dot"></span>LIVE · POLL' + (state.interval >= 3600 ? " · " : " ") + il; }
    else if (mode === "wait") { b.className = "live-badge wait"; b.innerHTML = '<span class="dot"></span>CONNECTING'; }
    else { b.className = "live-badge down"; b.innerHTML = '<span class="dot"></span>RECONNECTING'; }
  }

  /* ---------------- markets ---------------- */
  function loadMarkets() {
    return api("/api/v1/markets").then(function (r) {
      if (!r.ok || !r.json) return;
      state.markets = r.json.markets || [];
      var sel = $("marketSel");
      var names = state.markets.map(function (m) { return m.market; });
      // Every ruleset, even before a scan arrives. The house cut does not change between them.
      ["Normal", "PvP", "Roleplay", "Roleplay PvP"].forEach(function (rs) {
        ["Alliance", "Horde", "Neutral AH"].forEach(function (house) {
          var n = "US " + rs + " - " + house;
          if (names.indexOf(n) < 0) names.push(n);
        });
      });
      if (state.market && names.indexOf(state.market) < 0) names.push(state.market);
      sel.innerHTML = names.map(function (n) {
        var m = state.markets.filter(function (x) { return x.market === n; })[0];
        return '<option value="' + esc(n) + '">' + esc(n) + (m ? " (" + m.items + ")" : "") + "</option>";
      }).join("");
      if (!state.market && state.markets.length) {
        state.market = state.markets.slice().sort(function (a, b) { return (b.last_seen || 0) - (a.last_seen || 0); })[0].market;
      }
      if (state.market) sel.value = state.market;
      $("sScannersAll").textContent = r.json.active_scanners === undefined ? "" : "network total " + r.json.active_scanners;
    }).catch(function () {});
  }

  /* ---------------- watchlist ---------------- */
  function loadWatch() {
    return api("/api/v1/watchlist?" + mq(state.market)).then(function (r) {
      state.watch = {};
      if (r.ok && r.json) {
        state.watchCustom = !!r.json.custom;
        (r.json.items || []).forEach(function (w) { state.watch[w.item_key] = w.name; });
      }
      var lw = state.localWatch[state.market || "*"];
      if (lw) Object.keys(lw).forEach(function (k) { if (lw[k]) state.watch[k] = lw[k]; else delete state.watch[k]; });
      renderAll();
      updateWatchBtn();
    }).catch(function () {});
  }
  function isWatched(key) { return Object.prototype.hasOwnProperty.call(state.watch, key); }

  function toggleWatch() {
    var key = state.selected; if (!key) return;
    var add = !isWatched(key);
    var mk = state.market || "*";
    var items = Object.keys(state.watch);
    if (add) items.push(key); else items = items.filter(function (k) { return k !== key; });
    var btn = $("watchBtn"); btn.disabled = true;
    var headers = { "Content-Type": "application/json" };
    var tok = LS.get("token", "");
    if (tok) headers["Authorization"] = "Bearer " + tok;
    api("/api/v1/watchlist", { method: "POST", headers: headers, body: JSON.stringify({ market: mk, items: items, replace: true }) })
      .then(function (r) {
        btn.disabled = false;
        if (r.ok && r.json) {
          state.watch = {};
          (r.json.items || []).forEach(function (w) { state.watch[w.item_key] = w.name; });
          state.watchCustom = !!r.json.custom;
          if (state.localWatch[mk]) { delete state.localWatch[mk]; LS.set("localWatch", state.localWatch); }
          toast((add ? "★ Added to" : "Removed from") + " server watchlist: " + state.selectedName);
        } else if (r.status === 401) {
          var t = window.prompt("The server requires an ingest API key to change the shared watchlist.\nEnter the key to save for everyone, or press Cancel to keep a personal watchlist in this browser only:");
          if (t) { LS.set("token", t.trim()); btn.disabled = false; return toggleWatch(); }
          localWatchSet(mk, key, add);
        } else {
          localWatchSet(mk, key, add);
        }
        renderAll(); updateWatchBtn();
      }).catch(function () { btn.disabled = false; localWatchSet(mk, key, add); renderAll(); updateWatchBtn(); });
  }
  function localWatchSet(mk, key, add) {
    state.localWatch[mk] = state.localWatch[mk] || {};
    state.localWatch[mk][key] = add ? (state.selectedName || true) : false;
    LS.set("localWatch", state.localWatch);
    if (add) state.watch[key] = state.selectedName; else delete state.watch[key];
    toast((add ? "★ Added to" : "Removed from") + " personal watchlist (this browser): " + state.selectedName);
  }
  function updateWatchBtn() {
    var b = $("watchBtn");
    if (!state.selected) { b.disabled = true; b.textContent = "★ Watchlist"; b.className = "btn-watch"; return; }
    var w = isWatched(state.selected);
    b.disabled = false;
    b.textContent = w ? "− Remove from Watchlist" : "+ Add to Watchlist";
    b.className = "btn-watch" + (w ? " on" : "");
  }

  /* ---------------- live stream ---------------- */
  function streamParams() {
    var p = new URLSearchParams();
    if (state.market) p.set("market", state.market);
    p.set("limit", "5000");
    p.set("interval", String(state.interval));
    p.set("sort", "name");
    return p.toString();
  }
  function stopPoll() { if (state.pollTimer) { clearInterval(state.pollTimer); state.pollTimer = null; } }
  function startPoll() {
    if (state.pollTimer) return;
    var tick = function () {
      api("/api/v1/ticker?" + streamParams()).then(function (r) {
        if (r.ok && r.json) { setConn("poll"); onTicker(r.json); } else setConn("down");
      }).catch(function () { setConn("down"); });
    };
    tick();
    state.pollTimer = setInterval(tick, Math.max(5, state.interval) * 1000);
  }
  function connect() {
    if (state.es) { state.es.close(); state.es = null; }
    stopPoll();
    if (!window.EventSource) { startPoll(); return; }
    setConn(state.ticker ? "down" : "wait");
    var es = new EventSource("/api/v1/ticker/stream?" + streamParams());
    state.es = es;
    es.addEventListener("ticker", function (e) {
      state.esFails = 0; setConn("live");
      try { onTicker(JSON.parse(e.data)); } catch (x) {}
    });
    es.onopen = function () { state.esFails = 0; };
    es.onerror = function () {
      setConn("down");
      state.esFails += 1;
      // If SSE keeps failing (e.g. a proxy buffering streams), fall back to polling.
      if (state.esFails >= 3 && !state.ticker) { es.close(); state.es = null; startPoll(); }
      else if (state.esFails >= 6) { es.close(); state.es = null; startPoll(); }
    };
  }
  function onTicker(d) {
    if (d.market && !state.market) { state.market = d.market; $("marketSel").value = d.market; loadWatch(); }
    if (d.market && state.market && d.market !== state.market) return;
    state.ticker = d;
    state.receivedAt = Date.now();
    if (d.market) state.allTickers[d.market] = d;
    renderAll();
    if (state.selected) refreshDetail(false);
  }

  /* ---------------- other markets (spreads) ---------------- */
  function loadOtherMarkets() {
    var jobs = state.markets.filter(function (m) { return m.market !== state.market; }).slice(0, 24).map(function (m) {
      return api("/api/v1/ticker?limit=5000&" + mq(m.market)).then(function (r) {
        if (r.ok && r.json) state.allTickers[m.market] = r.json;
      }).catch(function () {});
    });
    return Promise.all(jobs).then(function () { renderMovers(); });
  }

  /* ---------------- rendering ---------------- */
  function liveAgeOffset() { return state.receivedAt ? Math.floor((Date.now() - state.receivedAt) / 1000) : 0; }

  function renderStatus() {
    var d = state.ticker;
    var m = state.markets.filter(function (x) { return x.market === state.market; })[0];
    $("sItems").textContent = m ? m.items.toLocaleString() : (d ? (d.count || 0).toLocaleString() : "0");
    $("sScanners").textContent = d ? d.active_scanners : (m ? m.active_scanners : 0);
    var a = d && d.latest_scan_age_sec !== null && d.latest_scan_age_sec !== undefined ? d.latest_scan_age_sec + liveAgeOffset()
      : (m && m.age_sec !== null ? m.age_sec : null);
    var el = $("sAge"); el.textContent = age(a); el.className = "v " + ageCls(a);
    $("sMarkets").textContent = state.markets.length;
    var srcs = m && m.sources ? m.sources : [];
    $("sSources").textContent = srcs.length ? srcs.map(function (s) { return SRC_LABEL[s] || s; }).join(", ") : "—";
    $("sWatch").textContent = Object.keys(state.watch).length + (state.watchCustom ? "" : " (default)");
  }

  function renderTape() {
    var d = state.ticker;
    var track = $("tapeTrack");
    if (!d || !d.items.length) {
      track.innerHTML = '<span class="tick-wait">Waiting for auction scans… run /fah scan in-game, then the companion uploader.</span>';
      track.style.animation = "none";
      return;
    }
    track.style.animation = "";
    var watched = d.items.filter(function (i) { return isWatched(i.item_key); });
    var rest = d.items.filter(function (i) { return !isWatched(i.item_key); })
      .sort(function (a, b) { return Math.abs(b.delta_pct || 0) - Math.abs(a.delta_pct || 0); });
    var list = watched.concat(rest).slice(0, 80);
    var html = list.map(function (it) {
      return '<span class="tick" data-key="' + esc(it.item_key) + '">' +
        (isWatched(it.item_key) ? '<span class="star">★</span>' : "") +
        '<span class="nm">' + esc(itemName(it)) + '</span><span class="pill">' + money(it.min !== null && it.min !== undefined ? it.min : it.mkt, { full: true }) +
        "</span>" + deltaHtml(it.delta_pct) + "</span>";
    }).join("");
    track.innerHTML = html + html;
    var secs = Math.max(30, list.length * 4);
    track.style.setProperty("--tape-dur", secs + "s");
  }

  function rowsForTab() {
    var d = state.ticker; if (!d) return [];
    var rows = d.items.slice();
    if (state.tab === "watch") rows = rows.filter(function (i) { return isWatched(i.item_key); });
    if (state.tab === "movers") rows = rows.filter(function (i) { return i.delta_pct !== null && i.delta_pct !== undefined && Math.abs(i.delta_pct) > 0.001; });
    var q = state.search.trim().toLowerCase();
    if (q) rows = rows.filter(function (i) {
      return itemName(i).toLowerCase().indexOf(q) >= 0 || String(i.item_id || "") === q || String(i.item_key) === q;
    });
    return rows;
  }
  function sortRows(rows) {
    var k = state.sortKey, dir = state.sortDir;
    var val = function (it) {
      if (k === "name") return itemName(it).toLowerCase();
      if (k === "delta") return it.delta_pct === null || it.delta_pct === undefined ? (dir === 1 ? Infinity : -Infinity) : (state.tab === "movers" ? Math.abs(it.delta_pct) : it.delta_pct);
      if (k === "source") return String(it.source || "");
      if (k === "keep") return afterCut(it.mkt, state.market);
      var v = it[k];
      return v === null || v === undefined ? -Infinity : v;
    };
    rows.sort(function (a, b) {
      var x = val(a), y = val(b);
      if (x < y) return -1 * dir; if (x > y) return 1 * dir;
      return itemName(a).localeCompare(itemName(b));
    });
    return rows;
  }

  function renderTable() {
    var d = state.ticker;
    var body = $("rows");
    document.querySelectorAll("#tbl th[data-sort]").forEach(function (th) {
      var a = th.querySelector(".arrow");
      a.textContent = th.getAttribute("data-sort") === state.sortKey ? (state.sortDir === 1 ? "▲" : "▼") : "";
    });
    document.querySelectorAll(".tabs button").forEach(function (b) { b.className = b.getAttribute("data-tab") === state.tab ? "on" : ""; });
    if (!d) { body.innerHTML = ""; return; }
    var rows = sortRows(rowsForTab());
    var total = rows.length;
    if (state.limit > 0) rows = rows.slice(0, state.limit);
    $("rowCount").textContent = rows.length + " shown / " + total + " matching / " + d.items.length + " loaded";
    $("empty").hidden = d.items.length > 0;
    if (d.items.length && !rows.length) {
      body.innerHTML = '<tr><td class="l" colspan="9" style="color:var(--dim);padding:24px">No items match this view' +
        (state.tab === "movers" ? " (no price changes recorded yet)." : ".") + "</td></tr>";
      return;
    }
    var off = liveAgeOffset();
    var html = rows.map(function (it) {
      var pk = (d.market || "") + "|" + it.item_key;
      var cls = "";
      if (state.prevMkt[pk] !== undefined && it.mkt !== null && state.prevMkt[pk] !== it.mkt) cls = it.mkt > state.prevMkt[pk] ? "flash-up" : "flash-down";
      if (state.selected === it.item_key) cls += " sel";
      var a = it.age_sec + off;
      return '<tr class="' + cls.trim() + '" data-key="' + esc(it.item_key) + '">' +
        '<td class="l"><span class="iname">' + (isWatched(it.item_key) ? '<span class="wstar">★</span>' : "") + esc(itemName(it)) +
        '</span><span class="iid">' + esc(it.item_id || it.item_key) + "</span></td>" +
        "<td>" + money(it.min) + "</td><td>" + money(it.mkt) + "</td><td>" + money(afterCut(it.mkt, d.market || state.market)) + "</td><td>" + num(it.qty) + "</td>" +
        '<td class="hide-sm col-cnt">' + num(it.cnt) + "</td>" +
        "<td>" + deltaHtml(it.delta_pct) + "</td>" +
        "<td>" + srcBadge(it.source) + "</td>" +
        '<td class="' + ageCls(a) + '">' + age(a) + "</td></tr>";
    }).join("");
    body.innerHTML = html;
    d.items.forEach(function (it) { state.prevMkt[(d.market || "") + "|" + it.item_key] = it.mkt; });
  }

  /* ---------------- movers & spreads ---------------- */
  function loadMovers() {
    return api("/api/v1/movers?" + mq(state.market)).then(function (r) {
      state.moversServer = (r.ok && r.json && typeof r.json === "object") ? r.json : false;
    }).catch(function () { state.moversServer = false; }).then(renderMovers);
  }
  function normMover(x) {
    return {
      item_key: String(x.item_key || x.item_id || (x.name ? "name:" + String(x.name).toLowerCase() : "")),
      name: x.name, delta: x.delta_pct !== undefined ? x.delta_pct : (x.change_pct !== undefined ? x.change_pct : x.pct),
      price: x.min !== undefined && x.min !== null ? x.min : (x.mkt !== undefined ? x.mkt : x.price),
      market: x.market
    };
  }
  function pickList(obj, keys) {
    for (var i = 0; i < keys.length; i++) if (Array.isArray(obj[keys[i]])) return obj[keys[i]].map(normMover);
    return null;
  }
  function moverLi(m, pctHtml, sub) {
    return '<li data-key="' + esc(m.item_key) + '"' + (m.market ? ' data-market="' + esc(m.market) + '"' : "") + '>' +
      '<span class="nm">' + esc(m.name || ("Item " + m.item_key)) + "</span>" +
      "<span>" + money(m.price) + "</span>" + '<span class="pct">' + pctHtml + "</span>" +
      (sub ? '<span class="sub">' + sub + "</span>" : "") + "</li>";
  }
  function renderMovers() {
    var srv = state.moversServer;
    var drops = null, spikes = null, srcLabel = "client calc";
    if (srv) {
      drops = pickList(srv, ["drops", "snipes", "biggest_drops", "losers", "down"]);
      spikes = pickList(srv, ["spikes", "gainers", "biggest_spikes", "risers", "up"]);
      if (Array.isArray(srv.movers)) {
        var all = srv.movers.map(normMover);
        drops = drops || all.filter(function (m) { return m.delta < 0; }).sort(function (a, b) { return a.delta - b.delta; });
        spikes = spikes || all.filter(function (m) { return m.delta > 0; }).sort(function (a, b) { return b.delta - a.delta; });
      }
      if (drops || spikes) srcLabel = "server /api/v1/movers";
    }
    var d = state.ticker;
    if ((!drops || !spikes) && d) {
      var withD = d.items.filter(function (i) { return i.delta_pct !== null && i.delta_pct !== undefined; });
      drops = drops || withD.filter(function (i) { return i.delta_pct < -0.05; }).sort(function (a, b) { return a.delta_pct - b.delta_pct; })
        .map(function (i) { return { item_key: i.item_key, name: itemName(i), delta: i.delta_pct, price: i.min !== null ? i.min : i.mkt }; });
      spikes = spikes || withD.filter(function (i) { return i.delta_pct > 0.05; }).sort(function (a, b) { return b.delta_pct - a.delta_pct; })
        .map(function (i) { return { item_key: i.item_key, name: itemName(i), delta: i.delta_pct, price: i.min !== null ? i.min : i.mkt }; });
    }
    drops = (drops || []).slice(0, 6); spikes = (spikes || []).slice(0, 6);
    $("dropsSrc").textContent = srcLabel; $("spikesSrc").textContent = srcLabel;
    $("dropsList").innerHTML = drops.length ? drops.map(function (m) { return moverLi(m, deltaHtml(m.delta)); }).join("")
      : '<li class="mover-empty">No price drops recorded yet.</li>';
    $("spikesList").innerHTML = spikes.length ? spikes.map(function (m) { return moverLi(m, deltaHtml(m.delta)); }).join("")
      : '<li class="mover-empty">No price spikes recorded yet.</li>';

    // Spreads: faction vs neutral after the house cut (5% / 15%), never the raw listing.
    var spreadHtml = "", spreadSrc = "after cut";
    var calc = computeSpreads().slice(0, 6);
    spreadHtml = calc.map(function (s) {
      return moverLi(s, '<span class="delta" style="color:var(--cyan)">' + s.spread_pct.toFixed(1) + "%</span>",
        "buy " + esc(s.cheap_market) + " " + moneyText(s.cheap) + " → sell " + esc(s.dear_market) + " " + moneyText(s.dear));
    }).join("");
    $("spreadsSrc").textContent = spreadSrc;
    $("spreadsList").innerHTML = spreadHtml || '<li class="mover-empty">Need prices on a faction AH and the Neutral AH to compare spreads.</li>';
  }
  function ahCutPercent(market) { return /neutral/i.test(market || "") ? 15 : 5; }
  function afterCut(copper, market) {
    if (copper === null || copper === undefined || isNaN(copper)) return null;
    var c = Math.round(Number(copper));
    return c - Math.floor(c * ahCutPercent(market) / 100);
  }
  function moneyText(c) {
    if (c === null || c === undefined) return "—";
    c = Math.round(c); var g = Math.floor(c / 10000), s = Math.floor((c % 10000) / 100), k = c % 100;
    return (g ? g + "g " : "") + (g || s ? s + "s " : "") + k + "c";
  }
  function shortMoney(c) {
    if (c === null || c === undefined) return "—";
    if (c >= 10000) { var g = c / 10000; return (g >= 100 ? Math.round(g).toLocaleString() : g.toFixed(g >= 10 ? 1 : 2)) + "g"; }
    if (c >= 100) return (c / 100).toFixed(c >= 1000 ? 0 : 1) + "s";
    return Math.round(c) + "c";
  }
  var PADL = 58;
  function priceOf(it) { return it.min !== null && it.min !== undefined ? it.min : it.mkt; }
  function computeSpreads() {
    var names = Object.keys(state.allTickers);
    var neutral = names.filter(function (n) { return /neutral/i.test(n); });
    var faction = names.filter(function (n) { return !/neutral/i.test(n); });
    var out = [];
    neutral.forEach(function (nm) {
      var region = nm.split(" - ")[0];
      var nIdx = {};
      (state.allTickers[nm].items || []).forEach(function (i) { nIdx[i.item_key] = i; });
      faction.forEach(function (fm) {
        if (fm.split(" - ")[0] !== region && names.length > 2) { /* still compare if region labels differ */ }
        (state.allTickers[fm].items || []).forEach(function (fi) {
          var ni = nIdx[fi.item_key]; if (!ni) return;
          var a = afterCut(priceOf(fi), fm), b = afterCut(priceOf(ni), nm);
          if (!a || !b || a <= 0 || b <= 0) return;
          var cheap = Math.min(a, b), dear = Math.max(a, b);
          var pct = (dear - cheap) / cheap * 100;
          if (pct < 1) return;
          out.push({
            item_key: fi.item_key, name: itemName(fi), price: cheap, spread_pct: pct, cheap: cheap, dear: dear,
            cheap_market: a <= b ? fm : nm, dear_market: a <= b ? nm : fm, market: a <= b ? fm : nm
          });
        });
      });
    });
    out.sort(function (a, b) { return b.spread_pct - a.spread_pct; });
    return out;
  }

  function renderAll() { renderStatus(); renderTape(); renderTable(); renderMovers(); }

  /* ---------------- item chart ---------------- */
  function selectItem(key, name, market) {
    if (market && market !== state.market && state.markets.some(function (m) { return m.market === market; })) {
      state.market = market; LS.set("market", market); $("marketSel").value = market; connect(); loadWatch();
    }
    state.selected = key; state.selectedName = name || "";
    $("chartPanel").classList.add("open");
    $("chartPlaceholder").hidden = true;
    $("chartBody").hidden = false;
    renderTable(); updateWatchBtn();
    refreshDetail(true);
  }
  function refreshDetail(reset) {
    var key = state.selected; if (!key) return;
    var idPart = key.indexOf("name:") === 0 ? key.slice(5) : key;
    var url = "/api/v1/items/" + encodeURIComponent(idPart) + "?hours=" + state.hours;
    // (no market filter: the response is keyed by market, so one call also fills the cross-market table)
    if (reset) $("chartMsg").textContent = "Loading history…";
    api(url).then(function (r) {
      if (state.selected !== key) return;
      if (r.status === 404) { state.detail = { latest: [], history: {}, name: state.selectedName }; $("chartMsg").textContent = "No history recorded for this item yet."; }
      else if (r.ok && r.json) { state.detail = r.json; $("chartMsg").textContent = ""; }
      else { $("chartMsg").textContent = "Could not load history (HTTP " + r.status + ")."; return; }
      if (state.detail.name) state.selectedName = state.detail.name;
      renderChart();
    }).catch(function () { $("chartMsg").textContent = "Could not load history (network error)."; });
  }

  function historyForMarket() {
    var h = (state.detail && state.detail.history) || {};
    if (state.market && h[state.market]) return h[state.market];
    var ks = Object.keys(h);
    return ks.length ? h[ks[0]] : [];
  }
  function historyMarketName() {
    var h = (state.detail && state.detail.history) || {};
    if (state.market && h[state.market]) return state.market;
    var ks = Object.keys(h);
    return ks.length ? ks[0] : (state.market || "");
  }

  function renderChart() {
    var det = state.detail || { latest: [], history: {} };
    $("chartTitle").textContent = state.selectedName || ("Item " + state.selected);
    var idTxt = state.selected && state.selected.indexOf("name:") === 0 ? state.selected : "ID " + state.selected;
    $("chartSub").textContent = idTxt + " · " + (state.market || "all markets");
    var cur = (det.latest || []).filter(function (l) { return l.market === state.market; })[0] || (det.latest || [])[0] || {};
    $("csMin").innerHTML = money(cur.min);
    $("csMkt").innerHTML = money(cur.mkt);
    $("csKeep").innerHTML = money(afterCut(cur.mkt, cur.market || state.market));
    var qty = cur.qty;
    if (qty === null || qty === undefined) {
      var hh = historyForMarket();
      for (var qi = hh.length - 1; qi >= 0; qi--) { if (hh[qi].qty !== null && hh[qi].qty !== undefined) { qty = hh[qi].qty; break; } }
    }
    $("csQty").textContent = num(qty);
    $("csDelta").innerHTML = deltaHtml(cur.delta_pct);
    $("csSrc").innerHTML = cur.source ? srcBadge(cur.source) : "—";
    $("csAge").textContent = age(cur.age_sec);
    updateWatchBtn();

    // cross-market table
    var cm = $("crossMarkets");
    var latest = det.latest || [];
    if (latest.length > 1) {
      cm.hidden = false;
      $("crossBody").innerHTML = latest.map(function (l) {
        return "<tr><td>" + esc(l.market) + "</td><td>" + money(l.min) + "</td><td>" + money(l.mkt) + "</td><td>" + money(afterCut(l.mkt, l.market)) + "</td><td>" + num(l.qty) + "</td></tr>";
      }).join("");
    } else cm.hidden = true;

    drawChart(historyForMarket().slice().sort(function (a, b) { return a.t - b.t; }));
  }

  var chartPts = [];
  function drawChart(pts) {
    var svg = $("chart");
    var cutMarket = historyMarketName();
    pts = (pts || []).map(function (p) {
      return {
        t: p.t, min: p.min, mkt: p.mkt, qty: p.qty, cnt: p.cnt, source: p.source,
        keep: afterCut(p.mkt, cutMarket)
      };
    });
    var W = svg.clientWidth || 440, H = svg.clientHeight || 340;
    svg.setAttribute("viewBox", "0 0 " + W + " " + H);
    chartPts = pts;
    if (!pts.length) {
      svg.innerHTML = '<text x="' + W / 2 + '" y="' + H / 2 + '" fill="#8aa0b4" text-anchor="middle" font-size="18">No history in this range</text>';
      return;
    }
    var padL = PADL, padR = 12, padT = 14, padB = 34;
    var volH = Math.round((H - padT - padB) * 0.24);
    var priceB = H - padB - volH - 8, priceT = padT;
    var t0 = pts[0].t, t1 = pts[pts.length - 1].t;
    if (t1 === t0) { t0 -= 1800; t1 += 1800; }
    var vals = [];
    pts.forEach(function (p) {
      if (p.min !== null && p.min !== undefined) vals.push(p.min);
      if (p.mkt !== null && p.mkt !== undefined) vals.push(p.mkt);
      if (p.keep !== null && p.keep !== undefined) vals.push(p.keep);
    });
    if (!vals.length) vals = [0, 1];
    var lo = Math.min.apply(null, vals), hi = Math.max.apply(null, vals);
    if (hi === lo) { hi = lo + Math.max(1, lo * 0.1); lo = Math.max(0, lo - Math.max(1, lo * 0.1)); }
    var span = hi - lo; lo = Math.max(0, lo - span * 0.08); hi = hi + span * 0.08;
    var maxQ = Math.max.apply(null, pts.map(function (p) { return p.qty || 0; }).concat([1]));
    var X = function (t) { return padL + (t - t0) / (t1 - t0) * (W - padL - padR); };
    var Y = function (v) { return priceB - (v - lo) / (hi - lo) * (priceB - priceT); };
    var out = [];
    // grid + y labels
    for (var i = 0; i <= 4; i++) {
      var v = lo + (hi - lo) * i / 4, y = Y(v);
      out.push('<line x1="' + padL + '" x2="' + (W - padR) + '" y1="' + y + '" y2="' + y + '" stroke="#1f2d3d" stroke-width="1"/>');
      out.push('<text x="' + (padL - 6) + '" y="' + (y + 5) + '" fill="#ffd166" text-anchor="end" font-size="13">' + esc(shortMoney(v)) + "</text>");
    }
    // x labels
    var ticks = Math.min(5, pts.length);
    for (var j = 0; j < ticks; j++) {
      var t = t0 + (t1 - t0) * (ticks === 1 ? 0.5 : j / (ticks - 1));
      var dt = new Date(t * 1000);
      var lbl = (t1 - t0) > 2 * 86400 ? (dt.getMonth() + 1) + "/" + dt.getDate() : dt.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
      if ((t1 - t0) > 2 * 86400 && ticks > 1 && j === 0) lbl = (dt.getMonth() + 1) + "/" + dt.getDate();
      var anchor = j === 0 ? "start" : (j === ticks - 1 ? "end" : "middle");
      out.push('<text x="' + X(t) + '" y="' + (H - 10) + '" fill="#8aa0b4" text-anchor="' + anchor + '" font-size="13">' + esc(lbl) + "</text>");
    }
    // qty bars
    var bw = Math.max(2, Math.min(18, (W - padL - padR) / Math.max(pts.length, 1) * 0.6));
    var volTop = H - padB - volH;
    pts.forEach(function (p) {
      var h = (p.qty || 0) / maxQ * volH;
      out.push('<rect x="' + (X(p.t) - bw / 2) + '" y="' + (H - padB - h) + '" width="' + bw + '" height="' + h + '" fill="rgba(56,214,255,.45)"/>');
    });
    out.push('<text x="' + (padL - 6) + '" y="' + (volTop + 12) + '" fill="#38d6ff" text-anchor="end" font-size="12">qty ' + maxQ.toLocaleString() + "</text>");
    // lines
    function line(field, color, width, dash) {
      var dpath = "", started = false, dots = "";
      pts.forEach(function (p) {
        var v = p[field];
        if (v === null || v === undefined) return;
        dpath += (started ? " L" : "M") + X(p.t).toFixed(1) + " " + Y(v).toFixed(1);
        started = true;
        dots += '<circle cx="' + X(p.t).toFixed(1) + '" cy="' + Y(v).toFixed(1) + '" r="' + (pts.length > 80 ? 1.5 : 3) + '" fill="' + color + '"/>';
      });
      return (dpath ? '<path d="' + dpath + '" fill="none" stroke="' + color + '" stroke-width="' + width + '"' + (dash ? ' stroke-dasharray="' + dash + '"' : "") + ' stroke-linejoin="round"/>' : "") + dots;
    }
    // mkt area fill
    var area = "", first = null, last = null;
    pts.forEach(function (p) {
      if (p.mkt === null || p.mkt === undefined) return;
      if (first === null) { first = X(p.t); area += "M" + X(p.t).toFixed(1) + " " + Y(p.mkt).toFixed(1); }
      else area += " L" + X(p.t).toFixed(1) + " " + Y(p.mkt).toFixed(1);
      last = X(p.t);
    });
    if (area) out.push('<path d="' + area + " L" + last.toFixed(1) + " " + priceB + " L" + first.toFixed(1) + " " + priceB + ' Z" fill="rgba(255,176,0,.10)"/>');
    out.push(line("mkt", "#ffb000", 3));
    out.push(line("min", "#00ff85", 2.5, "6 4"));
    out.push(line("keep", "#e0915a", 2, "2 3"));
    out.push('<line id="cross" x1="0" x2="0" y1="' + padT + '" y2="' + (H - padB) + '" stroke="#fff" stroke-opacity=".35" visibility="hidden"/>');
    out.push('<rect id="hoverZone" x="' + padL + '" y="0" width="' + (W - padL - padR) + '" height="' + H + '" fill="transparent"/>');
    svg.innerHTML = out.join("");
    svg._geom = { X: X, t0: t0, t1: t1, padL: padL, W: W, padR: padR };
  }

  function onChartMove(ev) {
    var svg = $("chart"), g = svg._geom, tip = $("chartTip");
    if (!g || !chartPts.length) return;
    var rect = svg.getBoundingClientRect();
    var cx = (ev.touches ? ev.touches[0].clientX : ev.clientX) - rect.left;
    var vx = cx * (g.W / rect.width);
    var best = chartPts[0], bd = Infinity;
    chartPts.forEach(function (p) { var dd = Math.abs(g.X(p.t) - vx); if (dd < bd) { bd = dd; best = p; } });
    var cross = $("cross");
    if (cross) { cross.setAttribute("x1", g.X(best.t)); cross.setAttribute("x2", g.X(best.t)); cross.setAttribute("visibility", "visible"); }
    tip.hidden = false;
    tip.innerHTML = '<div style="color:var(--dim)">' + esc(new Date(best.t * 1000).toLocaleString()) + "</div>" +
      '<div>min ' + money(best.min) + '</div><div>mkt ' + money(best.mkt) + '</div><div>keep ' + money(best.keep) +
      '</div><div style="color:var(--cyan)">qty ' + num(best.qty) +
      (best.cnt !== null && best.cnt !== undefined ? " · " + best.cnt + " auctions" : "") + "</div><div>" + srcBadge(best.source) + "</div>";
    var wrap = $("chartWrap").getBoundingClientRect();
    var left = cx + 14; if (left + tip.offsetWidth > wrap.width - 8) left = cx - tip.offsetWidth - 14;
    tip.style.left = Math.max(0, left) + "px";
    tip.style.top = Math.max(0, (ev.touches ? ev.touches[0].clientY : ev.clientY) - rect.top - 10) + "px";
  }
  function onChartLeave() { $("chartTip").hidden = true; var c = $("cross"); if (c) c.setAttribute("visibility", "hidden"); }

  /* ---------------- downloads modal ---------------- */
  function openModal() {
    $("modal").hidden = false;
    var o = ORIGIN;
    $("cmdAddon").textContent = "# Windows (PowerShell): extract the addon zip into your Forever AddOns folder\n" +
      "Expand-Archive -Force .\\ForeverAHScanner.zip \"$env:ProgramFiles(x86)\\World of Warcraft\\_forever_\\Interface\\AddOns\\\"\n\n" +
      "# macOS / Linux\n" +
      'unzip -o ForeverAHScanner.zip -d "/Applications/World of Warcraft/_forever_/Interface/AddOns/"';
    $("cmdRun").textContent = "# Windows\n" +
      "py -m companion.uploader --server " + o + " --interval 15\n\n" +
      "# macOS / Linux\n" +
      "python3 -m companion.uploader --server " + o + " --interval 15";
    $("cmdIngame").textContent = "/fah scan        -- full Auction House scan (15 min cooldown)\n" +
      "/fah watch       -- targeted watchlist scans\n" +
      "/fah add <item>  -- add an item to the watchlist\n" +
      "/fah status      -- show scan status";
    [["dlAddon", "/download/ForeverAHScanner.zip", "stAddon"], ["dlCompanion", "/download/forever-ah-companion.zip", "stCompanion"]].forEach(function (x) {
      $(x[0]).href = x[1];
      var st = $(x[2]); st.textContent = "checking…"; st.className = "dl-status";
      fetch(x[1], { method: "HEAD" }).then(function (r) {
        if (r.ok) { var sz = r.headers.get("content-length"); st.textContent = "available" + (sz ? " · " + Math.round(sz / 1024) + " KB" : ""); }
        else if (r.status === 405) { st.textContent = ""; }
        else { st.textContent = "not published on this server yet (HTTP " + r.status + ")"; st.className = "dl-status missing"; }
      }).catch(function () { st.textContent = ""; });
    });
  }
  function closeModal() { $("modal").hidden = true; }
  function copyText(btn) {
    var pre = $(btn.getAttribute("data-copy"));
    var txt = pre.textContent;
    var done = function () { btn.textContent = "COPIED ✓"; setTimeout(function () { btn.textContent = "COPY"; }, 1500); };
    if (navigator.clipboard && navigator.clipboard.writeText) navigator.clipboard.writeText(txt).then(done, function () { fallbackCopy(txt); done(); });
    else { fallbackCopy(txt); done(); }
  }
  function fallbackCopy(txt) {
    var ta = document.createElement("textarea"); ta.value = txt; document.body.appendChild(ta); ta.select();
    try { document.execCommand("copy"); } catch (e) {}
    document.body.removeChild(ta);
  }

  /* ---------------- events ---------------- */
  function bind() {
    $("marketSel").onchange = function () {
      state.market = this.value;
      if (state.selected) $("chartSub").textContent = (state.selected.indexOf("name:") === 0 ? state.selected : "ID " + state.selected) + " · " + state.market; LS.set("market", state.market); state.ticker = null; state.prevMkt = {};
      connect(); loadWatch(); loadMovers(); loadOtherMarkets();
      if (state.selected) refreshDetail(false);
    };
    var iseg = $("intervalSeg");
    if (iseg) {
      iseg.value = String(state.interval);
      iseg.onchange = function () {
        state.interval = normInterval(iseg.value); iseg.value = String(state.interval);
        LS.set("interval", state.interval);
        connect();
      };
    }
    document.querySelectorAll(".tabs button").forEach(function (b) {
      b.onclick = function () {
        state.tab = b.getAttribute("data-tab"); LS.set("tab", state.tab);
        if (state.tab === "movers" && state.sortKey === "name") { state.sortKey = "delta"; state.sortDir = -1; }
        renderTable();
      };
    });
    var st;
    $("search").oninput = function () { var v = this.value; clearTimeout(st); st = setTimeout(function () { state.search = v; renderTable(); }, 120); };
    $("limitSel").value = String(state.limit);
    $("limitSel").onchange = function () { state.limit = parseInt(this.value, 10); LS.set("limit", state.limit); renderTable(); };
    document.querySelectorAll("#tbl th[data-sort]").forEach(function (th) {
      th.onclick = function () {
        var k = th.getAttribute("data-sort");
        if (state.sortKey === k) state.sortDir = -state.sortDir;
        else { state.sortKey = k; state.sortDir = (k === "name" || k === "source" || k === "age") ? 1 : -1; }
        LS.set("sortKey", state.sortKey); LS.set("sortDir", state.sortDir);
        renderTable();
      };
    });
    $("rows").onclick = function (e) {
      var tr = e.target.closest("tr[data-key]"); if (!tr) return;
      var key = tr.getAttribute("data-key");
      var it = (state.ticker && state.ticker.items.filter(function (i) { return i.item_key === key; })[0]) || {};
      selectItem(key, itemName(it));
    };
    $("tapeTrack").onclick = function (e) {
      var t = e.target.closest(".tick[data-key]"); if (!t) return;
      var key = t.getAttribute("data-key");
      var it = (state.ticker && state.ticker.items.filter(function (i) { return i.item_key === key; })[0]) || {};
      selectItem(key, itemName(it));
    };
    document.querySelector(".movers").onclick = function (e) {
      var li = e.target.closest("li[data-key]"); if (!li) return;
      var key = li.getAttribute("data-key"); if (!key) return;
      selectItem(key, li.querySelector(".nm").textContent, li.getAttribute("data-market"));
    };
    $("watchBtn").onclick = toggleWatch;
    $("chartClose").onclick = function () { $("chartPanel").classList.remove("open"); };
    document.querySelectorAll("#ranges button").forEach(function (b) {
      b.className = parseInt(b.getAttribute("data-h"), 10) === state.hours ? "on" : "";
      b.onclick = function () {
        state.hours = parseInt(b.getAttribute("data-h"), 10); LS.set("hours", state.hours);
        document.querySelectorAll("#ranges button").forEach(function (x) { x.className = parseInt(x.getAttribute("data-h"), 10) === state.hours ? "on" : ""; });
        refreshDetail(true);
      };
    });
    var svg = $("chart");
    svg.addEventListener("mousemove", onChartMove);
    svg.addEventListener("mouseleave", onChartLeave);
    svg.addEventListener("touchstart", onChartMove, { passive: true });
    svg.addEventListener("touchmove", onChartMove, { passive: true });
    window.addEventListener("resize", function () { if (state.detail) drawChart(historyForMarket().slice().sort(function (a, b) { return a.t - b.t; })); });
    $("setupBtn").onclick = openModal;
    $("modalClose").onclick = closeModal;
    $("modal").onclick = function (e) { if (e.target === this) closeModal(); };
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape") { closeModal(); $("chartPanel").classList.remove("open"); }
      if (e.key === "/" && document.activeElement !== $("search") && $("modal").hidden) { e.preventDefault(); $("search").focus(); }
    });
    document.querySelectorAll(".copy-btn").forEach(function (b) { b.onclick = function () { copyText(b); }; });
  }


  /* ---------------- top scanners leaderboard ---------------- */
  var scanners = null;
  function shortId(c) {
    c = String(c || "anonymous");
    return c.length > 12 ? c.slice(0, 8) + "\u2026" : c;
  }
  function loadContributors() {
    return api("/api/v1/contributors?limit=50").then(function (r) {
      if (!r.ok || !r.json) return;
      scanners = r.json;
      renderScanners();
    }).catch(function () {});
  }
  function renderScanners() {
    var list = $("scannersList");
    if (!list || !scanners) return;
    var cs = scanners.contributors || [];
    if (!cs.length) { list.innerHTML = '<span class="scanner-empty">No scanners have uploaded yet. Be the first!</span>'; }
    else {
      list.innerHTML = cs.slice(0, 5).map(function (c) {
        var medal = "#" + c.rank;
        return '<span class="scanner-chip' + (c.active ? " live" : "") + '" title="' + esc(c.contributor) + ' \u00b7 ' +
          num(c.items_submitted) + ' items \u00b7 ' + esc((c.sources || []).join(", ")) + '">' +
          '<span class="rk rk-' + Math.min(c.rank, 4) + '">' + medal + '</span><span class="who">' + esc(shortId(c.contributor)) + '</span>' +
          '<span class="cnt">' + num(c.scans_count) + ' scans</span><span class="ago">' + age(c.age_sec) + ' ago</span></span>';
      }).join("") + '<span class="scanner-empty">' + num(scanners.total_contributors) + ' contributor' +
        (scanners.total_contributors === 1 ? "" : "s") + ' \u00b7 ' + num(scanners.total_scans) + ' scans total</span>';
    }
    var body = $("scannersRows");
    if (body) {
      body.innerHTML = cs.length ? cs.map(function (c) {
        return '<tr><td>' + c.rank + '</td><td class="l" title="' + esc(c.contributor) + '">' + esc(shortId(c.contributor)) +
          (c.active ? ' <span class="agefresh">\u25CF</span>' : "") + '</td><td>' + num(c.scans_count) + '</td><td>' +
          num(c.items_submitted) + '</td><td class="l">' + esc((c.sources || []).join(", ") || "\u2014") + '</td><td class="' +
          ageCls(c.age_sec) + '">' + age(c.age_sec) + ' ago</td></tr>';
      }).join("") : '<tr><td colspan="6" class="l alerts-dim">No contributors yet.</td></tr>';
      $("scannersSummary").textContent = num(scanners.total_contributors) + " contributors \u00b7 " + num(scanners.total_scans) +
        " scans \u00b7 " + num(scanners.total_items) + " items submitted \u00b7 " + num(scanners.active_scanners) +
        " active in the last " + Math.round((scanners.active_window_sec || 1800) / 60) + " min. IDs are anonymous scanner IDs.";
    }
  }

  /* ---------------- discord price alerts ---------------- */
  function alertHeaders(extra) {
    var h = extra || {};
    var k = ($("alertKey") && $("alertKey").value.trim()) || "";
    if (k) h["Authorization"] = "Bearer " + k;
    return h;
  }
  function setAlertStatus(msg, kind) {
    var s = $("alertsStatus"); s.textContent = msg || ""; s.className = "alerts-status" + (kind ? " " + kind : "");
  }
  function alertErr(r) {
    var d = r.json && r.json.detail;
    if (Array.isArray(d)) d = d.map(function (x) { return x.msg; }).join("; ");
    if (r.status === 401) d = "API key missing or wrong.";
    return (d || "HTTP " + r.status);
  }
  function fillAlertMarkets() {
    var sel = $("alertMarket"); if (!sel) return;
    var cur = sel.value;
    var ms = (state.markets || []).map(function (m) { return m.market; });
    sel.innerHTML = '<option value="">All markets</option>' + ms.map(function (m) {
      return '<option value="' + esc(m) + '">' + esc(m) + "</option>";
    }).join("");
    sel.value = cur;
  }
  function renderAlerts(rules) {
    var tb = $("alertsRows");
    if (!rules.length) { tb.innerHTML = '<tr><td colspan="8" class="l alerts-dim">No alert rules yet. Add one below.</td></tr>'; return; }
    tb.innerHTML = rules.map(function (a) {
      var nm = a.item_name || (String(a.item_id).indexOf("name:") === 0 ? a.item_id.slice(5) : "Item " + a.item_id);
      var fired = a.last_triggered ? age(Math.max(0, Date.now() / 1000 - a.last_triggered)) + " ago" : "never";
      return '<tr><td>' + a.id + '</td><td class="l"><b>' + esc(nm) + '</b> <span class="alerts-dim">' + esc(a.item_id) +
        '</span></td><td class="l">' + esc(a.market === "*" ? "All markets" : a.market) + '</td><td>' + money(a.below_copper) +
        '</td><td class="l hook">' + esc(String(a.webhook_url).replace("https://", "")) + '</td><td>' + Math.round(a.cooldown_sec / 60) + 'm</td><td>' + fired +
        '</td><td><button type="button" class="alert-del" data-del="' + a.id + '" aria-label="Delete alert ' + a.id + '">\u2715</button></td></tr>';
    }).join("");
    tb.querySelectorAll("button[data-del]").forEach(function (b) {
      b.onclick = function () { deleteAlert(b.getAttribute("data-del")); };
    });
  }
  function loadAlerts() {
    setAlertStatus("Loading\u2026");
    return api("/api/v1/alerts", { headers: alertHeaders(), cache: "no-store" }).then(function (r) {
      if (!r.ok) { setAlertStatus("Could not load alerts: " + alertErr(r), "err"); return; }
      try { sessionStorage.setItem("fah.alertKey", $("alertKey").value); } catch (e) {}
      var rules = (r.json && r.json.alerts) || [];
      renderAlerts(rules);
      setAlertStatus(rules.length + " alert rule" + (rules.length === 1 ? "" : "s") + " configured.", "ok");
    }).catch(function () { setAlertStatus("Network error loading alerts.", "err"); });
  }
  function deleteAlert(id) {
    if (!window.confirm("Delete alert #" + id + "?")) return;
    api("/api/v1/alerts/" + encodeURIComponent(id), { method: "DELETE", headers: alertHeaders() }).then(function (r) {
      if (!r.ok) { setAlertStatus("Delete failed: " + alertErr(r), "err"); return; }
      toast("Alert #" + id + " deleted");
      loadAlerts();
    }).catch(function () { setAlertStatus("Network error deleting alert.", "err"); });
  }
  function submitAlert(e) {
    e.preventDefault();
    var item = $("alertItem").value.trim();
    var g = parseFloat($("alertGold").value) || 0, sv = parseFloat($("alertSilver").value) || 0, c = parseFloat($("alertCopper").value) || 0;
    var below = Math.round(g * 10000 + sv * 100 + c);
    var hook = $("alertWebhook").value.trim();
    var cd = Math.max(1, parseInt($("alertCooldown").value, 10) || 15) * 60;
    if (!item) { setAlertStatus("Enter an item ID.", "err"); return; }
    if (below <= 0) { setAlertStatus("Enter a max price above 0.", "err"); return; }
    if (!/^https:\/\/(ptb\.|canary\.)?(discord\.com|discordapp\.com)\/api\/webhooks\/\d+\/[A-Za-z0-9._-]+$/.test(hook)) {
      setAlertStatus("Webhook must be an https Discord webhook URL (https://discord.com/api/webhooks/\u2026).", "err"); return;
    }
    var body = { market: $("alertMarket").value || null, below_copper: below, webhook_url: hook, cooldown_sec: cd };
    if (/^\d+$/.test(item)) body.item_id = item; else { body.item_name = item; }
    setAlertStatus("Saving\u2026");
    api("/api/v1/alerts", { method: "POST", headers: alertHeaders({ "Content-Type": "application/json" }), body: JSON.stringify(body) })
      .then(function (r) {
        if (!r.ok) { setAlertStatus("Could not add alert: " + alertErr(r), "err"); return; }
        $("alertWebhook").value = "";
        toast("Discord alert added");
        loadAlerts();
      }).catch(function () { setAlertStatus("Network error adding alert.", "err"); });
  }
  function openAlerts() {
    fillAlertMarkets();
    try { var k = sessionStorage.getItem("fah.alertKey"); if (k !== null && !$("alertKey").value) $("alertKey").value = k; } catch (e) {}
    $("alertsModal").hidden = false;
    loadAlerts();
  }
  function closeAlerts() { $("alertsModal").hidden = true; }
  function openScanners() { $("scannersModal").hidden = false; loadContributors(); }
  function closeScanners() { $("scannersModal").hidden = true; }
  function bindCommunity() {
    if (!$("alertsBtn")) return;
    $("alertsBtn").onclick = openAlerts;
    $("alertsClose").onclick = closeAlerts;
    $("alertsModal").onclick = function (e) { if (e.target === this) closeAlerts(); };
    $("alertsLoad").onclick = loadAlerts;
    $("alertKey").addEventListener("keydown", function (e) { if (e.key === "Enter") { e.preventDefault(); loadAlerts(); } });
    $("alertForm").onsubmit = submitAlert;
    $("scannersMore").onclick = openScanners;
    $("scannersClose").onclick = closeScanners;
    $("scannersModal").onclick = function (e) { if (e.target === this) closeScanners(); };
    document.addEventListener("keydown", function (e) { if (e.key === "Escape") { closeAlerts(); closeScanners(); } });
    loadContributors();
    setInterval(loadContributors, 30000);
  }

  /* ---------------- boot ---------------- */
  function boot() {
    bind();
    bindCommunity();
    setConn("wait");
    setInterval(function () { $("clock").textContent = new Date().toLocaleTimeString(); }, 1000);
    $("clock").textContent = new Date().toLocaleTimeString();
    loadMarkets().then(function () {
      if (state.market) $("marketSel").value = state.market;
      connect();
      loadWatch();
      loadMovers();
      setTimeout(loadOtherMarkets, 800);
    });
    api("/health").then(function (r) { if (r.ok) state.health = r.json; }).catch(function () {});
    setInterval(function () { loadMarkets().then(loadOtherMarkets); loadWatch(); loadMovers(); }, 30000);
    // keep ages ticking between pushes
    setInterval(function () { if (state.ticker) { renderStatus(); } }, 1000);
    setInterval(function () {
      if (!state.ticker) return;
      var off = liveAgeOffset();
      document.querySelectorAll("#rows tr[data-key]").forEach(function (tr) {
        var it = state.ticker.items.filter(function (i) { return i.item_key === tr.getAttribute("data-key"); })[0];
        if (!it) return;
        var td = tr.lastElementChild; td.textContent = age(it.age_sec + off); td.className = ageCls(it.age_sec + off);
      });
    }, 5000);
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot); else boot();
})();
