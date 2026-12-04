import { $, esc, api, section, confirmAction, notice, isLegacyInterface, saveInterfacePreference } from "./admin_ui.js";

export function settingsPage() {
  const classic = isLegacyInterface();
  const option = (mode, title, description, selected) => `<label class="interface-option">
    <input type="radio" name="cms-interface" value="${mode}" ${selected ? "checked" : ""}>
    <strong>${title}</strong>
    <span class="interface-preview interface-preview-${mode}" aria-hidden="true"><i></i><i></i><i></i><i></i></span>
    <small>${description}</small>
  </label>`;
  return {
    title: "CMS settings",
    description: "Choose how the administration console is presented on this browser.",
    breadcrumbs: [["Administration", "status"], ["CMS settings"]],
    html: section("Interface", `<fieldset class="interface-choices">
      <legend>Layout for this browser</legend>
      ${option("modern", "Realm console", "Operations overview and dedicated workspaces.", !classic)}
      ${option("legacy", "Classic CMS", "Compact navigation and table-based directories.", classic)}
    </fieldset><div class="form-actions"><button id="save-interface">Save interface preference</button></div>
    <p id="settings-result" class="help" role="status"></p>`),
    mount: () => bindServerControls()
  };
}

function countdownLabel(seconds) {
  if (seconds == null) return "Not scheduled";
  const whole = Math.max(0, Math.ceil(seconds));
  if (!whole) return "Countdown ended";
  return `${Math.floor(whole / 60)}:${String(whole % 60).padStart(2, "0")} remaining`;
}

export async function serverControlPage() {
  const data = await api("/api/server-control");
  const serviceRows = data.services.map(service => `<tr><td>${esc(service.name)}</td><td>${esc(service.port ?? "—")}</td><td><span class="status ${service.running ? "good" : "bad"}">${service.running ? "Running" : "Stopped"}</span></td><td>${esc(service.connections ?? "—")}</td></tr>`).join("");
  const unavailable = !data.available;
  const disabled = unavailable ? "disabled" : "";
  const maintenance = data.maintenance?.remaining_seconds;
  const deadline = maintenance == null ? null : performance.now() + maintenance * 1000;
  const maintenanceLabel = `<span data-maintenance-countdown>${esc(countdownLabel(maintenance))}</span>`;
  const operations = section("Operations", `<div class="control-grid">
        <article class="control-card"><h3>Maintenance countdown</h3><p>Notify active players. At zero, this server process and the CMS will stop.</p>
          <label>Countdown in minutes<input id="maintenance-minutes" type="number" min="1" max="1440" value="5" ${disabled}></label>
          <div class="form-actions"><button id="send-maintenance" ${disabled}>Send maintenance signal</button></div></article>
        <article class="control-card"><h3>Stop server</h3><p>Send a zero-minute maintenance signal and stop this process. The CMS will go offline too.</p>
          <div class="form-actions"><button id="stop-server" class="secondary" ${disabled}>Stop server</button></div></article>
      </div><p class="help">Use the server launcher to start or restart the game server. The CMS runs inside this server process.</p>`);
  const serverState = data.available ? "Game server is running" : data.can_start ? "Game server is stopped" : "Game server unavailable";
  const stateTone = data.available ? "good" : unavailable ? "bad" : "";
  const live = `<span class="status ${stateTone}">${serverState}</span>`;
  const warning = unavailable ? `<p class="control-warning">${esc(data.warning || "Game server controls are unavailable.")}</p>` : "";
  const shutdown = data.available ? section("Immediate shutdown", `<div class="control-warning">This stops the server process and the CMS without a maintenance notice. Active players may lose unsaved progress.</div>
    <div class="form-actions"><button id="shutdown-server" class="danger" ${disabled}>Shut down now</button></div>`) : "";
  const services = section("Running services", `<div class="table-wrap"><table><thead><tr><th>Service</th><th>Port</th><th>State</th><th>Connections</th></tr></thead><tbody>${serviceRows}</tbody></table></div>`);
  const classic = `<div class="control-live">${live}<span class="muted">${maintenanceLabel}</span></div>${warning}${operations}${shutdown}${services}`;
  const modern = `<div class="server-workspace">
    <div class="server-workspace-main">${warning}${operations}${services}</div>
    <aside aria-label="Server status and emergency controls">
      ${section("Current state", `<div class="server-state">${live}<dl><dt>Maintenance countdown</dt><dd>${maintenanceLabel}</dd><dt>Services running</dt><dd>${data.services.filter(service => service.running).length} / ${data.services.length}</dd></dl></div>`)}
      ${shutdown}
    </aside>
  </div>`;
  return {
    title: "Server control",
    description: "Manage the running game server and send a maintenance countdown to players.",
    breadcrumbs: [["Administration", "status"], ["Server control"]],
    html: isLegacyInterface() ? classic : modern,
    mount() {
      bindServerControls();
      if (deadline == null) return;
      const countdown = $("[data-maintenance-countdown]");
      const tick = () => {
        if (!countdown.isConnected) return;
        const remaining = (deadline - performance.now()) / 1000;
        countdown.textContent = countdownLabel(remaining);
        if (remaining > 0) setTimeout(tick, 250);
      };
      tick();
    }
  };
}

function bindServerControls() {
  const saveButton = $("#save-interface");
  saveButton?.addEventListener("click", () => {
    const mode = $('input[name="cms-interface"]:checked').value;
    try { saveInterfacePreference(mode); } catch {
      $("#settings-result").textContent = "This browser could not save the preference.";
      return;
    }
    location.reload();
  });

  const bind = (selector, action, title, message, label, payload = () => ({})) => {
    $(selector)?.addEventListener("click", async () => {
      const reason = await confirmAction(title, message, label);
      if (!reason) return;
      try {
        await api(`/api/server-control/${action}`, {...payload(), reason});
        if (action === "maintenance") {
          notice("Maintenance countdown scheduled.");
          window.dispatchEvent(new Event("reload-page"));
        } else if (action === "stop" || action === "shutdown") {
          notice(action === "stop"
            ? "Zero-minute maintenance signal sent. The CMS will go offline as the server stops."
            : "Server shutdown started. The CMS connection will end.");
        }
      } catch (error) { notice(error.message, true); }
    });
  };
  bind("#send-maintenance", "maintenance", "Send maintenance signal",
    "Players will see the countdown. At zero, the server process and CMS will stop.", "Send signal",
    () => ({minutes: Number($("#maintenance-minutes").value)}));
  bind("#stop-server", "stop", "Stop the game server",
    "Players will receive a zero-minute maintenance signal. The entire server process, including the CMS, will stop.", "Stop server");
  bind("#shutdown-server", "shutdown", "Shut down the server now",
    "Game services stop immediately without notifying players. The entire server process, including the CMS, will stop. Active players may lose unsaved progress.", "Shut down", () => ({}));
}
