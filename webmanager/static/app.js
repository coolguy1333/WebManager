document.querySelectorAll("form[data-confirm]").forEach((form) => {
  form.addEventListener("submit", (event) => {
    if (!window.confirm(form.dataset.confirm)) {
      event.preventDefault();
    }
  });
});

document.querySelectorAll("[data-confirm-button]").forEach((button) => {
  button.addEventListener("click", (event) => {
    if (!window.confirm(button.dataset.confirmButton)) {
      event.preventDefault();
    }
  });
});

document.querySelectorAll("form[data-loading]").forEach((form) => {
  form.addEventListener("submit", (event) => {
    if (event.defaultPrevented) {
      return;
    }

    // After this event, not during it: the browser builds what it sends once
    // the event is over, and leaves a disabled button's name=value out (which
    // is how "Reset to defaults" used to reset nothing).
    const pressed = event.submitter;
    window.setTimeout(() => {
      form.querySelectorAll('button[type="submit"]').forEach((button) => {
        button.disabled = true;
        button.classList.add("is-loading");
        button.setAttribute("aria-busy", "true");
        // The label is hidden behind the spinner, so say what is happening
        // to a screen reader ("Saving…", "Sending…").
        if (button === pressed && button.dataset.loadingText && !button.hasAttribute("aria-label")) {
          button.setAttribute("aria-label", button.dataset.loadingText);
          button.dataset.loadingLabel = "";
        }
      });
    }, 0);
  });
});

// Buttons disabled by data-loading stay disabled if the page is restored from
// the back/forward cache; re-enable them so the form can be used again.
window.addEventListener("pageshow", () => {
  document.querySelectorAll("button.is-loading").forEach((button) => {
    button.disabled = false;
    button.classList.remove("is-loading");
    button.removeAttribute("aria-busy");
    if ("loadingLabel" in button.dataset) {
      button.removeAttribute("aria-label");
      delete button.dataset.loadingLabel;
    }
  });
});

document.querySelectorAll(".flash-close").forEach((button) => {
  button.addEventListener("click", () => {
    button.closest(".flash")?.remove();
  });
});
document.querySelectorAll(".flash.success").forEach((flash) => {
  window.setTimeout(() => flash.remove(), 8000);
});

const connectPanel = document.querySelector("details#connect");
if (connectPanel && window.location.hash === "#connect") {
  connectPanel.open = true;
  connectPanel.querySelector("input")?.focus();
}

document.querySelector("[data-history-back]")?.addEventListener("click", () => {
  window.history.back();
});

document.querySelectorAll("[data-copy]:not([data-copy=''])").forEach((button) => {
  button.addEventListener("click", async () => {
    const original = button.textContent;
    try {
      await navigator.clipboard.writeText(button.dataset.copy);
      button.textContent = "Copied";
    } catch {
      button.textContent = "Copy failed";
    }
    window.setTimeout(() => {
      button.textContent = original;
    }, 1600);
  });
});

const slugifyPreview = (value) => value
  .toLowerCase()
  .replace(/[^a-z0-9]+/g, "-")
  .replace(/^-+|-+$/g, "")
  .slice(0, 48)
  .replace(/-+$/, "") || "site"; // cutting a long name can leave a dash at the end
const HOST_LABEL = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/;

// Filter rows in a folder list.
document.querySelectorAll("[data-folder-filter]").forEach((input) => {
  const scope = input.closest("section") || document;
  input.addEventListener("input", () => {
    const query = input.value.trim().toLowerCase();
    let visible = 0;
    scope.querySelectorAll("[data-folder-text]").forEach((row) => {
      row.hidden = Boolean(query) && !row.dataset.folderText.toLowerCase().includes(query);
      visible += row.hidden ? 0 : 1;
    });
    const empty = scope.querySelector("[data-folder-empty]");
    if (empty) {
      empty.hidden = visible > 0;
    }
  });
});

// Settings page: single-choice folder list.
document.querySelectorAll("[data-folder-option] input[type=radio]").forEach((radio) => {
  radio.addEventListener("change", () => {
    document.querySelectorAll("[data-folder-option]").forEach((row) => {
      row.classList.toggle("selected", row.querySelector("input").checked);
    });
  });
});

