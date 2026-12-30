/* =====================================================================
   Drone Survey - browser interface
   Keeps itself honest by talking only to the API in webapp.py.
   ===================================================================== */
(() => {
  "use strict";

  const $ = (selector) => document.querySelector(selector);
  const $$ = (selector) => Array.from(document.querySelectorAll(selector));

  const state = {
    route: [],
    settings: null,
    running: false,
    job: "",
    currentIndex: null,
    completedUpTo: 0,
    addMode: false,
    map: null,
    tiles: null,
    searchPin: null,
    routeLayer: null,
    droneMarker: null,
    connected: false,
    lastStatus: "idle",
  };

  /* ------------------------------------------------------------------ */
  /*  Tiny helpers                                                      */
  /* ------------------------------------------------------------------ */
  function toast(message, isError = false) {
    const box = $("#toast");
    box.textContent = message;
    box.classList.toggle("error", Boolean(isError));
    box.classList.remove("hidden");
    clearTimeout(toast._timer);
    toast._timer = setTimeout(() => box.classList.add("hidden"), 5200);
  }

  async function api(path, options = {}) {
    const response = await fetch(path, {
      headers: { "Content-Type": "application/json" },
      ...options,
    });
    let data = {};
    try {
      data = await response.json();
    } catch (error) {
      data = {};
    }
    if (!response.ok) {
      throw new Error(data.error || `Request failed (${response.status})`);
    }
    return data;
  }

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function formatCoords(lat, lon) {
    if (lat === null || lat === undefined || lon === null || lon === undefined) return "—";
    return `${Number(lat).toFixed(5)}, ${Number(lon).toFixed(5)}`;
  }

  function categoryLabel(value) {
    if (value === "plant") return "plant";
    if (value === "animal") return "animal";
    return "no match";
  }

  /* ------------------------------------------------------------------ */
  /*  Tabs                                                              */
  /* ------------------------------------------------------------------ */
  function showTab(name) {
    $$(".tab").forEach((tab) => tab.classList.toggle("active", tab.dataset.tab === name));
    $$(".tab-panel").forEach((panel) =>
      panel.classList.toggle("active", panel.id === `tab-${name}`)
    );
    if (name === "sightings" && !state.sightingsLoaded) loadSightings();
    if (state.map) setTimeout(() => state.map.invalidateSize(), 60);
  }

  $$(".tab").forEach((tab) => tab.addEventListener("click", () => showTab(tab.dataset.tab)));

  /* ------------------------------------------------------------------ */
  /*  Status pill                                                       */
  /* ------------------------------------------------------------------ */
  function setPill(kind, text) {
    const pill = $("#status-pill");
    pill.className = `pill ${kind}`;
    $("#status-text").textContent = text;
    state.lastStatus = kind;
  }

  function pillForStatus(status, message) {
    const map = {
      idle: ["idle", "Ready"],
      starting: ["running", "Starting"],
      connecting: ["running", "Connecting"],
      "taking off": ["running", "Taking off"],
      flying: ["running", "Flying"],
      landing: ["warn", "Landing"],
      checking: ["running", "Checking"],
      moving: ["running", "Moving drone"],
      finished: ["idle", "Finished"],
    };
    const [kind, fallback] = map[status] || ["idle", status || "Ready"];
    setPill(kind, message || fallback);
  }

  function setRunning(running) {
    state.running = running;
    const button = $("#start-stop");
    button.classList.toggle("danger", running);
    $("#start-stop-label").textContent = running ? "Stop & land" : "Start mission";
    button.querySelector(".btn-icon").innerHTML = running ? "&#9632;" : "&#9654;";
    if (!running) {
      state.currentIndex = null;
      renderRoute();
    }
    syncMoveButton();
  }

  /* ------------------------------------------------------------------ */
  /*  Move the simulator's drone to waypoint 1                          */
  /* ------------------------------------------------------------------ */
  // PX4 cannot be moved while it runs, so the app starts the simulator
  // again with waypoint 1 as its home (see sim.py). Only the simulator has
  // a home point we may choose, hence Simulator only.
  function syncMoveButton() {
    const button = $("#move-drone");
    const hint = $("#move-drone-hint");
    if (!button || !hint) return;
    const show = currentMode() === "real" && $("#sim-only").checked;
    button.classList.toggle("hidden", !show);
    hint.classList.toggle("hidden", !show);
    if (!show) return;
    const first = state.route[0];
    $("#move-drone-label").textContent =
      first && first.name ? `Move drone to ${first.name}` : "Move drone to waypoint 1";
    button.disabled = state.running || !state.route.length;
  }

  /* ------------------------------------------------------------------ */
  /*  Map                                                               */
  /* ------------------------------------------------------------------ */
  const HOME = [47.397742, 8.545594];

  /* ------------------------------------------------------------------ */
  /*  Find a place on the map                                           */
  /* ------------------------------------------------------------------ */
  // Photon is an open geocoder: no key, and it lets a page read its answer
  // (Access-Control-Allow-Origin: *). Nominatim does not, so a browser fetch
  // cannot use it directly - that is the whole reason for this choice.
  const GEOCODE = "https://photon.komoot.io/api/";
  const SEARCH_ZOOM = 16;

  function describePlace(feature) {
    const props = feature.properties || {};
    const parts = [props.name, props.street, props.city, props.state, props.country].filter(
      Boolean
    );
    return parts.length ? parts.join(", ") : "Unnamed place";
  }

  function closeSearch() {
    const list = $("#map-search-results");
    if (!list) return;
    list.innerHTML = "";
    list.classList.add("hidden");
  }

  function searchMessage(text) {
    const list = $("#map-search-results");
    if (!list) return;
    list.innerHTML = "";
    const row = document.createElement("li");
    row.className = "map-search-empty";
    row.textContent = text;
    list.appendChild(row);
    list.classList.remove("hidden");
  }

  function showPlaces(features) {
    const list = $("#map-search-results");
    if (!list) return;
    list.innerHTML = "";
    features.forEach((feature) => {
      const row = document.createElement("li");
      row.className = "map-search-row";
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = describePlace(feature);
      button.addEventListener("click", () => {
        goToPlace(feature);
        closeSearch();
      });
      row.appendChild(button);
      list.appendChild(row);
    });
    list.classList.remove("hidden");
  }

  function goToPlace(feature) {
    if (!state.map || !feature.geometry) return;
    const [lon, lat] = feature.geometry.coordinates;
    state.map.setView([lat, lon], SEARCH_ZOOM);
    if (state.searchPin) state.searchPin.remove();
    state.searchPin = L.marker([lat, lon]).addTo(state.map).bindPopup(describePlace(feature));
    state.searchPin.openPopup();
  }

  async function findPlace(query) {
    const text = query.trim();
    if (text.length < 3) {
      searchMessage("Type at least three letters of a place name.");
      return;
    }
    const centre = state.map ? state.map.getCenter() : { lat: HOME[0], lng: HOME[1] };
    const params = new URLSearchParams({
      q: text,
      limit: "6",
      lat: centre.lat.toFixed(5),
      lon: centre.lng.toFixed(5),
    });
    searchMessage("Looking…");
    try {
      const response = await fetch(`${GEOCODE}?${params.toString()}`);
      if (!response.ok) throw new Error(`the place service answered ${response.status}`);
      const data = await response.json();
      const features = (data.features || []).filter((feature) => feature.geometry);
      if (!features.length) {
        searchMessage(`No place found for "${text}".`);
        return;
      }
      showPlaces(features);
    } catch (error) {
      searchMessage(`Could not search: ${error.message}.`);
    }
  }

  const searchForm = $("#map-search");
  if (searchForm) {
    searchForm.addEventListener("submit", (event) => {
      event.preventDefault();
      findPlace($("#map-search-input").value);
    });
  }
  // Enter is handled here as well as on the form: some in-app browsers do not
  // submit a form from a search field, and an empty Enter is the commonest
  // thing anyone does in a search box.
  const searchInput = $("#map-search-input");
  if (searchInput) {
    searchInput.addEventListener("keydown", (event) => {
      if (event.key === "Enter") {
        event.preventDefault();
        findPlace(searchInput.value);
      }
    });
  }
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") closeSearch();
  });

  function initMap() {
    if (typeof L === "undefined") {
      $("#map").classList.add("hidden");
      $("#map-fallback").classList.remove("hidden");
      return;
    }
    try {
      state.map = L.map("map", { zoomControl: true }).setView(HOME, 16);
      // Two providers were tried before this one. OpenStreetMap's donated
      // servers answer 403 ("access blocked" in every tile) when they think a
      // network uses them too much, and CARTO's free basemap now stamps "API KEY
      // REQUIRED" across every tile. Esri's street map needs no key, returns real
      // tiles, and is the light, labelled map this dashboard started with. Note
      // the z/y/x order below, which is the reverse of OpenStreetMap's z/x/y.
      state.tiles = L.tileLayer(
        "https://server.arcgisonline.com/ArcGIS/rest/services/World_Street_Map" +
          "/MapServer/tile/{z}/{y}/{x}",
        {
          maxNativeZoom: 19, // the service stops there; Leaflet scales above it
          maxZoom: 19,
          attribution:
            'Tiles &copy; <a href="https://www.esri.com/">Esri</a> - Esri, HERE, ' +
            'Garmin, &copy; ' +
            '<a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> ' +
            'contributors, and the GIS user community',
        }
      ).addTo(state.map);
      // Tile servers do fail: they rate-limit, move house, or demand a key and
      // stamp the refusal across every tile. Say what happened in one sentence
      // instead of showing sixteen copies of a block page - the route list on
      // the left keeps working either way.
      let tileFailures = 0;
      state.tiles.on("tileerror", () => {
        tileFailures += 1;
        if (tileFailures >= 3) showMapTrouble();
      });
      // "load" also fires when every tile *failed*, so only a tile that really
      // arrived may take the message away again.
      state.tiles.on("tileload", () => {
        if (tileFailures) {
          tileFailures = 0;
          hideMapTrouble();
        }
      });
      state.map.on("click", (event) => {
        if (!state.addMode) return;
        addWaypoint(event.latlng.lat, event.latlng.lng);
      });
      drawRoute();
    } catch (error) {
      state.map = null;
      $("#map").classList.add("hidden");
      $("#map-fallback").classList.remove("hidden");
    }
  }

  function showMapTrouble() {
    const box = $("#map-fallback");
    if (!box || !box.classList.contains("hidden")) return;
    box.innerHTML =
      "The map pictures could not be loaded - the map service is busy or " +
      "unreachable. The mission still works: the route is listed on the left." +
      "<br><button type=\"button\" id=\"map-retry\">Try again</button>";
    box.classList.remove("hidden");

    const retry = $("#map-retry");
    if (retry) {
      retry.addEventListener("click", () => {
        hideMapTrouble();
        if (state.tiles) state.tiles.redraw();
      });
    }
  }

  function hideMapTrouble() {
    const box = $("#map-fallback");
    if (box) box.classList.add("hidden");
  }

  function pinIcon(number, current) {
    return L.divIcon({
      className: "",
      html: `<div class="wp-pin${current ? " current" : ""}"><span>${number}</span></div>`,
      iconSize: [26, 26],
      iconAnchor: [13, 26],
    });
  }

  function drawRoute() {
    if (!state.map) return;
    if (state.routeLayer) {
      state.routeLayer.clearLayers();
    } else {
      state.routeLayer = L.layerGroup().addTo(state.map);
    }
    const points = [];
    state.route.forEach((waypoint, index) => {
      const marker = L.marker([waypoint.lat, waypoint.lon], {
        draggable: true,
        icon: pinIcon(index + 1, state.currentIndex === index + 1),
        title: waypoint.name,
      });
      marker.on("dragend", () => {
        const moved = marker.getLatLng();
        waypoint.lat = moved.lat;
        waypoint.lon = moved.lng;
        renderRoute();
        drawRoute();
      });
      marker.addTo(state.routeLayer);
      points.push([waypoint.lat, waypoint.lon]);
    });
    if (points.length > 1) {
      L.polyline(points, {
        color: "#37d39b",
        weight: 2,
        opacity: 0.6,
        dashArray: "5 7",
      }).addTo(state.routeLayer);
    }
    if (points.length === 1) {
      state.map.setView(points[0], 17);
    } else if (points.length > 1) {
      state.map.fitBounds(points, { padding: [40, 40] });
    }
  }

  function updateDrone(position) {
    if (!state.map || position.latitude === null || position.latitude === undefined) return;
    const point = [position.latitude, position.longitude];
    if (!state.droneMarker) {
      state.droneMarker = L.marker(point, {
        icon: L.divIcon({
          className: "",
          html: '<div class="drone-pin"></div>',
          iconSize: [20, 20],
          iconAnchor: [10, 10],
        }),
        zIndexOffset: 1000,
        interactive: false,
      }).addTo(state.map);
    } else {
      state.droneMarker.setLatLng(point);
    }
    if (state.running) state.map.panTo(point, { animate: true, duration: 0.4 });
  }

  /* ------------------------------------------------------------------ */
  /*  Route editor                                                      */
  /* ------------------------------------------------------------------ */
  function addWaypoint(lat, lon) {
    const height = Number($("#takeoff").value) || 15;
    state.route.push({
      lat: Number(lat),
      lon: Number(lon),
      height,
      name: `Waypoint ${state.route.length + 1}`,
    });
    renderRoute();
    drawRoute();
  }

  function renderRoute() {
    const list = $("#route-list");
    list.innerHTML = "";
    if (!state.route.length) {
      const empty = el("p", "route-empty", "No waypoints yet — add one, or load the saved route.");
      list.appendChild(empty);
    }
    state.route.forEach((waypoint, index) => {
      const row = el("div", "route-row");
      if (state.currentIndex === index + 1) row.classList.add("current");
      if (state.completedUpTo >= index + 1) row.classList.add("done");

      row.appendChild(el("span", "idx", String(index + 1)));

      const name = document.createElement("input");
      name.value = waypoint.name;
      name.setAttribute("aria-label", `Waypoint ${index + 1} name`);
      name.addEventListener("change", () => {
        waypoint.name = name.value.trim() || `Waypoint ${index + 1}`;
        name.value = waypoint.name;
        updateRunHint();
      });
      row.appendChild(name);

      const height = document.createElement("input");
      height.type = "number";
      height.min = "1";
      height.max = "400";
      height.value = waypoint.height;
      height.title = "Metres above takeoff";
      height.setAttribute("aria-label", `Waypoint ${index + 1} height`);
      height.addEventListener("change", () => {
        const value = Number(height.value);
        if (value >= 1 && value <= 400) waypoint.height = value;
        else height.value = waypoint.height;
      });
      row.appendChild(height);

      const remove = el("button", "del", "×");
      remove.type = "button";
      remove.title = "Remove waypoint";
      remove.addEventListener("click", () => {
        state.route.splice(index, 1);
        renderRoute();
        drawRoute();
      });
      row.appendChild(remove);

      list.appendChild(row);
    });
    updateRunHint();
  }

  function updateRunHint() {
    syncMoveButton();
    const simOnly = $("#sim-only").checked;
    const mode = simOnly
      ? "simulator only"
      : currentMode() === "real"
        ? "real drone"
        : "mock drone";
    const dry = !simOnly && $("#dry-run").checked ? " · dry run" : "";
    const count = state.route.length;
    $("#run-hint").textContent = `${count} waypoint${count === 1 ? "" : "s"} · ${mode}${dry}`;
  }

  function currentMode() {
    const active = $("#mode-toggle button.active");
    return active ? active.dataset.mode : "mock";
  }

  /* ------------------------------------------------------------------ */
  /*  App update (see update.py)                                        */
  /* ------------------------------------------------------------------ */
  function showUpdate(info) {
    const current = $("#update-current");
    const install = $("#update-install");
    const note = $("#update-note");
    if (!current || !install || !note) return;

    current.textContent = info.current || "unknown";
    install.hidden = !info.available;
    install.disabled = false;

    if (!info.configured) {
      note.innerHTML =
        "<strong>No update link set.</strong> Put the address of your version file in " +
        "<code>UPDATE_URL</code> in <code>.env</code> &mdash; a small JSON file with " +
        "<code>version</code> and <code>url</code>. Nothing is downloaded until then.";
      return;
    }
    if (info.available) {
      const notes = info.notes ? ` ${escapeHtml(info.notes)}` : "";
      note.innerHTML = `<strong>Version ${escapeHtml(info.latest)} is available.</strong>${notes} ` +
        "The download is checked before anything is replaced, and your .env and photos are kept.";
      return;
    }
    // /api/update reports the link without touching the network, so `latest`
    // is still empty until Check for updates is pressed.
    if (!info.latest) {
      note.textContent = "Update link is set. Press Check for updates to look for a newer version.";
      return;
    }
    // The published release can be older than the copy in your hand - the app
    // is updated from GitHub, but a newer build may not be uploaded yet.
    if (info.ahead) {
      note.textContent =
        `This copy is version ${info.current}, which is newer than version ` +
        `${info.latest} on the update link. There is nothing to install.`;
      return;
    }
    note.textContent = `This is the newest version (${info.current || info.latest}).`;
  }

  async function loadUpdate() {
    if (!$("#update-current")) return;
    try {
      showUpdate(await api("/api/update"));
    } catch (error) {
      $("#update-current").textContent = "unknown";
    }
  }

  if ($("#update-check")) {
    $("#update-check").addEventListener("click", async (event) => {
      const button = event.currentTarget;
      button.disabled = true;
      $("#update-note").textContent = "Asking the update link…";
      try {
        showUpdate(await api("/api/update/check", { method: "POST", body: "{}" }));
      } catch (error) {
        $("#update-note").textContent = error.message;
      } finally {
        button.disabled = false;
      }
    });
  }

  if ($("#update-install")) {
    $("#update-install").addEventListener("click", async (event) => {
      const install = event.currentTarget;
      const ok = confirm(
        "Download and install the new version? The app closes and starts again."
      );
      if (!ok) return;
      install.disabled = true;
      $("#update-note").textContent = "Downloading and unpacking…";
      try {
        const result = await api("/api/update/apply", { method: "POST", body: "{}" });
        $("#update-note").textContent = result.message;
      } catch (error) {
        $("#update-note").textContent = error.message;
        install.disabled = false;
      }
    });
  }

  loadUpdate();

  /* ------------------------------------------------------------------ */
  /*  Settings                                                          */
  /* ------------------------------------------------------------------ */
  function applySettings(settings) {
    state.settings = settings;
    setMode(settings.mode || "mock");
    $("#connection").value = settings.connection || "";
    $("#takeoff").value = settings.takeoff_altitude_m ?? 10;
    $("#dry-run").checked = Boolean(settings.dry_run);
    $("#sim-only").checked = Boolean(settings.sim_only);
    syncSimOnly();
    state.route = (settings.waypoints || []).map((waypoint) => ({
      lat: Number(waypoint.lat),
      lon: Number(waypoint.lon),
      height: Number(waypoint.height),
      name: waypoint.name,
    }));
    if (settings.project) {
      $("#open-supabase").href = `https://supabase.com/dashboard/project/${settings.project}`;
    }
    renderRoute();
    drawRoute();
    updateRunHint();
  }

  async function loadSettings() {
    try {
      const settings = await api("/api/settings");
      applySettings(settings);
    } catch (error) {
      toast(`Could not read settings: ${error.message}`, true);
    }
  }

  function setMode(mode) {
    $$("#mode-toggle button").forEach((button) =>
      button.classList.toggle("active", button.dataset.mode === mode)
    );
    const badge = $("#mode-badge");
    badge.textContent = mode === "real" ? "real drone" : "mock drone";
    badge.classList.toggle("real", mode === "real");
    $("#connection").disabled = mode !== "real";
    $("#mode-hint").innerHTML =
      mode === "real"
        ? "Talks to a real autopilot (or a simulator) over MAVSDK."
        : "No hardware needed — flies a pretend route on this computer.";
    syncSimOnly();
  }

  function syncSimOnly() {
    const box = $("#sim-only");
    const row = $("#sim-only-row");
    const real = currentMode() === "real";
    if (!real) box.checked = false;
    box.disabled = !real;
    row.classList.toggle("disabled", !real);
    $("#sim-only-hint").textContent = real
      ? "PX4 only — no Gemini, no Supabase; photos stay here."
      : "Choose Real drone to use the simulator.";
    $("#dry-run").disabled = box.checked;
    $("#dry-run").closest(".switch").classList.toggle("disabled", box.checked);
    if (box.checked) $("#dry-run").checked = false;
    syncMoveButton();
    updateRunHint();
  }

  $$("#mode-toggle button").forEach((button) =>
    button.addEventListener("click", () => {
      if (state.running) {
        toast("Stop the current mission before changing modes.", true);
        return;
      }
      setMode(button.dataset.mode);
    })
  );

  $("#dry-run").addEventListener("change", updateRunHint);
  $("#sim-only").addEventListener("change", syncSimOnly);
  $("#takeoff").addEventListener("change", updateRunHint);

  $("#add-waypoint").addEventListener("click", () => {
    state.addMode = !state.addMode;
    $("#add-waypoint").textContent = state.addMode ? "Done" : "+ Add";
    $("#map-hint").classList.toggle("hidden", !state.addMode);
    if (!state.map && state.addMode) {
      toast("The map is unavailable, so waypoints cannot be placed by clicking.", true);
    }
  });

  $("#clear-route").addEventListener("click", () => {
    if (!state.route.length) return;
    if (!confirm("Remove every waypoint from the route?")) return;
    state.route = [];
    renderRoute();
    drawRoute();
  });

  $("#save-settings").addEventListener("click", async (event) => {
    const button = event.currentTarget;
    button.disabled = true;
    try {
      const payload = {
        mode: currentMode(),
        connection: $("#connection").value.trim(),
        takeoff_altitude_m: Number($("#takeoff").value) || 10,
        dry_run: $("#dry-run").checked,
        sim_only: $("#sim-only").checked,
        waypoints: state.route,
      };
      const result = await api("/api/settings", { method: "POST", body: JSON.stringify(payload) });
      applySettings(result.settings);
      toast("Saved to .env — the next launch starts with these.");
    } catch (error) {
      toast(error.message, true);
    } finally {
      button.disabled = false;
    }
  });

  /* ------------------------------------------------------------------ */
  /*  Mission start / stop                                              */
  /* ------------------------------------------------------------------ */
  async function startMission() {
    if (!state.route.length) {
      toast("Add at least one waypoint first.", true);
      return;
    }
    const payload = {
      mode: currentMode(),
      connection: $("#connection").value.trim(),
      dry_run: $("#dry-run").checked,
      sim_only: $("#sim-only").checked,
      takeoff_altitude_m: Number($("#takeoff").value) || 10,
      waypoints: state.route,
    };
    try {
      clearLog();
      clearFeed();
      state.completedUpTo = 0;
      setRunning(true);
      pillForStatus("starting", "Starting");
      await api("/api/mission/start", { method: "POST", body: JSON.stringify(payload) });
    } catch (error) {
      setRunning(false);
      pillForStatus("idle", "Ready");
      toast(error.message, true);
    }
  }

  async function stopMission() {
    try {
      await api("/api/mission/stop", { method: "POST", body: "{}" });
      toast("Landing as soon as the current step finishes.");
    } catch (error) {
      toast(error.message, true);
    }
  }

  $("#start-stop").addEventListener("click", () => {
    if (state.running) stopMission();
    else startMission();
  });

  $("#move-drone").addEventListener("click", async (event) => {
    if (!state.route.length) {
      toast("Add at least one waypoint first.", true);
      return;
    }
    const button = event.currentTarget;
    button.disabled = true;
    try {
      const result = await api("/api/sim/move", {
        method: "POST",
        body: JSON.stringify({
          mode: currentMode(),
          connection: $("#connection").value.trim(),
          sim_only: $("#sim-only").checked,
          takeoff_altitude_m: Number($("#takeoff").value) || 10,
          waypoints: state.route,
        }),
      });
      clearLog();
      appendLog(`Moving the drone to ${result.name} — the simulator restarts there.`);
      pillForStatus("moving", "Moving drone");
      setRunning(true);
    } catch (error) {
      toast(error.message, true);
      button.disabled = false;
    }
  });

  /* ------------------------------------------------------------------ */
  /*  Log, feed and stats                                               */
  /* ------------------------------------------------------------------ */
  function appendLog(text, kind = "log") {
    const box = $("#log");
    const empty = box.querySelector(".log-empty");
    if (empty) empty.remove();
    // Plain lines get no class: the container already owns `.log`, and a child
    // with the same class would inherit its fixed height.
    const line = el("p", kind === "log" ? "" : kind, text);
    box.appendChild(line);
    const nearBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 80;
    if (nearBottom || kind !== "log") box.scrollTop = box.scrollHeight;
    while (box.childElementCount > 900) box.removeChild(box.firstChild);
  }

  function clearLog() {
    $("#log").innerHTML = "";
  }

  $("#clear-log").addEventListener("click", clearLog);

  function clearFeed() {
    const feed = $("#feed");
    feed.innerHTML = "";
    feed.appendChild(
      el("p", "empty", "Photos and species show up here as the drone discovers them.")
    );
    $("#feed-count").textContent = "0 photos";
  }

  function addFeedCard(finding) {
    const feed = $("#feed");
    const empty = feed.querySelector(".empty");
    if (empty) empty.remove();

    const card = el("div", "feed-card");

    if (finding.filename) {
      const image = document.createElement("img");
      image.alt = finding.species || "photo";
      image.loading = "lazy";
      image.src = `/api/photo?name=${encodeURIComponent(finding.filename)}`;
      image.addEventListener("error", () => {
        image.style.visibility = "hidden";
      });
      card.appendChild(image);
    } else {
      card.appendChild(el("div", "thumb-placeholder"));
    }

    const body = el("div", "body");
    body.appendChild(el("span", `chip ${finding.category || "none"}`, categoryLabel(finding.category)));
    body.appendChild(el("span", "species", finding.species || "Not identified"));
    body.appendChild(el("span", "desc", finding.description || ""));
    const meta = el("div", "meta");
    meta.appendChild(el("span", "", finding.waypoint || ""));
    meta.appendChild(el("span", "", formatCoords(finding.latitude, finding.longitude)));
    body.appendChild(meta);

    if (finding.photo_url) {
      const link = el("a", "", "cloud photo ↗");
      link.href = finding.photo_url;
      link.target = "_blank";
      link.rel = "noopener";
      meta.appendChild(link);
    }
    card.appendChild(body);
    feed.appendChild(card);
    feed.scrollTop = feed.scrollHeight;
    const count = feed.querySelectorAll(".feed-card").length;
    $("#feed-count").textContent = `${count} photo${count === 1 ? "" : "s"}`;
  }

  function updateWaypointStats(event) {
    state.currentIndex = event.index || null;
    if (event.state === "arrived") state.completedUpTo = event.index;
    $("#stat-waypoint").textContent = `${event.index || "–"}/${event.total || "–"}`;
    $("#stat-waypoint-name").textContent = event.name || "\u00a0";
    renderRoute();
    drawRoute();
  }

  function updatePosition(event) {
    if (event.relative_altitude_m !== null && event.relative_altitude_m !== undefined) {
      $("#stat-altitude").textContent = `${Number(event.relative_altitude_m).toFixed(1)} m`;
    }
    if (event.remaining_m !== null && event.remaining_m !== undefined) {
      $("#stat-distance").textContent = `${Math.round(event.remaining_m)} m`;
      $("#stat-target").textContent = event.target || "\u00a0";
    }
    if (event.latitude !== null && event.latitude !== undefined) {
      $("#stat-coords").textContent = formatCoords(event.latitude, event.longitude);
    }
    updateDrone(event);
  }

  /* ------------------------------------------------------------------ */
  /*  Setup checks                                                      */
  /* ------------------------------------------------------------------ */
  function addCheckRow(check) {
    const box = $("#checks");
    const empty = box.querySelector(".empty");
    if (empty) empty.remove();
    const row = el("div", "check-row");
    row.dataset.name = check.name;
    row.appendChild(el("span", `check-status ${check.ok ? "pass" : "fail"}`, check.ok ? "PASS" : "FAIL"));
    row.appendChild(el("span", "check-name", check.name));
    row.appendChild(el("span", "check-detail", check.detail || ""));
    box.appendChild(row);
  }

  function clearChecks() {
    const box = $("#checks");
    box.innerHTML = "";
    box.appendChild(el("p", "empty", "No test run yet."));
  }

  $("#run-checks").addEventListener("click", async (event) => {
    const button = event.currentTarget;
    button.disabled = true;
    try {
      clearChecks();
      const result = await api("/api/checks", {
        method: "POST",
        body: JSON.stringify({
          mode: currentMode(),
          connection: $("#connection").value.trim(),
          dry_run: $("#dry-run").checked,
          sim_only: $("#sim-only").checked,
        }),
      });
      if (!result.ok) throw new Error("Could not start the checks.");
      pillForStatus("checking", "Testing setup");
    } catch (error) {
      button.disabled = false;
      toast(error.message, true);
    }
  });

  /* ------------------------------------------------------------------ */
  /*  Sightings gallery                                                 */
  /* ------------------------------------------------------------------ */
  async function loadSightings() {
    const gallery = $("#gallery");
    gallery.innerHTML = "";
    gallery.appendChild(el("p", "empty", "Loading…"));
    try {
      const data = await api("/api/sightings?limit=60");
      state.sightingsLoaded = true;
      gallery.innerHTML = "";
      if (!data.rows.length) {
        gallery.appendChild(
          el(
            "p",
            "empty",
            "No sightings yet. Fly a mission with a real photo in sample_photos/ and the rows will appear here."
          )
        );
        $("#sightings-count").textContent = "0";
        return;
      }
      data.rows.forEach((row) => gallery.appendChild(galleryCard(row)));
      $("#sightings-count").textContent = String(data.rows.length);
      $("#open-supabase").href = data.dashboard;
    } catch (error) {
      gallery.innerHTML = "";
      const box = el("div", "callout", `Could not read sightings: ${error.message}`);
      gallery.appendChild(box);
    }
  }

  function galleryCard(row) {
    const card = el("div", "gallery-card");
    if (row.photo_url) {
      const image = document.createElement("img");
      image.className = "thumb";
      image.alt = row.species_name || "sighting photo";
      image.loading = "lazy";
      image.src = row.photo_url;
      const link = document.createElement("a");
      link.href = row.photo_url;
      link.target = "_blank";
      link.rel = "noopener";
      link.appendChild(image);
      card.appendChild(link);
    }
    const body = el("div", "body");
    body.appendChild(el("span", `chip ${row.category || "none"}`, categoryLabel(row.category)));
    body.appendChild(el("span", "species", row.species_name || "Not identified"));
    if (row.description) body.appendChild(el("span", "desc", row.description));

    const meta = el("div", "meta");
    const coords = formatCoords(row.latitude, row.longitude);
    if (row.latitude !== null && row.latitude !== undefined) {
      const link = el("a", "", coords);
      link.href = `https://www.openstreetmap.org/?mlat=${row.latitude}&mlon=${row.longitude}#map=18/${row.latitude}/${row.longitude}`;
      link.target = "_blank";
      link.rel = "noopener";
      meta.appendChild(link);
    } else {
      meta.appendChild(el("span", "", coords));
    }
    meta.appendChild(el("span", "", row.waypoint_name || ""));
    body.appendChild(meta);

    if (row.captured_at) {
      const when = new Date(row.captured_at);
      body.appendChild(el("span", "muted", when.toLocaleString()));
    }
    card.appendChild(body);
    return card;
  }

  $("#refresh-sightings").addEventListener("click", loadSightings);

  /* ------------------------------------------------------------------ */
  /*  Live events (Server-Sent Events)                                  */
  /* ------------------------------------------------------------------ */
  function handleEvent(event) {
    switch (event.kind) {
      case "hello":
        restore(event);
        break;
      case "log":
        appendLog(event.text || "");
        break;
      case "section":
        appendLog(event.text || "", "section");
        break;
      case "step":
        appendLog(`>> ${event.text || ""}`, "step");
        break;
      case "warn":
        appendLog(event.text || "", "warn");
        if ((event.text || "").startsWith("Stop requested")) {
          setPill("warn", "Stopping…");
        }
        break;
      case "error":
        appendLog(event.text || "Something went wrong.", "error");
        toast(event.text || "Something went wrong.", true);
        break;
      case "status":
        pillForStatus(event.state, event.message);
        if (
          ["connecting", "taking off", "flying", "landing", "moving"].includes(event.state)
        ) {
          setRunning(true);
        }
        $("#stat-status-sub").textContent = event.message || event.state || "waiting";
        if (event.state === "landing") $("#stat-status-sub").textContent = "landing";
        break;
      case "waypoint":
        updateWaypointStats(event);
        break;
      case "position":
        updatePosition(event);
        break;
      case "sighting":
        addFeedCard(event);
        break;
      case "photo":
        if (event.filename) appendLog(`photo saved: ${event.filename}`);
        break;
      case "summary":
        state.completedUpTo = 0;
        if (event.cancelled) appendLog("Mission stopped by you.", "warn");
        (event.failures || []).forEach((failure) => appendLog(`step failed: ${failure}`, "warn"));
        break;
      case "check":
        addCheckRow(event);
        break;
      case "checks_done":
        $("#run-checks").disabled = false;
        pillForStatus("idle", event.everything_ok ? "Everything is ready" : "Some checks need attention");
        appendLog(
          event.everything_ok
            ? "Setup test finished: everything is ready."
            : "Setup test finished: see the red rows in the Setup tab.",
          event.everything_ok ? "section" : "warn"
        );
        break;
      case "finished":
        setRunning(false);
        $("#run-checks").disabled = false;
        if (!state.running) $("#stat-status-sub").textContent = "idle";
        loadSightings();
        break;
      default:
        break;
    }
  }

  function restore(event) {
    const snapshot = event.state || {};
    setRunning(Boolean(snapshot.running));
    if (snapshot.mode) setMode(snapshot.mode);
    if (snapshot.running && snapshot.sim_only !== undefined) {
      $("#sim-only").checked = Boolean(snapshot.sim_only);
      syncSimOnly();
    }
    pillForStatus(snapshot.status, snapshot.message);
    $("#stat-status-sub").textContent = snapshot.running
      ? snapshot.status || "running"
      : snapshot.status === "finished"
        ? "idle"
        : "waiting";

    clearLog();
    clearFeed();
    clearChecks();
    (event.events || []).forEach((item) => {
      if (["log", "section", "step", "warn", "error"].includes(item.kind)) {
        handleEvent(item);
      }
    });
    if (!$("#log").childElementCount) {
      appendLog("Ready. Press Start mission to fly the route.", "log");
    }
    (snapshot.findings || []).forEach(addFeedCard);
    (snapshot.checks || []).forEach(addCheckRow);
    if (snapshot.checks && snapshot.checks.length) $("#run-checks").disabled = false;

    if (snapshot.position) updatePosition(snapshot.position);
    if (snapshot.index) {
      $("#stat-waypoint").textContent = `${snapshot.index}/${snapshot.total || "–"}`;
      $("#stat-waypoint-name").textContent = snapshot.waypoint || "\u00a0";
    }
    if (!snapshot.running) setRunning(false);
  }

  function connectEvents() {
    const source = new EventSource("/api/events");
    source.onopen = () => {
      state.connected = true;
      if (!state.running) pillForStatus("idle", "Ready");
    };
    source.onmessage = (message) => {
      let event;
      try {
        event = JSON.parse(message.data);
      } catch (error) {
        return;
      }
      handleEvent(event);
    };
    source.onerror = () => {
      state.connected = false;
      if (!state.running) setPill("warn", "Reconnecting…");
    };
  }

  /* ------------------------------------------------------------------ */
  /*  Boot                                                              */
  /* ------------------------------------------------------------------ */
  async function boot() {
    initMap();
    await loadSettings();
    connectEvents();
    loadSightings();
  }

  boot();
})();
