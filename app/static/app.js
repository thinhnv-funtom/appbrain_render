const $ = (id) => document.getElementById(id);
let token = sessionStorage.getItem("browserToken") || "";
let sid = null, poller = null, busy = false;

function headers(json=true) {
  const h = {"X-Access-Token": token};
  if (json) h["Content-Type"] = "application/json";
  return h;
}
async function api(path, options={}) {
  const response = await fetch(path, {...options, headers: {...headers(), ...(options.headers||{})}});
  const data = response.headers.get("content-type")?.includes("application/json") ? await response.json() : null;
  if (!response.ok) throw new Error(data?.detail || `Request failed (${response.status})`);
  return data;
}
function connected(on) {
  ["url","go","back","forward","reload","scroll-up","scroll-down","end"].forEach(id => $(id).disabled = !on);
  $("status").textContent = on ? "Connected · Chromium" : "Not connected";
}
async function connect() {
  try {
    const data = await api("/api/sessions", {method:"POST"});
    sid = data.session_id;
    $("login").close();
    connected(true);
    $("url").focus();
    startPolling();
  } catch(e) {
    $("login-error").textContent = e.message;
  }
}
$("login-form").addEventListener("submit", async e => {
  e.preventDefault();
  token = $("token").value.trim();
  sessionStorage.setItem("browserToken", token);
  await connect();
});
if (token) { $("token").value = token; connect(); }

async function navigate() {
  if (!sid) return;
  const url = $("url").value.trim();
  if (!url) return;
  $("status").textContent = "Loading…";
  try {
    const result = await api(`/api/sessions/${sid}/navigate`, {method:"POST",body:JSON.stringify({url})});
    $("url").value = result.url || url;
    $("page-url").textContent = result.url || url;
    $("status").textContent = result.ok ? "Connected · Chromium" : "Navigation warning";
    await refreshScreen();
  } catch(e) { $("status").textContent = e.message; }
}
$("go").onclick = navigate;
$("url").addEventListener("keydown", e => { if(e.key==="Enter") navigate(); });
async function action(name, body={}) {
  if (!sid || busy) return;
  busy = true;
  try { await api(`/api/sessions/${sid}/${name}`, {method:"POST",body:JSON.stringify(body)}); }
  catch(e) { $("status").textContent = e.message; }
  finally { busy = false; await refreshScreen(); }
}
$("back").onclick = () => action("back");
$("forward").onclick = () => action("forward");
$("reload").onclick = () => action("reload");
$("scroll-up").onclick = () => action("scroll",{delta_y:-600});
$("scroll-down").onclick = () => action("scroll",{delta_y:600});
$("end").onclick = endSession;

async function refreshScreen() {
  if (!sid) return;
  try {
    const response = await fetch(`/api/sessions/${sid}/screenshot?t=${Date.now()}`, {headers:headers(false),cache:"no-store"});
    if (!response.ok) throw new Error("Screenshot unavailable");
    const blob = await response.blob();
    $("screen").src = URL.createObjectURL(blob);
    $("screen").style.display = "block";
    document.querySelector(".empty").style.display = "none";
  } catch(e) {}
}
function startPolling() {
  clearInterval(poller);
  refreshScreen();
  poller = setInterval(refreshScreen, 1200);
}
$("viewport").addEventListener("click", async e => {
  if (!sid || $("screen").style.display === "none") return;
  const rect = $("viewport").getBoundingClientRect();
  const x = (e.clientX - rect.left) / rect.width * 1365;
  const y = (e.clientY - rect.top) / rect.height * 850;
  await action("click",{x,y});
});
$("viewport").addEventListener("wheel", e => {
  e.preventDefault();
  action("scroll",{delta_x:e.deltaX,delta_y:e.deltaY});
},{passive:false});
document.addEventListener("keydown", e => {
  if (!sid || document.activeElement === $("url") || document.activeElement === $("token")) return;
  if (e.key === "Enter") action("key",{key:"Enter"});
  else if (e.key === "Backspace") action("key",{key:"Backspace"});
  else if (e.key.length === 1) action("type",{text:e.key});
});
async function endSession() {
  if (!sid) return;
  clearInterval(poller);
  try { await api(`/api/sessions/${sid}`,{method:"DELETE"}); } catch(e) {}
  sid = null;
  $("screen").style.display = "none";
  document.querySelector(".empty").style.display = "flex";
  connected(false);
  $("login").showModal();
}
