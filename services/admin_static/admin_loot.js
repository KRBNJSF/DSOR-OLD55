import { $, esc, api, section, table, debounce, confirmAction, notice, formError, mapWorkspace } from "./admin_ui.js";

const categories = [
  ["map_reward", "Listed map items"],
  ["unique_set", "Map and region Unique/Set items"],
  ["gem", "Gem"],
  ["ingredient", "Basic ingredients"],
];
const guaranteedRanks = [
  ["monster", "Normal Monster"],
  ["guardian", "Guardian"],
  ["leader", "Leader"],
  ["champion", "Champion"],
  ["boss", "Boss"],
  ["worldboss", "Worldboss"],
];

function percentInput(name, value, placeholder = "") {
  const shown = value == null ? "" : value;
  return `<input name="${esc(name)}" type="number" min="0" max="100" step="0.01" value="${esc(shown)}" placeholder="${esc(placeholder)}" ${placeholder ? "" : "required"}>`;
}

function mapResults(data) {
  if (!data.query) return '<p class="muted">Search by map name or access ID to edit a map/difficulty override.</p>';
  const rows = data.maps.map(map => [
    `<code class="resource">${esc(map.map_id || map.access_group)}</code>`,
    `Difficulty ${esc(map.difficulty)}`,
    `<code class="resource">${esc(map.access_id)}</code>`,
    `<button type="button" class="secondary" data-map-access-id="${esc(map.access_id)}">Edit</button>`,
  ]);
  return table(["Map", "Difficulty", "Access row", ""], rows,
    "No map reward rows matched this search.") +
    `<p class="muted">${data.total > data.maps.length ? `Showing ${data.maps.length} of ${data.total}. Add more characters to narrow the search.` : `${data.total} matching difficulty row(s).`}</p>`;
}

function renderContent(data) {
  const defaults = categories.map(([key, label]) => [
    `<label>${esc(label)}<small>Global default (%)</small>${percentInput(`default-${key}`, data.defaults[key])}</label>`,
  ]);
  const selected = data.selected;
  const overrides = categories.map(([key, label]) => [
    `<label>${esc(label)}<small>Blank uses the global default (${Number(data.defaults[key]).toFixed(2)}%)</small>${percentInput(`override-${key}`, data.selected_overrides[key] ?? "", "Inherit")}</label>`,
  ]);
  const selectedLabel = selected
    ? `${selected.map_id || selected.access_group} · Difficulty ${selected.difficulty} · ${selected.access_id}`
    : "No map difficulty selected";
  return mapWorkspace(section("Search map and difficulty", `<form id="loot-map-search" class="toolbar">
    <input name="q" aria-label="Search maps" placeholder="Map name or access ID (e.g. pw002)" maxlength="100" value="${esc(data.query || "")}">
    <button type="submit" class="secondary">Search</button>
  </form><div id="loot-map-results">${mapResults(data)}</div>`),
    `<form id="loot-rates-form" class="form-page">
      <fieldset class="form-section"><legend>Global default rates</legend>
        <p class="help">100% keeps the server's base chance, 50% halves it, and 0% disables it. Rates apply globally unless a map/difficulty override is set.</p>
        <div class="form-grid">${defaults.map(row => row[0]).join("")}</div>
      </fieldset>
      <fieldset class="form-section"><legend>Map and difficulty override</legend>
        <p class="muted">${esc(selectedLabel)}</p>
        ${selected ? `<p class="help">Enter a percentage to override only this access row. Leave a field blank to inherit the global default.</p><div class="form-grid">${overrides.map(row => row[0]).join("")}</div>` : '<p class="help">Choose a map from the search results to edit this map difficulty. Global defaults can be saved without selecting a map.</p>'}
      </fieldset>
      <p id="form-error" class="error-text" role="alert"></p>
      <div class="form-actions"><button type="submit">Save loot rates</button></div>
    </form>`) + section("Guaranteed loot by monster rank", `
      <p class="help">Items listed here are added to every matching monster kill. Mystic Cubes still require active Premium or Deluxe. Existing rank loot and boss rules continue to apply.</p>
      <form id="rank-guarantees-form">
        <label>Monster rank
          <select id="guaranteed-rank">${guaranteedRanks.map(([key, label]) =>
            `<option value="${key}">${label}</option>`).join("")}</select>
        </label>
        <div id="rank-guaranteed-items"></div>
        <div class="toolbar" role="search" aria-label="Search item templates">
          <input id="rank-item-query" type="search" maxlength="100" placeholder="Search item name or template ID">
          <button type="button" class="secondary" id="rank-item-search">Search items</button>
        </div>
        <div id="rank-item-results"></div>
        <p id="rank-form-error" class="error-text" role="alert"></p>
        <div class="form-actions"><button type="submit">Save guaranteed loot</button></div>
      </form>`);
}