// ---------- Deploy page ----------
const deployForm = document.querySelector("[data-deploy-form]");
if (deployForm) {
  const rows = [...deployForm.querySelectorAll("[data-deploy-option]")];
  const domainSelect = deployForm.querySelector("[data-hosting-domain]");
  const submit = deployForm.querySelector("[data-deploy-submit]");
  const label = deployForm.querySelector("[data-deploy-label]");
  const summary = deployForm.querySelector("[data-deploy-summary]");
  const detail = deployForm.querySelector("[data-deploy-detail]");
  const help = deployForm.querySelector("[data-hosting-help]");
  const scheme = deployForm.dataset.publicScheme || "https";

  rows.forEach((row) => {
    const name = row.querySelector("[data-site-name]");
    const slug = row.querySelector("[data-slug-input]");
    // The subdomain follows the site name until the user edits it directly.
    if (slug) {
      slug.dataset.auto = String(slug.value === slugifyPreview(name.value));
      slug.addEventListener("input", () => {
        slug.dataset.auto = String(slug.value === "");
        update();
      });
      slug.addEventListener("blur", () => {
        if (!slug.value.trim()) {
          slug.dataset.auto = "true";
        }
        update();
      });
    }
    name.addEventListener("input", update);
    row.querySelector('input[name="selected"]').addEventListener("change", (event) => {
      if (rootMode() && event.target.checked) {
        rows.forEach((other) => {
          if (other !== row) {
            other.querySelector('input[name="selected"]').checked = false;
          }
        });
      }
      update();
      if (event.target.checked) {
        name.focus();
        name.select();
      }
    });
  });

  function rootMode() {
    return deployForm.querySelector('input[name="hosting_mode"]:checked')?.value === "root";
  }

  function update() {
    const option = domainSelect?.selectedOptions[0];
    const domain = option?.dataset.domain || "";
    const root = rootMode();
    const rootAvailable = option?.dataset.rootAvailable !== "false";
    const selected = rows.filter((row) => row.querySelector('input[name="selected"]').checked);
    const seen = new Map();
    let invalid = false;

    if (root && selected.length > 1) {
      selected.slice(1).forEach((row) => { row.querySelector('input[name="selected"]').checked = false; });
      selected.length = 1;
    }

    rows.forEach((row) => {
      const isSelected = selected.includes(row);
      const name = row.querySelector("[data-site-name]");
      const slug = row.querySelector("[data-slug-input]");
      const error = row.querySelector("[data-slug-error]");
      const suffix = row.querySelector("[data-domain-suffix]");
      const host = row.querySelector("[data-row-host]");
      const url = row.querySelector("[data-row-url]");
      row.classList.toggle("selected", isSelected);
      row.classList.toggle("root-mode", root);
      if (suffix) {
        suffix.textContent = `.${domain}`;
      }
      if (!domain) {
        return;
      }
      if (slug && slug.dataset.auto === "true") {
        slug.value = slugifyPreview(name.value || "site");
      }
      const label = slug ? slug.value.trim().toLowerCase() : "";
      let message = "";
      if (isSelected && !root) {
        if (!HOST_LABEL.test(label)) {
          message = "Use lowercase letters, numbers, and dashes.";
        } else if (seen.has(label)) {
          message = "Another selected folder uses this subdomain.";
        }
        seen.set(label, row);
      }
      if (slug) {
        slug.classList.toggle("invalid", Boolean(message));
        slug.setCustomValidity(message);
        slug.disabled = !isSelected || root;
      }
      if (error) {
        error.textContent = message;
      }
      invalid = invalid || Boolean(message);
      const hostname = root ? domain : `${label || "…"}.${domain}`;
      if (host) {
        host.textContent = hostname;
      }
      if (url) {
        url.textContent = `${scheme}://${hostname}`;
      }
    });

    deployForm.querySelectorAll("[data-domain-alias]").forEach((input) => {
      const isPrimary = input.value === domainSelect?.value;
      input.disabled = isPrimary;
      if (isPrimary) {
        input.checked = false;
      }
      input.closest("label").hidden = isPrimary;
      const note = input.closest("label").querySelector("[data-alias-note]");
      if (note) {
        note.textContent = root ? `Served at ${input.dataset.domainName}` : "Same subdomain";
      }
    });

    if (help) {
      help.textContent = root
        ? rootAvailable
          ? `Publishes exactly one folder at ${domain}.`
          : `${domain} is already used by ${option.dataset.rootSite || "another site"}. Pick another domain or use subdomains.`
        : "Each site gets its own subdomain, which you can edit below.";
      help.classList.toggle("error-text", root && !rootAvailable);
    }
    deployForm.querySelectorAll("[data-select-all]").forEach((button) => { button.disabled = root; });

    const count = selected.length;
    if (label) {
      label.textContent = count === 1 ? "1 site" : `${count} sites`;
    }
    if (summary) {
      summary.textContent = count ? `${count} folder${count === 1 ? "" : "s"} selected` : "No folders selected";
    }
    if (detail) {
      const hosts = selected.map((row) => row.querySelector("[data-row-host]")?.textContent).filter(Boolean);
      detail.textContent = hosts.length ? hosts.join(" · ") : count ? "Internal ports assigned automatically." : "Tick at least one folder above.";
    }
    const maxSites = deployForm.dataset.maxSites === undefined ? Infinity : Number(deployForm.dataset.maxSites);
    const overLimit = count > maxSites;
    if (overLimit && detail) {
      detail.textContent = `Your limit allows ${maxSites} more site${maxSites === 1 ? "" : "s"}. Untick ${count - maxSites}.`;
      detail.classList.add("error-text");
    } else {
      detail?.classList.remove("error-text");
    }
    submit.disabled = count === 0 || invalid || overLimit || (root && !rootAvailable);
  }

  deployForm.querySelector("[data-select-all]")?.addEventListener("click", () => {
    rows.filter((row) => !row.hidden).forEach((row) => { row.querySelector('input[name="selected"]').checked = true; });
    update();
  });
  deployForm.querySelector("[data-select-none]")?.addEventListener("click", () => {
    rows.forEach((row) => { row.querySelector('input[name="selected"]').checked = false; });
    update();
  });
  domainSelect?.addEventListener("change", update);
  deployForm.querySelectorAll('input[name="hosting_mode"]').forEach((input) => input.addEventListener("change", update));
  update();
}

// ---------- Settings page: main address ----------
const settingsHosting = document.querySelector("[data-settings-hosting-preview]");
if (settingsHosting) {
  const domainSelect = settingsHosting.querySelector("[data-hosting-domain]");
  const slug = settingsHosting.querySelector("[data-settings-slug]");
  const rootToggle = settingsHosting.querySelector("[data-root-toggle]");
  const url = settingsHosting.querySelector("[data-settings-hosting-url]");
  const help = settingsHosting.querySelector("[data-settings-hosting-help]");
  const row = settingsHosting.querySelector(".hostname-row");
  const submit = document.querySelector('.settings-form button[type="submit"]');
  const scheme = settingsHosting.dataset.publicScheme || "https";
  const updateSettingsHosting = () => {
    const option = domainSelect.selectedOptions[0];
    const domain = option?.dataset.domain || "";
    const root = rootToggle.checked;
    const rootAvailable = option?.dataset.rootAvailable !== "false";
    const label = slugifyPreview(slug.value || "site");
    row.classList.toggle("root-mode", root && Boolean(domain));
    rootToggle.disabled = !domain;
    let blocked = false;
    if (!domain) {
      url.textContent = "Internal port only";
      help.textContent = "Choose a domain to give this site a public address.";
    } else if (root) {
      url.textContent = `${scheme}://${domain}`;
      blocked = !rootAvailable;
      help.textContent = blocked
        ? `${domain} is already used by ${option.dataset.rootSite || "another site"}.`
        : "This site will own the bare domain. The subdomain is still used for alternate addresses.";
    } else {
      url.textContent = `${scheme}://${label}.${domain}`;
      help.textContent = slug.value && slug.value.toLowerCase() !== label ? `Saved as “${label}”.` : "";
    }
    help.classList.toggle("error-text", blocked);
    if (submit) {
      submit.disabled = blocked;
    }
  };
  [domainSelect, rootToggle].forEach((el) => el.addEventListener("change", updateSettingsHosting));
  slug.addEventListener("input", updateSettingsHosting);
  updateSettingsHosting();
}

// Generic list filtering: a search box plus optional tag radios per group.
const runFilter = (group) => {
  const input = document.querySelector(`[data-filter-input="${group}"]`);
  const query = (input?.value || "").trim().toLowerCase();
  const tag = document.querySelector(`input[data-filter-kind="${group}"]:checked`)?.value || "";
  let visible = 0;
  document.querySelectorAll(`[data-filter-item="${group}"]`).forEach((item) => {
    const text = (item.dataset.filterText || item.textContent).toLowerCase();
    const tags = (item.dataset.filterTags || "").split(" ");
    item.hidden = (Boolean(query) && !text.includes(query)) || (Boolean(tag) && !tags.includes(tag));
    visible += item.hidden ? 0 : 1;
  });
  const empty = document.querySelector(`[data-filter-empty="${group}"]`);
  if (empty) {
    empty.hidden = visible > 0;
  }
};
document.querySelectorAll("[data-filter-input]").forEach((input) => {
  input.addEventListener("input", () => runFilter(input.dataset.filterInput));
});
document.querySelectorAll("input[data-filter-kind]").forEach((input) => {
  input.addEventListener("change", () => runFilter(input.dataset.filterKind));
});

