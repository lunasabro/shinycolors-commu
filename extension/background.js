/* コミュ記録 — 裏で動く部分
   記録中は、ゲームのタブの画面を0.6秒ごとに撮って offscreen.js に渡す（ブラウザの制限は1秒に2回まで）。
   offscreen.js が読み取った台詞・タイトル・選択肢を受け取り、コミュごとにまとめて保存する。
   ゲームの操作は一切しない（画面を撮るだけ）。 */

const INTERVAL = 600;          // 撮影の間隔（ミリ秒）
const IDLE_SAVE = 30 * 1000;   // 台詞がこの時間増えなければ、いったん保存する
const GAME = "https://shinycolors.enza.fun/";

// 保存のたびにブラウザのダウンロード表示が出ないようにする（対応していないブラウザでは何もしない）
try { chrome.downloads.setUiOptions?.({ enabled: false }).catch(() => {}); } catch {}
let st = null; // { recording, tabId, windowId, title, startedAt, lines, choices, lastLineAt, dirty, status }
let loading = null;            // loadState の読み込み（同時に呼ばれても1回だけ読み、st を差し替えない）
let queue = Promise.resolve(); // 状態を変える処理は、ここに並べて1つずつ実行する
let loopRunning = false;       // 撮影の繰り返しは常に1本だけ
let gen = 0;                   // 開始・停止・新規のたびに増やす。古い世代の読み取り結果は捨てる

/* ===== 状態（拡張の裏側は眠ることがあるので、毎回 storage に書いておく） ===== */

function loadState() {
  return (loading ||= chrome.storage.session.get("st").then(
    (v) => (st = v.st || { recording: false, lines: [], choices: [], title: "", status: "停止中" }),
    (e) => { loading = null; throw e; },
  ));
}
async function saveState() { await chrome.storage.session.set({ st }); }
const errorText = (e) => "エラー: " + (e?.message || e);
// 状態を変える処理を順番に実行する。失敗は status に残し、状態は必ず書き出す
function run(fn) {
  const p = queue.then(async () => {
    await loadState();
    try { await fn(); }
    catch (e) { st.status = errorText(e); }
    finally { await saveState(); }
  });
  queue = p.catch(() => {});
  return p;
}

/* ===== 文字の読み取り（offscreen.html の中で動く） ===== */

let creating = null;
function offscreen() {
  return (creating ||= (async () => {
    if (await chrome.offscreen.hasDocument()) return;
    await chrome.offscreen.createDocument({ url: "offscreen.html", reasons: ["WORKERS"], justification: "画面の文字を読み取る" });
  })().finally(() => { creating = null; }));
}

/* ===== 保存 ===== */

