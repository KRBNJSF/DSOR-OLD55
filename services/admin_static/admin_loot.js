import { $, esc, api, section, table, debounce, confirmAction, notice, formError, requireSearchQuery, mapWorkspace } from "./admin_ui.js";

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
const difficultyLabels = {0: "Normal", 1: "Painful", 2: "Grim", 3: "Fatal", 4: "Infernal I", 5: "Infernal II", 6: "Infernal III", 7: "Infernal IV", 8: "Infernal V", 9: "Infernal VI", 10: "Infernal VII"};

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
    `<p class="muted">${data.total > data.maps.length ? `Showing ${data.maps.length} of ${data.total}. Narrow the search to see more.` : `${data.total} matching difficulty row(s).`}</p>`;
}

function renderRates(state) {
  const data = state.loot;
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
    </form>`) + renderRankLoot(state);
}

function renderRankLoot(state) {
  return section("Guaranteed loot by monster rank", `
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

function renderBossRules(state) {
  const boss = state.drops.config.boss_drops || {guaranteed_unique: true, max_uniques_per_kill: 1, default_chance_percent: 15.0};
  return section("Boss unique and set drop rules", `
    <p class="help">When unchecked, a boss can drop no unique/set item. With no region-specific pool, Default drop chance is the total chance per kill across that boss's eligible pool; difficulty and item-find bonuses can raise it. Region-specific item chances remain individual rolls.</p>
    <form id="boss-drops-form">
      <div class="form-grid">
        <label class="check" style="grid-column: span 2;">
          <input name="guaranteed_unique" type="checkbox" ${boss.guaranteed_unique ? "checked" : ""}>
          <strong>Guaranteed unique drop</strong> — always deliver at least one eligible unique/set item from the boss pool, even when the random roll fails.
        </label>
        <label>Maximum uniques per kill
          <input name="max_uniques_per_kill" type="number" min="1" max="10" value="${esc(boss.max_uniques_per_kill)}">
          <small>Set to 1 so a boss cannot drop the whole pool at once.</small>
        </label>
        <label>Default drop chance (%)
          <input name="default_chance_percent" type="number" min="0" max="100" step="0.1" value="${esc(boss.default_chance_percent)}">
          <small>Total chance per kill when no region-specific item chances are set.</small>
        </label>
      </div>
      <p id="boss-form-error" class="error-text" role="alert"></p>
      <div class="form-actions"><button type="submit">Save boss rules</button></div>
    </form>`);
}

function renderRegionDrops(state) {
  const drops = state.drops;
  const config = drops.config;
  const options = drops.regions.map(region =>
    `<option value="${esc(region.id)}" ${region.id === drops.selected_region ? "selected" : ""}>${esc(region.name)}</option>`).join("");
  const items = drops.items.map(item => {
    const itemClass = esc(item.class || "All");
    return `<tr data-item-class="${itemClass.toLowerCase()}" class="drop-item-row">
      <td>
        <label class="check">
          <input type="checkbox" data-enabled="${esc(item.template_id)}" ${item.enabled ? "checked" : ""}>
          <strong>${esc(item.name || item.template_id)}</strong>
        </label>
        <small><code class="resource">${esc(item.template_id)}</code> · ${esc(item.rarity)} · ${item.class ? esc(item.class) : "All classes"}</small>
      </td>
      <td style="width: 160px;">
        <div class="toolbar" style="margin: 0;">
          <input data-chance="${esc(item.template_id)}" type="number" min="0" max="100" step="0.1" value="${esc(item.chance_percent)}" ${item.enabled ? "" : "disabled"} style="width: 100px;">
          <span>%</span>
        </div>
      </td>
    </tr>`;
  }).join("");
  return section("Boss and region unique/set drops", `
    <p class="help">Choose a boss or map region, then enable the unique and set items it may drop and set each chance. Changes apply to new kills immediately.</p>
    <label>Boss or map region
      <select id="region-select">
        <option value="">Choose a boss or region</option>${options}
      </select>
    </label>
    <form id="region-form" ${drops.selected_region ? "" : "hidden"}>
      <div class="toolbar" style="margin-top: 12px;">
        <span><strong>Class filter</strong></span>
        <button type="button" class="secondary class-filter-btn" data-class="all">All</button>
        <button type="button" class="secondary class-filter-btn" data-class="warrior">Dragonknight</button>
        <button type="button" class="secondary class-filter-btn" data-class="mage">Spellweaver</button>
        <button type="button" class="secondary class-filter-btn" data-class="ranger">Ranger</button>
        <button type="button" class="secondary class-filter-btn" data-class="dwarf">Steam Mechanicus</button>
      </div>
      <div class="toolbar">
        <span><strong>Quick chance</strong></span>
        <button type="button" class="secondary quick-chance-btn" data-val="5">5%</button>
        <button type="button" class="secondary quick-chance-btn" data-val="10">10%</button>
        <button type="button" class="secondary quick-chance-btn" data-val="25">25%</button>
        <button type="button" class="secondary toggle-all-btn" data-state="true">Enable all</button>
        <button type="button" class="secondary toggle-all-btn" data-state="false">Disable all</button>
      </div>
      <div class="table-wrap">
        <table>
          <thead><tr><th>Unique / set item</th><th>Drop chance (%)</th></tr></thead>
          <tbody id="drop-items-tbody">${items || "<tr><td colspan='2'>No unique or set items are authored for this region.</td></tr>"}</tbody>
        </table>
      </div>
      <p id="region-form-error" class="error-text" role="alert"></p>
      <div class="form-actions"><button type="submit">Save this region</button></div>
    </form>`);
}

function renderDifficulty(state) {
  const config = state.drops.config;
  const rows = Array.from({length: 11}, (_, tier) => {
    const settings = config.difficulty[String(tier)] || {item_find_bonus_percent: 0, currency_stack_multiplier: null};
    return `<tr><td>${difficultyLabels[tier]} <small>(tier ${tier})</small></td>
      <td><input name="find_${tier}" type="number" min="0" max="10000" step="0.1" value="${esc(settings.item_find_bonus_percent)}"></td>
      <td><input name="coins_${tier}" type="number" min="0" max="10000" step="0.1" placeholder="Inherit" value="${settings.currency_stack_multiplier == null ? "" : esc(settings.currency_stack_multiplier)}"></td></tr>`;
  }).join("");
  return section("Difficulty drop bonuses", `
    <p class="help">Item-find raises the chance of finding equipment. Currency stack multiplier scales currency stacks above the database value; leave it blank to inherit.</p>
    <form id="difficulty-form">
      <div class="table-wrap">
        <table>
          <thead><tr><th>Difficulty</th><th>Item-find bonus (%)</th><th>Currency stack multiplier</th></tr></thead>
          <tbody>${rows}</tbody>
        </table>
      </div>
      <p id="difficulty-form-error" class="error-text" role="alert"></p>
      <div class="form-actions"><button type="submit">Save difficulty bonuses</button></div>
    </form>`);
}

function renderContent(state) {
  return renderRates(state) + renderBossRules(state) + renderRegionDrops(state) + renderDifficulty(state);
}

export async function lootRatesPage(route = {params: {}}) {
  const region = route.params?.region || "";
  const [loot, drops] = await Promise.all([
    api("/api/loot-rates"),
    api(`/api/monster-drops${region ? `?region=${encodeURIComponent(region)}` : ""}`),
  ]);
  loot.query = "";
  loot.rank_guaranteed_drops ||= Object.fromEntries(
    guaranteedRanks.map(([key]) => [key, []]),
  );
  const state = {loot, drops};
  let currentRank = "guardian";
  const result = {
    title: "Loot and drops",
    description: "Tune Possible Rewards, guaranteed rank loot, boss unique rules, region drop pools, and difficulty bonuses in one place.",
    breadcrumbs: [["Administration", "status"], ["Loot and drops"]],
    html: "",
  };

  function draw() {
    $("#content").innerHTML = renderContent(state);
    $("#guaranteed-rank").value = currentRank;
    bind();
  }

  async function searchMaps(query) {
    const params = new URLSearchParams({q: query});
    if (state.loot.selected?.access_id) params.set("access_id", state.loot.selected.access_id);
    const fresh = await api(`/api/loot-rates?${params}`);
    state.loot.revision = fresh.revision;
    state.loot.maps = fresh.maps;
    state.loot.total = fresh.total;
    state.loot.query = query;
    // Only the results change, so unsaved edits in the rate form below survive.
    $("#loot-map-results").innerHTML = mapResults(state.loot);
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
    bindLootRates();
    bindBossRules();
    bindRegionDrops();
    bindDifficulty();
  }

  function bindLootRates() {
    $("#loot-rates-form").addEventListener("submit", async event => {
      event.preventDefault();
      const form = event.target;
      if (!form.reportValidity()) return;
      const values = new FormData(form);
      const defaults = Object.fromEntries(categories.map(([key]) => [
        key, Number(values.get(`default-${key}`)),
      ]));
      const accessRates = state.loot.selected ? Object.fromEntries(categories.map(([key]) => {
        const value = String(values.get(`override-${key}`) ?? "").trim();
        return [key, value === "" ? null : Number(value)];
      })) : {};
      const buttons = [...form.querySelectorAll("button")]; buttons.forEach(button => button.disabled = true);
      try {
        const reason = await confirmAction("Save loot rates?", "The new rates apply immediately to subsequent monster, gem, boss unique/set, and ingredient drops.", "Save rates");
        if (reason === null) return;
        const saved = await api("/api/loot-rates", {
          revision: state.loot.revision,
          defaults,
          access_id: state.loot.selected?.access_id || "",
          access_rates: accessRates,
          reason,
        });
        state.loot.revision = saved.revision;
        notice("Loot rates saved. New eligible drops use them immediately.");
        window.dispatchEvent(new Event("reload-page"));
      } catch (error) { if (form.isConnected) formError(error); }
      finally { buttons.forEach(button => button.disabled = false); }
    });
  }

  function bindBossRules() {
    $("#boss-drops-form").addEventListener("submit", async event => {
      event.preventDefault();
      const form = event.currentTarget;
      const values = new FormData(form);
      const boss_drops = {
        guaranteed_unique: form.querySelector("[name='guaranteed_unique']").checked,
        max_uniques_per_kill: Number(values.get("max_uniques_per_kill")),
        default_chance_percent: Number(values.get("default_chance_percent")),
      };
      const buttons = [...form.querySelectorAll("button")]; buttons.forEach(button => button.disabled = true);
      try {
        const reason = await confirmAction("Save boss drop rules?", "Guaranteed uniques and the per-kill maximum change future boss kills.", "Save boss rules");
        if (reason === null) return;
        const saved = await api("/api/monster-drops", { boss_drops, reason });
        state.drops.config = saved.config;
        notice("Boss drop rules saved.");
      } catch (error) { $("#boss-form-error").textContent = error.message; }
      finally { buttons.forEach(button => button.disabled = false); }
    });
  }

  function bindRegionDrops() {
    $("#region-select").addEventListener("change", event => {
      const value = event.target.value;
      location.hash = `#loot-rates${value ? `?region=${encodeURIComponent(value)}` : ""}`;
    });
    const form = $("#region-form");
    if (form.hidden) return;
    form.addEventListener("change", event => {
      if (event.target.matches("[data-enabled]")) {
        const input = form.querySelector(`[data-chance="${CSS.escape(event.target.dataset.enabled)}"]`);
        if (input) input.disabled = !event.target.checked;
      }
    });
    form.querySelectorAll(".class-filter-btn").forEach(btn => {
      btn.addEventListener("click", () => {
        const cls = btn.dataset.class;
        const aliases = {
          warrior: ["warrior", "dragonknight"],
          mage: ["mage", "spellweaver"],
          ranger: ["ranger"],
          dwarf: ["dwarf", "steammechanicus"],
        }[cls] || [];
        form.querySelectorAll(".drop-item-row").forEach(row => {
          const rowCls = (row.dataset.itemClass || "").toLowerCase().replace(/[^a-z]/g, "");
          row.style.display = cls === "all" || rowCls === "all" || aliases.some(alias => rowCls.includes(alias)) ? "" : "none";
        });
      });
    });
    form.querySelectorAll(".quick-chance-btn").forEach(btn => {
      btn.addEventListener("click", () => {
        form.querySelectorAll(".drop-item-row").forEach(row => {
          if (row.style.display === "none") return;
          const input = row.querySelector("input[data-chance]");
          if (input) input.value = btn.dataset.val;
        });
      });
    });
    form.querySelectorAll(".toggle-all-btn").forEach(btn => {
      btn.addEventListener("click", () => {
        const state_ = btn.dataset.state === "true";
        form.querySelectorAll(".drop-item-row").forEach(row => {
          if (row.style.display === "none") return;
          const checkbox = row.querySelector("input[data-enabled]");
          const input = row.querySelector("input[data-chance]");
          if (checkbox) checkbox.checked = state_;
          if (input) input.disabled = !state_;
        });
      });
    });
    form.addEventListener("submit", async event => {
      event.preventDefault();
      const items = [...form.querySelectorAll("[data-enabled]")].map(toggle => ({
        template_id: toggle.dataset.enabled,
        enabled: toggle.checked,
        chance_percent: Number(form.querySelector(`[data-chance="${CSS.escape(toggle.dataset.enabled)}"]`).value),
      }));
      const buttons = [...form.querySelectorAll("button")]; buttons.forEach(button => button.disabled = true);
      try {
        const reason = await confirmAction("Save region drop rules?", `Drop chances for ${state.drops.selected_region} change for future boss kills.`, "Save region");
        if (reason === null) return;
        const saved = await api("/api/monster-drops", {
          region: state.drops.selected_region,
          items,
          reason,
        });
        state.drops.config = saved.config;
        notice(`${state.drops.selected_region} drop rules saved.`);
      } catch (error) { $("#region-form-error").textContent = error.message; }
      finally { buttons.forEach(button => button.disabled = false); }
    });
  }

  function bindDifficulty() {
    $("#difficulty-form").addEventListener("submit", async event => {
      event.preventDefault();
      const form = event.currentTarget, values = new FormData(form), difficulty = {};
      for (let tier = 0; tier <= 10; tier++) {
        difficulty[String(tier)] = {
          item_find_bonus_percent: Number(values.get(`find_${tier}`)),
          currency_stack_multiplier: values.get(`coins_${tier}`) === "" ? null : Number(values.get(`coins_${tier}`)),
          rarity_weights: state.drops.config.difficulty[String(tier)].rarity_weights,
        };
      }
      const buttons = [...form.querySelectorAll("button")]; buttons.forEach(button => button.disabled = true);
      try {
        const reason = await confirmAction("Save difficulty bonuses?", "Item-find and currency scaling change for future kills per difficulty.", "Save bonuses");
        if (reason === null) return;
        const saved = await api("/api/monster-drops", { difficulty, reason });
        state.drops.config = saved.config;
        notice("Difficulty drop bonuses saved.");
      } catch (error) { $("#difficulty-form-error").textContent = error.message; }
      finally { buttons.forEach(button => button.disabled = false); }
    });
  }

  function renderGuaranteedItems() {
    const items = state.loot.rank_guaranteed_drops[currentRank] || [];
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
      const results = $("#rank-item-results");
      const query = requireSearchQuery($("#rank-item-query"), results);
      if (!query) return;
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
            const entries = state.loot.rank_guaranteed_drops[currentRank] || (state.loot.rank_guaranteed_drops[currentRank] = []);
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
        (state.loot.rank_guaranteed_drops[rank] || []).map(item => ({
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
        state.loot.rank_guaranteed_drops = Object.fromEntries(guaranteedRanks.map(([rank]) => [
          rank,
          (saved.config.rank_guaranteed_drops[rank] || []).map((item, index) => ({
            ...item,
            name: state.loot.rank_guaranteed_drops[rank]?.[index]?.name || item.template_id,
            category: state.loot.rank_guaranteed_drops[rank]?.[index]?.category || "",
            max_stack_size: state.loot.rank_guaranteed_drops[rank]?.[index]?.max_stack_size || 1,
          })),
        ]));
        state.drops.config = saved.config;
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
        if (state.loot.query) params.set("q", state.loot.query);
        const fresh = await api(`/api/loot-rates?${params}`);
        state.loot.revision = fresh.revision;
        state.loot.defaults = fresh.defaults;
        state.loot.selected = fresh.selected;
        state.loot.selected_overrides = fresh.selected_overrides;
        draw();
      } catch (error) { notice(error.message, true); }
    }));
  }

  result.html = renderContent(state);
  result.mount = bind;
  return result;
}