document.querySelectorAll("[data-permission-profile]").forEach((select) => {
  const form = select.closest("form");
  const customPermissions = form?.querySelector("[data-custom-permissions]");
  if (!customPermissions) {
    return;
  }
  const updateCustomPermissions = () => {
    customPermissions.hidden = select.value !== "custom";
  };
  select.addEventListener("change", updateCustomPermissions);
  updateCustomPermissions();
});

const sidebar = document.querySelector("[data-sidebar]");
const sidebarToggle = document.querySelector("[data-sidebar-toggle]");
const setSidebar = (open) => {
  sidebar?.classList.toggle("open", open);
  sidebarToggle?.setAttribute("aria-expanded", String(open));
  if (open) {
    sidebar?.querySelector("a, button")?.focus();
  }
};
sidebarToggle?.addEventListener("click", () => setSidebar(!sidebar?.classList.contains("open")));
document.querySelector("[data-sidebar-close]")?.addEventListener("click", () => setSidebar(false));
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && sidebar?.classList.contains("open")) {
    setSidebar(false);
    sidebarToggle?.focus();
  }
});

const aliasRows = document.querySelectorAll("[data-alias-row]");
const aliasPrimaryDomain = document.querySelector(".settings-form [data-hosting-domain]");
const aliasSiteSlug = document.querySelector('.settings-form input[name="slug"]');
const updateAliasRows = () => {
  const primaryId = aliasPrimaryDomain?.value || "";
  const slug = slugifyPreview(aliasSiteSlug?.value || "site");
  aliasRows.forEach((row) => {
    const enabled = row.querySelector("[data-alias-enabled]");
    const mode = row.querySelector("[data-alias-mode]");
    const prefix = row.querySelector("[data-alias-prefix]");
    const prefixWrap = row.querySelector("[data-alias-prefix-wrap]");
    const result = row.querySelector("[data-alias-result]");
    const summary = row.querySelector("[data-alias-summary]");
    const domain = row.querySelector(".alias-enable strong")?.textContent.trim() || "";
    const isPrimary = row.dataset.domainId === primaryId;
    row.classList.toggle("is-primary", isPrimary);

    if (isPrimary) {
      enabled.checked = false;
      enabled.disabled = true;
      mode.disabled = true;
      prefix.disabled = true;
      prefixWrap.hidden = true;
      result.textContent = "Main domain";
      summary.textContent = "Selected as the main domain";
      return;
    }

    enabled.disabled = false;
    const active = enabled.checked;
    mode.disabled = !active;
    const customSubdomain = mode.value === "subdomain";
    prefixWrap.hidden = !customSubdomain;
    prefix.disabled = !active || !customSubdomain;
    prefix.required = active && customSubdomain;
    row.classList.toggle("enabled", active);

    if (!active) {
      result.textContent = "Not connected";
      summary.textContent = "Not connected";
    } else if (mode.value === "root") {
      result.textContent = domain;
      summary.textContent = "Hosted at domain root";
    } else if (customSubdomain) {
      result.textContent = `${slugifyPreview(prefix.value || "subdomain")}.${domain}`;
      summary.textContent = "Custom subdomain";
    } else {
      result.textContent = `${slug}.${domain}`;
      summary.textContent = "Alternate address";
    }
  });
};
aliasRows.forEach((row) => {
  row.querySelector("[data-alias-enabled]")?.addEventListener("change", updateAliasRows);
  row.querySelector("[data-alias-mode]")?.addEventListener("change", updateAliasRows);
  row.querySelector("[data-alias-prefix]")?.addEventListener("input", updateAliasRows);
});
aliasPrimaryDomain?.addEventListener("change", updateAliasRows);
aliasSiteSlug?.addEventListener("input", updateAliasRows);
updateAliasRows();

const editor = document.querySelector(".code-editor");
if (editor) {
  const form = editor.closest("[data-editor-form]");
  const counter = document.querySelector("[data-character-count]");
  const initialValue = editor.value;
  let submitted = false;

  const updateCounter = () => {
    if (counter) {
      counter.textContent = editor.value.length.toLocaleString();
    }
  };

  editor.addEventListener("input", updateCounter);
  form?.addEventListener("submit", () => {
    submitted = true;
  });
  window.addEventListener("beforeunload", (event) => {
    if (!submitted && editor.value !== initialValue) {
      event.preventDefault();
      event.returnValue = "";
    }
  });

  // Tab indents; pressing Escape first lets Tab move focus out (keyboard users
  // are never trapped). execCommand keeps the browser's undo history intact.
  let releaseTab = false;
  editor.addEventListener("keydown", (event) => {
    if (event.key === "Escape") {
      releaseTab = true;
      return;
    }
    if (event.key === "Tab" && !event.shiftKey && !releaseTab) {
      event.preventDefault();
      if (!document.execCommand("insertText", false, "    ")) {
        const start = editor.selectionStart;
        editor.value = `${editor.value.slice(0, start)}    ${editor.value.slice(editor.selectionEnd)}`;
        editor.selectionStart = editor.selectionEnd = start + 4;
      }
      updateCounter();
      return;
    }
    releaseTab = false;
  });
}

// Sources: only show the auto-update interval when "Install automatically" is chosen.
document.querySelectorAll("[data-update-form]").forEach((form) => {
  const interval = form.querySelector("[data-auto-interval]");
  const sync = () => {
    const auto = form.querySelector('input[name="update_mode"]:checked')?.value === "auto";
    interval?.classList.toggle("is-hidden", !auto);
    interval?.querySelectorAll("input, select").forEach((input) => { input.disabled = !auto; });
  };
  form.querySelectorAll('input[name="update_mode"]').forEach((input) => input.addEventListener("change", sync));
  sync();
});

// Filter forms that apply as soon as a choice changes (analytics site/period).
document.querySelectorAll("form[data-autosubmit]").forEach((form) => {
  form.addEventListener("change", () => form.requestSubmit());
});

