"use strict";
// The viewer standings page, in two places with one renderer:
// - TL-P6C-010 local preview (`/viewer` on the Dashboard): one career from the URL, data from
//   the session-bound API, refreshed on the dashboard's change stream.
// - TL-P6C-011 public table (GitHub Pages, `<body data-source="snapshot">`): data from the
//   deployed `standings.json` next to the page (relative, so it works under the repository
//   subpath), refreshed by polling. It needs no account and no running Touchline.
// Both show the public total-points table (rank, viewer, points) that !top, !rank, !near and
// Matchday B Season Top 5 show, and keep a still-valid selection.

const FALLBACK = {
  title: "Prediction standings",
  badge: "Local preview",
  publicBadge: "Public table",
  competition: "Competition",
  edition: "Edition {number}",
  paused: "paused",
  rank: "Rank",
  viewer: "Viewer",
  points: "Points",
  period: "Standings period",
  currentSeason: "Current season",
  allTime: "All-time",
  totalPoints: "Total points",
  allTimeCaption: "All-time standings for {career}",
  allTimeEmpty: "No public prediction points have been settled in this career yet.",
  caption: "{competition} standings: rank, viewer and settled points",
  loading: "Loading standings…",
  noEditions: "No public prediction competition is running in this career. Activate one, or make it public, in Competitions.",
  empty: "No settled points yet. The table fills once a match viewers predicted is settled.",
  error: "The standings could not be loaded.",
  offline: "The table could not be loaded. Try again in a minute.",
  unpublished: "This table is not published right now.",
  noTournaments: "No tournament is published right now.",
  signedOut: "Your dashboard session has ended. Open the preview again from Prediction Leaderboard.",
  noCareer: "Open this preview from Prediction Leaderboard in the dashboard.",
  retry: "Retry",
  unavailable: "That competition is no longer available here. Showing {competition}.",
  updated: "Points updated {time}",
  neverUpdated: "No points settled yet",
};
const SNAPSHOT_REFRESH_MS = 60000;

const viewerState = { mode: "local", career: null, edition: null, view: null, period: "season", notice: null, version: null, strings: FALLBACK, lang: "en", loading: null, again: false };

function viewerText(strings, key, values = {}) {
  const template = strings?.[key] ?? FALLBACK[key] ?? key;
  return template.replace(/\{(\w+)\}/g, (match, name) => (name in values ? String(values[name]) : match));
}

// Distinguish editions with similar names: the edition number always, the slug when two
// competitions share a name regardless of case or spacing.
function editionLabels(editions, strings = FALLBACK) {
  const key = (name) => name.trim().replace(/\s+/g, " ").toLocaleLowerCase();
  const counts = new Map();
  for (const item of editions) counts.set(key(item.name), (counts.get(key(item.name)) ?? 0) + 1);
  return editions.map((item) => {
    const parts = [item.name];
    if (counts.get(key(item.name)) > 1) parts[0] = `${item.name} (${item.slug})`;
    parts.push(viewerText(strings, "edition", { number: item.number }));
    if (item.status === "paused") parts.push(viewerText(strings, "paused"));
    return parts.join(" · ");
  });
}

function formatUpdated(value, lang, strings = FALLBACK) {
  if (!value) return viewerText(strings, "neverUpdated");
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return viewerText(strings, "neverUpdated");
  const time = new Intl.DateTimeFormat(lang === "uk" ? "uk-UA" : "en-GB", { dateStyle: "medium", timeStyle: "short" }).format(date);
  return viewerText(strings, "updated", { time });
}

// A published snapshot (public_table_schema) as the page's view model. `missing` is true when
// the requested tournament is no longer published and the first one is shown instead.
function snapshotView(snapshot, wanted) {
  if (!snapshot || snapshot.schema !== 1) return { invalid: true };
  if (snapshot.status !== "published") return { unpublished: true };
  const tournaments = Array.isArray(snapshot.tournaments) ? snapshot.tournaments : [];
  const editions = tournaments.map((item) => ({ id: String(item.id), name: String(item.name), slug: String(item.id), number: item.edition, status: item.status }));
  const found = tournaments.find((item) => String(item.id) === wanted);
  const chosen = found ?? tournaments[0] ?? null;
  const allTime = snapshot.all_time;
  return {
    missing: Boolean(wanted) && !found && Boolean(chosen),
    view: {
      career: snapshot.career ?? "",
      editions,
      edition: chosen ? String(chosen.id) : null,
      rows: (chosen?.rows ?? []).map((row) => ({ rank: row.rank, viewer: String(row.viewer), points: row.points })),
      updated_at: chosen?.updated_at ?? null,
      ...(allTime && { all_time: { rows: allTime.rows, updated_at: allTime.updated_at } }),
    },
  };
}

