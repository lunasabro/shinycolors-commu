// シャニマスコミュ総覧 — 一覧の表示と絞り込み
// データは data.json（scripts/build_data.py が生成）。画像は sprites/sheets/*.webp のスプライト。
"use strict";

/* ===== 定数 ============================================================ */

const PAGE = 150; // 一度に表示する件数

const KINDS = [
  ["プロデュースアイドル", "--k-produce"],
  ["サポートアイドル", "--k-support"],
  ["イベントシナリオ", "--k-event"],
  ["プロデュースシナリオ", "--k-scenario"],
];
const RARITIES = ["UR", "SSR", "SR", "R"];
// ユニット構成と区分の並びは data.json の meta から読む（定義は scripts/common.py の1か所だけ）
let UNITS = {};
let UNIT_OF = {};
let COLLECTIONS = [];

/* ===== 状態 ============================================================ */

const initialState = () => ({
  pin: null, // focus() で指定された行。一覧の先頭に出す
  q: "", charas: [], match: "any", year: "", sort: "desc",
  kinds: new Set(), rars: new Set(), colls: new Set(),
  must: false, withUnit: true, shown: PAGE,
});
let st = initialState();
let rows = [];
let sheets = {};

/* ===== 小道具 ========================================================== */

const $ = (id) => document.getElementById(id);
const esc = (s) => String(s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
const stars = (n) => {
  const k = Math.max(0, Math.min(5, Math.floor(Number(n) || 0)));
  return `${"★".repeat(k)}<i>${"★".repeat(5 - k)}</i>`;
};
// 検索用の正規化：全角・半角、大文字・小文字、カタカナ・ひらがなの違いをなくす
const norm = (s) => String(s).normalize("NFKC").toLowerCase()
  .replace(/[\u30a1-\u30f6]/g, (c) => String.fromCharCode(c.charCodeAt(0) - 0x60));
const queryWords = () => norm(st.q).trim().split(/\s+/).filter(Boolean);
function update(fn) { st.pin = null; fn(); st.shown = PAGE; render(); }

/* ===== データ読み込み ================================================= */

function load(data) {
  const meta = data.meta || {};
  sheets = meta.sheets || {};
  UNITS = meta.units || {};
  UNIT_OF = Object.fromEntries(Object.entries(UNITS).flatMap(([u, ms]) => ms.map((m) => [m, u])));
  COLLECTIONS = meta.collections || [];
  // data.json にある色・ロゴを優先し、無いものはこのファイルの定義を使う
  Object.assign(IDOL_COLOR, meta.idol_colors);
  Object.assign(UNIT_LOGO, meta.unit_logos);
  // 各行は配列。並びは data.cols に書いてある（scripts/build_data.py の COLS）
  rows = data.rows.map((a) => Object.fromEntries(data.cols.map((c, i) => [c, a[i]])));
  rows.forEach((r) => {
    r.episodes = Array.isArray(r.episodes) ? r.episodes : []; // [[ep, label, title], ...]
    r.hay = norm([...r.tags, r.name, ...r.coll, ...r.episodes.flatMap(([, label, title]) => [title, label])].join(" "));
  });
  renderStamp(meta);
  renderPalette();
  buildControls();
  render();
}

/* ===== 絞り込み ======================================================= */

function matchChara(r, c) {
  if (r.tags.includes(c)) return true;
  if (!st.withUnit) return false;
  if (UNITS[c]) return r.tags.some((t) => UNIT_OF[t] === c); // ユニット → メンバー個人のコミュも
  return UNIT_OF[c] ? r.tags.includes(UNIT_OF[c]) : false;  // アイドル → 所属ユニットのコミュも
}

function charaOk(r) {
  if (!st.charas.length) return true;
  return st.match === "all" ? st.charas.every((c) => matchChara(r, c)) : st.charas.some((c) => matchChara(r, c));
}

function filtered() {
  const words = queryWords();
  const out = rows.filter((r) =>
    (!st.kinds.size || st.kinds.has(r.kind)) &&
    (!st.rars.size || st.rars.has(r.rarity)) &&
    (!st.colls.size || r.coll.some((c) => st.colls.has(c))) &&
    (!st.year || r.date.startsWith(st.year)) &&
    (!st.must || r.must) &&
    charaOk(r) &&
    words.every((w) => r.hay.includes(w)));

  const byDate = (a, b, dir) => dir * (a.date || "0000").localeCompare(b.date || "0000");
  if (st.sort.startsWith("must")) {
    const dir = st.sort === "mustdesc" ? -1 : 1;
    out.sort((a, b) => (!a.must !== !b.must ? (a.must ? -1 : 1)
      : a.must !== b.must ? dir * (a.must - b.must) : byDate(a, b, -1)));
  } else {
    out.sort((a, b) => byDate(a, b, st.sort === "desc" ? -1 : 1));
  }
  const i = out.indexOf(st.pin);
  if (i > 0) out.unshift(...out.splice(i, 1));
  return out;
}

/* ===== 描画 ============================================================ */

// 見出しの下の色見本：ユニットごとにメンバーのイメージカラーを並べる。押すとそのアイドルで絞り込む
function renderPalette() {
  $("palette").innerHTML = Object.entries(UNITS).map(([u, ms]) =>
    `<span class="pal-unit" title="${esc(u)}">` +
    ms.map((m) => `<button type="button" class="pal" data-pick="${esc(m)}" aria-pressed="false" aria-label="${esc(m)}" title="${esc(m)}" style="--c:${IDOL_COLOR[m] || "var(--line)"}"></button>`).join("") +
    "</span>").join("");
}

function renderStamp(m) {
  const d = (s) => (s || "-").replace(/-/g, "/");
  $("stamp").textContent = `最終更新 ${d(m.updated)}（毎週日曜 23:59 に自動更新）。`;
  $("wikiAsOf").textContent = `wikiはサポート ${d(m.support_wiki)}、プロデュース ${d(m.produce_wiki)} の実装分まで反映しています。`;
}

// アイドルのイメージカラー（ユニットはメンバーの色を並べる）
const IDOL_COLOR = {
  櫻木真乃: "#ffbad6", 風野灯織: "#144384", 八宮めぐる: "#ffe012",
  月岡恋鐘: "#f84cad", 田中摩美々: "#a846fb", 白瀬咲耶: "#006047", 三峰結華: "#3b91c4", 幽谷霧子: "#d9f2ff",
  小宮果穂: "#e5461c", 園田智代子: "#f93b90", 西城樹里: "#ffc602", 杜野凛世: "#89c3eb", 有栖川夏葉: "#90e677",
  大崎甘奈: "#f54275", 大崎甜花: "#e75bec", 桑山千雪: "#fbfafa",
  芹沢あさひ: "#f30100", 黛冬優子: "#5cfbf9", 和泉愛依: "#ff00ff",
  浅倉透: "#50d0d0", 樋口円香: "#be1e3e", 福丸小糸: "#7967c3", 市川雛菜: "#ffc639",
  七草にちか: "#a6cdb6", 緋田美琴: "#760f10",
  斑鳩ルカ: "#23120c", 鈴木羽那: "#ffb0c8", 郁田はるき: "#ead7a4",
  七草はづき: "#8adfb4",
};
// ユニットロゴ（assets/logos/。公式サイトのもの）
// [ファイル名, 横/縦の比]。ロゴの形がばらばらなので、面積がそろうように高さを決める
const UNIT_LOGO = {
  イルミネーションスターズ: ["illuminationstars", 1.81], アンティーカ: ["lantica", 2.44], 放課後クライマックスガールズ: ["hokagoclimaxgirls", 1.43],
  アルストロメリア: ["alstroemeria", 1.11], ストレイライト: ["straylight", 5.12], ノクチル: ["noctchill", 4.23],
  シーズ: ["shhis", 2.83], コメティック: ["cometik", 2.36],
};
const logo = (t, area) => {
  if (!UNIT_LOGO[t]) return "";
  const [file, ar] = UNIT_LOGO[t], h = Math.round(Math.sqrt(area / ar));
  return `<img class="logo" src="assets/logos/${file}.webp" alt="${esc(t)}" style="height:${h}px" loading="lazy">`;
};
const colorsOf = (t) => (IDOL_COLOR[t] ? [IDOL_COLOR[t]] : (UNITS[t] || []).map((m) => IDOL_COLOR[m]).filter(Boolean));
// 色の帯（縦のストライプ）。複数色なら等分して並べる
function stripe(cs, dir = "to bottom") {
  if (!cs.length) return "var(--line)";
  const step = 100 / cs.length;
  return `linear-gradient(${dir},${cs.map((c, i) => `${c} ${i * step}% ${(i + 1) * step}%`).join(",")})`;
}

function thumb(r) {
  if (!r.img || !sheets[r.img[0]]) return '<span class="th none" aria-hidden="true"></span>';
  const [sh, i] = r.img, n = sheets[sh], col = i % 10, row = Math.floor(i / 10);
  const style = `background-image:url(sprites/sheets/${sh}.webp);background-size:1000% ${n * 100}%;` +
    `background-position:${(col / 9) * 100}% ${n > 1 ? (row / (n - 1)) * 100 : 0}%`;
  const label = esc(`${r.tags.join("・")}【${r.name}】`);
  return `<span class="th" role="img" aria-label="${label}" style="${style}"></span>`;
}

// 収録コミュの折りたたみ一覧。検索語がタイトルに当たった話は強調して、開いた状態にする
function episodesHtml(r) {
  if (!r.episodes.length) return "";
  const words = queryWords();
  let epHit = false;
  const items = r.episodes.map(([ep, label, title]) => {
    const t = norm(title), hit = words.some((w) => t.includes(w));
    if (hit) epHit = true;
    return `<li${hit ? ' class="hit"' : ""} data-ep-id="${esc(r.id)}#${esc(ep)}">` +
      `<span class="ep-lbl">${esc(label)}</span><span class="ep-ttl">${esc(title)}</span></li>`;
  }).join("");
  return `<details class="eps"${epHit ? " open" : ""}><summary>収録コミュ（全${r.episodes.length}話）</summary><ul class="ep-list">${items}</ul></details>`;
}

function itemHtml(r) {
  const kindColor = (KINDS.find((k) => k[0] === r.kind) || [, "--k-scenario"])[1];
  const tags = r.tags.map((t) =>
    `<button type="button" class="tg${UNITS[t] ? " unit" : ""}${st.charas.includes(t) ? " on" : ""}" data-tag="${esc(t)}" style="--ic:${stripe(colorsOf(t), "to right")}" title="${esc(t)}">${logo(t, 2600) || esc(t)}</button>`).join("");
  const sub = r.coll.length
    ? `<span class="sub2">${r.coll.map((c) => `<span class="coll">${esc(c)}</span>`).join("")}</span>`
    : "";
  // 必読度・レア・種別は、空でも枠を出して列をそろえる
  const badges =
    (r.must ? `<span class="must" title="必読度 ${r.must}">${stars(r.must)}</span>` : '<span class="must"></span>') +
    (r.rarity ? `<span class="rar">${esc(r.rarity)}</span>` : "<span></span>") +
    `<span class="kind" style="--c:var(${kindColor})">${esc(r.kind.replace("アイドル", ""))}</span>`;
  // 日付順のときは見出しに年月があるので月日だけ。必読度順のときは年も出す
  const date = !r.date ? "—" : r === st.pin || st.sort.startsWith("must") ? r.date.replace(/-/g, "/") : r.date.slice(5).replace("-", "/");
  const band = stripe([...new Set(r.tags.flatMap(colorsOf))]);
  return `<div class="item" style="--band:${band}">` +
    `<span class="d">${date}</span>${thumb(r)}` +
    `<div class="card"><span class="tgs">${tags}</span><span class="nm">${esc(r.name)}</span>${sub}${episodesHtml(r)}</div>` +
    `<span class="tags">${badges}</span></div>`;
}

function groupOf(r) {
  if (r === st.pin) return { key: "pin", label: "指定のコミュ" };
  if (st.sort.startsWith("must")) {
    return r.must ? { key: `m${r.must}`, label: `必読度 ${"★".repeat(r.must)}` } : { key: "m0", label: "必読度なし" };
  }
  const ym = r.date ? r.date.slice(0, 7) : "";
  return { key: ym, label: ym ? ym.replace("-", "年") + "月" : "実装日不明" };
}

function renderList(out) {
  if (!out.length) {
    $("list").innerHTML = '<p class="empty">条件に合うコミュがありません。検索語や絞り込みを減らしてみてください。</p>';
    $("more").hidden = true;
    return;
  }
  const counts = {};
  out.forEach((r) => { const k = groupOf(r).key; counts[k] = (counts[k] || 0) + 1; });
  let html = "", cur = null;
  for (const r of out.slice(0, st.shown)) {
    const g = groupOf(r);
    if (g.key !== cur) {
      cur = g.key;
      html += `<div class="month"><h2>${g.label}</h2><span>${counts[g.key]}件</span></div>`;
    }
    html += itemHtml(r);
  }
  $("list").innerHTML = html;
  $("more").hidden = out.length <= st.shown;
  $("more").textContent = `さらに表示（残り ${Math.max(0, out.length - st.shown).toLocaleString()} 件）`;
}

function renderCount(out) {
  let note = "";
  const one = st.charas.length === 1 ? st.charas[0] : "";
  if (one && st.withUnit) {
    if (UNIT_OF[one]) {
      const u = UNIT_OF[one], n = out.filter((r) => r.tags.includes(u) && !r.tags.includes(one)).length;
      if (n) note = `（うち${esc(u)}のコミュ ${n}件）`;
    } else if (UNITS[one]) {
      const n = out.filter((r) => !r.tags.includes(one)).length;
      if (n) note = `（うちメンバー個人のコミュ ${n}件）`;
    }
  }
  $("count").innerHTML = `<b>${out.length.toLocaleString()}</b> 件${note}`;
}

function renderControls() {
  // 選択中のアイドル
  const picked = $("picked");
  picked.hidden = !st.charas.length;
  picked.innerHTML = !st.charas.length ? "" :
    '<span class="lbl">選択中</span>' +
    st.charas.map((c) => `<span class="pick">${esc(c)}<button type="button" data-rm="${esc(c)}" aria-label="${esc(c)}を外す">×</button></span>`).join("") +
    (st.charas.length > 1
      ? `<span class="seg" role="group" aria-label="複数選択の条件">` +
        `<button type="button" data-m="any" aria-pressed="${st.match === "any"}">いずれかが登場</button>` +
        `<button type="button" data-m="all" aria-pressed="${st.match === "all"}">全員が登場</button></span>`
      : "");
  // アイドル・ユニットのパネル
  // ユニットを選ぶと（ユニットを含める がオンのとき）メンバーのコミュも出るので、メンバーも薄く光らせる
  const viaUnit = new Set(st.withUnit ? st.charas.flatMap((c) => UNITS[c] || []) : []);
  document.querySelectorAll("#charaPanel [data-pick], #palette [data-pick]").forEach((b) => {
    const v = b.dataset.pick, on = st.charas.includes(v);
    b.setAttribute("aria-pressed", on);
    b.classList.toggle("via", !on && viaUnit.has(v));
  });
  const cs = $("charaSum");
  cs.textContent = st.charas.length ? st.charas.join("・") : "アイドル・ユニット：すべて";
  cs.classList.toggle("on", st.charas.length > 0);
  // 区分
  const ks = $("collSum");
  ks.textContent = st.colls.size ? [...st.colls].join("・") : "すべて";
  ks.classList.toggle("on", st.colls.size > 0);
  // トグル類
  document.querySelectorAll("[data-set]").forEach((b) => b.setAttribute("aria-pressed", st[b.dataset.set].has(b.dataset.val)));
  $("withUnit").setAttribute("aria-pressed", st.withUnit);
  $("mustOnly").setAttribute("aria-pressed", st.must);
  $("q").value = st.q;
  $("year").value = st.year;
  $("sort").value = st.sort;
}

function render() {
  const out = filtered();
  renderControls();
  renderCount(out);
  renderList(out);
}

/* ===== 操作部品の組み立て ============================================= */

function chip(label, set, val, n, color) {
  return `<button type="button" class="chip" data-set="${set}" data-val="${esc(val)}" aria-pressed="false"` +
    (color ? ` style="--c:var(${color})"` : "") + `>` +
    (color ? '<span class="dot"></span>' : "") + `${esc(label)} <span class="n">${n}</span></button>`;
}

function buildControls() {
  const count = (pred) => rows.filter(pred).length;
  $("kinds").insertAdjacentHTML("beforeend",
    KINDS.map(([k, c]) => chip(k.replace("アイドル", ""), "kinds", k, count((r) => r.kind === k), c)).join(""));
  $("rars").insertAdjacentHTML("beforeend",
    RARITIES.map((x) => chip(x, "rars", x, count((r) => r.rarity === x))).join(""));
  $("colls").innerHTML = COLLECTIONS.map((x) => [x, count((r) => r.coll.includes(x))])
    .filter(([, n]) => n).map(([x, n]) => chip(x, "colls", x, n)).join("");

  const all = new Set(rows.flatMap((r) => r.tags));
  const others = [...all].filter((t) => !UNITS[t] && !UNIT_OF[t]).sort((a, b) => a.localeCompare(b, "ja"));
  const group = (label, items) => `<div class="grp">${label ? `<span class="glbl">${esc(label)}</span>` : ""}` +
    items.map(([t, cls]) => `<button type="button" class="chip${cls}" data-pick="${esc(t)}" aria-pressed="false" style="--ic:${stripe(colorsOf(t), "to right")}" title="${esc(t)}">${logo(t, 3600) || `<span class="sw"></span>${esc(t)}`}</button>`).join("") + "</div>";
  $("charaPanel").innerHTML =
    Object.entries(UNITS).map(([u, ms]) => group("", [[u, " uchip"], ...ms.map((m) => [m, ""])])).join("") +
    (others.length ? group("その他", others.map((t) => [t, ""])) : "") +
    '<div class="ddfoot"><button type="button" class="reset" data-clear="1">選択を解除</button>' +
    '<button type="button" class="reset" data-close="1">閉じる</button></div>';

  [...new Set(rows.map((r) => r.date.slice(0, 4)).filter(Boolean))].sort().reverse()
    .forEach((y) => $("year").add(new Option(`${y}年`, y)));
}

/* ===== イベント ======================================================= */

function toggleChara(v) {
  update(() => {
    const i = st.charas.indexOf(v);
    if (i < 0) st.charas.push(v); else st.charas.splice(i, 1);
  });
}
const closeDropdowns = (except) => document.querySelectorAll("details.dd[open]").forEach((d) => { if (d !== except) d.open = false; });

$("q").addEventListener("input", (e) => update(() => { st.q = e.target.value; }));
$("year").addEventListener("change", (e) => update(() => { st.year = e.target.value; }));
$("sort").addEventListener("change", (e) => update(() => { st.sort = e.target.value; }));
$("withUnit").addEventListener("click", () => update(() => { st.withUnit = !st.withUnit; }));
$("mustOnly").addEventListener("click", () => update(() => { st.must = !st.must; }));
$("more").addEventListener("click", () => { st.shown += PAGE; render(); });
$("reset").addEventListener("click", () => { closeDropdowns(); update(() => { st = initialState(); }); });

// 種別・レア・区分のチップ（data-set の Set を切り替える）
document.addEventListener("click", (e) => {
  const b = e.target.closest("[data-set]");
  if (!b) return;
  update(() => {
    const set = st[b.dataset.set], v = b.dataset.val;
    if (set.has(v)) set.delete(v); else set.add(v);
  });
});

$("charaPanel").addEventListener("click", (e) => {
  const b = e.target.closest("[data-pick]");
  if (b) return toggleChara(b.dataset.pick);
  if (e.target.closest("[data-clear]")) update(() => { st.charas = []; });
  if (e.target.closest("[data-close]")) $("charaDD").open = false;
});
$("palette").addEventListener("click", (e) => {
  const b = e.target.closest("[data-pick]");
  if (b) toggleChara(b.dataset.pick);
});
$("picked").addEventListener("click", (e) => {
  const rm = e.target.closest("[data-rm]"), m = e.target.closest("[data-m]");
  if (rm) toggleChara(rm.dataset.rm);
  else if (m) update(() => { st.match = m.dataset.m; });
});
$("list").addEventListener("click", (e) => {
  const b = e.target.closest(".tg");
  if (b) toggleChara(b.dataset.tag);
});

// ドロップダウン：外側クリック・Esc で閉じ、同時に1つだけ開く
document.addEventListener("click", (e) => document.querySelectorAll("details.dd[open]").forEach((d) => { if (!d.contains(e.target)) d.open = false; }));
document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeDropdowns(); });
document.querySelectorAll("details.dd").forEach((d) => d.addEventListener("toggle", () => { if (d.open) closeDropdowns(d); }));