// ---------- Sites: search, status filter, and grouping ----------
const siteToolbar = document.querySelector("[data-site-toolbar]");
if (siteToolbar) {
  const list = document.querySelector(".sites-list");
  const rows = [...list.querySelectorAll("[data-site-row]")];
  const search = siteToolbar.querySelector("[data-site-search]");
  const groupSelect = siteToolbar.querySelector("[data-site-group]");
  const empty = list.querySelector("[data-site-empty]");
  const storageKey = "webmanager.sites.groupBy";
  try {
    const saved = window.localStorage.getItem(storageKey);
    if (saved !== null && groupSelect.querySelector(`option[value="${CSS.escape(saved)}"]`)) {
      groupSelect.value = saved;
    }
  } catch { /* storage unavailable */ }

  const apply = () => {
    const query = search.value.trim().toLowerCase();
    const terms = query.split(/\s+/).filter(Boolean);
    const status = siteToolbar.querySelector('input[name="site_status"]:checked')?.value || "all";
    const group = groupSelect.value;
    list.querySelectorAll(".list-group-head").forEach((head) => head.remove());

    const visible = rows.filter((row) => {
      const matches = terms.every((term) => row.dataset.search.includes(term))
        && (status === "all" || row.dataset.status === status);
      row.hidden = !matches;
      return matches;
    });

    let ordered = rows;
    if (group) {
      const key = `group${group[0].toUpperCase()}${group.slice(1)}`;
      ordered = [...rows].sort((a, b) => a.dataset[key].localeCompare(b.dataset[key], undefined, { sensitivity: "base" }));
      const counts = new Map();
      visible.forEach((row) => counts.set(row.dataset[key], (counts.get(row.dataset[key]) || 0) + 1));
      let current = null;
      ordered.forEach((row) => {
        list.insertBefore(row, empty);
        if (!row.hidden && row.dataset[key] !== current) {
          current = row.dataset[key];
          const head = document.createElement("div");
          head.className = "list-group-head";
          head.setAttribute("role", "row");
          const name = document.createElement("span");
          name.textContent = current;
          const badge = document.createElement("span");
          badge.className = "badge";
          badge.textContent = counts.get(current);
          head.append(name, badge);
          list.insertBefore(head, row);
        }
      });
    } else {
      ordered.forEach((row) => list.insertBefore(row, empty));
    }
    empty.hidden = visible.length > 0;
    try { window.localStorage.setItem(storageKey, group); } catch { /* ignore */ }
  };

  search.addEventListener("input", apply);
  groupSelect.addEventListener("change", apply);
  siteToolbar.querySelectorAll('input[name="site_status"]').forEach((input) => input.addEventListener("change", apply));
  list.querySelector("[data-site-reset]")?.addEventListener("click", () => {
    search.value = "";
    siteToolbar.querySelector('input[name="site_status"][value="all"]').checked = true;
    apply();
  });
  // The "Needs attention" stat jumps straight to the filtered list.
  document.querySelector("[data-show-attention], .stats .stat.danger")?.addEventListener("click", () => {
    siteToolbar.querySelector('input[name="site_status"][value="attention"]').checked = true;
    apply();
    list.scrollIntoView({ behavior: "smooth", block: "start" });
  });
  apply();
}

// Runs `task` now and then every `every` ms while the tab is visible, never
// starting one while the last is still waiting for the server (a slow server
// would otherwise be buried in requests). With `again`, it also runs once
// about a second in: the server's first reading of a busy figure needs a
// moment, so the page fills in without waiting a whole interval.
const poll = (task, { every = 2000, again = false } = {}) => {
  let running = false;
  const tick = async () => {
    if (running || document.hidden) return;
    running = true;
    try { await task(); } finally { running = false; }
  };
  tick();
  if (again) window.setTimeout(tick, 1000);
  window.setInterval(tick, every);
};

// ---------- System: live resource usage ----------
const metricsPanel = document.querySelector("[data-metrics]");
if (metricsPanel) {
  const formatBytes = (value) => {
    if (value === null || value === undefined) return "n/a";
    const units = [["TB", 1099511627776], ["GB", 1073741824], ["MB", 1048576]];
    for (const [unit, size] of units) {
      if (value >= size) return `${(value / size).toFixed(1)} ${unit}`;
    }
    return `${Math.round(value / 1024)} KB`;
  };
  const set = (name, value) => {
    const el = metricsPanel.querySelector(`[data-metric="${name}"]`);
    if (el && value !== null && value !== undefined) el.textContent = value;
  };
  const setMeter = (resource, percent) => {
    const fill = metricsPanel.querySelector(`[data-resource="${resource}"] [data-meter-fill]`);
    if (!fill || percent === null || percent === undefined) return;
    fill.setAttribute("width", String(Math.min(100, percent)));
    fill.classList.toggle("warm", percent >= 75 && percent < 90);
    fill.classList.toggle("hot", percent >= 90);
  };
  const live = metricsPanel.querySelector("[data-metrics-live]");
  const meshLive = document.querySelector("[data-mesh-live]");
  const setMesh = (row, name, value) => {
    const el = row.querySelector(`[data-mesh-stat="${name}"]`);
    if (el && value !== null && value !== undefined) el.textContent = value;
  };
  const refreshMesh = (peers) => {
    if (!Array.isArray(peers)) return;
    const byUrl = new Map(peers.map((peer) => [peer.url, peer]));
    document.querySelectorAll("[data-mesh-row]").forEach((row) => {
      const peer = byUrl.get(row.dataset.peerUrl);
      if (!peer) return;
      const statusCell = row.querySelector('[data-mesh-stat="status"]');
      if (statusCell) {
        const badge = document.createElement("span");
        const dot = document.createElement("span");
        dot.className = "dot";
        badge.append(dot);
        if (peer.reachable) {
          badge.className = "badge badge-success";
          badge.append("Online");
        } else if (peer.checked_at) {
          badge.className = "badge badge-danger";
          badge.title = peer.error || "";
          badge.append("Unreachable");
        } else {
          badge.className = "badge";
          badge.textContent = "Checking…";
        }
        statusCell.replaceChildren(badge);
      }
      const problem = row.querySelector("[data-mesh-problem]");
      if (problem) {
        const failed = !peer.reachable && Boolean(peer.checked_at);
        problem.hidden = !failed;
        if (failed) {
          const seen = peer.last_seen ? ` Last seen ${peer.last_seen}.` : " Never reached yet.";
          problem.textContent = (peer.hint || peer.error || "") + seen;
        }
      }
      row.toggleAttribute("data-mesh-empty", !peer.version && !peer.sites && (peer.cpu_percent === null || peer.cpu_percent === undefined));
      setMesh(row, "version", peer.version || "—");
      const ownVersion = row.closest("[data-own-version]")?.dataset.ownVersion || "";
      const updating = ["requested", "testing", "backing_up", "installing"].includes(peer.update_state);
      const updateForm = row.querySelector("[data-mesh-update]");
      const updatingBadge = row.querySelector("[data-mesh-updating]");
      const updateFailed = row.querySelector("[data-mesh-update-failed]");
      if (updatingBadge) updatingBadge.hidden = !updating;
      if (updateForm && !updateForm.querySelector('[aria-busy="true"]')) {
        updateForm.hidden = !ownVersion || !peer.reachable || !peer.version || peer.version === ownVersion || updating;
      }
      if (updateFailed) updateFailed.hidden = peer.update_state !== "error" || peer.version === ownVersion;
      // A change to its app hosting finished: show the result (and the right button).
      const manage = row.querySelector("[data-mesh-manage]");
      if (manage && manage.hasAttribute("data-apps-busy") && !["requested", "running"].includes(peer.apps_change)
          && peer.reachable && !document.querySelector('[aria-busy="true"]')) {
        window.location.reload();
      }
      setMesh(row, "sites", peer.sites ? `${peer.sites.running}/${peer.sites.total} running` : "—");
      setMesh(row, "apps", peer.apps ? `${peer.apps.running}/${peer.apps.total} running` : (peer.apps_enabled === false ? "Off" : "—"));
      setMesh(row, "cpu", peer.cpu_percent !== null && peer.cpu_percent !== undefined ? `${peer.cpu_percent}%` : "—");
      setMesh(row, "memory", peer.memory_percent !== null && peer.memory_percent !== undefined ? `${peer.memory_percent}%` : "—");
      setMesh(row, "disk", peer.disk_percent !== null && peer.disk_percent !== undefined ? `${peer.disk_percent}%` : "—");
    });
  };
  const refresh = async () => {
    if (document.hidden) return;
    try {
      const response = await fetch(metricsPanel.dataset.metricsUrl, { credentials: "same-origin", headers: { Accept: "application/json" } });
      if (!response.ok) throw new Error(String(response.status));
      const m = await response.json();
      set("cpu_percent", m.cpu_percent);
      setMeter("cpu", m.cpu_percent);
      if (m.load) set("load", m.load.join(" / "));
      if (m.memory) {
        set("memory_percent", m.memory.percent);
        set("memory_used", formatBytes(m.memory.used));
        setMeter("memory", m.memory.percent);
      }
      if (m.disk) {
        set("disk_percent", m.disk.percent);
        set("disk_free", formatBytes(m.disk.free));
        setMeter("disk", m.disk.percent);
      }
      set("process_memory", formatBytes(m.process_memory));
      if (m.network) {
        set("net_rx", formatBytes(m.network.received));
        set("net_tx", formatBytes(m.network.sent));
      }
      if (m.uptime) {
        set("uptime", m.uptime >= 86400
          ? `${Math.floor(m.uptime / 86400)}d ${Math.floor((m.uptime % 86400) / 3600)}h`
          : `${Math.floor(m.uptime / 3600)}h ${Math.floor((m.uptime % 3600) / 60)}m`);
      }
      refreshMesh(m.mesh);
      live?.classList.remove("stale");
      meshLive?.classList.remove("stale");
    } catch {
      live?.classList.add("stale");
      meshLive?.classList.add("stale");
    }
  };
  poll(refresh);
}