export async function lootRatesPage() {
  const data = await api("/api/loot-rates");
  data.query = "";
  data.rank_guaranteed_drops ||= Object.fromEntries(
    guaranteedRanks.map(([key]) => [key, []]),
  );
  let currentRank = "guardian";
  const result = {
    title: "Loot rates",
    description: "Tune Possible Rewards chances and guaranteed loot by monster rank.",
    breadcrumbs: [["Administration", "status"], ["Loot rates"]],
    html: "",
  };

  function draw() {
    $("#content").innerHTML = renderContent(data);
    $("#guaranteed-rank").value = currentRank;
    bind();
  }

  async function searchMaps(query) {
    const params = new URLSearchParams({q: query});
    if (data.selected?.access_id) params.set("access_id", data.selected.access_id);
    const fresh = await api(`/api/loot-rates?${params}`);
    data.revision = fresh.revision;
    data.maps = fresh.maps;
    data.total = fresh.total;
    data.query = query;
    // Only the results change, so unsaved edits in the rate form below survive.
    $("#loot-map-results").innerHTML = mapResults(data);
    bindMapResults();
  }

  function bind() {
    const form = $("#loot-map-search");
    const search = async () => {
      const button = form.querySelector("button"); button.disabled = true;
      try { await searchMaps(String(new FormData(form).get("q") || "").trim()); }
      catch (error) { notice(error.message, true); }
      finally { button.disabled = false; }
    };
    form.addEventListener("submit", event => { event.preventDefault(); search(); });
    form.elements.q.addEventListener("input", debounce(search));
    bindMapResults();
    bindGuaranteedRankLoot();
    $("#loot-rates-form").addEventListener("submit", async event => {
      event.preventDefault();
      const form = event.target;
      if (!form.reportValidity()) return;
      const values = new FormData(form);
      const defaults = Object.fromEntries(categories.map(([key]) => [
        key, Number(values.get(`default-${key}`)),
      ]));
      const accessRates = data.selected ? Object.fromEntries(categories.map(([key]) => {
        const value = String(values.get(`override-${key}`) ?? "").trim();
        return [key, value === "" ? null : Number(value)];
      })) : {};
      const buttons = [...form.querySelectorAll("button")]; buttons.forEach(button => button.disabled = true);
      try {
        const reason = await confirmAction("Save loot rates?", "The new rates apply immediately to subsequent monster, gem, boss unique/set, and ingredient drops.", "Save rates");
        if (reason === null) return;
        const saved = await api("/api/loot-rates", {
          revision: data.revision,
          defaults,
          access_id: data.selected?.access_id || "",
          access_rates: accessRates,
          reason,
        });
        data.revision = saved.revision;
        notice("Loot rates saved. New eligible drops use them immediately.");
        window.dispatchEvent(new Event("reload-page"));
      } catch (error) { if (form.isConnected) formError(error); }
      finally { buttons.forEach(button => button.disabled = false); }
    });
  }

  function renderGuaranteedItems() {
    const items = data.rank_guaranteed_drops[currentRank] || [];
    const rows = items.map((item, index) => [
      `<strong>${esc(item.name || item.template_id)}</strong><small><code class="resource">${esc(item.template_id)}</code>${item.category ? ` · ${esc(item.category)}` : ""}</small>`,
      `<input data-rank-amount="${index}" type="number" min="1" max="${Math.max(1, Number(item.max_stack_size) || 1)}" step="1" value="${esc(item.amount)}" aria-label="Amount for ${esc(item.template_id)}">`,
      `<button type="button" class="danger" data-remove-rank-item="${index}">Remove</button>`,
    ]);
    $("#rank-guaranteed-items").innerHTML = table(
      ["Guaranteed item", "Amount", ""], rows,
      `No extra guaranteed items configured for ${guaranteedRanks.find(([key]) => key === currentRank)?.[1] || currentRank}.`,
    );
    $("#rank-guaranteed-items").querySelectorAll("[data-rank-amount]").forEach(input => {
      input.addEventListener("input", () => {
        items[Number(input.dataset.rankAmount)].amount = input.value === "" ? "" : Number(input.value);
      });
    });
    $("#rank-guaranteed-items").querySelectorAll("[data-remove-rank-item]").forEach(button => {
      button.addEventListener("click", () => {
        items.splice(Number(button.dataset.removeRankItem), 1);
        renderGuaranteedItems();
      });
    });
  }

  function bindGuaranteedRankLoot() {
    $("#guaranteed-rank").addEventListener("change", event => {
      currentRank = event.target.value;
      renderGuaranteedItems();
    });
    renderGuaranteedItems();
    $("#rank-item-query").addEventListener("keydown", event => {
      if (event.key === "Enter") {
        event.preventDefault();
        $("#rank-item-search").click();
      }
    });

    $("#rank-item-search").addEventListener("click", async () => {
      const query = $("#rank-item-query").value.trim();
      const results = $("#rank-item-results");
      if (!query) {
        results.innerHTML = '<p class="muted">Enter an item name or template ID first.</p>';
        return;
      }
      const button = $("#rank-item-search");
      button.disabled = true;
      try {
        const found = await api(`/api/items?q=${encodeURIComponent(query)}&limit=20&sort=name`);
        const rows = found.rows.map(item => [
          `<strong>${esc(item.name || item.template_id)}</strong><small><code class="resource">${esc(item.template_id)}</code> · ${esc(item.category)}</small>`,
          `<button type="button" class="secondary" data-add-rank-item="${esc(item.template_id)}">Add</button>`,
        ]);
        results.innerHTML = table(["Item", ""], rows, "No matching item templates.") +
          (found.total > found.rows.length ? `<p class="muted">Showing ${found.rows.length} of ${found.total}; refine the search.</p>` : "");
        const catalogById = new Map(found.rows.map(item => [item.template_id, item]));
        results.querySelectorAll("[data-add-rank-item]").forEach(addButton => {
          addButton.addEventListener("click", () => {
            const item = catalogById.get(addButton.dataset.addRankItem);
            const entries = data.rank_guaranteed_drops[currentRank] || (data.rank_guaranteed_drops[currentRank] = []);
            if (entries.some(entry => entry.template_id === item.template_id)) {
              notice("That item is already listed for this rank.", true);
              return;
            }
            entries.push({
              template_id: item.template_id,
              name: item.name,
              category: item.category,
              max_stack_size: Math.max(1, Number(item.max_stack_size) || 1),
              amount: 1,
            });
            renderGuaranteedItems();
          });
        });
      } catch (error) { results.innerHTML = `<p class="error-text">${esc(error.message)}</p>`; }
      finally { button.disabled = false; }
    });

    $("#rank-guarantees-form").addEventListener("submit", async event => {
      event.preventDefault();
      const form = event.currentTarget;
      if (!form.reportValidity()) return;
      const payload = Object.fromEntries(guaranteedRanks.map(([rank]) => [
        rank,
        (data.rank_guaranteed_drops[rank] || []).map(item => ({
          template_id: item.template_id,
          amount: Number(item.amount),
        })),
      ]));
      const buttons = [...form.querySelectorAll("button")];
      buttons.forEach(button => { button.disabled = true; });
      try {
        const reason = await confirmAction(
          "Save guaranteed rank loot?",
          "Every listed stack is added on each matching monster kill. Existing loot rules remain active.",
          "Save guaranteed loot",
        );
        if (reason === null) return;
        const saved = await api("/api/monster-drops", {
          rank_guaranteed_drops: payload,
          reason,
        });
        data.rank_guaranteed_drops = Object.fromEntries(guaranteedRanks.map(([rank]) => [
          rank,
          (saved.config.rank_guaranteed_drops[rank] || []).map((item, index) => ({
            ...item,
            name: data.rank_guaranteed_drops[rank]?.[index]?.name || item.template_id,
            category: data.rank_guaranteed_drops[rank]?.[index]?.category || "",
            max_stack_size: data.rank_guaranteed_drops[rank]?.[index]?.max_stack_size || 1,
          })),
        ]));
        notice("Guaranteed rank loot saved. It applies to new monster kills.");
        renderGuaranteedItems();
      } catch (error) {
        $("#rank-form-error").textContent = error.message;
      } finally { buttons.forEach(button => { button.disabled = false; }); }
    });
  }

  function bindMapResults() {
    document.querySelectorAll("[data-map-access-id]").forEach(button => button.addEventListener("click", async () => {
      button.disabled = true;
      try {
        const params = new URLSearchParams({access_id: button.dataset.mapAccessId});
        if (data.query) params.set("q", data.query);
        const fresh = await api(`/api/loot-rates?${params}`);
        data.revision = fresh.revision;
        data.defaults = fresh.defaults;
        data.selected = fresh.selected;
        data.selected_overrides = fresh.selected_overrides;
        draw();
      } catch (error) { notice(error.message, true); }
    }));
  }

  result.html = renderContent(data);
  result.mount = bind;
  return result;
}