function preferredLanguage(languages) {
  return (languages ?? []).some((item) => String(item).toLowerCase().startsWith("uk")) ? "uk" : "en";
}

function node(tag, attributes = {}, children = []) {
  const element = document.createElement(tag);
  for (const [name, value] of Object.entries(attributes)) {
    if (value === null || value === undefined || value === false) continue;
    if (name === "text") element.textContent = String(value);
    else element.setAttribute(name, value === true ? "" : String(value));
  }
  for (const child of [].concat(children)) if (child) element.append(child);
  return element;
}

function byId(id) {
  return document.getElementById(id);
}

async function fetchJson(path, init = {}) {
  let response;
  try {
    response = await fetch(path, { credentials: "same-origin", headers: { Accept: "application/json" }, ...init });
  } catch {
    return { ok: false, status: 0, code: "network" };
  }
  const data = await response.json().catch(() => ({}));
  return response.ok ? { ok: true, data } : { ok: false, status: response.status, code: data?.error?.code ?? "error" };
}

async function loadCatalogs(lang, path) {
  const catalogs = await Promise.all([...new Set(["en", lang])].map((code) => fetchJson(path(code))));
  const pages = catalogs.map((item) => (item.ok ? item.data.viewerPage ?? {} : {}));
  viewerState.strings = Object.assign({}, FALLBACK, ...pages);
  viewerState.lang = lang;
  document.documentElement.lang = lang;
}

async function loadLanguage() {
  if (viewerState.mode === "snapshot") {
    await loadCatalogs(preferredLanguage(navigator.languages ?? [navigator.language]), (code) => `i18n/${code}.json`);
    return { ok: true };
  }
  const session = await fetchJson("/api/session");
  if (!session.ok) return session;
  await loadCatalogs(session.data.ui_language === "uk" ? "uk" : "en", (code) => `/static/i18n/${code}.json`);
  return session;
}

function showState(key, values = {}, retry = false) {
  const body = byId("viewer-body");
  const children = [node("p", { class: "viewer-state", text: viewerText(viewerState.strings, key, values) })];
  if (retry) {
    const button = node("button", { type: "button", class: "secondary", text: viewerText(viewerState.strings, "retry") });
    button.addEventListener("click", () => refresh({ announce: true }));
    children.push(button);
  }
  body.replaceChildren(...children);
}

function renderSelector(view) {
  const wrap = byId("viewer-select");
  const select = byId("viewer-edition-select");
  wrap.hidden = view.editions.length < 2;
  const labels = editionLabels(view.editions, viewerState.strings);
  const signature = JSON.stringify([labels, view.editions.map((item) => item.id)]);
  if (select.dataset.signature !== signature) {
    // Rebuilt only when the list changes, so a refresh keeps keyboard focus and position.
    select.replaceChildren(...view.editions.map((item, index) => node("option", { value: item.id, text: labels[index] })));
    select.dataset.signature = signature;
  }
  if (view.edition) select.value = view.edition;
}

function renderTable(view, allTime) {
  const strings = viewerState.strings;
  const current = view.editions.find((item) => item.id === view.edition);
  const caption = node("caption", { class: "sr-only", text: allTime
    ? viewerText(strings, "allTimeCaption", { career: view.career })
    : viewerText(strings, "caption", { competition: current?.name ?? "" }) });
  const head = node("thead", {}, node("tr", {}, [
    node("th", { scope: "col", class: "num viewer-rank", text: viewerText(strings, "rank") }),
    node("th", { scope: "col", text: viewerText(strings, "viewer") }),
    node("th", { scope: "col", class: "num", text: viewerText(strings, allTime ? "totalPoints" : "points") }),
  ]));
  const body = node("tbody", {}, (allTime ? view.all_time.rows : view.rows).map((row) => node("tr", { class: row.rank <= 3 ? `rank-${row.rank}` : null }, [
    node("td", { class: "num viewer-rank", text: row.rank }),
    node("th", { scope: "row", class: "viewer-name", text: row.viewer }),
    node("td", { class: "num viewer-points", text: row.points }),
  ])));
  // The wrapper scrolls on a narrow screen and can take keyboard focus to do so.
  return node("div", { class: "viewer-table", tabindex: "0", role: "region", "aria-label": caption.textContent },
    node("table", {}, [caption, head, body]));
}