// ---------- Apps: live container usage (list views) ----------
const appsLive = document.querySelector("[data-apps-live]");
if (appsLive) {
  const refreshAppsList = async () => {
    if (document.hidden) return;
    try {
      const response = await fetch(appsLive.dataset.appsStatsUrl, { credentials: "same-origin", headers: { Accept: "application/json" } });
      if (!response.ok) throw new Error(String(response.status));
      const stats = await response.json();
      appsLive.querySelectorAll("[data-app-row]").forEach((row) => {
        const stat = stats[row.dataset.siteId];
        const cpu = row.querySelector('[data-stat="cpu"]');
        const memory = row.querySelector('[data-stat="memory"]');
        const net = row.querySelector('[data-stat="net"]');
        if (cpu) cpu.textContent = stat && stat.cpu_percent !== null && stat.cpu_percent !== undefined ? `${stat.cpu_percent}%` : "—";
        if (memory) memory.textContent = stat ? `${stat.memory_used} / ${stat.memory_limit}` : "—";
        if (net) net.textContent = stat ? `↓ ${stat.net_rx} ↑ ${stat.net_tx}` : "—";
      });
    } catch {
      // Leave the last known values on screen; try again next tick.
    }
  };
  poll(refreshAppsList, { again: true });
}

// ---------- App page: live container status & usage ----------
const appStatus = document.querySelector("[data-app-status]");
if (appStatus) {
  const refreshAppStatus = async () => {
    if (document.hidden) return;
    try {
      const response = await fetch(appStatus.dataset.appStatusUrl, { credentials: "same-origin", headers: { Accept: "application/json" } });
      if (!response.ok) throw new Error(String(response.status));
      const data = await response.json();
      const set = (name, value) => {
        const el = appStatus.querySelector(`[data-app-stat="${name}"]`);
        if (el) el.textContent = value;
      };
      if (data.status) set("status", data.status.charAt(0).toUpperCase() + data.status.slice(1));
      set("restarts", data.restarts !== null && data.restarts !== undefined ? data.restarts : "—");
      const stat = data.stats;
      set("cpu", stat && stat.cpu_percent !== null && stat.cpu_percent !== undefined ? `${stat.cpu_percent}%` : "—");
      set("memory", stat ? `${stat.memory_used} / ${stat.memory_limit}` : "—");
      set("net", stat ? `↓ ${stat.net_rx} ↑ ${stat.net_tx}` : "—");
      const hint = appStatus.querySelector('[data-app-stat="hint"]');
      if (hint) hint.textContent = stat ? "CPU, memory and network refresh every 2 seconds while this page is open." : "";
    } catch {
      // Leave the last known values on screen; try again next tick.
    }
  };
  poll(refreshAppStatus, { again: true });
}

// ---------- New site: one choice, one name, one address ----------
const deployChoice = document.querySelector("[data-deploy-choice]");
if (deployChoice) {
  const nameInput = deployChoice.querySelector("[data-choice-name]");
  const slugInput = deployChoice.querySelector("[data-choice-slug]");
  const domainSelect = deployChoice.querySelector("[data-choice-domain]");
  const rootBox = deployChoice.querySelector("[data-choice-root]");
  const urlHint = deployChoice.querySelector("[data-choice-url]");
  const label = deployChoice.querySelector("[data-choice-label]");
  const note = deployChoice.querySelector("[data-choice-note]");
  const scheme = deployChoice.dataset.publicScheme || "https";
  const slugify = (value) => value.toLowerCase().normalize("NFKD").replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "").slice(0, 48).replace(/-+$/, "");
  // Typed by hand: then a different choice no longer replaces it.
  // A form shown again after a refused deploy keeps what was typed.
  let nameEdited = "restored" in deployChoice.dataset;
  let slugEdited = "restored" in deployChoice.dataset;
  const chosen = () => deployChoice.querySelector('input[name="choice"]:checked');
  const showUrl = () => {
    if (!urlHint || !domainSelect) return;
    const domain = domainSelect.selectedOptions[0]?.dataset.domain || "";
    const atRoot = rootBox?.checked;
    if (slugInput) slugInput.disabled = Boolean(atRoot);
    const host = atRoot ? domain : `${slugInput.value || "…"}.${domain}`;
    urlHint.textContent = `${scheme}://${host}`;
  };
  const applyChoice = () => {
    const radio = chosen();
    if (!radio) return;
    const isApp = radio.dataset.kind === "app";
    if (nameInput && !nameEdited) nameInput.value = radio.dataset.name;
    if (slugInput && !slugEdited) slugInput.value = radio.dataset.slug;
    deployChoice.querySelectorAll("[data-site-only]").forEach((item) => { item.hidden = isApp; });
    if (label) label.textContent = isApp ? "Deploy app" : "Deploy website";
    if (note) {
      note.textContent = isApp
        ? "The first build can take a few minutes. You'll be asked for any required settings first."
        : "It's live in a few seconds.";
    }
    deployChoice.querySelectorAll(".choice-card").forEach((card) => {
      card.classList.toggle("selected", card.contains(radio));
    });
    showUrl();
  };
  deployChoice.addEventListener("change", (event) => {
    if (event.target.name === "choice") applyChoice();
    else showUrl();
  });
  nameInput?.addEventListener("input", () => {
    nameEdited = true;
    if (slugInput && !slugEdited) slugInput.value = slugify(nameInput.value);
    showUrl();
  });
  slugInput?.addEventListener("input", () => { slugEdited = true; showUrl(); });
  applyChoice();
}

