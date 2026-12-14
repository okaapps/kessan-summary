"use strict";
// 表示はすべて textContent で組み立てる（データ由来の文字列を HTML として解釈しない）
(() => {
  const $ = (id) => document.getElementById(id);
  const KEYS = ["sales", "operating", "ordinary", "net"];
  const STATUS_TEXT = {
    turn_profit: ["黒字化", "up"], turn_loss: ["赤字転落", "down"],
    loss_narrow: ["赤字縮小", "up"], loss_widen: ["赤字拡大", "down"],
  };
  const SAFE_URL = /^https:\/\/www\.release\.tdnet\.info\/inbs\/[0-9A-Za-z_\-]+\.pdf$/;
  const store = {
    get(k) { try { return localStorage.getItem(k); } catch (e) { return null; } },
    set(k, v) { try { localStorage.setItem(k, v); } catch (e) { /* 使えない環境は無視 */ } },
  };

  let dates = [];
  let day = null;
  let view = store.get("view") === "table" ? "table" : "card";

  function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined && text !== null) e.textContent = text;
    return e;
  }

  function link(url, text) {
    if (!url || !SAFE_URL.test(url)) return null;
    const a = el("a", null, text);
    a.href = url; a.target = "_blank"; a.rel = "noopener noreferrer";
    return a;
  }

  function fmtDate(d) {
    const w = "日月火水木金土"[new Date(+d.slice(0, 4), +d.slice(4, 6) - 1, +d.slice(6, 8)).getDay()];
    return `${d.slice(0, 4)}/${d.slice(4, 6)}/${d.slice(6, 8)}(${w})`;
  }

  // 円 → 億円表示
  function fmtYen(v) {
    if (v === null || v === undefined) return "－";
    const oku = v / 1e8;
    const a = Math.abs(oku);
    const digits = a >= 100 ? 0 : a >= 10 ? 1 : 2;
    return oku.toLocaleString("ja-JP", { minimumFractionDigits: digits, maximumFractionDigits: digits });
  }

  // 増減セル: [テキスト, 色クラス, 強調するか]
  function change(m) {
    if (!m || m.cur === null) return ["－", "na", false];
    if (STATUS_TEXT[m.status]) {
      const [t, c] = STATUS_TEXT[m.status];
      return [t, c, true];
    }
    if (m.chg === null) return ["－", "na", false];
    const mark = m.src === "calc" ? "*" : "";
    if (m.chg > 0) return [`↑ +${m.chg.toFixed(1)}%${mark}`, "up", m.chg >= 20];
    if (m.chg < 0) return [`↓ ${m.chg.toFixed(1)}%${mark}`, "down", m.chg <= -20];
    return [`→ 0.0%${mark}`, "na", false];
  }

  function sortValue(it, key) {
    const m = it.metrics && it.metrics[key];
    if (!m) return -Infinity;
    if (m.status === "turn_profit") return 1e9;
    if (m.status === "turn_loss") return -1e9;
    return m.chg === null ? -Infinity : m.chg;
  }

  function filtered() {
    const q = $("q").value.trim().toLowerCase();
    let items = day ? day.items.slice() : [];
    if (q) items = items.filter((it) => `${it.code} ${it.name}`.toLowerCase().includes(q));
    const s = $("sort").value;
    if (s === "code") items.sort((a, b) => a.code.localeCompare(b.code));
    else if (s !== "time") items.sort((a, b) => sortValue(b, s) - sortValue(a, s));
    return items;
  }

  function tagsOf(it) {
    return [it.period, it.standard, it.market ? `${it.market}市場` : ""].filter(Boolean);
  }

  function linksOf(it) {
    const box = el("div", "links");
    const p = link(it.pdf, "決算短信");
    if (p) box.append(p);
    (it.materials || []).forEach((m, i) => {
      const a = link(m.url, it.materials.length > 1 ? `説明資料${i + 1}` : "説明資料");
      if (a) { a.title = m.title; box.append(a); }
    });
    return box;
  }

  function renderCards(items) {
    const grid = el("div", "grid");
    for (const it of items) {
      const card = el("article", "card");
      const head = el("div", "head");
      head.append(el("span", "time", it.time), el("span", "code", it.code), el("span", "name", it.name));
      const tags = el("div", "tags");
      tagsOf(it).forEach((t) => tags.append(el("span", "tag", t)));
      card.append(head, tags);
      if (it.metrics) {
        const rows = el("div", "rows");
        for (const k of KEYS) {
          const m = it.metrics[k];
          const [t, c, strong] = change(m);
          rows.append(el("span", "lbl", m ? m.label : ""), el("span", "val", fmtYen(m && m.cur)),
            el("span", `chg ${c}${strong ? " strong" : ""}`, t));
        }
        card.append(rows);
      } else {
        card.append(el("div", "err", `数値なし（${it.error || "不明"}）`));
      }
      card.append(linksOf(it));
      grid.append(card);
    }
    return grid;
  }

  function renderTable(items) {
    const wrap = el("div", "tablewrap");
    const table = el("table");
    const thead = el("thead");
    const hr = el("tr");
    ["時刻", "コード", "社名", "区分"].forEach((h) => hr.append(el("th", "l", h)));
    ["売上高", "営業利益", "経常利益", "純利益"].forEach((h) => hr.append(el("th", null, h), el("th", null, "前年比")));
    hr.append(el("th", "l", "資料"));
    thead.append(hr);
    const tbody = el("tbody");
    for (const it of items) {
      const tr = el("tr");
      tr.append(el("td", "l", it.time), el("td", "l", it.code), el("td", "l", it.name), el("td", "l", tagsOf(it).join(" ")));
      for (const k of KEYS) {
        const m = it.metrics && it.metrics[k];
        const [t, c, strong] = change(m);
        const v = el("td", null, fmtYen(m && m.cur));
        if (m && m.label !== { sales: "売上高", operating: "営業利益", ordinary: "経常利益", net: "純利益" }[k]) v.title = m.label;
        tr.append(v, el("td", `chg ${c}${strong ? " strong" : ""}`, t));
      }
      const td = el("td", "l");
      td.append(linksOf(it));
      tr.append(td);
      tbody.append(tr);
    }
    table.append(thead, tbody);
    wrap.append(table);
    return wrap;
  }

  function render() {
    const items = filtered();
    const list = $("list");
    list.replaceChildren(view === "table" ? renderTable(items) : renderCards(items));
    $("empty").hidden = items.length > 0;
    $("meta").textContent = day ? `${fmtDate(day.date)}　${items.length}件 / ${day.count}件　最終更新 ${day.updated}　単位：億円` : "";
    $("v-card").setAttribute("aria-pressed", String(view === "card"));
    $("v-table").setAttribute("aria-pressed", String(view === "table"));
  }

  async function loadDay(date) {
    const i = dates.indexOf(date);
    $("prev").disabled = i < 0 || i >= dates.length - 1;
    $("next").disabled = i <= 0;
    $("date").value = date;
    if (location.hash.slice(1) !== date) history.replaceState(null, "", `#${date}`);
    try {
      const r = await fetch(`data/${date}.json`, { cache: "no-cache" });
      day = r.ok ? await r.json() : null;
    } catch (e) { day = null; }
    render();
  }

  async function init() {
    try {
      const r = await fetch("data/index.json", { cache: "no-cache" });
      const idx = await r.json();
      dates = idx.dates.map((d) => d.date).filter((d) => /^\d{8}$/.test(d));
      const sel = $("date");
      for (const d of idx.dates) {
        if (!/^\d{8}$/.test(d.date)) continue;
        sel.append(new Option(`${fmtDate(d.date)}  ${d.count}件`, d.date));
      }
    } catch (e) { dates = []; }
    if (!dates.length) { $("empty").hidden = false; return; }
    const h = location.hash.slice(1);
    $("sort").value = store.get("sort") || "time";
    if (!$("sort").value) $("sort").value = "time";
    loadDay(dates.includes(h) ? h : dates[0]);
  }

  $("date").addEventListener("change", (e) => loadDay(e.target.value));
  $("prev").addEventListener("click", () => loadDay(dates[dates.indexOf($("date").value) + 1]));
  $("next").addEventListener("click", () => loadDay(dates[dates.indexOf($("date").value) - 1]));
  $("sort").addEventListener("change", (e) => { store.set("sort", e.target.value); render(); });
  $("q").addEventListener("input", render);
  $("v-card").addEventListener("click", () => { view = "card"; store.set("view", view); render(); });
  $("v-table").addEventListener("click", () => { view = "table"; store.set("view", view); render(); });
  init();
})();