const safe = (s) => s.replace(/[\\/:*?"<>|\s]+/g, "_").slice(0, 60) || "タイトル不明";
function stamp(t) {
  const d = new Date(t), p = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}${p(d.getMonth() + 1)}${p(d.getDate())}-${p(d.getHours())}${p(d.getMinutes())}${p(d.getSeconds())}`;
}
// 1行目「# タイトル」、台詞を1行ずつ。選んだ選択肢の行の前に「## 選択肢: …」（scripts/commu_text.py と同じ形）
async function save() {
  if (!st.lines.length || !st.dirty) return;
  // 2行目：アルバムで開いた画面（カードの詳細ならカード名、アイドルのアルバムならアイドル名＝共通コミュなど）
  const from = st.card ? `カード: ${st.card}` : st.idol ? `アイドル: ${st.idol}` : "";
  const text = `# ${st.title || "タイトル不明"}\n` + (from ? from + "\n" : "") + st.lines.join("\n") + "\n";
  await chrome.downloads.download({
    url: "data:text/plain;charset=utf-8," + encodeURIComponent(text),
    filename: `コミュログ/${st.card || st.idol ? safe(st.card || st.idol) + "_" : ""}${safe(st.title)}_${stamp(st.startedAt)}.txt`,
    conflictAction: "overwrite", saveAs: false,
  });
  st.dirty = false;
}
// 調整用：読み取った場所の画像と読めた文字を「コミュログ/調整用」に残す（popup でオンにしたときだけ、40枚まで）
async function saveDebug(d) {
  st.debugCount = (st.debugCount || 0) + 1;
  const base = `コミュログ/調整用/${stamp(Date.now())}_${String(st.debugCount).padStart(2, "0")}_${d.name}`;
  await chrome.downloads.download({ url: d.png, filename: base + ".png", conflictAction: "uniquify", saveAs: false });
  if (d.text) await chrome.downloads.download({ url: "data:text/plain;charset=utf-8," + encodeURIComponent(d.text), filename: base + ".txt", conflictAction: "uniquify", saveAs: false });
}
function newCommu(title) {
  const c = st.context || {};
  Object.assign(st, { title, card: c.card || "", idol: c.idol || "", startedAt: Date.now(), lines: [], choices: [], lastLineAt: Date.now(), dirty: false, away: 0 });
}

/* ===== 記録の繰り返し ===== */

function similar(a, b) {
  const g = (t) => new Set([...Array(Math.max(0, t.length - 1))].map((_, i) => t.slice(i, i + 2)));
  const A = g(a), B = g(b);
  if (!A.size || !B.size) return 0;
  let n = 0; A.forEach((x) => { if (B.has(x)) n++; });
  return (2 * n) / (A.size + B.size);
}

// 撮影と読み取りはキューの外で行い（停止などの操作を待たせない）、結果の反映だけをキューに並べる
async function tick(my) {
  const stale = () => my !== gen || !st.recording;
  let r, error, hidden = false;
  try {
    const tab = await chrome.tabs.get(st.tabId);
    if (stale()) return;
    if (!tab.active || !tab.url?.startsWith(GAME)) hidden = true;
    else {
      const dataUrl = await chrome.tabs.captureVisibleTab(tab.windowId, { format: "png" });
      if (stale()) return;
      await offscreen();
      if (stale()) return;
      r = await chrome.runtime.sendMessage({ to: "offscreen", type: "frame", dataUrl, debug: !!st.debug });
    }
  } catch (e) {
    error = e;
  }
  await run(async () => {
    if (stale()) return;
    if (error) throw error;
    if (hidden) st.status = "ゲームのタブが表示されていないので待っています";
    else await apply(r);
  });
}

// 読み取った結果を状態に反映する（run() の中から呼ぶ）
async function apply(r) {
  st.status = r?.status || "記録中";
  if (r?.context) st.context = r.context;
  // コミュの画面が5秒ほど続けて出ていない（アルバムに戻った）＝そのコミュは終わり。保存して次に備える
  if (r?.commu === false) st.away = (st.away || 0) + 1; else if (r?.commu) st.away = 0; // 読み取り中（結果なし）は数えない
  if (st.away >= 8 && st.lines.length) { await save(); newCommu(""); } // 保存に失敗したら次の回にやり直す
  // タイトルの帯：まだタイトルのないコミュならそのコミュの名前に、別のタイトルなら次のコミュの始まり
  if (r?.title && r.title !== st.title) {
    if (!st.title) { st.title = r.title; if (!st.lines.length) st.startedAt = Date.now(); const c = st.context || {}; st.card = c.card || ""; st.idol = c.idol || ""; st.dirty = true; }
    else { await save(); newCommu(r.title); }
  }
  if (r?.choices?.length) st.choices = r.choices;
  if (r?.line) {
    const last = st.lines[st.lines.length - 1] || "";
    const head = (t, n) => t.slice(0, n);
    // 1文字ずつ表示している途中を読んでしまったとき：続きまで読めたら前の行を置き換える
    if (last && r.line.length > last.length && similar(last, head(r.line, last.length)) >= 0.7) {
      st.lines[st.lines.length - 1] = r.line;
      st.lastLineAt = Date.now();
      st.dirty = true;
    } else if (last && (similar(r.line, last) >= 0.7 || (r.line.length >= 5 && similar(r.line, head(last, r.line.length)) >= 0.7))) {
      // 同じ台詞の読み直し（誤読の違いだけ）や、途中までのもの：記録しない
    } else {
      // 選択肢を選んだあと：選んだ文言と同じ台詞が出たら、その前に区切りを入れる
      const picked = st.choices.find((c) => similar(c, r.line) >= 0.6);
      if (picked) { st.lines.push(`## 選択肢: ${picked}`); st.choices = []; }
      st.lines.push(r.line);
      st.lastLineAt = Date.now();
      st.dirty = true;
    }
  }
  if (st.lines.length && Date.now() - st.lastLineAt > IDLE_SAVE) await save();
  // 調整用の保存は最後に（失敗しても台詞の記録は済んでいるように）
  if (r?.debug && (st.debugCount || 0) < 40) await saveDebug(r.debug);
}

async function loop() {
  if (loopRunning) return;
  loopRunning = true;
  try {
    while (st.recording) {
      try { await tick(gen); }
      catch (e) { st.status = errorText(e); }
      await new Promise((ok) => setTimeout(ok, INTERVAL));
    }
  } finally {
    loopRunning = false;
  }
}

/* ===== 開始と停止（run() の中から呼ぶ） ===== */

async function start(tab) {
  if (!tab?.url?.startsWith(GAME)) { st.status = "シャニマスのタブで開始してください"; return; }
  await offscreen();
  await chrome.runtime.sendMessage({ to: "offscreen", type: "reset" });
  gen++;
  Object.assign(st, { recording: true, tabId: tab.id, windowId: tab.windowId, status: "記録中", away: 0 });
  if (!st.startedAt) newCommu("");
  loop();
}
async function stop() {
  gen++;
  st.recording = false;
  st.status = "停止中";
  await save();
}

/* ===== 画面（popup）とショートカットから ===== */

const actions = {
  start: (m) => start(m.tab),
  stop: () => stop(),
  save: () => save(),
  title: (m) => { if (st.title !== m.title) { st.title = m.title; st.dirty = true; } },
  new: async () => { await save(); gen++; newCommu(""); },
  debug: (m) => { st.debug = m.on; st.debugCount = 0; },
};

chrome.runtime.onMessage.addListener((m, _s, reply) => {
  if (m.to !== "background") return;
  run(() => actions[m.type]?.(m)).then(
    () => reply(st),
    (e) => reply({ ...st, status: errorText(e) }), // 状態の読み書き自体に失敗したとき
  );
  return true;
});
chrome.commands.onCommand.addListener((cmd) => {
  if (cmd !== "toggle") return;
  run(async () => {
    if (st.recording) return stop();
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    return start(tab);
  }).catch((e) => console.error(e));
});
// 記録していたタブが閉じられたら、保存して停止する
chrome.tabs.onRemoved.addListener((tabId) => {
  run(async () => {
    if (!st.recording || st.tabId !== tabId) return;
    await stop();
    st.status = "ゲームのタブが閉じられたので停止しました";
  }).catch((e) => console.error(e));
});
// 裏側が眠って起きたとき、記録中なら続ける
loadState().then(() => { if (st.recording) loop(); });
