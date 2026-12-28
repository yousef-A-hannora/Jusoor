// Shared by every page: calls to the API, the top bar, and safe text.

const COUNTRIES = { EG: "Egypt", SA: "Saudi Arabia", AE: "UAE", KW: "Kuwait" };

async function api(path, options = {}) {
  const headers = { "Content-Type": "application/json" };
  if (localStorage.token) headers.Authorization = "Bearer " + localStorage.token;
  const response = await fetch(path, { ...options, headers });
  const data = await response.json().catch(() => ({}));
  if (response.status === 401 && !path.startsWith("/auth")) logOut();
  if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : "Please check what you entered and try again.");
  return data;
}

function post(path, body) {
  return api(path, { method: "POST", body: JSON.stringify(body || {}) });
}

function logOut() {
  delete localStorage.token;
  location.href = "login.html";
}

async function latestTicket() {
  return (await api("/tickets/latest")).ticket;
}

// Company data comes from the web: always escape it before it goes into the page.
function safe(text) {
  const span = document.createElement("span");
  span.textContent = text ?? "";
  return span.innerHTML.replaceAll('"', "&quot;");
}

// "amenity=restaurant" and "Dining and Drinking > Restaurant" both become "Restaurant".
function industryName(raw) {
  const name = (raw || "Other").split(/[=>]/).pop().trim().replaceAll("_", " ");
  return name[0].toUpperCase() + name.slice(1);
}

function badges(items) {
  return `<div class="badges">${items.map((x) => `<span class="badge" dir="auto">${safe(x)}</span>`).join("")}</div>`;
}

function showEmpty(title, text) {
  document.querySelector("#content").innerHTML =
    `<div class="card empty"><h2>${title}</h2><p>${text}</p><a class="button" href="chat.html">Open the chat</a></div>`;
}

// The top bar of the pages behind the login: <header class="top" data-app></header>
const bar = document.querySelector("[data-app]");
if (bar) {
  if (!localStorage.token) logOut();
  const pages = { "chat.html": "Chat", "profile.html": "Business profile", "leads.html": "Matches", "candidates.html": "Final candidates", "odoo.html": "Odoo" };
  const links = Object.entries(pages).map(([page, name]) =>
    `<a href="${page}" ${location.pathname.endsWith(page) ? 'class="here" aria-current="page"' : ""}>${name}</a>`);
  bar.innerHTML = `<div class="wrap"><a class="logo" href="/">Jusoor<span>.</span></a>
    <button class="button quiet small menu" aria-expanded="false">Menu</button>
    <nav class="links">${links.join("")}<a class="button quiet small" href="#" id="log-out">Log out</a></nav></div>`;
  document.querySelector("#log-out").onclick = (event) => { event.preventDefault(); logOut(); };
}

const menu = document.querySelector(".menu");
if (menu) menu.onclick = () => menu.setAttribute("aria-expanded", document.querySelector(".links").classList.toggle("open"));
document.querySelectorAll(".links a").forEach((a) => a.addEventListener("click", () => document.querySelector(".links").classList.remove("open")));