// ---------- Docs: search, and links open their topic ----------
const docSearch = document.querySelector("[data-doc-search]");
const docTopics = [...document.querySelectorAll("[data-doc-topic]")];
if (docTopics.length) {
  const openFromHash = () => {
    const id = decodeURIComponent(window.location.hash.slice(1));
    const target = id && document.getElementById(id);
    const topic = target && target.closest("[data-doc-topic]");
    if (!topic) return;
    topic.open = true;
    target.scrollIntoView();
  };
  openFromHash();
  window.addEventListener("hashchange", openFromHash);
  // A contents link to the topic already in the address bar fires no
  // hashchange: open it anyway.
  document.querySelectorAll('.docs a[href^="#"]').forEach((link) => {
    link.addEventListener("click", () => window.setTimeout(openFromHash, 0));
  });
  const empty = document.querySelector("[data-doc-empty]");
  const groups = [...document.querySelectorAll(".doc-group")];
  docSearch?.addEventListener("input", () => {
    const words = docSearch.value.trim().toLowerCase().split(/\s+/).filter(Boolean);
    let shown = 0;
    docTopics.forEach((topic) => {
      const text = topic.textContent.toLowerCase();
      const match = words.every((word) => text.includes(word));
      topic.hidden = !match;
      if (words.length) topic.open = match;
      if (match) shown += 1;
    });
    // A group heading shows while any topic under it does.
    groups.forEach((heading) => {
      let next = heading.nextElementSibling;
      let any = false;
      while (next && !next.classList.contains("doc-group")) {
        if (next.matches("[data-doc-topic]") && !next.hidden) any = true;
        next = next.nextElementSibling;
      }
      heading.hidden = !any;
    });
    if (empty) empty.hidden = shown > 0;
  });
}

// ---------- Sideways strips (tab rows, the settings list on a phone) ----------
// A row that doesn't fit swipes sideways: fade whichever edge has more to see
// and keep the current item in sight, on every page (System, Domains, Logs,
// People & access...), not only where the tabs switch panels in place.
const strips = [...document.querySelectorAll(".tabs, .settings-nav")];
const markStripEdges = (strip) => {
  const more = strip.scrollWidth - strip.clientWidth;
  strip.toggleAttribute("data-more-before", more > 1 && strip.scrollLeft > 1);
  strip.toggleAttribute("data-more-after", more > 1 && strip.scrollLeft < more - 1);
};
const keepInStrip = (strip, item) => {
  if (strip && item && strip.scrollWidth > strip.clientWidth) {
    const edge = 32;
    const box = strip.getBoundingClientRect();
    const rect = item.getBoundingClientRect();
    if (rect.left < box.left + edge) strip.scrollLeft -= box.left + edge - rect.left;
    else if (rect.right > box.right - edge) strip.scrollLeft += rect.right - (box.right - edge);
  }
  if (strip) markStripEdges(strip);
};
strips.forEach((strip) => {
  strip.setAttribute("data-strip", "");
  keepInStrip(strip, strip.querySelector("a.active, a[aria-current]"));
  strip.addEventListener("scroll", () => markStripEdges(strip), { passive: true });
});
window.addEventListener("resize", () => strips.forEach(markStripEdges));

