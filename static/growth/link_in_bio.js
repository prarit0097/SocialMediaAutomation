(() => {
  const form = document.getElementById("bioForm");
  const preview = document.getElementById("bioPreview");
  if (!form || !preview) return;

  document.getElementById("bioAddLink")?.addEventListener("click", (ev) => {
    const next = form.querySelector(".gz-link-row[hidden]");
    if (next) {
      next.hidden = false;
      next.querySelector("input")?.focus();
    }
    if (!form.querySelector(".gz-link-row[hidden]")) ev.currentTarget.hidden = true;
  });

  // Live preview of name, bio, theme and link titles.
  const render = () => {
    const name = form.elements.display_name.value.trim();
    preview.querySelector("[data-preview-name]").textContent = name || "Your name";
    preview.querySelector("[data-preview-initial]").textContent = (name[0] || "P").toUpperCase();
    preview.querySelector("[data-preview-bio]").textContent = form.elements.bio.value.trim();
    const theme = form.querySelector("[name='theme']:checked")?.value || "sunrise";
    preview.className = preview.className.replace(/gz-theme-\S+/, `gz-theme-${theme}`);
    preview.querySelectorAll(".gz-bio-link").forEach((el) => el.remove());
    const titles = [...form.querySelectorAll(".gz-link-row")]
      .map((row) => row.querySelector("input").value.trim())
      .filter(Boolean);
    (titles.length ? titles : ["Your first link"]).forEach((title) => {
      const span = document.createElement("span");
      span.className = "gz-bio-link";
      span.textContent = title;
      preview.insertBefore(span, preview.querySelector(".gz-bio-made"));
    });
  };
  form.addEventListener("input", render);
  form.addEventListener("change", render);

  document.querySelectorAll("[data-copy]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(btn.dataset.copy);
        btn.textContent = "Copied";
      } catch (_err) {
        btn.textContent = "Copy failed";
      }
      setTimeout(() => (btn.textContent = "Copy link"), 1800);
    });
  });
})();
