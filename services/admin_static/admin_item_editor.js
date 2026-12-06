import { $, esc, rarities, api, section, status, notice, announce, confirmAction, debounce, navigate, routeInfo } from "./admin_ui.js";

// Edits an equipment item's enchantments, their tiers and its base-stat roll.
// Every change is previewed by the server, which computes values with the
// combat code, so the numbers shown are the ones the game applies.

const percent = value => `${(Number(value) * 100).toFixed(1).replace(/\.0$/, "")}%`;
const gamePercent = value => `${Math.round(Number(value) * 100)}%`;
const range = ([low, high]) => low === high ? percent(low) : `${percent(low)}–${percent(high)}`;
const tierLabel = (tier, factors) => `Tier ${tier.tier}${tier.name ? ` · ${tier.name}` : ""} · ${range(factors)}`;
const editable = ({template_id, value, game_quality, tier, kind, origin_item_level}) => ({
  template_id, value, game_quality, tier, kind, origin_item_level,
});
const qualityValue = entry => Number.isFinite(entry.game_quality) ? entry.game_quality : entry.value;
const gradeClasses = ["grade-standard", "grade-silver", "grade-gold", "grade-platinum"];
const qualityGrade = value => {
  // Grade the same whole-number percentage the editor displays. Otherwise a
  // 94.6% roll is shown as 95% but keeps the Gold color instead of Platinum.
  const quality = Math.min(100, Math.max(0, Math.round((Number(value) || 0) * 100)));
  // Keep the former meter's 34%/80% cutoffs and reserve the top 5% for platinum.
  if (quality >= 95) return {name: "platinum", label: "Platinum"};
  if (quality >= 80) return {name: "gold", label: "Gold"};
  if (quality >= 34) return {name: "silver", label: "Silver"};
  return {name: "standard", label: "Standard"};
};
const applyGrade = (element, grade) => {
  if (!element) return;
  element.classList.remove(...gradeClasses);
  if (grade) element.classList.add(`grade-${grade.name}`);
};

export function itemEditorSection(doc) {
  if (!doc.editable) return "";
  const notes = (doc.online ? status("Online", "good") : status("Offline")) + " · " + [
    doc.online ? "Saving sends the item to the game client at once." : "Saving updates the character's save.",
    doc.equipped && doc.online ? "Equipped, so combat stats are recalculated on save." : ""].filter(Boolean).join(" ");
  return section("Stats editor", `<form id="item-editor" class="item-editor" novalidate>
    <p class="help editor-note">${notes} Enchantment percentages measure the full game-quality range for this item's slot and stat. At 100%, the editor selects a stronger compatible R225 template when the current one cannot reach the game's maximum.</p>
    <fieldset class="form-section"><legend>Base stats</legend>
      <div class="form-grid">
        <label>Base tier<select name="base_tier"></select><small data-base-tier-label></small><small>Bounds every tier-scaled base stat for this ${esc(doc.item.rarity_name)} item.</small></label>
        <div class="roll-field"><label for="base-target">Base roll</label>
          <div class="roll-control"><input id="base-target" name="base_target" type="range" min="0" max="100" step="1" aria-describedby="base-target-help">
            <input name="base_target_number" type="number" min="0" max="100" step="1" aria-label="Base roll percent"><span aria-hidden="true">%</span></div>
          <small id="base-target-help">Picks the closest of the 16,384 rolls the game can give this item. The first search takes a few seconds.</small></div>
      </div>
      <div id="base-stats"></div>
      <p class="help seed-line">Roll seed <input name="base_seed" type="number" min="1" max="${doc.options.max_seed}" step="1" aria-label="Base roll seed">
        <button type="button" class="secondary" data-action="random-seed">Random roll</button></p>
    </fieldset>
    <fieldset class="form-section"><legend>Enchantments</legend>
      <div class="toolbar enchant-tools">
        <button type="button" class="secondary" data-action="max-quality" title="Set every enchantment to the top of its native game-quality range">Max every roll</button>
        <select name="all_tiers" aria-label="Tier for every enchantment"></select>
        <button type="button" class="secondary" data-action="apply-tier">Set every tier</button>
        <span class="spacer"></span><span class="list-count" id="enchant-count"></span>
      </div>
      <ol id="enchant-list" class="enchant-list"></ol>
      <p class="help">${doc.options.rolled_count == null ? "This rarity carries a fixed enchantment set." : `${esc(doc.item.rarity_name)} items roll ${doc.options.rolled_count} random enchantment${doc.options.rolled_count === 1 ? "" : "s"}.`}
        An enchantment can come from equipment of a different rarity. Up to ${doc.options.max_enchantments} are allowed.</p>
      <button type="button" class="secondary" data-action="add">Add enchantment</button>
    </fieldset>
    <p id="item-editor-error" class="error-text" role="alert"></p>
    <div class="editor-actions"><span id="editor-state" class="muted" aria-live="polite">No changes</span>
      <button type="button" class="secondary" data-action="reset">Reset changes</button>
      <button type="submit">Save item</button></div>
  </form>`);
}