/* ===== ほかのファイルから使う入口（shot-search.js） ===================== */

// 固定されている絞り込み欄に隠れない位置までスクロールする
function scrollBelowRail(el) {
  const rail = document.querySelector(".rail");
  const offset = getComputedStyle(rail).position === "sticky" ? rail.offsetHeight : 0;
  window.scrollTo({ top: el.getBoundingClientRect().top + window.scrollY - offset - 8, behavior: "smooth" });
}

// スクショ検索パネルの開閉に合わせて、開くボタンの状態を更新し、開いたらパネルを見える位置へ
new MutationObserver(() => {
  const open = !$("shot").hidden;
  $("shotOpen").setAttribute("aria-expanded", open);
  if (open) scrollBelowRail($("shot"));
}).observe($("shot"), { attributes: true, attributeFilter: ["hidden"] });

const keyOf = (r) => `${r.kind}|${r.name}|${r.date}`;
window.commuSite = {
  // id から行を引く。見つからなければ以前の「種別|名前|実装日」でも引く
  rowByKey: (key) => rows.find((r) => r.id === key) || rows.find((r) => keyOf(r) === key),
  // その行が先頭に出るように絞り込んで、一覧へ移る
  focus(key) {
    const r = this.rowByKey(key);
    if (!r) return false;
    closeDropdowns();
    update(() => { st = initialState(); st.pin = r; st.q = r.name; st.charas = [...r.tags]; st.match = "all"; st.withUnit = false; });
    // 呼び出し側がパネルを閉じるなどしてレイアウトが変わったあとで位置を測る
    requestAnimationFrame(() => scrollBelowRail($("list")));
    return true;
  },
};

/* ===== 起動 ============================================================ */

fetch("data.json", { cache: "no-store" })
  .then((r) => { if (!r.ok) throw new Error(r.status); return r.json(); })
  .then(load)
  .catch((err) => {
    console.error(err);
    $("list").innerHTML = '<p class="empty">データを読み込めませんでした。ページを再読み込みしてください。</p>';
    $("stamp").textContent = "";
  });
