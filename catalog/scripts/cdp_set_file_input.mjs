// Set a file on a page's <input type=file> through Chrome's debugging port.
// For hidden inputs that `chrome-devtools-axi upload` cannot reach (Spotify for
// Creators' audio and episode-art inputs). Exactly one open page must match
// <urlSubstring> (use the draft id); otherwise it lists the matches and exits 1.
// Gives up after 30 s. Prints the CDP result; exits 1 on any failure.
// usage: node catalog/scripts/cdp_set_file_input.mjs <port> <urlSubstring> <cssSelector> <absFile>
const [port, urlSub, sel, file] = process.argv.slice(2);
const fail = (msg) => { console.error(msg); process.exit(1); };
if (!port || !urlSub || !sel || !file) fail("usage: cdp_set_file_input.mjs <port> <urlSubstring> <cssSelector> <absFile>");
setTimeout(() => fail("timed out after 30 s"), 30_000);

const tabs = await (await fetch(`http://127.0.0.1:${port}/json/list`, { signal: AbortSignal.timeout(10_000) })).json();
const matches = tabs.filter((t) => t.type === "page" && t.url.includes(urlSub));
if (matches.length !== 1) fail(`expected one page matching ${urlSub}, found ${matches.length}: ${matches.map((t) => t.url).join(" ")}`);

const ws = new WebSocket(matches[0].webSocketDebuggerUrl);
let id = 0;
const pending = new Map();
ws.onmessage = (e) => { const m = JSON.parse(e.data); if (m.id && pending.has(m.id)) { pending.get(m.id)(m); pending.delete(m.id); } };
ws.onerror = () => fail("debugging connection failed");
ws.onclose = () => { if (pending.size) fail("debugging connection closed"); };
const send = (method, params = {}) => new Promise((resolve) => { const i = ++id; pending.set(i, resolve); ws.send(JSON.stringify({ id: i, method, params })); });
await new Promise((resolve) => { ws.onopen = resolve; });

const doc = await send("DOM.getDocument", { depth: 0 });
const q = await send("DOM.querySelector", { nodeId: doc.result.root.nodeId, selector: sel });
if (!q.result?.nodeId) fail(`no element matches ${sel}: ${JSON.stringify(q)}`);
const res = await send("DOM.setFileInputFiles", { nodeId: q.result.nodeId, files: [file] });
console.log(JSON.stringify(res));
ws.onclose = null;
ws.close();
process.exit(res.error ? 1 : 0);