export function bindItemEditor(doc, characterId) {
  const form = $("#item-editor");
  if (!form) return;
  const path = `/api/characters/${characterId}/inventory/${doc.item.item_id}/editor`;
  const options = doc.options, tiers = new Map(options.tiers.map(tier => [tier.tier, tier]));
  const choices = new Map(options.enchantments.map(choice => [choice.template_id, choice]));
  const duplicateNames = new Set(options.enchantments.map(c => c.name).filter((name, i, all) => all.indexOf(name) !== i));
  const saved = {base_enchantment_tier: doc.base.tier, base_seed: doc.base.seed, enchantments: doc.enchantments.map(editable)};
  let draft = structuredClone(saved), target = null, request = 0, pending = null;
  const fields = form.elements;

  const choiceLabel = choice => {
    const quality = Number.isFinite(choice.max_game_quality)
      ? ` · game quality up to ${gamePercent(choice.max_game_quality)}`
      : "";
    const label = `${choice.summary ? `${choice.name} — up to ${choice.summary}` : choice.name}${quality}`;
    return duplicateNames.has(choice.name) ? `${label} (${choice.template_id})` : label;
  };
  const tierOptions = (kind, selected) => options.tiers.map(tier =>
    `<option value="${tier.tier}" ${tier.tier === selected ? "selected" : ""}>${esc(tierLabel(tier, tier.factors[kind] || tier.factors[0]))}</option>`).join("");
  const originBounds = entry => choices.get(entry.template_id)?.origins?.[entry.kind];
  const fitOrigin = entry => {
    const choice = choices.get(entry.template_id);
    if (!choice) return;
    if (!originBounds(entry)) entry.kind = choice.default_origin_rarity;
    const [low, high] = originBounds(entry);
    entry.origin_item_level = Math.max(low, Math.min(high, entry.origin_item_level || doc.item.item_level));
  };
  const updateBaseTierLabel = () => {
    form.querySelector("[data-base-tier-label]").textContent = `Tier ${draft.base_enchantment_tier}`;
  };
  const updateRowGrades = (row, entry, lines = null) => {
    const qualities = lines?.filter(line => Number.isFinite(line.quality)).map(line => line.quality) || [];
    const quality = qualities.length ? Math.min(...qualities) : undefined;
    const grade = quality === undefined ? null : qualityGrade(quality);
    const rollBadge = row.querySelector("[data-roll-grade]");
    const tierSelect = row.querySelector('[data-field="tier"]');
    const usesTierFactor = Boolean(choices.get(entry.template_id)?.tier_factor);
    applyGrade(rollBadge, grade);
    rollBadge.textContent = grade
      ? `${grade.label} · ${gamePercent(quality)} game quality`
      : lines ? "" : "Updating game quality…";
    applyGrade(row.querySelector('[data-field="game_quality_number"]'), grade);
    applyGrade(row.querySelector('[data-field="game_quality"]'), grade);
    tierSelect.disabled = !usesTierFactor;
    row.querySelector("[data-tier-label]").textContent = usesTierFactor
      ? `Tier ${entry.tier}`
      : "This enchantment does not use tiers";
  };

  fields.base_tier.innerHTML = options.base_tiers.map(tier =>
    `<option value="${tier.tier}">${esc(tierLabel(tier, tier.range))}</option>`).join("");
  fields.base_tier.value = String(draft.base_enchantment_tier);
  fields.all_tiers.innerHTML = options.tiers.map(tier => `<option value="${tier.tier}">Tier ${tier.tier}${tier.name ? ` · ${esc(tier.name)}` : ""}</option>`).join("");
  updateBaseTierLabel();
  const rolled = doc.base.stats.filter(stat => stat.roll !== null);
  const startQuality = rolled.length ? Math.round(rolled.reduce((sum, stat) => sum + stat.quality, 0) / rolled.length * 100) : 100;
  fields.base_target.value = fields.base_target_number.value = startQuality;
  form.querySelector(".roll-field").hidden = form.querySelector(".seed-line").hidden = !rolled.length;

  function enchantmentRow(entry, index) {
    const choice = choices.get(entry.template_id);
    const [minimumLevel, maximumLevel] = originBounds(entry) || [entry.origin_item_level, entry.origin_item_level];
    return `<li class="enchant-row" data-index="${index}">
      <label class="enchant-name">Enchantment ${index + 1}<select data-field="template_id">${options.enchantments.map(c =>
        `<option value="${esc(c.template_id)}" ${c.template_id === entry.template_id ? "selected" : ""}>${esc(choiceLabel(c))}</option>`).join("")}</select>
        <small class="mono">${esc(entry.template_id)}</small></label>
      <label>Tier<select data-field="tier">${tierOptions(entry.kind, entry.tier)}</select><small data-tier-label></small></label>
      <label>Origin rarity<select data-field="kind">${rarities.map((name, value) =>
        choice?.origins?.[value] || value === entry.kind
          ? `<option value="${value}" ${value === entry.kind ? "selected" : ""}>${esc(name)}</option>`
          : "").join("")}</select>
        <small>Origin level</small><input data-field="origin_item_level" aria-label="Enchantment ${index + 1} origin level"
          type="number" min="${minimumLevel}" max="${maximumLevel}" value="${entry.origin_item_level}"></label>
      <div class="roll-field"><label for="roll-${index}">Game quality</label><div class="roll-control enchant-roll">
        <input id="roll-${index}" data-field="game_quality" type="range" min="0" max="1000" step="1" value="${Math.round(qualityValue(entry) * 1000)}">
        <input data-field="game_quality_number" type="number" min="0" max="100" step="0.1" value="${(qualityValue(entry) * 100).toFixed(1)}" aria-label="Enchantment ${index + 1} game quality percent"><span aria-hidden="true">%</span>
        <small data-roll-grade></small></div></div>
      <div class="enchant-result" data-result aria-live="polite"></div>
      <button type="button" class="text-button" data-action="remove" aria-label="Remove enchantment ${index + 1}">Remove</button>
    </li>`;
  }

  function renderRows(focusIndex = null) {
    $("#enchant-list").innerHTML = draft.enchantments.map(enchantmentRow).join("") ||
      '<li class="empty">No enchantments. Add one below.</li>';
    $("#enchant-count").textContent = `${draft.enchantments.length} of ${options.max_enchantments}`;
    form.querySelector('[data-action="add"]').disabled = draft.enchantments.length >= options.max_enchantments || !options.enchantments.length;
    form.querySelectorAll("[data-result]").forEach(cell => { cell.innerHTML = '<span class="muted">Updating…</span>'; });
    form.querySelectorAll(".enchant-row").forEach(row => updateRowGrades(row, draft.enchantments[Number(row.dataset.index)]));
    if (focusIndex !== null) form.querySelector(`.enchant-row[data-index="${focusIndex}"] select`)?.focus();
  }

  function showResults(result) {
    draft.enchantments = draft.enchantments.map((current, index) => {
      const applied = result.enchantments[index];
      return applied ? {
        ...current,
        template_id: applied.template_id,
        value: applied.value,
        game_quality: applied.game_quality,
        tier: applied.tier,
        kind: applied.kind,
        origin_item_level: applied.origin_item_level,
      } : current;
    });
    renderRows();
    fields.base_tier.value = String(draft.base_enchantment_tier);
    fields.base_seed.value = String(draft.base_seed);
    updateBaseTierLabel();
    $("#base-stats").innerHTML = !result.base.stats.length ? '<p class="muted">This item has no base stats.</p>' :
      `<div class="table-wrap"><table><thead><tr><th scope="col">Base stat</th><th scope="col">Value</th><th scope="col">Range at this tier</th><th scope="col">Roll quality</th></tr></thead><tbody>${
      result.base.stats.map((stat, i) => {
        const before = doc.base.stats[i];
        const moved = before && before.text !== stat.text;
        const grade = qualityGrade(stat.quality);
        const valueClasses = [moved ? "changed" : "", stat.quality === null ? "" : `grade-${grade.name}`].filter(Boolean).join(" ");
        return `<tr><td>${esc(stat.label)}<span class="sub">${esc(stat.name)}</span></td>
          <td><strong class="${valueClasses}" title="${stat.quality === null ? "Fixed value" : `${grade.label} roll quality`}">${esc(stat.text)}</strong>${moved ? `<span class="sub">was ${esc(before.text)}</span>` : ""}</td>
          <td>${esc(stat.range || "Fixed")}</td>
          <td>${stat.quality === null ? '<span class="muted">Fixed</span>' : qualityBar(stat.quality)}</td></tr>`;
      }).join("")}</tbody></table></div>`;
    form.querySelectorAll(".enchant-row").forEach(row => {
      const index = Number(row.dataset.index), lines = result.enchantments[index]?.lines || [];
      const entry = draft.enchantments[index];
      updateRowGrades(row, entry, lines);
      const renderedLines = lines.map(line => {
        const tint = line.tooltip_tint === "gold" || line.tooltip_tint === "unique"
          ? ` enchant-tint-${line.tooltip_tint}`
          : "";
        const quality = Number.isFinite(line.quality) ? ` (${gamePercent(line.quality)})` : "";
        return `<strong class="enchant-value${tint}">${esc(line.text)}</strong> <span>${esc(line.label)}${quality}</span><small>${esc(line.range || "")}</small>`;
      }).join("");
      row.querySelector("[data-result]").innerHTML = renderedLines || '<span class="muted">—</span>';
    });
    const changes = describe();
    $("#editor-state").textContent = changes.length ? `${changes.length} unsaved change${changes.length === 1 ? "" : "s"}` : "No changes";
    form.querySelector('button[type="submit"]').disabled = !changes.length;
    form.querySelector('[data-action="reset"]').disabled = !changes.length && target === null;
  }

  function qualityBar(quality) {
    const value = Math.round(quality * 100);
    const grade = qualityGrade(quality);
    return `<span class="quality grade-${grade.name}" role="meter" aria-label="${grade.label} roll quality" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${value}"><span class="quality-track"><span style="width:${value}%"></span></span><strong>${grade.label} · ${value}%</strong></span>`;
  }

  const preview = debounce(() => { pending = load(); }, 250);
  async function load() {
    const id = ++request;
    $("#item-editor-error").textContent = "";
    $("#editor-state").textContent = target !== null ? "Searching rolls…" : "Updating preview…";
    try {
      const query = new URLSearchParams({draft: JSON.stringify(target === null ? draft : {...draft, base_target: target})});
      const result = await api(`${path}?${query}`);
      if (id !== request || !form.isConnected) return;
      if (target !== null) { draft.base_seed = result.base.seed; target = null; }
      showResults(result);
      announce($("#editor-state").textContent);
    } catch (error) {
      if (id !== request || !form.isConnected) return;
      $("#item-editor-error").textContent = error.message;
      $("#editor-state").textContent = "Preview failed";
    }
  }
  const changed = () => {
    request++;
    form.querySelector('button[type="submit"]').disabled = true;
    preview();
  };

  function describe() {
    const lines = [], name = id => choices.get(id)?.name || id;
    if (draft.base_enchantment_tier !== saved.base_enchantment_tier) lines.push(`base tier ${saved.base_enchantment_tier} → ${draft.base_enchantment_tier}`);
    if (draft.base_seed !== saved.base_seed) lines.push(`base roll seed ${saved.base_seed} → ${draft.base_seed}`);
    const count = Math.max(draft.enchantments.length, saved.enchantments.length);
    for (let i = 0; i < count; i++) {
      const before = saved.enchantments[i], after = draft.enchantments[i];
      if (!after) { lines.push(`removed ${name(before.template_id)}`); continue; }
      if (!before) { lines.push(`added ${name(after.template_id)} (tier ${after.tier}, game quality ${percent(qualityValue(after))})`); continue; }
      const parts = [];
      if (before.template_id !== after.template_id) parts.push(`${name(before.template_id)} → ${name(after.template_id)}`);
      if (before.tier !== after.tier) parts.push(`tier ${before.tier} → ${after.tier}`);
      if (before.kind !== after.kind) parts.push(`origin ${rarities[before.kind]} → ${rarities[after.kind]}`);
      if (before.origin_item_level !== after.origin_item_level) parts.push(`origin level ${before.origin_item_level} → ${after.origin_item_level}`);
      if (qualityValue(before) !== qualityValue(after)) parts.push(`game quality ${percent(qualityValue(before))} → ${percent(qualityValue(after))}`);
      if (parts.length) lines.push(`enchantment ${i + 1}: ${parts.join(", ")}`);
    }
    return lines;
  }

  form.addEventListener("input", event => {
    const element = event.target, row = element.closest(".enchant-row");
    if (row) {
      const entry = draft.enchantments[Number(row.dataset.index)];
      if (element.dataset.field === "game_quality") {
        entry.game_quality = Number(element.value) / 1000;
        row.querySelector('[data-field="game_quality_number"]').value = (entry.game_quality * 100).toFixed(1);
      } else if (element.dataset.field === "game_quality_number") {
        const value = Number(element.value);
        if (element.value === "" || !Number.isFinite(value)) return;
        entry.game_quality = Math.min(1, Math.max(0, Math.round(value * 10) / 1000));
        row.querySelector('[data-field="game_quality"]').value = Math.round(entry.game_quality * 1000);
      } else return;
      updateRowGrades(row, entry);
      changed();
    } else if (element.name === "base_target" || element.name === "base_target_number") {
      const value = Math.min(100, Math.max(0, Math.round(Number(element.value))));
      if (element.value === "" || !Number.isFinite(value)) return;
      fields.base_target.value = fields.base_target_number.value = value;
      target = value / 100;
      changed();
    }
  });
  form.addEventListener("change", event => {
    const element = event.target, row = element.closest(".enchant-row");
    if (row) {
      const index = Number(row.dataset.index), entry = draft.enchantments[index];
      if (element.dataset.field === "template_id") {
        entry.template_id = element.value;
        fitOrigin(entry);
        renderRows(index);
      } else if (element.dataset.field === "tier") entry.tier = Number(element.value);
      else if (element.dataset.field === "kind") {
        entry.kind = Number(element.value);
        fitOrigin(entry);
        renderRows();
        form.querySelector(`.enchant-row[data-index="${index}"] [data-field="kind"]`)?.focus();
      } else if (element.dataset.field === "origin_item_level") {
        const level = Number(element.value);
        const [low, high] = originBounds(entry) || [entry.origin_item_level, entry.origin_item_level];
        if (!Number.isInteger(level) || level < low || level > high) {
          element.value = entry.origin_item_level;
          return;
        }
        entry.origin_item_level = level;
      } else return;
      if (row.isConnected) updateRowGrades(row, entry);
      changed();
    } else if (element.name === "base_tier") {
      draft.base_enchantment_tier = Number(element.value);
      updateBaseTierLabel();
      changed();
    } else if (element.name === "base_seed") {
      const seed = Number(element.value);
      if (!Number.isInteger(seed) || seed < 1 || seed > options.max_seed) {
        $("#item-editor-error").textContent = `The roll seed must be a whole number from 1 to ${options.max_seed}.`;
        return;
      }
      draft.base_seed = seed; target = null;
      changed();
    }
  });
  form.addEventListener("click", event => {
    const button = event.target.closest("button[data-action]");
    if (!button) return;
    const action = button.dataset.action;
    if (action === "remove") {
      const index = Number(button.closest(".enchant-row").dataset.index);
      draft.enchantments.splice(index, 1);
      renderRows();
      (form.querySelector(`.enchant-row[data-index="${Math.min(index, draft.enchantments.length - 1)}"] select`) || form.querySelector('[data-action="add"]')).focus();
    } else if (action === "add") {
      const used = new Set(draft.enchantments.map(entry => entry.template_id));
      const choice = options.enchantments.find(c => !used.has(c.template_id)) || options.enchantments[0];
      const tier = draft.enchantments.at(-1)?.tier ?? 0;
      const entry = {
        template_id: choice.template_id, value: 1,
        game_quality: Number.isFinite(choice.max_game_quality) ? 1 : null,
        tier, kind: doc.item.rarity, origin_item_level: doc.item.item_level,
      };
      fitOrigin(entry);
      draft.enchantments.push(entry);
      renderRows(draft.enchantments.length - 1);
    } else if (action === "max-quality") {
      draft.enchantments.forEach(entry => {
        if (Number.isFinite(entry.game_quality)) entry.game_quality = 1;
        else entry.value = 1;
      });
      renderRows();
    } else if (action === "apply-tier") {
      const tier = Number(fields.all_tiers.value);
      draft.enchantments.forEach(entry => {
        if (choices.get(entry.template_id)?.tier_factor) entry.tier = tier;
      });
      renderRows();
    } else if (action === "random-seed") {
      draft.base_seed = 1 + Math.floor(Math.random() * options.max_seed); target = null;
    } else if (action === "reset") {
      draft = structuredClone(saved); target = null;
      fields.base_target.value = fields.base_target_number.value = startQuality;
      renderRows();
    }
    changed();
  });
  form.addEventListener("submit", async event => {
    event.preventDefault();
    const button = form.querySelector('button[type="submit"]');
    button.disabled = true;
    try {
      await pending;
      if (target !== null) { pending = load(); await pending; }
      const lines = describe();
      if (!lines.length) throw new Error("No changes to save.");
      const reason = await confirmAction("Save item stats?",
        `${doc.item.template_id} (item ${doc.item.item_id}): ${lines.join("; ")}.`, "Save item");
      if (reason === null) return;
      const result = await api(`/api/characters/${characterId}/inventory/${doc.item.item_id}/edit`,
        {changes: draft, reason});
      notice(`Saved ${result.template_id} (item ${result.item_id})${result.online ? " and sent it to the game client" : ""}.`);
      if (String(result.item_id) !== String(doc.item.item_id)) {
        const route = routeInfo();
        const path = route.path.replace(/\/inventory\/[^/]+$/, `/inventory/${encodeURIComponent(result.item_id)}`);
        if (path !== route.path) navigate(path, route.params);
        else window.dispatchEvent(new Event("reload-page"));
      } else window.dispatchEvent(new Event("reload-page"));
    } catch (error) {
      $("#item-editor-error").textContent = error.message;
      $("#item-editor-error").scrollIntoView({block: "nearest"});
    } finally { button.disabled = !describe().length; }
  });
  renderRows();
  showResults(doc);
}