function render(view, notice) {
  const strings = viewerState.strings;
  viewerState.view = view;
  viewerState.edition = view.edition;
  viewerState.notice = notice;
  const period = byId("viewer-period");
  const allTime = Boolean(period && view.all_time && viewerState.period === "allTime");
  if (period) {
    period.hidden = !view.all_time;
    byId("viewer-season").setAttribute("aria-pressed", String(!allTime));
    byId("viewer-all-time").setAttribute("aria-pressed", String(allTime));
  }
  document.title = `TOUCHLINE · ${viewerText(strings, "title")}`;
  byId("viewer-badge").textContent = viewerText(strings, viewerState.mode === "snapshot" ? "publicBadge" : "badge");
  byId("viewer-select-label").textContent = viewerText(strings, "competition");
  byId("viewer-career").textContent = view.career;
  const current = view.editions.find((item) => item.id === view.edition);
  byId("viewer-title").textContent = allTime ? viewerText(strings, "allTime") : current?.name ?? viewerText(strings, "title");
  byId("viewer-edition").textContent = current && !allTime ? editionLabels([current], strings)[0].split(" · ").slice(1).join(" · ") : "";
  renderSelector(view);
  if (allTime) byId("viewer-select").hidden = true;
  const noticeNode = byId("viewer-notice");
  noticeNode.hidden = allTime || !notice;
  noticeNode.textContent = notice ?? "";
  byId("viewer-updated").textContent = allTime || current
    ? formatUpdated(allTime ? view.all_time.updated_at : view.updated_at, viewerState.lang, strings) : "";
  if (allTime) {
    if (!view.all_time.rows.length) showState("allTimeEmpty");
    else byId("viewer-body").replaceChildren(renderTable(view, true));
  } else if (!view.editions.length) showState(viewerState.mode === "snapshot" ? "noTournaments" : "noEditions");
  else if (!view.rows.length) showState("empty");
  else byId("viewer-body").replaceChildren(renderTable(view));
}

function clearPage() {
  viewerState.view = null;
  viewerState.notice = null;
  const period = byId("viewer-period");
  if (period) period.hidden = true;
  for (const id of ["viewer-career", "viewer-edition", "viewer-updated"]) byId(id).textContent = "";
  byId("viewer-title").textContent = viewerText(viewerState.strings, "title");
  byId("viewer-select").hidden = true;
  byId("viewer-notice").hidden = true;
}

async function request(edition) {
  const query = new URLSearchParams();
  if (edition) query.set("edition", edition);
  const suffix = query.toString() ? `?${query}` : "";
  return fetchJson(`/api/careers/${encodeURIComponent(viewerState.career)}/viewer-standings${suffix}`);
}

// One answer for either source: { ok, data (view), notice } or { ok: false, status, code }.
async function load(wanted) {
  if (viewerState.mode === "snapshot") {
    const result = await fetchJson(`standings.json?ts=${Date.now()}`, { cache: "no-store", credentials: "omit" });
    if (!result.ok) return result;
    const mapped = snapshotView(result.data, wanted);
    const version = result.data?.version;
    if (mapped.invalid || !Number.isInteger(version) || version < 0) return { ok: false, status: 0, code: "invalid" };
    if (mapped.unpublished) return { ok: false, status: 410, code: "unpublished", version };
    const fallback = mapped.view.editions.find((item) => item.id === mapped.view.edition);
    return { ok: true, version, data: mapped.view, notice: mapped.missing ? viewerText(viewerState.strings, "unavailable", { competition: fallback.name }) : null };
  }
  let result = await request(wanted);
  let notice = null;
  if (!result.ok && result.code === "viewer_edition_unavailable" && wanted) {
    // The kept selection ended or became private: fall back to the default, and say so.
    result = await request(null);
    if (result.ok && result.data.edition) {
      const fallback = result.data.editions.find((item) => item.id === result.data.edition);
      notice = viewerText(viewerState.strings, "unavailable", { competition: fallback.name });
    }
  }
  return { ...result, notice };
}

