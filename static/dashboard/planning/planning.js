(() => {
  const app = document.getElementById("planningApp");
  if (!app) return;

  const csrfToken = document.querySelector("[name='csrfmiddlewaretoken']")?.value || "";
  const monthLabel = document.getElementById("planningMonthLabel");
  const grid = document.getElementById("planningGrid");
  const prevBtn = document.getElementById("planningPrevMonth");
  const nextBtn = document.getElementById("planningNextMonth");
  const reloadBtn = document.getElementById("planningReloadBtn");
  const createForm = document.getElementById("planningCreateForm");
  const tagForm = document.getElementById("planningTagForm");
  const tagsList = document.getElementById("planningTagsList");
  const aiForm = document.getElementById("planningAiForm");
  const aiStatus = document.getElementById("planningAiStatus");
  const aiResult = document.getElementById("planningAiResult");

  function trackPixelEvent(eventName, payload = {}, custom = false) {
    const name = String(eventName || "").trim();
    if (!name) return;
    const safePayload = payload && typeof payload === "object" ? payload : {};
    if (typeof window.fbq === "function") {
      window.fbq(custom ? "trackCustom" : "track", name, safePayload);
    }
    if (typeof window.gtag === "function") {
      window.gtag("event", name, safePayload);
    }
  }

  let cursor = new Date();
  cursor.setDate(1);
  let items = [];

  const pad = (n) => String(n).padStart(2, "0");
  const monthKey = (d) => `${d.getFullYear()}-${pad(d.getMonth() + 1)}`;
  const escapeHtml = (value) =>
    String(value ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  const safeTagColor = (value) => (/^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$/.test(String(value || "").trim()) ? String(value).trim() : "#1f6feb");
  const fmtLocalInput = (iso) => {
    const d = new Date(iso);
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
  };

  // Build a Scheduler URL pre-filled from a planned calendar item (no double entry).
  const schedulerUrlForItem = (item) => {
    const p = new URLSearchParams();
    if (item.platform) p.set("platform", item.platform);
    if (item.connected_account_id) p.set("account_id", String(item.connected_account_id));
    if (item.caption) p.set("message", item.caption);
    if (item.start_at) {
      const sf = fmtLocalInput(item.start_at);
      if (sf && sf.indexOf("NaN") === -1) p.set("scheduled_for", sf);
    }
    p.set("planning_item", String(item.id));
    return "/dashboard/scheduler/?" + p.toString();
  };

  async function fetchJSON(url, options = {}) {
    const response = await fetch(url, options);
    const body = await response.json().catch(() => ({}));
    if (!response.ok) {
      throw new Error(body.error || body.details || "Request failed");
    }
    return body;
  }

  function statusClass(value) {
    return `status-${String(value || "draft").toLowerCase()}`;
  }

  function renderCalendar() {
    const year = cursor.getFullYear();
    const month = cursor.getMonth();
    monthLabel.textContent = cursor.toLocaleDateString(undefined, { month: "long", year: "numeric" });

    const firstDay = new Date(year, month, 1);
    const startWeekday = firstDay.getDay();
    const daysInMonth = new Date(year, month + 1, 0).getDate();

    grid.innerHTML = "";

    for (let i = 0; i < 42; i++) {
      const dateNum = i - startWeekday + 1;
      const cellDate = new Date(year, month, dateNum);
      const inMonth = dateNum >= 1 && dateNum <= daysInMonth;
      const cell = document.createElement("div");
      cell.className = `planning-cell ${inMonth ? "" : "is-muted"}`.trim();
      cell.dataset.date = `${cellDate.getFullYear()}-${pad(cellDate.getMonth() + 1)}-${pad(cellDate.getDate())}`;
      cell.innerHTML = `<div class="planning-cell-date">${cellDate.getDate()}</div><div class="planning-cell-items"></div>`;

      const itemsWrap = cell.querySelector(".planning-cell-items");
      if (inMonth) {
        const cellItems = items.filter((item) => {
          const d = new Date(item.start_at);
          return d.getFullYear() === year && d.getMonth() === month && d.getDate() === cellDate.getDate();
        });

        cellItems.forEach((item) => {
          const badge = document.createElement("button");
          badge.type = "button";
          badge.className = `planning-item ${statusClass(item.status)}`;
          badge.draggable = true;
          badge.dataset.id = String(item.id);
          badge.title = `${item.title}\n${item.platform} | ${item.status}\nClick to schedule this`;
          badge.textContent = `${item.title}`;
          badge.addEventListener("dragstart", (ev) => {
            badge.dataset.dragging = "1";
            ev.dataTransfer.setData("text/plain", String(item.id));
          });
          badge.addEventListener("dragend", () => { delete badge.dataset.dragging; });
          badge.addEventListener("click", () => {
            // Ignore the click that can fire at the end of a drag-to-move.
            if (badge.dataset.dragging === "1") return;
            window.location.href = schedulerUrlForItem(item);
          });
          const del = document.createElement("button");
          del.type = "button";
          del.className = "planning-item-delete";
          del.textContent = "×";
          del.title = `Delete "${item.title}"`;
          del.setAttribute("aria-label", `Delete ${item.title}`);
          del.addEventListener("click", async () => {
            if (!confirm(`Delete "${item.title}" from the planning calendar? This cannot be undone.`)) return;
            try {
              await fetchJSON(`/api/planning/calendar/${item.id}/`, {
                method: "DELETE",
                headers: { "X-CSRFToken": csrfToken },
              });
              items = items.filter((it) => it.id !== item.id);
              renderCalendar();
            } catch (err) {
              alert(`Delete failed: ${err.message}`);
            }
          });
          const row = document.createElement("div");
          row.className = "planning-item-row";
          row.append(badge, del);
          itemsWrap.appendChild(row);
        });

        cell.addEventListener("dragover", (ev) => ev.preventDefault());
        cell.addEventListener("drop", async (ev) => {
          ev.preventDefault();
          const id = Number(ev.dataTransfer.getData("text/plain"));
          if (!id) return;
          const targetDate = cell.dataset.date;
          const source = items.find((it) => it.id === id);
          if (!source || !targetDate) return;
          const sourceDate = new Date(source.start_at);
          if (Number.isNaN(sourceDate.getTime())) { alert("This item has an invalid date and cannot be moved."); return; }
          const [ty, tm, td] = targetDate.split("-").map(Number);
          // Send an explicit UTC instant; a bare local string would be read as UTC by the server.
          const nextStart = new Date(ty, tm - 1, td, sourceDate.getHours(), sourceDate.getMinutes()).toISOString();
          try {
            const updated = await fetchJSON(`/api/planning/calendar/${id}/`, {
              method: "PATCH",
              headers: {
                "Content-Type": "application/json",
                "X-CSRFToken": csrfToken,
              },
              body: JSON.stringify({ start_at: nextStart }),
            });
            items = items.map((it) => (it.id === id ? updated : it));
            renderCalendar();
          } catch (err) {
            alert(`Move failed: ${err.message}`);
          }
        });
      }

      grid.appendChild(cell);
    }
  }

  async function loadItems() {
    const payload = await fetchJSON(`/api/planning/calendar/?month=${monthKey(cursor)}`);
    items = payload.items || [];
    renderCalendar();
  }

  async function loadTags() {
    const payload = await fetchJSON(`/api/planning/tags/`);
    const tags = payload.tags || [];
    tagsList.innerHTML = "";
    const tagSelect = document.getElementById("planningTagSelect");
    const chosen = new Set(tagSelect ? Array.from(tagSelect.selectedOptions, (o) => o.value) : []);
    if (tagSelect) tagSelect.innerHTML = "";
    tags.forEach((tag) => {
      const pill = document.createElement("span");
      pill.className = "planning-tag-pill";
      pill.style.setProperty("--tag-color", safeTagColor(tag.color));
      pill.textContent = `${tag.name} (${tag.category})`;
      tagsList.appendChild(pill);
      if (tagSelect) {
        const option = document.createElement("option");
        option.value = String(tag.id);
        option.textContent = `${tag.name} (${tag.category})`;
        option.selected = chosen.has(option.value);
        tagSelect.appendChild(option);
      }
    });
    if (tagSelect && !tags.length) {
      const empty = document.createElement("option");
      empty.disabled = true;
      empty.textContent = "No pillars or tags yet. Create one below.";
      tagSelect.appendChild(empty);
    }
  }

  const calendarLoadFailed = (err) => {
    console.error(err);
    if (monthLabel) monthLabel.textContent = "Calendar unavailable. Click Reload to retry.";
  };

  prevBtn?.addEventListener("click", async () => {
    cursor = new Date(cursor.getFullYear(), cursor.getMonth() - 1, 1);
    try { await loadItems(); } catch (err) { calendarLoadFailed(err); }
  });

  nextBtn?.addEventListener("click", async () => {
    cursor = new Date(cursor.getFullYear(), cursor.getMonth() + 1, 1);
    try { await loadItems(); } catch (err) { calendarLoadFailed(err); }
  });

  reloadBtn?.addEventListener("click", async () => {
    try { await loadItems(); await loadTags(); } catch (err) { calendarLoadFailed(err); }
  });

  createForm?.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const formData = new FormData(createForm);
    const tagIds = formData
      .getAll("tag_ids")
      .map((v) => Number(v))
      .filter((v) => Number.isFinite(v) && v > 0);

    const startLocal = String(formData.get("start_at") || "");
    const startDate = new Date(startLocal);
    const body = {
      title: String(formData.get("title") || "").trim(),
      start_at: Number.isNaN(startDate.getTime()) ? startLocal : startDate.toISOString(),
      platform: String(formData.get("platform") || "both"),
      status: String(formData.get("status") || "draft"),
      caption: String(formData.get("caption") || ""),
      notes: String(formData.get("notes") || ""),
      tag_ids: tagIds,
    };

    try {
      await fetchJSON(`/api/planning/calendar/create/`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-CSRFToken": csrfToken,
        },
        body: JSON.stringify(body),
      });
      createForm.reset();
      resetStartInput();
      await loadItems();
    } catch (err) {
      alert(`Create failed: ${err.message}`);
    }
  });

  tagForm?.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const formData = new FormData(tagForm);
    const body = {
      name: String(formData.get("name") || "").trim(),
      category: String(formData.get("category") || "tag"),
      color: String(formData.get("color") || "#1f6feb"),
    };
    try {
      await fetchJSON(`/api/planning/tags/create/`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-CSRFToken": csrfToken,
        },
        body: JSON.stringify(body),
      });
      tagForm.reset();
      await loadTags();
    } catch (err) {
      alert(`Tag create failed: ${err.message}`);
    }
  });

  aiForm?.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const formData = new FormData(aiForm);
    const submitBtn = aiForm.querySelector("button[type='submit']");
    const body = {
      niche: String(formData.get("niche") || "").trim(),
      goal: String(formData.get("goal") || "").trim(),
      language: String(formData.get("language") || "English"),
      platform: String(formData.get("platform") || "both"),
      duration_days: Number(formData.get("duration_days") || 30),
      save_to_calendar: formData.get("save_to_calendar") === "on",
    };
    const accountId = Number(formData.get("account_id") || 0);
    if (accountId > 0) body.account_id = accountId;
    try {
      if (submitBtn) submitBtn.disabled = true;
      if (aiStatus) aiStatus.textContent = `Writing your ${body.duration_days}-day plan with captions and festivals. This can take a minute...`;
      const payload = await fetchJSON(`/api/planning/ai-calendar/`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-CSRFToken": csrfToken,
        },
        body: JSON.stringify(body),
      });
      const plan = payload.plan || {};
      const rows = Array.isArray(plan.calendar_items) ? plan.calendar_items : [];
      const saved = Array.isArray(payload.saved_item_ids) ? payload.saved_item_ids.length : 0;
      if (aiStatus) {
        aiStatus.textContent = `Plan ready${payload.account_context?.page_name ? ` for ${payload.account_context.page_name}` : ""}: ${rows.length} posts.` +
          (saved ? ` ${saved} drafts added to your calendar.` : "");
      }
      const festivals = Array.isArray(plan.festivals) ? plan.festivals : [];
      const fmtDate = (iso) => {
        const d = new Date(`${iso}T00:00:00`);
        return Number.isNaN(d.getTime()) ? iso : d.toLocaleDateString(undefined, { weekday: "short", day: "numeric", month: "short" });
      };
      if (aiResult) {
        aiResult.innerHTML = `
          <article class="ai-report-card">
            <h3>Strategy summary</h3>
            <p>${escapeHtml(plan.strategy_summary || "-")}</p>
            <p><strong>Cadence:</strong> ${escapeHtml(plan.cadence_recommendation || "-")}</p>
            <p><strong>Best time:</strong> ${escapeHtml(plan.best_time_recommendation || "-")}</p>
            ${festivals.length ? `<p><strong>Festivals covered:</strong> ${festivals.map((f) => escapeHtml(`${f.name} (${fmtDate(f.date)})`)).join(", ")}</p>` : ""}
          </article>
          <div class="planning-ai-list">
            ${rows
              .map(
                (row) => `
                  <article class="planning-ai-item${row.festival ? " is-festival" : ""}">
                    <p class="eyebrow">${escapeHtml(row.day_label || "")} · ${escapeHtml(fmtDate(row.date || ""))} · ${escapeHtml(row.post_time || "")}</p>
                    ${row.festival ? `<span class="planning-festival-badge">${escapeHtml(row.festival)}</span>` : ""}
                    <h3>${escapeHtml(row.post_type || "-")} | ${escapeHtml(row.platform || "-")}</h3>
                    <p><strong>Topic:</strong> ${escapeHtml(row.topic || "-")}</p>
                    ${row.caption ? `<p class="planning-ai-caption">${escapeHtml(row.caption)}</p>` : `<p><strong>Hook:</strong> ${escapeHtml(row.hook || "-")}</p>`}
                    ${row.hashtags ? `<p class="planning-ai-tags">${escapeHtml(row.hashtags)}</p>` : ""}
                  </article>
                `
              )
              .join("")}
          </div>
        `;
      }
      if (saved && rows[0]?.date) {
        const first = new Date(`${rows[0].date}T00:00:00`);
        cursor = new Date(first.getFullYear(), first.getMonth(), 1);
        await loadItems();
      }
      trackPixelEvent("AIPlannerGenerated", {
        platform: body.platform,
        duration_days: body.duration_days,
        language: body.language,
        has_account_context: Boolean(body.account_id),
        generated_items: rows.length,
        saved_items: saved,
      }, true);
    } catch (err) {
      if (aiStatus) aiStatus.textContent = `AI planner unavailable: ${err.message}`;
      if (aiResult) aiResult.innerHTML = "<p class='ai-output-empty'>Unable to generate AI content calendar.</p>";
    } finally {
      if (submitBtn) submitBtn.disabled = false;
    }
  });

  // reset() empties the datetime field; refill it so the next item has a valid default time.
  function resetStartInput() {
    const input = createForm?.querySelector("[name='start_at']");
    if (input) input.value = fmtLocalInput(new Date().toISOString());
  }

  (async () => {
    resetStartInput();
    try {
      await loadItems();
      await loadTags();
    } catch (err) {
      calendarLoadFailed(err);
    }
  })();
})();
