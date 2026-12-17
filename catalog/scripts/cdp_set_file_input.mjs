// Set a file on a page's <input type=file> through Chrome's debugging port.
// For hidden inputs that `chrome-devtools-axi upload` cannot reach (Spotify for
// Creators' audio and episode-art inputs). Prints the CDP result; exits 1 if the
// tab or input is missing.
// usage: node catalog/scripts/cdp_set_file_input.mjs <port> <urlSubstring> <cssSelector> <absFile>
const [port, urlSub, sel, file] = process.argv.slice(2);
const tabs = await (await fetch(`http://127.0.0.1:${port}/json/list`)).json();
const tab = tabs.find(t => t.type === "page" && t.url.includes(urlSub));
if (!tab) { console.error("no tab"); process.exit(1); }
const ws = new WebSocket(tab.webSocketDebuggerUrl);
let id = 0; const pending = new Map();
ws.onmessage = e => { const m = JSON.parse(e.data); if (m.id && pending.has(m.id)) { pending.get(m.id)(m); pending.delete(m.id); } };
const send = (method, params = {}) => new Promise(r => { const i = ++id; pending.set(i, r); ws.send(JSON.stringify({ id: i, method, params })); });
await new Promise(r => ws.onopen = r);
const doc = await send("DOM.getDocument", { depth: 0 });
const q = await send("DOM.querySelector", { nodeId: doc.result.root.nodeId, selector: sel });
if (!q.result?.nodeId) { console.error("no node", JSON.stringify(q)); process.exit(1); }
const res = await send("DOM.setFileInputFiles", { nodeId: q.result.nodeId, files: [file] });
console.log(JSON.stringify(res));
ws.close();
if (res.error) process.exit(1);