// ---------- Tabs within a page (System) ----------
// One panel shows at a time. A tab links to the first section of its panel,
// so an address like ?section=updates#apps (or #backups after a form) opens
// the right tab and scrolls to that section. Without scripts every panel
// shows, in the same order.
const tabList = document.querySelector("[data-tabs]");
if (tabList) {
  const tabs = [...tabList.querySelectorAll("[data-tab]")];
  const panels = [...document.querySelectorAll("[data-tab-panel]")];
  const tabStoreKey = `webmanager.tab:${window.location.pathname}${window.location.search}`;
  const select = (name, { focus = false } = {}) => {
    if (!tabs.some((tab) => tab.dataset.tab === name)) name = tabs[0]?.dataset.tab;
    tabs.forEach((tab) => {
      const on = tab.dataset.tab === name;
      tab.classList.toggle("active", on);
      tab.setAttribute("aria-selected", on ? "true" : "false");
      tab.tabIndex = on ? 0 : -1;
      if (on && focus) tab.focus();
    });
    // On a narrow screen the strip scrolls sideways: keep the chosen tab in sight.
    keepInStrip(tabList, tabs.find((tab) => tab.dataset.tab === name));
    panels.forEach((panel) => { panel.hidden = panel.dataset.tabPanel !== name; });
    strips.forEach(markStripEdges);
    try { window.sessionStorage.setItem(tabStoreKey, name); } catch { /* storage unavailable */ }
  };
  // Settings has sub-sections (This server, Sign-in methods, Email…): a list
  // on the left that shows one at a time. Without scripts they all show and
  // the list jumps to each.
  const subnav = document.querySelector("[data-subnav]");
  const subtabs = subnav ? [...subnav.querySelectorAll("[data-subtab]")] : [];
  const subpanels = [...document.querySelectorAll("[data-subpanel]")];
  const selectSub = (name) => {
    if (!subtabs.some((link) => link.dataset.subtab === name)) name = subtabs[0]?.dataset.subtab;
    subtabs.forEach((link) => {
      if (link.dataset.subtab !== name) { link.removeAttribute("aria-current"); return; }
      link.setAttribute("aria-current", "true");
    });
    subpanels.forEach((panel) => { panel.hidden = panel.dataset.subpanel !== name; });
    // On a phone the list is a sideways row: keep the chosen one in sight
    // (after the panels switch, so the row is laid out).
    keepInStrip(subnav, subtabs.find((link) => link.dataset.subtab === name));
  };
  if (subnav) {
    selectSub(null);
    subnav.addEventListener("click", (event) => {
      const link = event.target.closest("[data-subtab]");
      if (!link) return;
      event.preventDefault();
      history.replaceState(null, "", link.getAttribute("href"));
      selectSub(link.dataset.subtab);
      const top = subnav.closest("[data-tab-panel]") || subnav;
      if (top.getBoundingClientRect().top < 0) top.scrollIntoView();
    });
  }
  // The tab that holds the element an address's #fragment points at.
  const tabForHash = () => {
    const id = decodeURIComponent(window.location.hash.slice(1));
    const target = id && document.getElementById(id);
    const panel = target && target.closest("[data-tab-panel]");
    return panel ? { name: panel.dataset.tabPanel, target } : null;
  };
  const fromHash = () => {
    const found = tabForHash();
    if (!found) return false;
    select(found.name);
    const sub = found.target.closest("[data-subpanel]");
    if (sub) selectSub(sub.dataset.subpanel);
    // A section folded away in a disclosure (#mail-dns, #cloudflare-report) opens.
    for (let fold = found.target.closest("details"); fold; fold = fold.parentElement.closest("details")) {
      fold.open = true;
    }
    const tab = tabs.find((item) => item.dataset.tab === found.name);
    // A tab's (or settings sub-section's) own link stays at the top, with the
    // page header and the tabs in sight; a deeper link scrolls to its section.
    if (tab && tab.getAttribute("href") !== `#${found.target.id}` && found.target !== sub) {
      found.target.scrollIntoView();
    } else {
      window.scrollTo(0, 0);
    }
    return true;
  };
  // Opening the page at such an address: the browser jumps to the #fragment
  // by itself as the page finishes loading, after this ran; undo that jump.
  if (tabForHash()) {
    window.addEventListener("load", () => {
      const found = tabForHash();
      const tab = found && tabs.find((item) => item.dataset.tab === found.name);
      const own = tab && (tab.getAttribute("href") === `#${found.target.id}` || found.target.matches("[data-subpanel]"));
      if (own) window.setTimeout(() => window.scrollTo(0, 0), 0);
    }, { once: true });
  }
  if (!fromHash()) {
    let remembered = null;
    try { remembered = window.sessionStorage.getItem(tabStoreKey); } catch { /* ignore */ }
    select(remembered);
  }
  tabList.addEventListener("click", (event) => {
    const tab = event.target.closest("[data-tab]");
    if (!tab) return;
    event.preventDefault();
    history.replaceState(null, "", tab.getAttribute("href"));
    select(tab.dataset.tab);
    // The Settings tab opens its first sub-section, as its address says.
    const sub = document.getElementById(tab.getAttribute("href").slice(1))?.closest("[data-subpanel]");
    if (sub) selectSub(sub.dataset.subpanel);
  });
  tabList.addEventListener("keydown", (event) => {
    const index = tabs.indexOf(document.activeElement);
    if (index < 0) return;
    const moves = { ArrowRight: index + 1, ArrowLeft: index - 1, Home: 0, End: tabs.length - 1 };
    if (!(event.key in moves)) return;
    event.preventDefault();
    const next = tabs[(moves[event.key] + tabs.length) % tabs.length];
    history.replaceState(null, "", next.getAttribute("href"));
    select(next.dataset.tab, { focus: true });
  });
  window.addEventListener("hashchange", fromHash);
}

// Reload while an app is building/starting so the page reflects the result.
// Some panels cap how often they reload (data-auto-refresh-max) so a check
// that never finishes can't keep the page reloading forever.
const autoRefresh = document.querySelector("[data-auto-refresh]");
const autoRefreshKey = `webmanager.autoRefresh:${window.location.pathname}`;
if (autoRefresh) {
  const limit = Number(autoRefresh.dataset.autoRefreshMax || 0);
  let attempts = 0;
  try { attempts = Number(window.sessionStorage.getItem(autoRefreshKey) || 0); } catch { /* storage unavailable */ }
  const delay = Number(autoRefresh.dataset.autoRefresh || 5) * 1000;
  // Reload only once WebManager answers: some of these changes restart it,
  // and a reload mid-restart would leave the browser's own error page.
  const reloadWhenUp = async () => {
    try {
      const response = await fetch("/healthz", { cache: "no-store", credentials: "same-origin" });
      if (!response.ok) throw new Error(String(response.status));
    } catch {
      window.setTimeout(reloadWhenUp, 3000);
      return;
    }
    try { window.sessionStorage.setItem(autoRefreshKey, String(attempts + 1)); } catch { /* ignore */ }
    window.location.reload();
  };
  if (!limit || attempts < limit) {
    window.setTimeout(reloadWhenUp, delay);
  }
} else {
  try { window.sessionStorage.removeItem(autoRefreshKey); } catch { /* ignore */ }
}

// ---------- App deploy form: subdomain is optional at the domain root ----------
document.querySelectorAll("[data-app-address]").forEach((address) => {
  const form = address.closest("form");
  const root = form?.querySelector("[data-app-root]");
  const slug = address.querySelector("[data-app-slug]");
  if (!root || !slug) return;
  const update = () => {
    slug.disabled = root.checked;
    address.classList.toggle("root-mode", root.checked);
  };
  root.addEventListener("change", update);
  update();
});

// ---------- Servers: keep the copy-paste join commands in step with the address ----------
document.querySelectorAll("[data-join]").forEach((panel) => {
  const address = panel.querySelector("[data-join-address]");
  if (!address) return;
  const update = () => {
    const value = address.value.trim().replace(/\/+$/, "") || "http://THIS-SERVER:8080";
    panel.querySelectorAll("[data-join-command]").forEach((code) => {
      const command = code.dataset.joinCommand
        .replace("{address}", value)
        .replace("{token}", code.dataset.joinToken);
      const lines = code.textContent.split("\n");
      lines[lines.length - 1] = command;
      code.textContent = lines.join("\n");
    });
  };
  address.addEventListener("input", update);
});

