(function () {
  function splitTags(val) {
    return (val || "")
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean)
      .slice(0, 4);
  }

  function escapeHtml(str) {
    return String(str || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function renderPitchCard(p) {
    const poster = p.poster_path
      ? '<img class="poster" src="https://image.tmdb.org/t/p/w342' + escapeHtml(p.poster_path) + '" alt="">'
      : '<div class="poster-fallback">No Poster</div>';
    let fwBadge = '<span class="badge badge-gray">Trope Firewall: Unverified</span>';
    if (p.trope_scan_status === "clear") {
      fwBadge = '<span class="badge badge-green">Trope Firewall: Clear</span>';
    } else if (p.trope_scan_status === "red_flag") {
      const names = (p.trope_flags || [])
        .map((f) => f.topic + (f.yes_sum ? " (" + f.yes_sum + "y/" + f.no_sum + "n)" : ""))
        .join(", ");
      fwBadge = '<span class="badge badge-red">⚠ Red Flag: ' + escapeHtml(names) + "</span>";
    }
    const seasonTag = p.media_type === "series" ? ' <span class="badge badge-amber">S' + p.season_number + "</span>" : "";
    const killReasons = ["Slow pacing", "Cheating/melodrama", "Not my vibe", "Already saw it"];
    const killBtns = killReasons
      .map(
        (kr) =>
          '<button type="button" class="btn btn-danger btn-sm" data-action="kill-pitch" data-id="' +
          p.id +
          '" data-reason="' +
          escapeHtml(kr) +
          '">Kill: ' +
          escapeHtml(kr) +
          "</button>"
      )
      .join("");

    return (
      '<div class="pitch-card" id="pitch-' +
      p.id +
      '">' +
      poster +
      "<div>" +
      "<div><strong>" +
      escapeHtml(p.title) +
      "</strong>" +
      seasonTag +
      ' <span class="muted">(' +
      escapeHtml(p.release_year || "?") +
      ") · " +
      escapeHtml(p.runtime_minutes || "?") +
      "m</span></div>" +
      '<div style="margin:0.35rem 0;">' +
      fwBadge +
      (p.pacing_vibe ? ' <span class="badge badge-gray">' + escapeHtml(p.pacing_vibe) + "</span>" : "") +
      "</div>" +
      '<p class="muted" style="margin:0.3rem 0;">' +
      escapeHtml(p.why_youll_bite || "") +
      "</p>" +
      '<div class="row" style="margin-top:0.5rem;">' +
      '<button type="button" class="btn btn-primary btn-sm" data-action="quick-request" data-media-type="' +
      escapeHtml(p.media_type) +
      '" data-tmdb-id="' +
      p.tmdb_id +
      '" data-season="' +
      p.season_number +
      '">Request (Admin Approval)</button>' +
      killBtns +
      "</div></div></div>"
    );
  }

  const chatQueue = [];
  let chatBusy = false;

  function updateQueueBadge() {
    const badge = document.getElementById("chat-queue-badge");
    if (!badge) return;
    if (chatQueue.length > 0) {
      badge.textContent = chatQueue.length + " queued";
      badge.hidden = false;
    } else {
      badge.textContent = "";
      badge.hidden = true;
    }
  }

  function updateModelTracker(provider, model) {
    const label = document.getElementById("chat-model-label");
    if (!label || !model) return;
    label.textContent = model;
    const pill = document.getElementById("chat-model-badge");
    if (pill && provider) {
      pill.dataset.provider = provider;
    }
  }

  function autoResizeChatInput(el) {
    if (!el) return;
    const prevScrollTop = el.scrollTop;
    const atBottom = el.selectionStart === el.value.length;
    el.style.height = "auto";
    const cs = window.getComputedStyle(el);
    const lh = parseFloat(cs.lineHeight) || 22;
    const pad = (parseFloat(cs.paddingTop) || 0) + (parseFloat(cs.paddingBottom) || 0);
    const bdr = (parseFloat(cs.borderTopWidth) || 0) + (parseFloat(cs.borderBottomWidth) || 0);
    const maxH = Math.ceil(lh * 5 + pad + bdr);
    const contentH = el.scrollHeight + bdr;
    const nextH = Math.min(contentH, maxH);
    el.style.height = nextH + "px";
    if (contentH > maxH) {
      el.style.overflowY = "auto";
      el.scrollTop = atBottom ? el.scrollHeight : prevScrollTop;
    } else {
      el.style.overflowY = "hidden";
    }
  }

  function buildReceiptHtml(receipts) {
    if (!receipts || !receipts.length) return "";
    const pills = receipts
      .map((r) => {
        if (r.outcome === "logged") {
          return '<span class="badge badge-green">✓ Logged: ' + escapeHtml(r.title) + " (" + escapeHtml(r.sentiment) + ", " + escapeHtml(r.score) + "/10)</span>";
        }
        if (r.outcome === "saved" && r.rating) {
          return '<span class="badge badge-green">✓ Rated: ' + escapeHtml(r.rating.title) + " (" + escapeHtml(r.rating.score) + "/10)</span>";
        }
        if (r.outcome === "rule_saved" && r.rule) {
          return '<span class="badge badge-amber">✓ Rubric: ' + escapeHtml(r.rule.label) + " (" + escapeHtml(r.rule.weight) + ")</span>";
        }
        if (r.outcome === "pending_approval" || r.outcome === "waiting_for_finale") {
          return '<span class="badge badge-amber">✓ Request: ' + escapeHtml(r.title) + " (" + escapeHtml(r.outcome) + ")</span>";
        }
        return "";
      })
      .filter(Boolean)
      .join("");
    return pills ? '<div class="receipt-strip">' + pills + "</div>" : "";
  }

  function createThinkingBubble() {
    const el = document.createElement("div");
    el.className = "msg msg-assistant msg-thinking";
    el.setAttribute("aria-live", "polite");
    el.setAttribute("aria-label", "Cinight is thinking");
    el.innerHTML = '<span class="typing-dots"><span></span><span></span><span></span></span>';
    return el;
  }

  function createAssistantBubble(opts) {
    const isErr = Boolean(opts.isError || opts.provider === "system" || opts.model === "error");
    const botDiv = document.createElement("div");
    botDiv.className = isErr ? "msg msg-assistant msg-error" : "msg msg-assistant";
    const providerTag =
      opts.model && !isErr
        ? '<div class="msg-model-meta">via ' +
          escapeHtml(opts.provider || "ai") +
          " · " +
          escapeHtml(opts.model) +
          "</div>"
        : "";
    botDiv.innerHTML = (opts.html || "") + buildReceiptHtml(opts.receipts) + providerTag;
    if (opts.model && !isErr) {
      updateModelTracker(opts.provider || "", opts.model);
    }
    return botDiv;
  }

  function updateQuotaLabel(remaining) {
    const qEl = document.getElementById("chat-quota");
    if (qEl && remaining !== undefined && remaining !== null) {
      qEl.textContent = remaining + " msgs left today";
    }
  }

  async function pollInFlightUntilDone(box, placeholderDiv) {
    const lastId = Number((box && box.dataset && box.dataset.lastMessageId) || 0);
    for (let attempt = 0; attempt < 60; attempt++) {
      const st = await window.cinightApi("/api/chat/status", "GET", undefined, 8000).catch(() => null);
      if (st) {
        updateQuotaLabel(st.chat_remaining);
        if (!st.in_flight) {
          const latest = st.latest_message;
          if (latest && latest.role === "assistant" && Number(latest.id || 0) > lastId) {
            box.dataset.lastMessageId = String(latest.id);
            const botDiv = createAssistantBubble({
              html: latest.html || "",
              receipts: latest.receipts || [],
              provider: latest.provider || "",
              model: latest.model || "",
              isError: latest.provider === "system" || latest.model === "error",
            });
            placeholderDiv.replaceWith(botDiv);
            box.scrollTop = box.scrollHeight;
            return true;
          }
          if (placeholderDiv && placeholderDiv.id === "chat-in-flight-bubble") {
            placeholderDiv.remove();
          }
          return false;
        }
      }
      await new Promise((resolve) => setTimeout(resolve, 1500));
    }
    if (placeholderDiv && placeholderDiv.id === "chat-in-flight-bubble") {
      placeholderDiv.replaceWith(
        createAssistantBubble({
          html: "<p>Still waiting on the AI provider timed out — try refreshing or sending again.</p>",
          receipts: [],
          isError: true,
        })
      );
      box.scrollTop = box.scrollHeight;
    }
    return false;
  }

  async function drainChatQueue(box) {
    if (chatBusy) return;
    chatBusy = true;
    try {
      while (chatQueue.length > 0) {
        const item = chatQueue.shift();
        updateQueueBadge();

        item.userDiv.classList.remove("msg-queued");
        if (item.pill) item.pill.remove();

        const thinkingDiv = createThinkingBubble();
        item.userDiv.insertAdjacentElement("afterend", thinkingDiv);
        box.scrollTop = box.scrollHeight;

        try {
          const res = await window.cinightApi("/api/chat/message", "POST", { message: item.text }, 75000);
          if (res.assistant_message_id) {
            box.dataset.lastMessageId = String(res.assistant_message_id);
          }
          const botDiv = createAssistantBubble({
            html: res.reply_html || "",
            receipts: res.receipts || [],
            provider: res.provider || "",
            model: res.model || "",
            isError: Boolean(res.is_error),
          });
          thinkingDiv.replaceWith(botDiv);
          updateQuotaLabel(res.chat_remaining);
        } catch (err) {
          const st = await window.cinightApi("/api/chat/status", "GET", undefined, 5000).catch(() => null);
          const lastId = Number((box && box.dataset && box.dataset.lastMessageId) || 0);
          if (st && st.in_flight) {
            thinkingDiv.id = "chat-in-flight-bubble";
            thinkingDiv.innerHTML =
              '<span class="typing-dots"><span></span><span></span><span></span></span>' +
              '<span class="muted" style="margin-left:0.5rem; font-size:0.8rem;">Still working on your reply...</span>';
            await pollInFlightUntilDone(box, thinkingDiv);
          } else if (st && st.latest_message && st.latest_message.role === "assistant" && Number(st.latest_message.id || 0) > lastId) {
            box.dataset.lastMessageId = String(st.latest_message.id);
            updateQuotaLabel(st.chat_remaining);
            thinkingDiv.replaceWith(
              createAssistantBubble({
                html: st.latest_message.html || "",
                receipts: st.latest_message.receipts || [],
                provider: st.latest_message.provider || "",
                model: st.latest_message.model || "",
                isError: st.latest_message.provider === "system" || st.latest_message.model === "error",
              })
            );
          } else {
            const errDiv = createAssistantBubble({
              html: '<span class="badge badge-red">Error</span> ' + escapeHtml(err.message),
              receipts: [],
              isError: true,
            });
            thinkingDiv.replaceWith(errDiv);
          }
        }
        box.scrollTop = box.scrollHeight;
      }
    } finally {
      chatBusy = false;
      updateQueueBadge();
    }
  }

  window.addEventListener("DOMContentLoaded", function () {
    const box = document.getElementById("chat-box");
    if (box) box.scrollTop = box.scrollHeight;
    const inp = document.getElementById("chat-input");
    if (inp) {
      autoResizeChatInput(inp);
      inp.addEventListener("input", function () {
        autoResizeChatInput(inp);
      });
      inp.addEventListener("keydown", function (e) {
        if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
          e.preventDefault();
          const form = document.getElementById("chat-form");
          if (form) form.requestSubmit();
        }
      });
    }
    const inFlightBubble = document.getElementById("chat-in-flight-bubble");
    if (inFlightBubble && box) {
      chatBusy = true;
      (async () => {
        try {
          await pollInFlightUntilDone(box, inFlightBubble);
        } finally {
          chatBusy = false;
          updateQueueBadge();
          drainChatQueue(box);
        }
      })();
    }
  });

  document.addEventListener("submit", async function (e) {
    const form = e.target;
    if (form.id === "login-form") {
      e.preventDefault();
      const errBox = document.getElementById("login-error");
      errBox.hidden = true;
      try {
        await window.cinightApi("/api/auth/login", "POST", {
          username: form.username.value,
          password: form.password.value,
        });
        window.location.href = form.dataset.next || "/";
      } catch (err) {
        errBox.textContent = err.message;
        errBox.hidden = false;
      }
      return;
    }

    if (form.id === "chat-form") {
      e.preventDefault();
      const inp = document.getElementById("chat-input");
      const box = document.getElementById("chat-box");
      const text = inp.value.trim();
      if (!text) return;
      inp.value = "";
      autoResizeChatInput(inp);

      const userDiv = document.createElement("div");
      userDiv.className = chatBusy ? "msg msg-user msg-queued" : "msg msg-user";
      userDiv.textContent = text;
      let pill = null;
      if (chatBusy) {
        pill = document.createElement("span");
        pill.className = "queued-pill";
        pill.textContent = "Queued";
        userDiv.appendChild(pill);
      }
      box.appendChild(userDiv);
      box.scrollTop = box.scrollHeight;

      chatQueue.push({ text: text, userDiv: userDiv, pill: pill });
      updateQueueBadge();
      drainChatQueue(box);
      return;
    }

    if (form.id === "vault-search-form") {
      e.preventDefault();
      const q = document.getElementById("vault-search-q").value.trim();
      const mtype = document.getElementById("vault-search-type").value;
      const out = document.getElementById("vault-search-results");
      out.innerHTML = '<div class="muted">Searching TMDB...</div>';
      try {
        const data = await window.cinightApi(
          "/api/media/search?q=" + encodeURIComponent(q) + "&media_type=" + encodeURIComponent(mtype),
          "GET"
        );
        if (!data.results || !data.results.length) {
          out.innerHTML = '<div class="muted">No matches found.</div>';
          return;
        }
        out.innerHTML = data.results
          .map(
            (r) =>
              '<div class="row" style="justify-content:space-between; padding:0.45rem 0; border-top:1px solid var(--border);">' +
              "<div><strong>" +
              escapeHtml(r.title) +
              '</strong> <span class="muted">(' +
              escapeHtml(r.release_year || "?") +
              ")</span></div>" +
              '<div class="row">' +
              (mtype === "series"
                ? '<input type="number" min="1" max="50" value="1" class="season-pick" style="width:72px;" title="Season">'
                : "") +
              '<button type="button" class="btn btn-primary btn-sm" data-action="add-manual-watch" data-media-type="' +
              mtype +
              '" data-tmdb-id="' +
              r.tmdb_id +
              '">Add to Vault</button>' +
              '<button type="button" class="btn btn-sm" data-action="quick-request" data-media-type="' +
              mtype +
              '" data-tmdb-id="' +
              r.tmdb_id +
              '" data-season="' +
              (mtype === "series" ? "1" : "0") +
              '">Request</button>' +
              "</div></div>"
          )
          .join("");
      } catch (err) {
        out.innerHTML = '<div class="alert-err">' + escapeHtml(err.message) + "</div>";
      }
      return;
    }

    if (form.classList.contains("rating-inline-form")) {
      e.preventDefault();
      try {
        await window.cinightApi("/api/ratings", "POST", {
          media_type: form.dataset.mediaType,
          tmdb_id: Number(form.dataset.tmdbId),
          season_number: Number(form.dataset.season),
          score: Number(form.score.value),
          status: form.status.value,
          liked_traits: splitTags(form.liked_traits.value),
          drop_reasons: splitTags(form.drop_reasons.value),
          notes: form.notes.value,
        });
        window.location.reload();
      } catch (err) {
        alert(err.message);
      }
      return;
    }

    if (form.id === "add-rule-form") {
      e.preventDefault();
      try {
        let w = Number(form.weight.value);
        if (form.rule_type.value !== "green_flag" && w > 0) w = -w;
        if (form.rule_type.value === "green_flag" && w < 0) w = -w;
        await window.cinightApi("/api/taste/rules", "POST", {
          rule_type: form.rule_type.value,
          label: form.label.value,
          weight: w,
        });
        window.location.reload();
      } catch (err) {
        alert(err.message);
      }
    }
  });

  document.addEventListener("click", async function (e) {
    const btn = e.target.closest("[data-action], #load-discover-btn");
    if (!btn) return;

    if (btn.id === "load-discover-btn") {
      const mtype = btn.dataset.mediaType || "movie";
      const box = document.getElementById("discover-pitches");
      box.innerHTML = '<div class="card muted">Scanning TMDB Discover + DoesTheDogDie Trope Firewall...</div>';
      try {
        const res = await window.cinightApi("/api/discover?media_type=" + encodeURIComponent(mtype), "GET");
        if (!res.pitches || !res.pitches.length) {
          box.innerHTML = '<div class="card muted">No fresh pitches found right now.</div>';
          return;
        }
        box.innerHTML = res.pitches.map(renderPitchCard).join("");
      } catch (err) {
        box.innerHTML = '<div class="alert-err">' + escapeHtml(err.message) + "</div>";
      }
      return;
    }

    const action = btn.dataset.action;
    try {
      if (action === "logout") {
        await window.cinightApi("/api/auth/logout", "POST");
        window.location.href = "/login";
      } else if (action === "prefill-chat") {
        const inp = document.getElementById("chat-input");
        if (inp) {
          inp.value = btn.dataset.text || "";
          autoResizeChatInput(inp);
          inp.focus();
        }
      } else if (action === "dismiss-prompt") {
        await window.cinightApi("/api/prompts/dismiss", "POST", {
          media_item_id: Number(btn.dataset.mediaId),
          season_number: Number(btn.dataset.season),
        });
        window.location.reload();
      } else if (action === "clear-chat") {
        chatQueue.length = 0;
        updateQueueBadge();
        await window.cinightApi("/api/chat/clear", "POST");
        window.location.reload();
      } else if (action === "add-manual-watch") {
        const row = btn.closest(".row");
        const sp = row ? row.querySelector(".season-pick") : null;
        const season = sp ? Number(sp.value) : 0;
        await window.cinightApi("/api/vault/manual", "POST", {
          media_type: btn.dataset.mediaType,
          tmdb_id: Number(btn.dataset.tmdbId),
          season_number: season,
          status: "completed",
        });
        window.location.reload();
      } else if (action === "quick-request") {
        const row = btn.closest(".row");
        const sp = row ? row.querySelector(".season-pick") : null;
        const season = sp ? Number(sp.value) : Number(btn.dataset.season || 0);
        const res = await window.cinightApi("/api/requests", "POST", {
          media_type: btn.dataset.mediaType,
          tmdb_id: Number(btn.dataset.tmdbId),
          season_number: season,
        });
        alert("Request created: " + res.status);
        window.location.href = "/requests";
      } else if (action === "kill-pitch") {
        await window.cinightApi("/api/pitches/" + btn.dataset.id + "/kill", "POST", {
          reason: btn.dataset.reason,
          add_anti_trope: true,
        });
        const card = document.getElementById("pitch-" + btn.dataset.id);
        if (card) card.remove();
      } else if (action === "delete-rule") {
        await window.cinightApi("/api/taste/rules/" + btn.dataset.id, "DELETE");
        window.location.reload();
      } else if (action === "add-preset-rule") {
        await window.cinightApi("/api/taste/rules", "POST", {
          rule_type: btn.dataset.ruleType,
          label: btn.dataset.label,
          ddd_topic_id: btn.dataset.dddId ? Number(btn.dataset.dddId) : null,
          weight: Number(btn.dataset.weight),
        });
        window.location.reload();
      } else if (action === "cancel-request") {
        await window.cinightApi("/api/requests/" + btn.dataset.id + "/cancel", "POST");
        window.location.reload();
      } else if (action === "admin-approve") {
        await window.cinightApi("/api/admin/requests/" + btn.dataset.id + "/approve", "POST");
        window.location.reload();
      } else if (action === "admin-reject") {
        const note = prompt("Optional rejection note:") || "";
        await window.cinightApi("/api/admin/requests/" + btn.dataset.id + "/reject", "POST", { admin_note: note });
        window.location.reload();
      } else if (action === "admin-retry") {
        await window.cinightApi("/api/admin/requests/" + btn.dataset.id + "/retry", "POST");
        window.location.reload();
      } else if (action === "admin-sync") {
        await window.cinightApi("/api/admin/sync-now?include_radar=true", "POST");
        alert("Jellyfin + Series Radar sync started!");
      }
    } catch (err) {
      alert(err.message);
    }
  });
})();
