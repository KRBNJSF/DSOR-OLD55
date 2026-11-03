import { $, $$, esc, api, notice } from "./admin_ui.js";

const label = tier => ({0: "Normal", 1: "Painful", 2: "Grim", 3: "Fatal", 4: "Infernal I", 5: "Infernal II", 6: "Infernal III"}[tier]);
const reasonField = '<label>Reason / Açıklama<textarea name="reason" required minlength="3" maxlength="500" rows="2" placeholder="Değişiklik sebebi (denetim kaydı için)"></textarea></label>';

export async function monsterDropsPage(route) {
  const queryRegion = route.params.region || "";
  const data = await api(`/api/monster-drops${queryRegion ? `?region=${encodeURIComponent(queryRegion)}` : ""}`);
  const config = data.config;
  const bossDropsCfg = config.boss_drops || { guaranteed_unique: true, max_uniques_per_kill: 1, default_chance_percent: 15.0 };

  const difficultyRows = Array.from({length: 7}, (_, tier) => {
    const settings = config.difficulty[String(tier)];
    return `<tr><td>${label(tier)} <small>(tier ${tier})</small></td>
      <td><input name="find_${tier}" type="number" min="0" max="10000" step="0.1" value="${esc(settings.item_find_bonus_percent)}"></td>
      <td><input name="coins_${tier}" type="number" min="0" max="10000" step="0.1" placeholder="Database" value="${settings.currency_stack_multiplier == null ? "" : esc(settings.currency_stack_multiplier)}"></td></tr>`;
  }).join("");

  const regionOptions = data.regions.map(r => {
    const id = typeof r === "object" ? r.id : r;
    const name = typeof r === "object" ? r.name : r;
    return `<option value="${esc(id)}" ${id === data.selected_region ? "selected" : ""}>${esc(name)}</option>`;
  }).join("");

  const itemRows = data.items.map(item => {
    const itemClass = esc(item.class || "All");
    return `<tr data-item-class="${itemClass.toLowerCase()}" class="drop-item-row">
      <td>
        <label class="check">
          <input type="checkbox" data-enabled="${esc(item.template_id)}" ${item.enabled ? "checked" : ""}>
          <strong>${esc(item.name || item.template_id)}</strong>
        </label>
        <small><code>${esc(item.template_id)}</code> · <span class="badge">${esc(item.rarity)}</span> · ${item.class ? `<strong>${esc(item.class)}</strong>` : "Tüm Sınıflar"}</small>
      </td>
      <td style="width: 160px;">
        <div style="display:flex; align-items:center; gap:6px;">
          <input data-chance="${esc(item.template_id)}" type="number" min="0" max="100" step="0.1" value="${esc(item.chance_percent)}" ${item.enabled ? "" : "disabled"} style="width: 100px;">
          <span>%</span>
        </div>
      </td>
    </tr>`;
  }).join("");

  return {
    title: "Monster & Boss Drops",
    description: "Ara dünya boss droplarını, eşsiz item düşme oranlarını ve sınırlarını yapılandırın.",
    breadcrumbs: [["Monster drops", "monster-drops"]],
    html: `
      <section class="section">
        <div class="section-heading"><h2>Boss Eşsiz Drop Kuralları (Genel)</h2></div>
        <p class="help">Boss kesildiğinde tüm eşyaların aynı anda düşmesini engellemek ve garantili eşsiz düşme kuralını yönetmek için burayı kullanın.</p>
        <form id="boss-drops-form">
          <div class="form-grid">
            <label class="check" style="grid-column: span 2;">
              <input name="guaranteed_unique" type="checkbox" ${bossDropsCfg.guaranteed_unique ? "checked" : ""}>
              <strong>Garantili Eşsiz Drop (Guaranteed Drop):</strong> Boss kesildiğinde şans tutmasa bile listeden en az 1 adet eşsiz/set eşya garanti düşsün.
            </label>
            <label>
              Boss Başına Maksimum Eşsiz Sayısı (Max Uniques Per Kill)
              <input name="max_uniques_per_kill" type="number" min="1" max="10" value="${esc(bossDropsCfg.max_uniques_per_kill)}">
              <small class="muted">1 seçilirse boss öldüğünde en fazla 1 adet eşsiz düşer (tüm itemlerin aynı anda düşmesini engeller).</small>
            </label>
            <label>
              Varsayılan Drop Şansı (% Default Chance)
              <input name="default_chance_percent" type="number" min="0" max="100" step="0.1" value="${esc(bossDropsCfg.default_chance_percent)}">
              <small class="muted">Özel oran girilmemiş eşsiz eşyaların temel düşme ihtimali.</small>
            </label>
          </div>
          ${reasonField}
          <div class="form-actions"><button type="submit">Boss Genel Ayarlarını Kaydet</button></div>
        </form>
      </section>

      <section class="section">
        <div class="section-heading"><h2>Boss ve Bölge Drop Oranları</h2></div>
        <p class="help">Her bir Boss veya Bölge için düşebilecek Eşsiz / Set eşyaları ve düşme yüzdelerini ayrı ayrı ayarlayabilirsiniz.</p>
        <div style="margin-bottom: 16px;">
          <label><strong>Boss / Harita Bölgesi Seçin:</strong>
            <select id="region-select" style="font-size: 1.05rem; padding: 6px 10px; min-width: 340px;">
              <option value="">-- Bir Boss veya Bölge Seçin --</option>
              ${regionOptions}
            </select>
          </label>
        </div>

        <form id="region-form" ${data.selected_region ? "" : "hidden"}>
          <div style="display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:10px; margin-bottom:12px; padding:10px; background:var(--bg-card); border-radius:6px; border:1px solid var(--line);">
            <div style="display:flex; align-items:center; gap:6px; flex-wrap:wrap;">
              <span style="font-size:0.9rem; font-weight:600; margin-right:4px;">Sınıf Filtresi:</span>
              <button type="button" class="secondary class-filter-btn" data-class="all">Tümü</button>
              <button type="button" class="secondary class-filter-btn" data-class="warrior">Dragonknight</button>
              <button type="button" class="secondary class-filter-btn" data-class="mage">Spellweaver</button>
              <button type="button" class="secondary class-filter-btn" data-class="ranger">Ranger</button>
              <button type="button" class="secondary class-filter-btn" data-class="dwarf">Steammechanicus</button>
            </div>
            <div style="display:flex; align-items:center; gap:6px; flex-wrap:wrap;">
              <span style="font-size:0.9rem; font-weight:600; margin-right:4px;">Hızlı Ayar:</span>
              <button type="button" class="secondary quick-chance-btn" data-val="5">%5 Yap</button>
              <button type="button" class="secondary quick-chance-btn" data-val="10">%10 Yap</button>
              <button type="button" class="secondary quick-chance-btn" data-val="25">%25 Yap</button>
              <button type="button" class="secondary toggle-all-btn" data-state="true">Tümünü Aç</button>
              <button type="button" class="secondary toggle-all-btn" data-state="false">Tümünü Kapat</button>
            </div>
          </div>

          <div class="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>Eşsiz / Set Eşya (Unique / Set)</th>
                  <th>Düşme Şansı (%)</th>
                </tr>
              </thead>
              <tbody id="drop-items-tbody">
                ${itemRows || "<tr><td colspan='2'>Bu bölge için tanımlı eşsiz eşya bulunamadı.</td></tr>"}
              </tbody>
            </table>
          </div>
          ${reasonField}
          <div class="form-actions"><button type="submit">Bu Bölgenin Drop Oranlarını Kaydet</button></div>
        </form>
      </section>

      <section class="section">
        <div class="section-heading"><h2>Zorluk Derecesi Bonusları</h2></div>
        <form id="difficulty-form">
          <div class="table-wrap">
            <table>
              <thead>
                <tr><th>Zorluk Kademesi</th><th>Item-Find Bonusu (%)</th><th>Altın Çarpanı</th></tr>
              </thead>
              <tbody>${difficultyRows}</tbody>
            </table>
          </div>
          <div class="form-grid" style="margin-top:16px;">
            <label>Temel Şampiyon + Lider Sayısı<input name="elite_base" type="number" min="0" max="100" value="${esc(config.elite_population.base)}"></label>
            <label>Zorluk Başına Ekstra Elit<input name="elite_per_difficulty" type="number" min="0" max="100" value="${esc(config.elite_population.per_difficulty)}"></label>
            <label>İki Zorlukta Bir Ekstra Lider<input name="leaders_per_two" type="number" min="0" max="100" value="${esc(config.elite_population.leaders_per_two_difficulties)}"></label>
          </div>
          ${reasonField}
          <div class="form-actions"><button type="submit">Zorluk Ayarlarını Kaydet</button></div>
        </form>
      </section>`,
    mount: () => {
      // Region selection dropdown
      $("#region-select").addEventListener("change", event => {
        const region = event.target.value;
        location.hash = `#monster-drops${region ? `?region=${encodeURIComponent(region)}` : ""}`;
      });

      // Boss general drops form
      $("#boss-drops-form").addEventListener("submit", async event => {
        event.preventDefault();
        const form = event.currentTarget;
        const values = new FormData(form);
        const boss_drops = {
          guaranteed_unique: form.querySelector("[name='guaranteed_unique']").checked,
          max_uniques_per_kill: Number(values.get("max_uniques_per_kill")),
          default_chance_percent: Number(values.get("default_chance_percent"))
        };
        try {
          await api("/api/monster-drops", { boss_drops, reason: values.get("reason") });
          notice("Boss genel drop ayarları kaydedildi.");
        } catch (error) { notice(error.message, true); }
      });

      // Region drops form
      const regionForm = $("#region-form");
      if (regionForm) {
        regionForm.addEventListener("change", event => {
          if (event.target.matches("[data-enabled]")) {
            const input = regionForm.querySelector(`[data-chance="${CSS.escape(event.target.dataset.enabled)}"]`);
            if (input) input.disabled = !event.target.checked;
          }
        });

        // Class filters
        $$(".class-filter-btn").forEach(btn => {
          btn.addEventListener("click", () => {
            const cls = btn.dataset.class;
            $$(".drop-item-row").forEach(row => {
              const rowCls = row.dataset.itemClass || "";
              if (cls === "all" || rowCls.includes(cls) || rowCls === "all") {
                row.style.display = "";
              } else {
                row.style.display = "none";
              }
            });
          });
        });

        // Quick chance buttons
        $$(".quick-chance-btn").forEach(btn => {
          btn.addEventListener("click", () => {
            const val = btn.dataset.val;
            $$(".drop-item-row").forEach(row => {
              if (row.style.display !== "none") {
                const input = row.querySelector("input[data-chance]");
                if (input) input.value = val;
              }
            });
          });
        });

        // Toggle all buttons
        $$(".toggle-all-btn").forEach(btn => {
          btn.addEventListener("click", () => {
            const state = btn.dataset.state === "true";
            $$(".drop-item-row").forEach(row => {
              if (row.style.display !== "none") {
                const checkbox = row.querySelector("input[data-enabled]");
                const input = row.querySelector("input[data-chance]");
                if (checkbox) checkbox.checked = state;
                if (input) input.disabled = !state;
              }
            });
          });
        });

        // Submit region drops
        regionForm.addEventListener("submit", async event => {
          event.preventDefault();
          const form = event.currentTarget;
          const items = [...form.querySelectorAll("[data-enabled]")].map(toggle => ({
            template_id: toggle.dataset.enabled,
            enabled: toggle.checked,
            chance_percent: Number(form.querySelector(`[data-chance="${CSS.escape(toggle.dataset.enabled)}"]`).value)
          }));
          try {
            await api("/api/monster-drops", {
              region: data.selected_region,
              items,
              reason: new FormData(form).get("reason")
            });
            notice(`${data.selected_region} drop oranları başarıyla kaydedildi.`);
          } catch (error) { notice(error.message, true); }
        });
      }

      // Difficulty form
      $("#difficulty-form").addEventListener("submit", async event => {
        event.preventDefault();
        const form = event.currentTarget, values = new FormData(form), difficulty = {};
        for (let tier = 0; tier <= 6; tier++) {
          difficulty[String(tier)] = {
            item_find_bonus_percent: Number(values.get(`find_${tier}`)),
            currency_stack_multiplier: values.get(`coins_${tier}`) === "" ? null : Number(values.get(`coins_${tier}`))
          };
        }
        try {
          await api("/api/monster-drops", {
            difficulty,
            elite_population: {
              base: Number(values.get("elite_base")),
              per_difficulty: Number(values.get("elite_per_difficulty")),
              leaders_per_two_difficulties: Number(values.get("leaders_per_two"))
            },
            reason: values.get("reason")
          });
          notice("Zorluk ve elit ayarları kaydedildi.");
        } catch (error) { notice(error.message, true); }
      });
    }
  };
}