// ---------- System: health checks ----------
document.querySelectorAll("[data-health]").forEach((panel) => {
  const list = panel.querySelector("[data-health-list]");
  const badge = panel.querySelector("[data-health-badge]");
  const button = panel.querySelector("[data-health-run]");
  const symbols = { ok: "✓", info: "i", warn: "!", fail: "✕" };
  const kinds = { ok: "success", info: "info", warn: "warning", fail: "error" };
  const el = (tag, className, text) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  };
  const render = (report) => {
    const rows = report.checks.map((check) => {
      const row = el("div", `alert ${kinds[check.status] || "info"}`);
      row.append(el("span", "health-symbol", symbols[check.status] || "i"));
      const body = el("div", "alert-body");
      body.append(el("strong", "", check.title), document.createTextNode(` ${check.detail}`));
      if (check.fix) {
        const fix = el("div", "health-fix");
        fix.append(el("span", "hint", "What to do: "), el("span", "", check.fix)); // a sentence, not a command
        body.append(fix);
      }
      row.append(body);
      return row;
    });
    list.replaceChildren(...rows);
    const bad = report.counts.fail, warn = report.counts.warn;
    badge.className = `badge ${bad ? "badge-danger" : warn ? "badge-warning" : "badge-success"}`;
    badge.textContent = bad ? `${bad} problem${bad === 1 ? "" : "s"}` : warn ? `${warn} to look at` : "All good";
  };
  const run = async () => {
    button.disabled = true;
    badge.className = "badge";
    badge.textContent = "Checking…";
    try {
      const response = await fetch(panel.dataset.healthUrl, { credentials: "same-origin", headers: { Accept: "application/json" } });
      if (!response.ok) throw new Error(String(response.status));
      render(await response.json());
    } catch {
      list.replaceChildren(el("p", "muted", "The checks couldn't be run just now. Try again."));
      badge.textContent = "Unknown";
    } finally {
      button.disabled = false;
    }
  };
  button.addEventListener("click", run);
  run();
});

// ---------- Copy buttons ----------
document.querySelectorAll("[data-copy]").forEach((button) => {
  button.addEventListener("click", async () => {
    const source = button.closest(".copy-row, .doc-file, [data-copy-scope]")?.querySelector("[data-copy-source]");
    if (!source) return;
    const text = source.textContent.trim();
    try {
      await navigator.clipboard.writeText(text);
    } catch {
      // No clipboard permission (plain http): select the text so Ctrl+C works.
      const range = document.createRange();
      range.selectNodeContents(source);
      const selection = window.getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
      return;
    }
    const label = button.textContent;
    button.textContent = "Copied";
    window.setTimeout(() => { button.textContent = label; }, 1500);
  });
});

// ---------- Sources: Test connection ----------
document.querySelectorAll("[data-source-form]").forEach((form) => {
  const button = form.querySelector("[data-source-test]");
  const box = form.querySelector("[data-source-result]");
  const urlField = form.querySelector("[data-source-url]");
  const branchField = form.querySelector("[data-source-branch]");
  if (!button || !box || !urlField) return;
  const show = (ok, title, text) => {
    box.hidden = false;
    box.className = `alert ${ok ? "success" : "error"}`;
    box.replaceChildren();
    const body = document.createElement("div");
    body.className = "alert-body";
    const strong = document.createElement("strong");
    strong.textContent = title;
    body.append(strong, document.createTextNode(text));
    box.append(body);
  };
  button.addEventListener("click", async (event) => {
    event.preventDefault();
    if (!urlField.value.trim()) {
      show(false, "Paste an address first", "For example https://github.com/you/project.");
      urlField.focus();
      return;
    }
    const label = button.textContent;
    button.disabled = true;
    button.textContent = "Testing…";
    try {
      const response = await fetch(button.formAction, {
        method: "POST",
        body: new FormData(form),
        headers: { Accept: "application/json" },
        credentials: "same-origin",
      });
      const result = await response.json();
      if (result.ok) {
        show(true, "It works", ` ${result.message}`);
        if (branchField && !branchField.value && result.branch) branchField.placeholder = result.branch;
      } else {
        show(false, "WebManager can't read it", ` ${result.message}`);
      }
    } catch {
      show(false, "The test didn't finish", " Check your connection and try again.");
    } finally {
      button.disabled = false;
      button.textContent = label;
    }
  });
});

// ---------- Sharing: the email field only matters when sharing with a person ----------
document.querySelectorAll("[data-share-target]").forEach((select) => {
  const email = select.closest("form")?.querySelector("[data-share-email]");
  if (!email) return;
  const sync = () => { email.hidden = select.value !== ""; };
  select.addEventListener("change", sync);
  sync();
});

// A record that the address's #fragment names (a person just saved, a source
// linked from a site page) is open on arrival.
(() => {
  const id = decodeURIComponent(window.location.hash.slice(1));
  const target = id && document.getElementById(id);
  if (target instanceof HTMLDetailsElement && target.classList.contains("record")) target.open = true;
})();

// ---------- Keyboard reach ----------
// A code box that scrolls can be focused, so it can be scrolled with the arrow
// keys. Checked again whenever its size or its text changes (logs keep growing,
// and a box inside a closed tab has no size until the tab opens).
(() => {
  const check = (pre) => {
    const scrolls = pre.scrollWidth > pre.clientWidth + 1 || pre.scrollHeight > pre.clientHeight + 1;
    if (scrolls && !pre.hasAttribute("tabindex")) {
      pre.tabIndex = 0;
      pre.dataset.scrollFocus = "";
    } else if (!scrolls && "scrollFocus" in pre.dataset) {
      pre.removeAttribute("tabindex");
      delete pre.dataset.scrollFocus;
    }
  };
  const sizes = "ResizeObserver" in window ? new ResizeObserver((entries) => entries.forEach((entry) => check(entry.target))) : null;
  document.querySelectorAll("pre").forEach((pre) => {
    check(pre);
    sizes?.observe(pre);
    new MutationObserver(() => check(pre)).observe(pre, { childList: true, characterData: true, subtree: true });
  });
})();

// A detail cut to two lines (the activity log) opens in full on a click or
// Enter, not only in a mouse tooltip.
document.querySelectorAll("[data-expand]").forEach((detail) => {
  if (detail.scrollHeight <= detail.clientHeight + 1) return;
  detail.tabIndex = 0;
  detail.setAttribute("role", "button");
  detail.setAttribute("aria-expanded", "false");
  const toggle = () => detail.setAttribute("aria-expanded", String(detail.classList.toggle("expanded")));
  detail.addEventListener("click", toggle);
  detail.addEventListener("keydown", (event) => {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      toggle();
    }
  });
});

// ---------- Charts: a tap shows that day's total (touch screens show no hover tooltip) ----------
document.querySelectorAll("svg.chart").forEach((chart) => {
  if (!chart.querySelector(".chart-point")) return;
  const readout = document.createElement("p");
  readout.className = "chart-readout";
  readout.setAttribute("aria-live", "polite");
  chart.after(readout);
  chart.addEventListener("click", (event) => {
    const point = event.target.closest(".chart-point");
    if (!point) return;
    chart.querySelectorAll(".chart-point.active").forEach((item) => item.classList.remove("active"));
    point.classList.add("active");
    readout.textContent = point.querySelector("title")?.textContent || "";
  });
});
