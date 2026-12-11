// Small progressive enhancements; the portal works without JS.
document.addEventListener("click", (e) => {
  const add = e.target.closest("[data-add-line]");
  if (add) {
    e.preventDefault();
    const tbody = document.getElementById(add.dataset.addLine);
    const row = tbody.querySelector("tr").cloneNode(true);
    row.querySelectorAll("input").forEach((i) => (i.value = ""));
    tbody.appendChild(row);
    recalc(tbody);
  }
  const del = e.target.closest("[data-del-line]");
  if (del) {
    e.preventDefault();
    const tbody = del.closest("tbody");
    if (tbody.rows.length > 1) del.closest("tr").remove();
    else del.closest("tr").querySelectorAll("input").forEach((i) => (i.value = ""));
    recalc(tbody);
  }
});

document.addEventListener("input", (e) => {
  const tbody = e.target.closest("tbody[data-quote]");
  if (tbody) recalc(tbody);
});

function recalc(tbody) {
  let total = 0;
  tbody.querySelectorAll("input[name=line_amount]").forEach((i) => (total += parseFloat(i.value) || 0));
  const out = document.getElementById(tbody.id + "-total");
  if (out) out.textContent = total.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

document.addEventListener("submit", (e) => {
  const msg = e.target.dataset.confirm;
  if (msg && !confirm(msg)) {
    e.preventDefault();
    return;
  }
  const utcField = e.target.querySelector('input[name="appointment_at_utc"]');
  const localField = e.target.querySelector('input[name="appointment_at"]');
  if (utcField && localField && localField.value) {
    const dt = new Date(localField.value);
    if (!Number.isNaN(dt.getTime())) {
      utcField.value = dt.toISOString();
    }
  }
});

// Dropdowns that save as soon as they change (kept out of inline handlers so the CSP can forbid inline script).
document.addEventListener("change", (e) => {
  if (e.target.matches("select[data-autosubmit]")) e.target.form.submit();
});

// Real-time staff SSE notifications & live patient message indicator
(function initStaffRealtime() {
  const bell = document.querySelector(".topbar .bell");
  if (!bell || typeof EventSource === "undefined") return;

  function bumpBadge(selector, parentEl, cls) {
    let el = document.querySelector(selector);
    if (el) {
      el.textContent = String((parseInt(el.textContent || "0", 10) || 0) + 1);
    } else if (parentEl) {
      el = document.createElement("span");
      el.className = cls;
      el.textContent = "1";
      parentEl.appendChild(el);
    }
  }

  function showLiveToast(text, href) {
    let box = document.getElementById("wcg-live-toast");
    if (!box) {
      box = document.createElement("div");
      box.id = "wcg-live-toast";
      box.style.cssText =
        "position:fixed;bottom:20px;right:20px;z-index:9999;max-width:360px;background:#0f2744;color:#fff;" +
        "padding:12px 16px;border-radius:10px;box-shadow:0 8px 24px rgba(15,39,68,0.25);font-size:13px;" +
        "display:flex;align-items:center;gap:12px;";
      document.body.appendChild(box);
    }
    box.textContent = "";
    const span = document.createElement("span");
    span.textContent = text;
    box.appendChild(span);
    if (href) {
      const a = document.createElement("a");
      a.href = href;
      a.textContent = "View";
      a.style.cssText = "color:#6ee7d8;font-weight:700;text-decoration:underline;white-space:nowrap;";
      box.appendChild(a);
    }
    clearTimeout(box._timer);
    box._timer = setTimeout(() => {
      if (box.parentNode) box.remove();
    }, 8000);
  }

  const es = new EventSource("/api/staff/events");
  es.onmessage = (e) => {
    let evt;
    try {
      evt = JSON.parse(e.data);
    } catch {
      return;
    }
    if (!evt || evt.type === "connected") return;

    if (evt.type === "staff_notification") {
      bumpBadge(".topbar .bell .dot", bell, "dot");
      const navNotif = document.querySelector('a.nav-item[href="/notifications"]');
      bumpBadge('a.nav-item[href="/notifications"] .badge', navNotif, "badge b-red");
      if (evt.text) showLiveToast(evt.text, evt.link || "/notifications");
    }

    if (evt.type === "patient_presence" && evt.patient_id) {
      const badge = document.getElementById("wcg-patient-presence");
      if (badge && String(badge.dataset.patientId) === String(evt.patient_id)) {
        badge.dataset.online = evt.online ? "1" : "0";
        badge.className = evt.online ? "badge b-green" : "badge";
        badge.textContent = evt.online ? "● Patient online in portal" : "○ Patient offline";
      }
    }

    if (evt.type === "message_created" && evt.case_pk) {
      const onThisCase = window.location.pathname === `/cases/${evt.case_pk}`;
      if (onThisCase) {
        const list = document.getElementById("wcg-comms-list");
        if (list) {
          const empty = list.querySelector(".empty");
          if (empty) empty.remove();
          const li = document.createElement("li");
          li.style.background = "#eff6ff";
          li.style.borderRadius = "6px";
          li.style.padding = "6px 8px";
          const dirBadge = document.createElement("span");
          dirBadge.className = "badge";
          const ch = evt.channel || "portal";
          dirBadge.textContent = `${ch} ${evt.direction === "out" ? "→ patient" : "← patient"}`;
          li.appendChild(dirBadge);
          li.appendChild(document.createTextNode(" "));
          const subj = document.createElement("b");
          subj.textContent = evt.subject || (evt.direction === "in" ? "Message from patient" : "Contact logged");
          li.appendChild(subj);
          li.appendChild(document.createTextNode(" · "));
          const meta = document.createElement("span");
          meta.className = "muted";
          const who = evt.sender_name || (evt.direction === "in" ? "patient portal" : "Staff");
          meta.textContent = `${evt.created_at || "just now"} ${who}`;
          li.appendChild(meta);
          if (evt.visible_to_patient) {
            li.appendChild(document.createTextNode(" "));
            const portalBadge = document.createElement("span");
            portalBadge.className = "badge b-blue";
            portalBadge.textContent = "in patient portal";
            li.appendChild(portalBadge);
          }
          if (evt.body) {
            const bodyDiv = document.createElement("div");
            bodyDiv.className = "muted";
            bodyDiv.textContent = evt.body;
            li.appendChild(bodyDiv);
          }
          list.prepend(li);
          setTimeout(() => {
            li.style.background = "";
            li.style.padding = "";
          }, 4000);
        }
        if (evt.direction === "in") {
          showLiveToast(`New message from ${evt.sender_name || "patient"}`, `#comms`);
        }
      }
    }
  };
})();

// Coordinator LiveKit Audio / Video Call Room (CSP-safe, zero inline JS)
(function initStaffCalls() {
  let activeRoom = null;
  let activeCallId = null;

  // Clean up an active/ringing call if the coordinator closes or reloads the tab mid-call
  window.addEventListener("beforeunload", () => {
    if (!activeCallId) return;
    const cid = activeCallId;
    activeCallId = null;
    fetch(`/api/staff/calls/${cid}/end`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ status: "completed", outcome_notes: "", internal_notes: "" }),
      keepalive: true,
    }).catch(() => {});
  });

  function startRingbackTone() {
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (!AudioCtx) return () => {};
    let ctx;
    try {
      ctx = new AudioCtx();
    } catch {
      return () => {};
    }
    let stopped = false;

    function playPulse() {
      if (stopped || !ctx) return;
      try {
        if (ctx.state === "suspended") ctx.resume().catch(() => {});
        const now = ctx.currentTime;
        const gain = ctx.createGain();
        gain.gain.setValueAtTime(0.0001, now);
        gain.gain.exponentialRampToValueAtTime(0.05, now + 0.05);
        gain.gain.setValueAtTime(0.05, now + 0.9);
        gain.gain.exponentialRampToValueAtTime(0.0001, now + 1.0);
        gain.connect(ctx.destination);

        [440, 480].forEach((freq) => {
          const osc = ctx.createOscillator();
          osc.type = "sine";
          osc.frequency.setValueAtTime(freq, now);
          osc.connect(gain);
          osc.start(now);
          osc.stop(now + 1.02);
        });
      } catch {
        // Ignore audio playback errors
      }
    }

    playPulse();
    const timer = setInterval(playPulse, 3000);
    return () => {
      stopped = true;
      clearInterval(timer);
      if (ctx) {
        ctx.close().catch(() => {});
        ctx = null;
      }
    };
  }

  function buildOverlay(caseRef, patientName, mode) {
    const root = document.createElement("div");
    root.id = "wcg-staff-call-overlay";
    root.style.cssText =
      "position:fixed;inset:0;z-index:10000;background:#091829;color:#fff;display:flex;flex-direction:column;font-family:system-ui,sans-serif;";

    const top = document.createElement("div");
    top.style.cssText =
      "padding:14px 20px;display:flex;justify-content:space-between;align-items:center;border-bottom:1px solid rgba(255,255,255,0.12);";
    const title = document.createElement("div");
    title.innerHTML = "";
    const strong = document.createElement("strong");
    strong.textContent = `${mode === "video" ? "Video" : "Audio"} Call · ${patientName} (${caseRef})`;
    const statusEl = document.createElement("div");
    statusEl.id = "wcg-call-status";
    statusEl.style.cssText = "font-size:12px;color:#8fdad2;margin-top:2px;";
    statusEl.textContent = "Ringing patient in portal...";
    title.appendChild(strong);
    title.appendChild(statusEl);
    top.appendChild(title);

    const badge = document.createElement("span");
    badge.style.cssText = "font-size:12px;background:rgba(255,255,255,0.1);padding:4px 10px;border-radius:999px;";
    badge.textContent = "Encrypted · Recording Off";
    top.appendChild(badge);

    const stage = document.createElement("div");
    stage.style.cssText = "flex:1;position:relative;display:flex;align-items:center;justify-content:center;overflow:hidden;";
    const remoteVid = document.createElement("div");
    remoteVid.id = "wcg-remote-video";
    remoteVid.style.cssText = "width:100%;height:100%;display:none;";
    const remoteAud = document.createElement("div");
    remoteAud.id = "wcg-remote-audio";
    remoteAud.style.display = "none";
    const placeholder = document.createElement("div");
    placeholder.id = "wcg-remote-placeholder";
    placeholder.style.cssText = "text-align:center;color:#c2d4e6;font-size:16px;";
    placeholder.textContent = `Waiting for ${patientName} to answer...`;
    const localVid = document.createElement("div");
    localVid.id = "wcg-local-video";
    localVid.style.cssText =
      "position:absolute;bottom:18px;right:18px;width:180px;height:120px;border-radius:10px;overflow:hidden;background:#132c47;border:2px solid rgba(255,255,255,0.22);display:none;";
    stage.append(remoteVid, remoteAud, placeholder, localVid);

    const controls = document.createElement("div");
    controls.style.cssText =
      "padding:16px;display:flex;justify-content:center;gap:14px;border-top:1px solid rgba(255,255,255,0.12);";

    const btnStyle =
      "padding:10px 18px;border-radius:999px;border:none;font-weight:700;font-size:13px;cursor:pointer;color:#fff;";
    const micBtn = document.createElement("button");
    micBtn.type = "button";
    micBtn.textContent = "Mute Mic";
    micBtn.style.cssText = btnStyle + "background:rgba(255,255,255,0.16);";

    const camBtn = document.createElement("button");
    camBtn.type = "button";
    camBtn.textContent = mode === "video" ? "Camera Off" : "Camera On";
    camBtn.style.cssText = btnStyle + "background:rgba(255,255,255,0.16);";

    const endBtn = document.createElement("button");
    endBtn.type = "button";
    endBtn.textContent = "End Call";
    endBtn.style.cssText = btnStyle + "background:#c72f3d;";

    controls.append(micBtn, camBtn, endBtn);
    root.append(top, stage, controls);
    document.body.appendChild(root);

    return { root, statusEl, remoteVid, remoteAud, placeholder, localVid, micBtn, camBtn, endBtn };
  }

  function showWrapUpModal(callId) {
    const wrap = document.createElement("div");
    wrap.style.cssText =
      "position:fixed;inset:0;z-index:10001;background:rgba(9,24,41,0.72);display:flex;align-items:center;justify-content:center;padding:20px;";
    const card = document.createElement("div");
    card.style.cssText =
      "background:#fff;color:#0f2744;border-radius:14px;padding:22px;max-width:440px;width:100%;box-shadow:0 16px 40px rgba(0,0,0,0.28);";

    const h = document.createElement("h3");
    h.style.margin = "0 0 10px 0";
    h.textContent = "Call ended — Save call notes";

    const outLabel = document.createElement("label");
    outLabel.style.cssText = "display:block;font-size:12px;font-weight:700;margin-bottom:4px;";
    outLabel.textContent = "Call outcome (summary)";
    const outInput = document.createElement("textarea");
    outInput.rows = 2;
    outInput.placeholder = "e.g. Confirmed travel dates and passport upload";
    outInput.style.cssText = "width:100%;padding:8px;border:1px solid #cbd5e1;border-radius:8px;margin-bottom:10px;box-sizing:border-box;";

    const intLabel = document.createElement("label");
    intLabel.style.cssText = "display:block;font-size:12px;font-weight:700;margin-bottom:4px;";
    intLabel.textContent = "Internal notes (staff only — never shown to patient)";
    const intInput = document.createElement("textarea");
    intInput.rows = 2;
    intInput.placeholder = "Optional internal coordination notes";
    intInput.style.cssText = "width:100%;padding:8px;border:1px solid #cbd5e1;border-radius:8px;margin-bottom:14px;box-sizing:border-box;";

    const actions = document.createElement("div");
    actions.style.cssText = "display:flex;justify-content:flex-end;gap:10px;";
    const skipBtn = document.createElement("button");
    skipBtn.type = "button";
    skipBtn.className = "btn";
    skipBtn.textContent = "Close";
    skipBtn.addEventListener("click", () => {
      wrap.remove();
      window.location.reload();
    });
    const saveBtn = document.createElement("button");
    saveBtn.type = "button";
    saveBtn.className = "btn btn-primary";
    saveBtn.textContent = "Save Notes";
    saveBtn.addEventListener("click", async () => {
      saveBtn.disabled = true;
      await fetch(`/api/staff/calls/${callId}/notes`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          outcome_notes: outInput.value,
          internal_notes: intInput.value,
        }),
      }).catch(() => {});
      wrap.remove();
      window.location.reload();
    });

    actions.append(skipBtn, saveBtn);
    card.append(h, outLabel, outInput, intLabel, intInput, actions);
    wrap.appendChild(card);
    document.body.appendChild(wrap);
  }

  document.addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-start-call]");
    if (!btn) return;
    if (!window.LivekitClient) {
      alert("LiveKit client library failed to load. Refresh and try again.");
      return;
    }

    const mode = btn.dataset.startCall || "video";
    const caseId = btn.dataset.caseId;
    const caseRef = btn.dataset.caseRef || "";
    const patientName = btn.dataset.patientName || "Patient";

    const presenceEl = document.getElementById("wcg-patient-presence");
    if (presenceEl && presenceEl.dataset.online === "0") {
      const ok = confirm(
        `${patientName} is currently offline in the Patient Portal.\n\nRing anyway? (If unanswered after 45 seconds, a missed-call alert will be left in their portal.)`
      );
      if (!ok) return;
    }

    btn.disabled = true;
    let resp;
    try {
      const r = await fetch(`/api/staff/cases/${caseId}/calls`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ mode, call_type: "coordinator_call" }),
      });
      if (!r.ok) {
        const err = await r.json().catch(() => ({}));
        throw new Error(err.detail || `HTTP ${r.status}`);
      }
      resp = await r.json();
    } catch (err) {
      btn.disabled = false;
      alert(`Unable to start call: ${err.message}`);
      return;
    }

    activeCallId = resp.call.id;
    const ui = buildOverlay(caseRef, patientName, mode);
    const { Room, RoomEvent, Track } = window.LivekitClient;
    const room = new Room({ adaptiveStream: true, dynacast: true });
    activeRoom = room;

    let micOn = true;
    let camOn = mode === "video";
    let answered = false;
    let ringRemaining = 45;
    const stopRingback = startRingbackTone();
    ui.statusEl.textContent = `Ringing ${patientName} in portal... (${ringRemaining}s)`;

    const ringInterval = setInterval(async () => {
      if (answered || !activeRoom) {
        clearInterval(ringInterval);
        stopRingback();
        return;
      }
      ringRemaining -= 1;
      if (ringRemaining > 0) {
        ui.statusEl.textContent = `Ringing ${patientName} in portal... (${ringRemaining}s)`;
        return;
      }
      clearInterval(ringInterval);
      stopRingback();
      const cid = activeCallId;
      activeCallId = null;
      if (activeRoom) {
        activeRoom.disconnect();
        activeRoom = null;
      }
      if (cid) {
        await fetch(`/api/staff/calls/${cid}/end`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            status: "missed",
            outcome_notes: "No answer after 45s",
            internal_notes: "",
          }),
        }).catch(() => {});
      }
      ui.root.remove();
      btn.disabled = false;
      alert(`No answer — ${patientName} did not pick up within 45 seconds. A missed-call alert was sent to their portal.`);
      window.location.reload();
    }, 1000);

    room
      .on(RoomEvent.ParticipantConnected, (p) => {
        answered = true;
        clearInterval(ringInterval);
        stopRingback();
        ui.statusEl.style.color = "#8fdad2";
        ui.statusEl.textContent = `${p.name || patientName} joined · Connected (Encrypted)`;
        ui.placeholder.textContent = `${p.name || patientName} connected (camera off)`;
      })
      .on(RoomEvent.ParticipantDisconnected, (p) => {
        ui.remoteVid.innerHTML = "";
        ui.remoteVid.style.display = "none";
        ui.placeholder.style.display = "block";
        ui.statusEl.style.color = "#fbbf24";
        ui.statusEl.textContent = `${p.name || patientName} disconnected — waiting to reconnect, or click End Call`;
        ui.placeholder.textContent = `${p.name || patientName} left the call. Waiting for them to rejoin...`;
      })
      .on(RoomEvent.TrackSubscribed, (track) => {
        if (track.kind === Track.Kind.Video) {
          ui.remoteVid.innerHTML = "";
          const el = track.attach();
          el.style.cssText = "width:100%;height:100%;object-fit:cover;";
          ui.remoteVid.appendChild(el);
          ui.remoteVid.style.display = "block";
          ui.placeholder.style.display = "none";
        } else if (track.kind === Track.Kind.Audio) {
          ui.remoteAud.appendChild(track.attach());
        }
      })
      .on(RoomEvent.TrackUnsubscribed, (track) => {
        track.detach().forEach((el) => el.remove());
        if (track.kind === Track.Kind.Video) {
          ui.remoteVid.style.display = "none";
          ui.placeholder.style.display = "block";
        }
      })
      .on(RoomEvent.Reconnecting, () => {
        ui.statusEl.textContent = "Reconnecting...";
      })
      .on(RoomEvent.Reconnected, () => {
        ui.statusEl.textContent = "Connected (Encrypted)";
      });

    try {
      await room.connect(resp.livekit.livekit_url, resp.livekit.token);
      try {
        await room.localParticipant.setMicrophoneEnabled(true);
      } catch {
        micOn = false;
        ui.micBtn.textContent = "Unmute Mic";
      }
      if (mode === "video") {
        try {
          await room.localParticipant.setCameraEnabled(true);
          const pub = Array.from(room.localParticipant.videoTrackPublications.values())[0];
          if (pub && pub.track) {
            const el = pub.track.attach();
            el.style.cssText = "width:100%;height:100%;object-fit:cover;transform:scaleX(-1);";
            ui.localVid.appendChild(el);
            ui.localVid.style.display = "block";
          }
        } catch {
          camOn = false;
          ui.camBtn.textContent = "Camera On";
        }
      }
    } catch (err) {
      clearInterval(ringInterval);
      stopRingback();
      ui.root.remove();
      btn.disabled = false;
      alert(`Could not connect to LiveKit (${resp.livekit.livekit_url}): ${err.message}`);
      return;
    }

    ui.micBtn.addEventListener("click", async () => {
      micOn = !micOn;
      await room.localParticipant.setMicrophoneEnabled(micOn);
      ui.micBtn.textContent = micOn ? "Mute Mic" : "Unmute Mic";
    });

    ui.camBtn.addEventListener("click", async () => {
      camOn = !camOn;
      await room.localParticipant.setCameraEnabled(camOn);
      ui.camBtn.textContent = camOn ? "Camera Off" : "Camera On";
      ui.localVid.innerHTML = "";
      if (camOn) {
        const pub = Array.from(room.localParticipant.videoTrackPublications.values())[0];
        if (pub && pub.track) {
          const el = pub.track.attach();
          el.style.cssText = "width:100%;height:100%;object-fit:cover;transform:scaleX(-1);";
          ui.localVid.appendChild(el);
          ui.localVid.style.display = "block";
        }
      } else {
        ui.localVid.style.display = "none";
      }
    });

    ui.endBtn.addEventListener("click", async () => {
      clearInterval(ringInterval);
      stopRingback();
      ui.endBtn.disabled = true;
      const cid = activeCallId;
      activeCallId = null;
      if (activeRoom) {
        activeRoom.disconnect();
        activeRoom = null;
      }
      // Immediately end the call on the server so the patient is disconnected right away
      if (cid) {
        await fetch(`/api/staff/calls/${cid}/end`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            status: answered ? "completed" : "missed",
            outcome_notes: "",
            internal_notes: "",
          }),
        }).catch(() => {});
      }
      ui.root.remove();
      btn.disabled = false;
      if (cid) showWrapUpModal(cid);
    });
  });

  // Schedule new call & re-propose time forms (convert local datetime-local to ISO UTC)
  document.addEventListener("submit", async (e) => {
    const schedForm = e.target.closest("[data-schedule-call-form]");
    if (schedForm) {
      e.preventDefault();
      const caseId = schedForm.dataset.caseId;
      const fd = new FormData(schedForm);
      const localVal = String(fd.get("scheduled_at") || "");
      const dt = new Date(localVal);
      if (Number.isNaN(dt.getTime())) {
        alert("Please choose a valid date and time.");
        return;
      }
      const submitBtn = schedForm.querySelector('button[type="submit"]');
      if (submitBtn) submitBtn.disabled = true;
      try {
        const r = await fetch(`/api/staff/cases/${caseId}/calls/schedule`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            mode: String(fd.get("mode") || "video"),
            call_type: "coordinator_call",
            scheduled_at: dt.toISOString(),
            agenda: String(fd.get("agenda") || ""),
          }),
        });
        if (!r.ok) {
          const err = await r.json().catch(() => ({}));
          throw new Error(err.detail || `HTTP ${r.status}`);
        }
        window.location.reload();
      } catch (err) {
        if (submitBtn) submitBtn.disabled = false;
        alert(`Failed to schedule call: ${err.message}`);
      }
      return;
    }

    const reschedForm = e.target.closest("[data-reschedule-call-form]");
    if (reschedForm) {
      e.preventDefault();
      const callId = reschedForm.dataset.callId;
      const fd = new FormData(reschedForm);
      const localVal = String(fd.get("scheduled_at") || "");
      const dt = new Date(localVal);
      if (Number.isNaN(dt.getTime())) {
        alert("Please choose a valid date and time.");
        return;
      }
      const submitBtn = reschedForm.querySelector('button[type="submit"]');
      if (submitBtn) submitBtn.disabled = true;
      try {
        const r = await fetch(`/api/staff/calls/${callId}/schedule`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            scheduled_at: dt.toISOString(),
            agenda: String(fd.get("agenda") || ""),
          }),
        });
        if (!r.ok) {
          const err = await r.json().catch(() => ({}));
          throw new Error(err.detail || `HTTP ${r.status}`);
        }
        window.location.reload();
      } catch (err) {
        if (submitBtn) submitBtn.disabled = false;
        alert(`Failed to propose new time: ${err.message}`);
      }
    }
  });

  // Confirm a patient-requested scheduled call
  document.addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-confirm-scheduled-call]");
    if (!btn) return;
    const callId = btn.dataset.confirmScheduledCall;
    btn.disabled = true;
    try {
      const r = await fetch(`/api/staff/calls/${callId}/confirm`, { method: "POST" });
      if (!r.ok) {
        const err = await r.json().catch(() => ({}));
        throw new Error(err.detail || `HTTP ${r.status}`);
      }
      window.location.reload();
    } catch (err) {
      btn.disabled = false;
      alert(`Unable to confirm call: ${err.message}`);
    }
  });

  // Join an already-confirmed scheduled call directly
  document.addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-join-scheduled-call]");
    if (!btn) return;
    if (!window.LivekitClient) {
      alert("LiveKit client library failed to load. Refresh and try again.");
      return;
    }
    const callId = btn.dataset.joinScheduledCall;
    const mode = btn.dataset.mode || "video";
    const caseRef = btn.dataset.caseRef || "";
    const patientName = btn.dataset.patientName || "Patient";
    btn.disabled = true;
    let resp;
    try {
      const r = await fetch(`/api/staff/calls/${callId}/token`, { method: "POST" });
      if (!r.ok) {
        const err = await r.json().catch(() => ({}));
        throw new Error(err.detail || `HTTP ${r.status}`);
      }
      resp = await r.json();
    } catch (err) {
      btn.disabled = false;
      alert(`Unable to join scheduled call: ${err.message}`);
      return;
    }
    activeCallId = resp.call.id;
    const ui = buildOverlay(caseRef, patientName, mode);
    ui.statusEl.textContent = `Connected to scheduled call · Waiting for ${patientName}... (00:00)`;
    const { Room, RoomEvent, Track } = window.LivekitClient;
    const room = new Room({ adaptiveStream: true, dynacast: true });
    activeRoom = room;
    let micOn = true;
    let camOn = mode === "video";
    let patientJoined = false;
    let waitSec = 0;

    const waitTimer = setInterval(() => {
      if (patientJoined || !activeRoom) {
        clearInterval(waitTimer);
        return;
      }
      waitSec += 1;
      const m = String(Math.floor(waitSec / 60)).padStart(2, "0");
      const s = String(waitSec % 60).padStart(2, "0");
      ui.statusEl.textContent = `Connected to scheduled call · Waiting for ${patientName}... (${m}:${s})`;
    }, 1000);

    room
      .on(RoomEvent.ParticipantConnected, (p) => {
        patientJoined = true;
        clearInterval(waitTimer);
        ui.statusEl.style.color = "#8fdad2";
        ui.statusEl.textContent = `${p.name || patientName} joined · Connected (Encrypted)`;
        ui.placeholder.textContent = `${p.name || patientName} connected (camera off)`;
      })
      .on(RoomEvent.ParticipantDisconnected, (p) => {
        ui.remoteVid.innerHTML = "";
        ui.remoteVid.style.display = "none";
        ui.placeholder.style.display = "block";
        ui.statusEl.style.color = "#fbbf24";
        ui.statusEl.textContent = `${p.name || patientName} disconnected — waiting to reconnect, or click End Call`;
      })
      .on(RoomEvent.TrackSubscribed, (track) => {
        if (track.kind === Track.Kind.Video) {
          ui.remoteVid.innerHTML = "";
          const el = track.attach();
          el.style.cssText = "width:100%;height:100%;object-fit:cover;";
          ui.remoteVid.appendChild(el);
          ui.remoteVid.style.display = "block";
          ui.placeholder.style.display = "none";
        } else if (track.kind === Track.Kind.Audio) {
          ui.remoteAud.appendChild(track.attach());
        }
      });

    try {
      await room.connect(resp.livekit.livekit_url, resp.livekit.token);
      if (room.remoteParticipants && room.remoteParticipants.size > 0) {
        patientJoined = true;
        clearInterval(waitTimer);
        ui.statusEl.style.color = "#8fdad2";
        ui.statusEl.textContent = `${patientName} is in the room · Connected (Encrypted)`;
      }
      await room.localParticipant.setMicrophoneEnabled(true).catch(() => { micOn = false; ui.micBtn.textContent = "Unmute Mic"; });
      if (mode === "video") {
        await room.localParticipant.setCameraEnabled(true).catch(() => { camOn = false; ui.camBtn.textContent = "Camera On"; });
        const pub = Array.from(room.localParticipant.videoTrackPublications.values())[0];
        if (pub && pub.track) {
          const el = pub.track.attach();
          el.style.cssText = "width:100%;height:100%;object-fit:cover;transform:scaleX(-1);";
          ui.localVid.appendChild(el);
          ui.localVid.style.display = "block";
        }
      }
    } catch (err) {
      clearInterval(waitTimer);
      ui.root.remove();
      btn.disabled = false;
      alert(`Could not connect to LiveKit: ${err.message}`);
      return;
    }

    ui.micBtn.addEventListener("click", async () => {
      micOn = !micOn;
      await room.localParticipant.setMicrophoneEnabled(micOn);
      ui.micBtn.textContent = micOn ? "Mute Mic" : "Unmute Mic";
    });
    ui.camBtn.addEventListener("click", async () => {
      camOn = !camOn;
      await room.localParticipant.setCameraEnabled(camOn);
      ui.camBtn.textContent = camOn ? "Camera Off" : "Camera On";
    });
    ui.endBtn.addEventListener("click", async () => {
      clearInterval(waitTimer);
      ui.endBtn.disabled = true;
      const cid = activeCallId;
      activeCallId = null;
      if (activeRoom) { activeRoom.disconnect(); activeRoom = null; }
      if (cid) {
        await fetch(`/api/staff/calls/${cid}/end`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            status: patientJoined ? "completed" : "missed",
            outcome_notes: patientJoined ? "" : "Patient did not join scheduled call (no-show)",
            internal_notes: "",
          }),
        }).catch(() => {});
      }
      ui.root.remove();
      btn.disabled = false;
      if (cid) showWrapUpModal(cid);
    });
  });
})();