async function refresh({ announce = false } = {}) {
  // One request at a time; a change during a request triggers one more afterwards.
  if (viewerState.loading) {
    viewerState.again = true;
    return viewerState.loading;
  }
  viewerState.loading = (async () => {
    const main = byId("viewer");
    if (announce || !viewerState.view) main.setAttribute("aria-busy", "true");
    if (announce) showState("loading");
    const wanted = viewerState.edition;
    const result = await load(wanted);
    if (viewerState.edition !== wanted) {
      // The viewer chose another competition meanwhile: this answer is stale, ask again.
      viewerState.again = true;
      return;
    }
    main.setAttribute("aria-busy", "false");
    if (result.version !== undefined) {
      if (result.version < viewerState.version) {
        if (viewerState.view) render(viewerState.view, viewerState.notice);
        else showState("unpublished");
        return;
      }
      viewerState.version = result.version;
    }
    if (result.ok) render(result.data, result.notice);
    else if (result.status === 401) showState("signedOut");
    else if (result.code === "unpublished") {
      clearPage();
      showState("unpublished");
    } else if (viewerState.mode === "snapshot") {
      // A temporary failure keeps the table already on screen.
      if (!viewerState.view) showState("offline", {}, true);
    } else showState("error", {}, true);
  })();
  try {
    await viewerState.loading;
  } finally {
    viewerState.loading = null;
  }
  if (viewerState.again) {
    viewerState.again = false;
    await refresh();
  }
}

function listen() {
  if (viewerState.mode === "snapshot") {
    // The published file changes only when Touchline publishes; a slow poll is enough.
    setInterval(() => refresh(), SNAPSHOT_REFRESH_MS);
    document.addEventListener("visibilitychange", () => { if (document.visibilityState === "visible") refresh(); });
    return;
  }
  // The dashboard's change stream: settlement, corrections and edition changes all move it.
  if (typeof EventSource === "undefined") return;
  const source = new EventSource(`/api/careers/${encodeURIComponent(viewerState.career)}/stream`);
  source.addEventListener("message", () => refresh());
  window.addEventListener("pagehide", () => source.close());
}

function selectionUrl() {
  if (viewerState.mode === "snapshot") {
    // Relative: the page keeps its own path, including the repository subpath.
    return `?${new URLSearchParams({ t: viewerState.edition })}`;
  }
  return `/viewer?${new URLSearchParams({ career: viewerState.career, edition: viewerState.edition })}`;
}

async function start() {
  const params = new URLSearchParams(location.search);
  viewerState.mode = document.body.dataset.source === "snapshot" ? "snapshot" : "local";
  viewerState.career = params.get("career");
  viewerState.edition = viewerState.mode === "snapshot" ? params.get("t") : params.get("edition");
  const session = await loadLanguage();
  byId("viewer").setAttribute("aria-busy", "false");
  if (!session.ok) return showState(session.status === 401 ? "signedOut" : "error", {}, session.status !== 401);
  if (viewerState.mode === "local" && !viewerState.career) return showState("noCareer");
  const period = byId("viewer-period");
  if (period) {
    period.setAttribute("aria-label", viewerText(viewerState.strings, "period"));
    for (const [id, key] of [["viewer-season", "currentSeason"], ["viewer-all-time", "allTime"]]) {
      const button = byId(id);
      button.textContent = viewerText(viewerState.strings, key);
      button.addEventListener("click", () => {
        if (!viewerState.view?.all_time) return;
        viewerState.period = key;
        render(viewerState.view, viewerState.notice);
      });
    }
  }
  byId("viewer-edition-select").addEventListener("change", (event) => {
    viewerState.edition = event.target.value;
    history.replaceState(null, "", selectionUrl());
    refresh({ announce: true });
  });
  await refresh({ announce: true });
  listen();
}

if (typeof module !== "undefined" && module.exports) {
  module.exports = { FALLBACK, viewerText, editionLabels, formatUpdated, snapshotView, preferredLanguage };
} else {
  start();
}
