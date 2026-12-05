/* =====================================================================
   Phone lens - Teachable Machine on the phone
   =====================================================================
   The team trains an image model in the browser at teachablemachine.
   withgoogle.com; this page runs that model here, on the phone, with
   TensorFlow.js. So there is no API key, no daily limit and no wait: the
   frame never leaves the phone unless you press "Save to survey".

   Two ways to get a picture, because the browser decides, not us:

     live   navigator.mediaDevices exists only on a secure page: localhost, or
            https. This computer counts as secure on 127.0.0.1, and --https
            gives the phone a real https page too - after the certificate it
            prints is installed on the phone, once.
     tap    on plain http the button opens the phone's camera app; the photo
            comes back as a file, gets shown, and is recognised the same way.

   The label shown is always the model's own. The browser does not guess.
   ===================================================================== */
(() => {
  "use strict";

  const $ = (selector) => document.querySelector(selector);

  const SCAN_INTERVAL_MS = 250; // how often the live camera is looked at
  const SMOOTHING = 0.55; // how much of the previous scores to keep
  const SURE_ENOUGH = 0.55; // below this the page says "not sure" out loud
  const CONFIDENCE_FLOOR = 0.35; // a frame weaker than this does not vote
  const VOTE_WINDOW = 5; // frames remembered: about a second at four a second
  const VOTE_NEEDED = 3; // frames that must agree before the name changes
  const MAX_EDGE = 1024; // pixels, long side - keeps a saved frame ~150 KB
  const QUALITY = 0.82;
  const SNAPSHOT_HOLD_MS = 1600;
  const CAMERA_KEY = "drone-camera"; // remembers which camera you chose

  // Mirrors the server's category_for_label(), only for the coloured tag.
  const PLANT_WORDS = [
    "dandelion", "daisy", "sunflower", "rose", "maple", "tree", "flower",
    "plant", "grass", "fern", "moss", "lichen", "leaf", "leaves", "clover", "oak",
    "fir", "pine", "cedar", "spruce", "hemlock", "alder", "birch", "willow",
    "conifer", "evergreen",
  ];
  const EMPTY_WORDS = ["other", "nothing", "none", "background", "unknown", "not a"];

  const state = {
    info: null,
    models: [],
    stream: null,
    live: false,
    paused: false,
    loading: false,
    scores: null,
    votes: [], // the last few frames' winners, for the majority vote
    label: null, // the name on screen, which only changes on a majority
    timer: null,
    holdTimer: null,
    lastFrame: null,
    last: null,
    frameBusy: false,
    wakeLock: null,
    deviceId: null,
    switching: false,
  };

  const el = {
    chip: $("#chip"),
    chipText: $("#chip-text"),
    stage: $("#stage"),
    video: $("#cam"),
    snap: $("#snap"),
    stageMsg: $("#stage-msg"),
    tap: $("#tap"),
    file: $("#file"),
    camera: $("#camera"),
    cameraRow: $("#camera-row"),
    answer: $("#answer"),
    answerEmpty: $("#answer-empty"),
    answerBody: $("#answer-body"),
    species: $("#answer-species"),
    category: $("#answer-category"),
    modelLine: $("#answer-model"),
    meter: $("#meter"),
    fill: $("#answer-fill"),
    desc: $("#answer-desc"),
    others: $("#others"),
    snapButton: $("#snap-button"),
    snapText: $("#snap-text"),
    pauseButton: $("#pause-button"),
    hint: $("#hint"),
    quota: $("#quota"),
    setup: $("#setup"),
    modelUrl: $("#model-url"),
    modelSave: $("#model-save"),
    setupNote: $("#setup-note"),
    secure: $("#secure-hint"),
    trustLink: $("#trust-link"),
    secureLink: $("#secure-link"),
  };

  /* ------------------------------------------------------------------ */
  /*  Small helpers                                                     */
  /* ------------------------------------------------------------------ */
  function chip(kind, text) {
    el.chip.className = `chip ${kind}`;
    el.chipText.textContent = text;
  }

  function hint(text, warn = false) {
    el.hint.innerHTML = text || "&nbsp;";
    el.hint.classList.toggle("warn", Boolean(warn));
  }

  function answerBox(kind, message) {
    el.answerBody.classList.add("hidden");
    el.others.hidden = true;
    el.answerEmpty.classList.remove("hidden");
    el.answerEmpty.textContent = message;
    el.answer.className = `answer ${kind}`;
  }

  function readable(message) {
    return String(message).split("\n")[0];
  }

  function categoryOf(label) {
    const text = String(label || "").toLowerCase();
    if (!text || EMPTY_WORDS.some((word) => text.includes(word))) return "none";
    return PLANT_WORDS.some((word) => text.includes(word)) ? "plant" : "animal";
  }

  async function postJson(path, body) {
    const response = await fetch(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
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

  /* ------------------------------------------------------------------ */
  /*  Camera                                                            */
  /* ------------------------------------------------------------------ */
  function explainCameraError(error) {
    const name = error && error.name ? error.name : "";
    if (name === "NotAllowedError" || name === "SecurityError") {
      return "The browser refused the camera. Allow camera access for this page, then reload.";
    }
    if (name === "NotFoundError" || name === "OverconstrainedError") {
      return "No camera found on this device.";
    }
    if (name === "NotReadableError") {
      return "Another app is using the camera. Close it and reload.";
    }
    return `The camera could not start (${name || "unknown"}).`;
  }

  function useTapMode(reason) {
    state.live = false;
    state.switching = false; // never leave the auto-restart suppressed
    // There is no live picture to choose from, so the picker would be a lie.
    if (el.cameraRow) el.cameraRow.classList.add("hidden");
    el.stageMsg.textContent = reason || "";
    el.tap.hidden = false;
    el.video.classList.add("hidden");
    el.snapButton.disabled = !state.models.length;
    el.snapText.textContent = "Save to survey";
    chip(state.models.length ? "ready" : "error", state.models.length ? "shutter mode" : "no camera");
  }

  function rememberedCamera() {
    try {
      return window.localStorage.getItem(CAMERA_KEY) || "";
    } catch (error) {
      return ""; // private mode: simply keep the default camera
    }
  }

  function rememberCamera(deviceId) {
    try {
      if (deviceId) window.localStorage.setItem(CAMERA_KEY, deviceId);
      else window.localStorage.removeItem(CAMERA_KEY); // forget a camera that is gone
    } catch (error) {
      /* private mode - the choice just will not survive a reload */
    }
  }

  async function startCamera(deviceId) {
    if (!window.isSecureContext) {
      // Plain http: browsers withhold live video from a network address. If the
      // app was started with --https it prints an https link, which does get the
      // camera, so point at that instead of only explaining why it is missing.
      const secure = state.info && state.info.https_url;
      useTapMode(
        secure
          ? "Live video needs the secure page. Install the certificate once (link " +
            "above), then open the secure page - the camera starts there."
          : "Tap the button below to take the photo - the browser withholds live " +
            "video on an http page, so this opens your camera app instead."
      );
      hint(
        secure
          ? "On this http page you can take one photo at a time."
          : "One photo at a time here — the answer appears under the picture."
      );
      return;
    }
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      useTapMode("This browser has no camera support. The button below still works.");
      return;
    }
    const wanted = deviceId || rememberedCamera();
    try {
      state.stream = await navigator.mediaDevices.getUserMedia({
        video: wanted
          ? { deviceId: { exact: wanted }, width: { ideal: 1280 } }
          : { facingMode: { ideal: "environment" }, width: { ideal: 1280 } },
        audio: false,
      });
    } catch (error) {
      // A remembered camera that is no longer there (unplugged, or the browser
      // renamed it after a restart) must not leave the page with no picture.
      if (wanted) {
        rememberCamera("");
        return startCamera("");
      }
      useTapMode(explainCameraError(error));
      return;
    }
    // If the phone takes the camera away (a call, the lock screen), start again
    // by itself instead of leaving a still picture on screen.
    const [track] = state.stream.getVideoTracks ? state.stream.getVideoTracks() : [];
    if (track) {
      const settings = track.getSettings ? track.getSettings() : {};
      state.deviceId = settings.deviceId || wanted || state.deviceId;
      track.addEventListener("ended", () => {
        state.live = false;
        if (!state.paused && !state.switching) {
          setTimeout(() => startCamera(state.deviceId), 600);
        }
      });
    }

    el.video.srcObject = state.stream;
    try {
      await el.video.play();
    } catch (error) {
      /* muted + autoplay, so this should not happen; the stream is still live */
    }
    state.live = true;
    state.switching = false;
    el.video.classList.remove("hidden");
    el.tap.hidden = true;
    el.stageMsg.textContent = "";
    chip(state.models.length ? "live" : "error", state.models.length ? "watching" : "no model yet");
    keepAwake();
    await listCameras(state.deviceId);
    startLoop();
  }

  async function keepAwake() {
    try {
      if (navigator.wakeLock && navigator.wakeLock.request) {
        state.wakeLock = await navigator.wakeLock.request("screen");
        state.wakeLock.addEventListener("release", () => {
          state.wakeLock = null;
        });
      }
    } catch (error) {
      /* unsupported, or the battery is nearly flat - not important */
    }
  }

  function stopCamera() {
    // Stopping on purpose must not look like the phone dropped the stream, or
    // the "restart when the track ends" handler would fight the switcher.
    state.switching = true;
    if (state.stream) {
      state.stream.getTracks().forEach((track) => track.stop());
      state.stream = null;
    }
    state.live = false;
  }

  /* ---------------------------------------------------------------- */
  /*  Which camera: phones often have two or three.                   */
  /* ---------------------------------------------------------------- */
  async function listCameras(active) {
    if (!navigator.mediaDevices || !navigator.mediaDevices.enumerateDevices) return;
    let inputs = [];
    try {
      const devices = await navigator.mediaDevices.enumerateDevices();
      inputs = devices.filter((device) => device.kind === "videoinput");
    } catch (error) {
      return; // listing is a nicety; the running camera still works
    }

    // One camera means nothing to choose, so the row stays out of the way.
    if (inputs.length < 2) {
      el.cameraRow.classList.add("hidden");
      el.camera.innerHTML = "";
      return;
    }

    const chosen = active || state.deviceId || inputs[0].deviceId;
    el.camera.innerHTML = inputs
      .map((device, index) => {
        const label = device.label || `Camera ${index + 1}`;
        const selected = device.deviceId === chosen ? " selected" : "";
        return `<option value="${escapeHtml(device.deviceId)}"${selected}>${escapeHtml(
          label
        )}</option>`;
      })
      .join("");
    el.cameraRow.classList.remove("hidden");
  }

  async function switchCamera(deviceId) {
    if (!deviceId || deviceId === state.deviceId) return;
    rememberCamera(deviceId);
    state.deviceId = deviceId;
    state.scores = null; // scores from the old camera do not belong to this one
    state.votes = [];
    state.label = null;
    chip("busy", "switching camera");
    stopCamera();
    await startCamera(deviceId);
    state.switching = false;
  }

  el.camera.addEventListener("change", () => switchCamera(el.camera.value));

  /* ------------------------------------------------------------------ */
  /*  Loading the model                                                 */
  /* ------------------------------------------------------------------ */
  /* ---------------------------------------------------------------- */
  /*  The secure page, when the app was started with --https            */
  /* ---------------------------------------------------------------- */
  function showSecureLinks(info) {
    if (info.trust_url) {
      el.trustLink.href = info.trust_url;
      el.trustLink.hidden = false;
    }
    if (info.https_url) {
      el.secureLink.href = info.https_url;
      el.secureLink.hidden = false;
    }
    // On https everything already works, so the box would only be noise.
    // The element carries both a class and the attribute, so take both off.
    if (!window.isSecureContext) {
      el.secure.classList.remove("hidden");
      el.secure.hidden = false;
    }
  }

  function listModels(info) {
    // /api/lens/info lists every model the lens runs; an older answer carried one.
    if (info && Array.isArray(info.models) && info.models.length) return info.models;
    if (info && info.model_url) return [{ model_url: info.model_url, labels: info.labels || [] }];
    return [];
  }

  async function predictAll(input) {
    // Both models look at the same picture; the answer is the class either of
    // them is most sure about, so one model cannot veto the other.
    const best = new Map();
    for (const model of state.models) {
      const predictions = await model.predict(input);
      for (const entry of predictions) {
        const before = best.get(entry.className);
        if (before === undefined || entry.probability > before) {
          best.set(entry.className, entry.probability);
        }
      }
    }
    return [...best].map(([className, probability]) => ({ className, probability }));
  }

  async function loadModel() {
    if (state.loading) return;
    const wanted = listModels(state.info);
    if (!wanted.length) {
      showSetup("Paste the link to your model to start recognising.");
      return;
    }
    if (typeof tmImage === "undefined" || typeof tf === "undefined") {
      chip("error", "recogniser missing");
      answerBox(
        "error",
        "The recognition library did not load. Reinstall the app, or check that webui/vendor is there."
      );
      return;
    }

    state.loading = true;
    chip("busy", "loading model");
    el.stageMsg.textContent =
      wanted.length > 1 ? "Loading your models…" : "Loading your model…";
    try {
      // tmImage.load wants the two files, not the folder. Every model on the
      // list is loaded, so all of them answer each picture.
      state.models = [];
      for (const one of wanted) {
        // The server hands out its own copy of the model files, so the phone
        // needs no internet; an older answer still has a Google model_url.
        const base = one.load_url || one.model_url;
        state.models.push(await tmImage.load(`${base}model.json`, `${base}metadata.json`));
      }
    } catch (error) {
      state.loading = false;
      state.models = [];
      chip("error", "model failed");
      el.stageMsg.textContent = "";
      answerBox(
        "error",
        `The model could not be loaded: ${readable(error && error.message ? error.message : error)}. ` +
          "Check the link in .env (TM_MODEL_URL) or paste it again below."
      );
      showSetup("That link did not load. Paste it again, or train and export a new model.");
      return;
    }
    state.loading = false;
    state.scores = null;
    state.votes = []; // a new model has new classes: forget the old vote
    state.label = null;
    setPaused(false);
    // Only clear the line under the camera when there really is a live picture;
    // otherwise it was telling the person why they have to tap instead.
    if (state.live) el.stageMsg.textContent = "";
    el.snapButton.disabled = false;
    chip(state.live ? "live" : "ready", state.live ? "watching" : "photo mode");
    const count = state.info.labels ? state.info.labels.length : "?";
    const from = state.models.length > 1 ? ` from ${state.models.length} models` : "";
    el.quota.textContent = `${count} classes${from} · runs on this phone`;
    hint(
      "Point the camera at a plant or animal. The name under it updates by itself."
    );
    startLoop();
  }

  function showSetup(message) {
    el.setup.hidden = false;
    el.setupNote.textContent = message || "";
    if (state.info && state.info.model_url) el.modelUrl.value = state.info.model_url;
    el.snapButton.disabled = true;
  }

  /* ------------------------------------------------------------------ */
  /*  Looking continuously                                              */
  /* ------------------------------------------------------------------ */
  function startLoop() {
    clearInterval(state.timer);
    state.timer = setInterval(scanOnce, SCAN_INTERVAL_MS);
  }

  function scanOnce() {
    if (state.paused || state.frameBusy || !state.models.length) return;
    if (document.hidden) return;
    if (!state.live) return;
    if (!el.video.videoWidth) return;

    state.frameBusy = true;
    Promise.resolve(predictAll(el.video))
      .then((predictions) => render(predictions))
      .catch((error) => {
        chip("error", "recognition error");
        hint(readable(error && error.message ? error.message : error), true);
      })
      .finally(() => {
        state.frameBusy = false;
      });
  }

  function smooth(predictions) {
    // A model that is 60% sure, 55%, 61% looks like a flickering screen; a
    // little memory makes the name underneath hold still.
    const next = {};
    for (const entry of predictions) {
      const before = state.scores && state.scores[entry.className];
      next[entry.className] =
        before === undefined
          ? entry.probability
          : before * SMOOTHING + entry.probability * (1 - SMOOTHING);
    }
    state.scores = next;
    return Object.entries(next)
      .map(([className, probability]) => ({ className, probability }))
      .sort((a, b) => b.probability - a.probability);
  }

  function votedLabel(current) {
    // A short majority vote: a name only replaces the one on screen after most
    // of the last few frames agreed on it, so one odd frame cannot repaint it.
    const counts = new Map();
    for (const name of state.votes) {
      if (name) counts.set(name, (counts.get(name) || 0) + 1);
    }
    let winner = null;
    let agreed = 0;
    for (const [name, count] of counts) {
      if (count > agreed) {
        winner = name;
        agreed = count;
      }
    }
    const clear = [...counts.values()].reduce((sum, count) => sum + count, 0);
    const unclear = state.votes.length - clear;
    if (unclear >= VOTE_NEEDED) return null; // nothing convincing for long enough
    if (winner === current) return current; // already showing the winner
    const currentVotes = current ? counts.get(current) || 0 : 0;
    // A change needs a real majority, not just one frame more than the name on
    // screen: two classes alternating frame by frame could otherwise still
    // repaint every frame. Leading by two frames is what makes it hold still.
    if (winner && agreed >= VOTE_NEEDED && agreed > currentVotes + 1) return winner;
    // Before a full window exists there is nothing to wait for: show the first
    // answer rather than a blank for half a second.
    if (current === null && winner && state.votes.length < VOTE_NEEDED) return winner;
    return current; // too close to call: keep the name that is already there
  }

  function render(predictions, instant = false) {
    if (!predictions || !predictions.length) return;
    const ranked = smooth(predictions);
    const top = ranked[0];
    const score = new Map(ranked.map((entry) => [entry.className, entry.probability]));
    // A class the model is barely sure about is not a sighting: it does not
    // vote, and on its own it shows "Not sure" rather than a guess.
    const candidate = top.probability >= CONFIDENCE_FLOOR ? top.className : null;

    if (instant) {
      state.votes = [];
      state.label = candidate;
    } else {
      state.votes.push(candidate);
      while (state.votes.length > VOTE_WINDOW) state.votes.shift();
      state.label = votedLabel(state.label);
    }

    const label = state.label;
    const showing = label !== null;
    const probability = showing ? score.get(label) || 0 : top.probability;
    const category = showing ? categoryOf(label) : "none";
    const sure = showing && probability >= SURE_ENOUGH;

    el.answerEmpty.classList.add("hidden");
    el.answerBody.classList.remove("hidden");
    el.species.textContent = showing ? label : "Not sure";
    el.category.textContent = showing
      ? category === "none"
        ? "not in the model"
        : category
      : "too close to call";
    el.category.className = `tag ${category === "none" ? "none" : category}`;
    el.modelLine.textContent = showing
      ? `${Math.round(probability * 100)}% sure`
      : "no clear answer";
    el.fill.style.width = `${Math.round(probability * 100)}%`;
    el.meter.className = `meter ${category === "none" ? "none" : category}`;

    if (!showing) {
      el.answer.className = "answer unsure";
      el.desc.textContent =
        top.probability < CONFIDENCE_FLOOR
          ? "Nothing is clear enough yet — move closer, fill the picture with it, and hold still."
          : "The picture keeps changing — hold still for a moment.";
    } else if (category === "none") {
      el.answer.className = "answer none";
      el.desc.textContent = "Nothing from your picture folders — this is the 'other' class.";
    } else if (sure) {
      el.answer.className = "answer done";
      el.desc.textContent = `Your model is ${Math.round(probability * 100)}% sure this is ${article(
        label
      )}.`;
    } else {
      el.answer.className = "answer unsure";
      el.desc.textContent = "Not sure yet — move closer, fill the picture with it, and hold still.";
    }

    // The runners-up, so a wrong guess is visible as a close call.
    const others = ranked
      .filter((entry) => entry.className !== label)
      .slice(0, 3)
      .filter((entry) => entry.probability >= 0.08);
    el.others.hidden = others.length === 0;
    el.others.innerHTML = others
      .map(
        (entry) =>
          `<li><span>${escapeHtml(entry.className)}</span><b>${Math.round(
            entry.probability * 100
          )}%</b></li>`
      )
      .join("");

    // Only what is on screen can be saved, so the row and the photo agree.
    state.last = showing ? { label, confidence: round2(probability) } : null;
    el.snapButton.disabled = false;
  }

  function article(label) {
    return /^[aeiou]/i.test(String(label)) ? `an ${label}` : `a ${label}`;
  }

  function round2(value) {
    return Math.round(value * 100) / 100;
  }

  function escapeHtml(text) {
    return String(text).replace(/[&<>"']/g, (character) => {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[character];
    });
  }

  /* ------------------------------------------------------------------ */
  /*  One photo, from the camera app                                    */
  /* ------------------------------------------------------------------ */
  async function shrink(source, width, height) {
    const scale = Math.min(1, MAX_EDGE / Math.max(width, height));
    const canvas = document.createElement("canvas");
    canvas.width = Math.max(1, Math.round(width * scale));
    canvas.height = Math.max(1, Math.round(height * scale));
    canvas.getContext("2d").drawImage(source, 0, 0, canvas.width, canvas.height);
    return canvas.toDataURL("image/jpeg", QUALITY);
  }

  function frameFromVideo() {
    return shrink(el.video, el.video.videoWidth, el.video.videoHeight);
  }

  function showSnapshot(dataUrl) {
    el.snap.src = dataUrl;
    el.snap.classList.remove("hidden");
    clearTimeout(state.holdTimer);
    state.holdTimer = setTimeout(() => el.snap.classList.add("hidden"), SNAPSHOT_HOLD_MS);
  }

  el.file.addEventListener("change", async () => {
    const file = el.file.files && el.file.files[0];
    el.file.value = ""; // so the same photo can be taken twice
    if (!file || !state.models.length) return;
    chip("busy", "looking");
    try {
      const bitmap = await createImageBitmap(file);
      const dataUrl = await shrink(bitmap, bitmap.width, bitmap.height);
      state.lastFrame = dataUrl; // so "Save to survey" has the photo it just read
      if (bitmap.close) bitmap.close();
      const image = new Image();
      await new Promise((resolve, reject) => {
        image.onload = resolve;
        image.onerror = reject;
        image.src = dataUrl;
      });
      const predictions = await predictAll(image);
      state.scores = null;
      render(predictions, true); // one photo, one frame: no vote to wait for
      el.snap.src = dataUrl;
      el.snap.classList.remove("hidden");
      clearTimeout(state.holdTimer);
      chip("ready", "photo");
    } catch (error) {
      chip("error", "no answer");
      hint(`That photo could not be read (${readable(error.message || error)}).`, true);
    }
  });

  el.tap.addEventListener("click", () => el.file.click());

  /* ------------------------------------------------------------------ */
  /*  Saving                                                            */
  /* ------------------------------------------------------------------ */
  function position() {
    return new Promise((resolve) => {
      if (!navigator.geolocation) return resolve(null);
      let settled = false;
      const done = (value) => {
        if (!settled) {
          settled = true;
          resolve(value);
        }
      };
      try {
        navigator.geolocation.getCurrentPosition(
          (found) =>
            done({
              latitude: found.coords.latitude,
              longitude: found.coords.longitude,
              altitude_m: found.coords.altitude,
            }),
          () => done(null),
          { enableHighAccuracy: true, timeout: 8000, maximumAge: 30000 }
        );
      } catch (error) {
        done(null);
      }
      setTimeout(() => done(null), 9000);
    });
  }

  el.snapButton.addEventListener("click", async () => {
    if (!state.last) {
      hint("Nothing recognised yet — point the camera at something first.", true);
      return;
    }
    el.snapButton.disabled = true;
    const buttonText = el.snapText.textContent;
    try {
      let frame = state.lastFrame;
      if (state.live) {
        frame = await frameFromVideo();
        showSnapshot(frame);
      }
      if (!frame) {
        hint("Take a photo first, then save it.", true);
        return;
      }
      state.lastFrame = frame;
      el.snapText.textContent = "finding your position…";
      const where = await position();
      if (!where) {
        hint(
          "This browser will not share a location on an http address, so the sighting " +
            "has nowhere to go on the map. Turn on <code>DRY_RUN=true</code> in .env to " +
            "save without one.",
          true
        );
        return;
      }
      el.snapText.textContent = "saving…";
      const result = await postJson("/api/lens/save", {
        image: frame,
        sighting: state.last,
        position: where,
      });
      el.snapText.textContent = "Saved ✓";
      if (result.queued) {
        hint(
          `Saved ${state.last.label} on this computer — it will upload by itself when ` +
            `the connection is back (${result.pending} waiting). If it keeps waiting, ` +
            "the app window says why."
        );
      } else {
        hint(
          result.dry_run
            ? `Dry run: ${result.photo_file} was kept on the computer, nothing went to Supabase.`
            : `Saved ${state.last.label} to the survey (${result.photo_file}).`
        );
      }
    } catch (error) {
      hint(readable(error.message), true);
      el.snapText.textContent = buttonText;
    } finally {
      el.snapButton.disabled = !state.models.length;
      setTimeout(() => {
        if (el.snapText.textContent === "Saved ✓") el.snapText.textContent = "Save to survey";
      }, 2500);
    }
  });

  /* ------------------------------------------------------------------ */
  /*  Pause                                                             */
  /* ------------------------------------------------------------------ */
  function setPaused(paused) {
    state.paused = paused;
    el.pauseButton.textContent = paused ? "Resume" : "Pause";
    el.pauseButton.setAttribute("aria-pressed", String(paused));
    el.pauseButton.classList.toggle("on", paused);
    if (!state.live) return; // the chip already explains why there is no camera
    chip(paused ? "ready" : "live", paused ? "paused" : "watching");
    hint(
      paused
        ? "Paused. The video keeps running; the name stays where it was."
        : "Looking again…"
    );
  }

  el.pauseButton.addEventListener("click", () => setPaused(!state.paused));

  /* ------------------------------------------------------------------ */
  /*  Model setup                                                       */
  /* ------------------------------------------------------------------ */
  el.modelSave.addEventListener("click", async () => {
    const url = el.modelUrl.value.trim();
    if (!url) {
      el.setupNote.textContent = "Paste the link first.";
      return;
    }
    el.modelSave.disabled = true;
    el.setupNote.textContent = "Checking the model with Google…";
    try {
      const result = await postJson("/api/lens/model", { url });
      el.setupNote.textContent = `Found it: ${result.class_count} classes (${result.labels
        .slice(0, 4)
        .join(", ")}${result.labels.length > 4 ? ", …" : ""}).`;
      state.info = {
        ...state.info,
        model_url: result.model_url,
        models: result.models || [],
        labels: result.labels,
      };
      el.setup.hidden = true;
      await loadModel();
    } catch (error) {
      el.setupNote.textContent = readable(error.message);
    } finally {
      el.modelSave.disabled = false;
    }
  });

  /* ------------------------------------------------------------------ */
  /*  Boot                                                              */
  /* ------------------------------------------------------------------ */
  async function boot() {
    let info = {};
    try {
      const response = await fetch("/api/lens/info");
      info = await response.json();
    } catch (error) {
      answerBox("error", "The app is not answering. Is the black window still running?");
      chip("error", "offline");
      return;
    }
    state.info = info;
    showSecureLinks(info);

    if (!info.ready) {
      chip("error", "no model");
      el.quota.textContent = "no model yet";
      answerBox("error", info.error || "No Teachable Machine model yet.");
      showSetup(info.error || "Paste the link to your model.");
    }

    // The camera and the model are independent: a slow camera, or a permission
    // prompt nobody has answered yet, must not hold up the recogniser.
    const camera = startCamera(rememberedCamera());
    if (info.ready) {
      await loadModel();
    }
    await camera;
    if (!info.ready && !state.live) {
      hint(
        info.https_url
          ? "Install the certificate once (link above): the secure page gives live video."
          : "The button below opens your phone's camera app — the answer works the same."
      );
    }
  }

  document.addEventListener("visibilitychange", () => {
    if (document.hidden) return;
    if (state.live) {
      keepAwake();
      Promise.resolve(el.video.play()).catch(() => {});
      startLoop();
    } else if (state.models.length && !state.paused) {
      // The phone slept and dropped the stream: pick the same camera back up.
      startCamera(state.deviceId);
    }
  });

  window.addEventListener("pagehide", stopCamera);

  boot();
})();
