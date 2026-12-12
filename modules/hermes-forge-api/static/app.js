(() => {
  const tg = window.Telegram && window.Telegram.WebApp;
  let session = "";
  let current = null;
  let catalog = null;
  let capabilityStates = new Map();
  let kitchenAgent = null;
  let kitchenOptional = new Set();

  const $ = (id) => document.getElementById(id);
  const text = (id, value) => { $(id).textContent = value == null ? "—" : String(value); };
  const result = (id, value, bad=false) => { const el=$(id); el.textContent=value||""; el.style.color=bad?"#9b2e22":"#555"; };
  const pill = (el, label, kind="") => { el.textContent=label; el.className="pill"+(kind?" "+kind:""); };
  const friendlyError = (code) => ({
    profile_busy:"Hermes сейчас занят задачей. Повтори после её завершения.",
    profile_unhealthy:"Сначала восстанови здоровье Hermes, затем меняй инструменты.",
    capability_not_installed:"Инструмент ещё не установлен на этом Hermes.",
    capability_config_mismatch:"Конфигурация инструмента требует технической проверки.",
    capability_requires_connection:"Этот инструмент подключается через отдельную настройку доступа.",
    capability_requires_consent:"Для этого инструмента нужен отдельный экран разрешений.",
    capability_planned:"Этот инструмент пока только в плане.",
    capability_verification_failed:"Изменение не прошло проверку и было отменено.",
    capability_rollback_failed:"Не удалось безопасно завершить откат. Требуется техническая проверка.",
    planned_restart_contract_missing:"Безопасный механизм перезапуска ещё не установлен для этого Hermes.",
    restart_signal_failed:"Hermes не принял безопасную команду перезапуска.",
    reauth_required:"Сессия устарела: закройте и снова откройте мини-приложение.",
    subscription_paused:"Подписка приостановлена. Оплатите продление 5 000 ₽ / мес для запуска агента.",
    secret_not_allowed:"Недопустимое имя секрета.",
    member_not_found:"Участник не найден.",
    workspace_member_not_found:"Участник не найден.",
    workspace_member_limit:"Достигнут лимит участников команды (1 человек).",
    restart_identity_invalid:"Обновите состояние Hermes перед перезапуском.",
    workspace_owner_cannot_be_removed:"Нельзя удалить владельца команды.",
  })[code] || code || "request_failed";

  const ID_RE = /^\d{5,20}$/;

  async function request(path, options={}, isRetry=false) {
    const headers = {"Content-Type":"application/json", ...(options.headers||{})};
    if (session) headers.Authorization = "Bearer " + session;
    const response = await fetch(path, {...options, headers});
    const payload = await response.json().catch(() => ({ok:false,error:"invalid_response"}));
    if (response.status === 401 && payload.error === "reauth_required" && !isRetry && tg && tg.initData) {
      const auth = await request("/v1/auth/telegram", {method:"POST", body:JSON.stringify({init_data:tg.initData})}, true);
      session = auth.session;
    if (auth.user && Number(auth.user.id) === 450206471 && $("costs-tab-btn")) { $("costs-tab-btn").classList.remove("hidden"); loadCostsAnalytics("month"); }
      return request(path, options, true);
    }
    if (!response.ok || payload.ok !== true) throw new Error(friendlyError(payload.error));
    return payload.result;
  }

  async function authenticate() {
    if (!tg || !tg.initData) throw new Error("Открой Hermes Forge внутри Telegram");
    tg.ready(); tg.expand();
    const auth = await request("/v1/auth/telegram", {method:"POST", body:JSON.stringify({init_data:tg.initData})});
    session = auth.session;
    const sp=(tg.initDataUnsafe&&tg.initDataUnsafe.start_param)||"";
    if (sp.startsWith("invite_")) { await request(`/v1/invites/${sp.slice(7)}/accept`, { method: "POST", body: JSON.stringify({ actor_name: (tg.initDataUnsafe && tg.initDataUnsafe.user && tg.initDataUnsafe.user.first_name) || "Участник" }) }); text("auth-state", "Приглашение принято. Теперь откройте Telegram-бот Hermes владельца."); return; }
    if (auth && auth.user && Number(auth.user.id) === 450206471 && $("costs-tab-btn")) { $("costs-tab-btn").classList.remove("hidden"); loadCostsAnalytics("month"); }
    text("auth-state", "Безопасная сессия подключена");
    const [catalogData, hermesData] = await Promise.all([request("/v1/catalog"), request("/v1/hermes")]);
    catalog = catalogData;
    renderCatalog(catalog);
    $("app").classList.remove("hidden");
    const items = hermesData.items || [];
    if (!items.length) {
      $("empty-state").classList.remove("hidden");
      document.querySelectorAll("[data-requires-hermes]").forEach(x=>x.classList.add("hidden"));
      selectTab("employees");
      return;
    }
    current = items[0];
    renderHermes(current);
    await Promise.all([loadConnections(), loadSecrets(), loadCapabilityStates(), loadMembers()]);
  }

  function renderHermes(item) {
    text("bot-name", item.bot_name || "Hermes");
    text("bot-username", item.bot_username ? "@"+item.bot_username : item.profile);
    const h=item.health||{};
    pill($("status-pill"), h.healthy ? "Онлайн" : "Требует внимания", h.healthy?"ok":"bad");
    text("runtime-version", (h.release_id && h.release_id !== "unknown") ? h.release_id : h.code_version);
    text("telegram-state", h.telegram);
    text("telemetry-state", h.telemetry_enabled ? "Включена" : "Выключена");
    text("active-agents", h.active_agents ?? 0);
    const b = item.billing || {};
    if (b.status === "paused") {
      pill($("status-pill"), "Пауза (ожидает оплаты)", "warn");
      if ($("billing-pill")) pill($("billing-pill"), "Ожидает 5 000 ₽", "warn");
      if ($("billing-desc")) $("billing-desc").textContent = "Подписка приостановлена. Вся память, переписки и настройки сохранены. Сразу после оплаты агент включится автоматически.";
    } else if (b.status === "exempt") {
      if ($("billing-card")) $("billing-card").classList.add("hidden");
    } else {
      if ($("billing-pill")) pill($("billing-pill"), b.paid_until_date ? ("Активна до " + b.paid_until_date) : "Активна", "ok");
    }
    if ($("ownership-pill")) {
      const isManaged = item.source === "managed";
      pill($("ownership-pill"), isManaged ? "В вашем аккаунте" : "Доступна передача", isManaged ? "ok" : "warn");
    }
  }


  async function loadCostsAnalytics(period = "month") {
    const box = $("costs-summary");
    if (!box) return;
    const labels = { day: "Сегодня", week: "7 дней", month: "30 дней", all: "Всё время" };
    if ($("costs-period-pill")) pill($("costs-period-pill"), labels[period] || period, "ok");
    const mk = (tag, cls, txt) => {
      const node = document.createElement(tag);
      if (cls) node.className = cls;
      if (txt !== undefined && txt !== null) node.textContent = String(txt);
      return node;
    };
    box.replaceChildren();
    const loadingCard = mk("div", "card");
    loadingCard.append(mk("div", "muted", "Загружаю счётчики токенов и расходов…"));
    box.append(loadingCard);
    try {
      const d = await request(`/v1/analytics/${period}`);
      const t = d.totals || {};
      box.replaceChildren();

      const sumCard = mk("div", "card");
      sumCard.append(mk("div", "muted", `Сводка по всем агентам (${labels[period] || period})`));
      const h2 = mk("h2", "", `${Number(t.cash_cost_rub || 0).toFixed(1)} ₽ `);
      const usdSpan = mk("span", "muted", `($${Number(t.cash_cost_usd || 0).toFixed(4)})`);
      usdSpan.style.fontSize = "14px";
      h2.append(usdSpan);
      sumCard.append(h2);

      const p1 = mk("p", "muted", `Из подписки UnoRouter (0 ₽ доплат): $${Number(t.subscription_equiv_usd || 0).toFixed(4)}`);
      const p2 = mk("p", "muted", `Токены: ${Number(t.total_tokens || 0).toLocaleString("ru-RU")} (вход ${Number(t.prompt_tokens || 0).toLocaleString("ru-RU")} · выход ${Number(t.completion_tokens || 0).toLocaleString("ru-RU")})`);
      const p3 = mk("p", "muted", `Голос TTS: ${Number(t.tts_chars || 0).toLocaleString("ru-RU")} симв. · STT: ${t.stt_calls || 0} ГС · Картинки: ${t.images || 0} · B-roll Wan 3.0: ${t.video_broll_sec || 0}с · Рендер Modal: ${t.modal_render_sec || 0}с`);
      sumCard.append(p1, p2, p3);
      box.append(sumCard);

      const clientsCard = mk("div", "card");
      clientsCard.append(mk("div", "muted", "По клиентам и агентам"));
      for (const c of (d.by_client || [])) {
        const row = mk("div", "");
        row.style.padding = "8px 0";
        row.style.borderBottom = "1px solid rgba(0,0,0,0.06)";
        const topLine = mk("div", "");
        topLine.append(
          mk("b", "", c.label || c.client || "—"),
          mk("span", "mono muted", ` (${c.client}) — `),
          mk("b", "", `${Number(c.cash_cost_rub || 0).toFixed(1)} ₽`),
          mk("span", "", ` ($${Number(c.cash_cost_usd || 0).toFixed(3)})`)
        );
        const subLine = mk(
          "div",
          "muted",
          `${Number(c.total_tokens || 0).toLocaleString("ru-RU")} tok · TTS ${c.tts_chars || 0} · img ${c.images || 0} · vid ${c.video_broll_sec || 0}с · modal ${c.modal_render_sec || 0}с`
        );
        subLine.style.fontSize = "13px";
        row.append(topLine, subLine);
        clientsCard.append(row);
      }
      box.append(clientsCard);

      if ((d.by_model || []).length) {
        const modelsCard = mk("div", "card");
        modelsCard.append(mk("div", "muted", "По моделям и провайдерам"));
        for (const m of d.by_model.slice(0, 10)) {
          const subBadge = (m.subscription_equiv_usd > 0 && m.cash_cost_usd === 0) ? " · подписка" : "";
          const row = mk("div", "");
          row.style.padding = "6px 0";
          row.style.borderBottom = "1px solid rgba(0,0,0,0.06)";
          row.style.fontSize = "13px";
          row.append(
            mk("div", "mono", m.key || "—"),
            mk("div", "", `$${Number(m.cash_cost_usd || 0).toFixed(4)}${subBadge} · ${m.requests || 0} запр. · ${Number(m.total_tokens || 0).toLocaleString("ru-RU")} tok`)
          );
          modelsCard.append(row);
        }
        box.append(modelsCard);
      }
    } catch (e) {
      box.replaceChildren();
      const errCard = mk("div", "card");
      errCard.append(mk("div", "muted", String((e && e.message) || e)));
      box.append(errCard);
    }
  }

  function selectTab(name) {
    document.querySelectorAll(".tab").forEach(x=>x.classList.toggle("active",x.dataset.tab===name));
    document.querySelectorAll("[data-panel]").forEach(x=>x.classList.toggle("hidden",x.dataset.panel!==name));
  }

  function catalogCard(item, statusLabel, statusKind) {
    const card=document.createElement("div"); card.className="card catalog-card";
    const top=document.createElement("div"); top.className="catalog-top";
    const titleWrap=document.createElement("div");
    const title=document.createElement("h2"); title.textContent=item.name||item.id;
    const publisher=document.createElement("div"); publisher.className="muted"; publisher.textContent=item.publisher||"Hermes";
    titleWrap.append(title,publisher);
    const state=document.createElement("span"); pill(state,statusLabel,statusKind);
    top.append(titleWrap,state);
    const summary=document.createElement("p"); summary.className="catalog-summary"; summary.textContent=item.summary||"";
    const meta=document.createElement("div"); meta.className="catalog-meta";
    for (const value of [item.kind||item.role, item.version ? "v"+item.version : "", item.connection_mode||""]) {
      if (!value) continue; const span=document.createElement("span"); span.textContent=value; meta.append(span);
    }
    card.append(top,summary,meta);
    return card;
  }

  function capabilityPresentation(item) {
    if (item.availability !== "available") return {label:"Скоро", kind:"warn"};
    const state=capabilityStates.get(item.id);
    if (!state) return {label:"Доступен", kind:"ok"};
    if (!state.installed) return {label:"Не установлен", kind:"warn"};
    if (!state.enabled || state.health === "disabled") return {label:"Выключен", kind:"warn"};
    if (state.health === "healthy") return {label:"Работает", kind:"ok"};
    if (state.health === "degraded") return {label:"Проблема", kind:"bad"};
    return {label:"Нужна проверка", kind:"warn"};
  }

  function capabilityReason(reason) {
    return ({
      ready:"Локальная проверка: OK",
      disabled:"Выключен в настройках",
      not_installed:"Компонент не установлен",
      config_mismatch:"Конфигурация требует внимания",
      runtime_unavailable:"Hermes сейчас не запущен",
      shared_dependency_unavailable:"Общий сервис недоступен",
      external_check_required:"Внешнее подключение проверяется отдельно",
      planned:"Скоро",
    })[reason] || "";
  }

  function capabilityActionButton(item, live) {
    if (!current || !live || item.availability !== "available") return null;
    if (item.id === "maton") {
      const button=document.createElement("button");
      button.className="secondary capability-button";
      button.dataset.capabilitySettings="maton";
      button.textContent="Настроить";
      return button;
    }
    if (!new Set(["image-studio","video-editor","web-search"]).has(item.id)) return null;
    if (!live.installed || live.reason === "config_mismatch") return null;
    const button=document.createElement("button");
    button.className=live.enabled?"danger-soft capability-button":"secondary capability-button";
    button.dataset.capabilityId=item.id;
    button.dataset.capabilityAction=live.enabled?"disable":"enable";
    button.textContent=live.enabled?"Выключить":"Включить";
    return button;
  }

  function catalogCapability(id) {
    return ((catalog&&catalog.capabilities)||[]).find(item=>item.id===id) || null;
  }

  function openKitchen(agentId) {
    const agent=((catalog&&catalog.agents)||[]).find(item=>item.id===agentId);
    if (!agent) { result("kitchen-result","Роль не найдена в текущем каталоге",true); return; }
    kitchenAgent=agent; kitchenOptional=new Set();
    text("kitchen-agent-name", agent.name||agent.id);
    text("kitchen-agent-summary", agent.summary||"");
    const required=$("kitchen-required"); required.textContent="";
    for (const id of agent.required_capabilities||[]) {
      const cap=catalogCapability(id); const chip=document.createElement("span"); chip.className="chip";
      chip.textContent="Обязательно: "+(cap&&cap.name||id); required.append(chip);
    }
    const options=$("kitchen-options"); options.textContent="";
    const optional=agent.optional_capabilities||[];
    if (!optional.length) { const note=document.createElement("p"); note.className="muted"; note.textContent="У этой роли нет дополнительных возможностей."; options.append(note); }
    for (const id of optional) {
      const cap=catalogCapability(id); const button=document.createElement("button");
      button.type="button"; button.className="secondary kitchen-option"; button.dataset.kitchenCapability=id;
      button.setAttribute("aria-pressed","false"); button.textContent="+ "+(cap&&cap.name||id); options.append(button);
    }
    $("kitchen-preview-button").disabled=false; $("kitchen-preview").textContent=""; $("kitchen-preview").classList.add("hidden");
    result("kitchen-result",""); selectTab("kitchen");
  }

  function kitchenConnectionLabel(connection) {
    if (!connection) return "Без подключения";
    if (connection.secret_required) return "Нужен личный ключ";
    if ((connection.oauth_scopes||[]).length) return "Нужен OAuth";
    return ({platform:"Через платформу",telegram:"Telegram",none:"Без подключения"})[connection.mode] || "Подключение: "+String(connection.mode||"none");
  }

  function renderKitchenPreview(data) {
    const root=$("kitchen-preview"); root.textContent=""; root.classList.remove("hidden");
    const summary=document.createElement("div"); summary.className="card catalog-card";
    const top=document.createElement("div"); top.className="catalog-top";
    const wrap=document.createElement("div"); const title=document.createElement("h2"); title.textContent=data.agent.name||data.agent.id;
    const subtitle=document.createElement("div"); subtitle.className="muted"; subtitle.textContent="План "+String(data.plan_sha256||"").slice(0,12)+" · каталог "+String(data.catalog_sha256||"").slice(0,12);
    wrap.append(title,subtitle); const state=document.createElement("span"); pill(state,"Ничего не применено","warn"); top.append(wrap,state);
    const meta=document.createElement("div"); meta.className="catalog-capabilities";
    for (const value of ["Runtime "+data.effective_runtime,"Пакет v"+(data.agent.version||""),"Модель "+(data.models&&data.models.primary||"platform/default")]) { const chip=document.createElement("span"); chip.className="chip"; chip.textContent=value; meta.append(chip); }
    summary.append(top,meta); root.append(summary);
    for (const item of data.capabilities||[]) {
      const card=catalogCard(item,item.required?"Обязательно":"Опционально",item.required?"ok":"warn");
      const chips=document.createElement("div"); chips.className="catalog-capabilities";
      const labels=[kitchenConnectionLabel(item.connection),"Действия: "+String(item.permissions&&item.permissions.action_default||"observe")];
      if (item.metering && item.metering!=="none") labels.push("Учёт использования");
      for (const value of labels) { const chip=document.createElement("span"); chip.className="chip"; chip.textContent=value; chips.append(chip); }
      card.append(chips); root.append(card);
    }
  }

  async function loadKitchenPreview() {
    if (!kitchenAgent) throw new Error("Сначала выбери AI-сотрудника");
    result("kitchen-result","Собираю безопасный рецепт…");
    const data=await request("/v1/kitchen/preview",{method:"POST",body:JSON.stringify({agent_id:kitchenAgent.id,optional_capabilities:[...kitchenOptional].sort()})});
    renderKitchenPreview(data); result("kitchen-result","Рецепт готов. Ничего не установлено и не изменено.");
  }

  function renderCatalog(data) {
    const capabilities=(data&&data.capabilities)||[];
    const agents=(data&&data.agents)||[];
    text("tools-count", capabilities.length);
    text("employees-count", agents.length);
    const toolsRoot=$("tools-list"); toolsRoot.textContent="";
    const sorted=[...capabilities].sort((a,b)=>Number(b.availability==="available")-Number(a.availability==="available") || String(a.name).localeCompare(String(b.name)));
    for (const item of sorted) {
      const presentation=capabilityPresentation(item);
      const card=catalogCard(item,presentation.label,presentation.kind);
      const meta=document.createElement("div"); meta.className="catalog-capabilities";
      const action=document.createElement("span"); action.className="chip"; action.textContent="Режим: "+(item.action_default||"observe"); meta.append(action);
      const live=capabilityStates.get(item.id);
      if (live) {
        const installed=document.createElement("span"); installed.className="chip"; installed.textContent=live.installed?"Установлен":"Не установлен"; meta.append(installed);
        const enabled=document.createElement("span"); enabled.className="chip"; enabled.textContent=live.enabled?"Включён":"Выключен"; meta.append(enabled);
        const reason=capabilityReason(live.reason); if (reason) { const detail=document.createElement("span"); detail.className="chip"; detail.textContent=reason; meta.append(detail); }
      }
      if (item.metering && item.metering!=="none") { const metering=document.createElement("span"); metering.className="chip"; metering.textContent="Usage metering"; meta.append(metering); }
      card.append(meta);
      const actionButton=capabilityActionButton(item,live);
      if (actionButton) { const actions=document.createElement("div"); actions.className="actions capability-actions"; actions.append(actionButton); card.append(actions); }
      toolsRoot.append(card);
    }
    const employeesRoot=$("employees-list"); employeesRoot.textContent="";
    const nameById=new Map(capabilities.map(x=>[x.id,x.name||x.id]));
    for (const item of agents) {
      const card=catalogCard(item,"Official","ok");
      const chips=document.createElement("div"); chips.className="catalog-capabilities";
      for (const id of item.required_capabilities||[]) { const chip=document.createElement("span"); chip.className="chip"; chip.textContent="✓ "+(nameById.get(id)||id); chips.append(chip); }
      for (const id of item.optional_capabilities||[]) { const chip=document.createElement("span"); chip.className="chip"; chip.textContent="+ "+(nameById.get(id)||id); chips.append(chip); }
      const actions=document.createElement("div"); actions.className="actions";
      const kitchen=document.createElement("button"); kitchen.type="button"; kitchen.className="secondary"; kitchen.dataset.kitchenAgent=item.id; kitchen.textContent="Собрать рецепт"; actions.append(kitchen);
      card.append(chips,actions); employeesRoot.append(card);
    }
  }

  async function loadCapabilityStates() {
    if (!current) return;
    try {
      const data=await request(`/v1/hermes/${current.profile}/capabilities`);
      capabilityStates=new Map((data.items||[]).map(item=>[item.id,item]));
      renderCatalog(catalog);
    } catch (_err) {
      capabilityStates=new Map();
      renderCatalog(catalog);
    }
  }


  async function loadMembers(){
    if(!current)return;
    const prof=encodeURIComponent(current.profile);
    const d=await request(`/v1/hermes/${prof}/members`);
    text("member-count",`${(d.members||[]).length} / ${d.limit||1}`);
    const r=$("members-list");
    r.textContent="";
    for(const m of d.members||[]){
      const c=document.createElement("div");
      c.className="card";
      const grants=(d.grants||[]).filter(g=>g.member_user_id==m.user_id);
      const top=document.createElement("div");
      top.className="row-between";
      const info=document.createElement("div");
      const strong=document.createElement("strong");
      strong.textContent=m.name||String(m.user_id);
      const sub=document.createElement("div");
      sub.className="muted";
      sub.textContent="Участник · полная память";
      info.append(strong,sub);
      const remove=document.createElement("button");
      remove.className="danger-soft";
      remove.dataset.removeMember=m.user_id;
      remove.textContent="Удалить";
      top.append(info,remove);
      const ge=document.createElement("div");
      ge.className="muted grants";
      c.append(top,ge);
      if(grants.length){
        ge.textContent="";
        for(const g of grants){
          const row=document.createElement("div");
          row.className="row-between";
          const label=document.createElement("span");
          label.textContent=`${g.tool_name} · до ${new Date(g.expires_at*1000).toLocaleDateString()}`;
          const rb=document.createElement("button");
          rb.className="danger-soft";
          rb.dataset.revokeMember=m.user_id;
          rb.dataset.revokeTool=g.tool_name;
          rb.textContent="Отозвать";
          row.append(label,rb);
          ge.append(row);
        }
      } else ge.textContent="Инструменты: разрешений пока нет";
      r.append(c);
    }
    for(const q of d.pending||[]){
      const c=document.createElement("div");
      c.className="card";
      const t=document.createElement("strong");
      t.textContent=`${q.member_name||q.member_user_id} просит: ${q.tool_name}`;
      const a=document.createElement("div");
      a.className="actions";
      for(const days of [1,7,30]){
        const b=document.createElement("button");
        b.className="secondary";
        b.dataset.grantMember=q.member_user_id;
        b.dataset.grantTool=q.tool_name;
        b.dataset.grantDays=days;
        b.textContent=`Разрешить ${days} дн.`;
        a.append(b);
      }
      c.append(t,a);
      r.append(c);
    }
    try {
      const invData=await request(`/v1/hermes/${prof}/invites`);
      for(const inv of invData.items||[]){
        const c=document.createElement("div");
        c.className="card";
        const top=document.createElement("div");
        top.className="row-between";
        const info=document.createElement("div");
        const strong=document.createElement("strong");
        strong.textContent="Активное приглашение";
        const sub=document.createElement("div");
        sub.className="muted";
        sub.textContent=`Действует до ${new Date(inv.expires_at*1000).toLocaleString()}`;
        info.append(strong,sub);
        const rev=document.createElement("button");
        rev.className="danger-soft";
        rev.dataset.revokeInvite=inv.token;
        rev.textContent="Отозвать";
        top.append(info,rev);
        c.append(top);
        r.append(c);
      }
    } catch (_e) {}
    $("create-invite").disabled=(d.members||[]).length>=(d.limit||1);
  }

  async function loadConnections() {
    if (!current) return;
    const data = await request(`/v1/hermes/${current.profile}/connections`);
    const root=$("connections-list"); root.textContent="";
    for (const item of data.items||[]) {
      const card=document.createElement("div"); card.className="card connection";
      const left=document.createElement("div");
      const title=document.createElement("strong"); title.textContent=item.id==="maton"?"Maton":"Telegram";
      const sub=document.createElement("div"); sub.className="muted"; sub.textContent=item.id==="maton"?"MCP и внешние сервисы":"Канал связи с Hermes";
      left.append(title,sub);
      const state=document.createElement("span"); state.className="pill";
      const ok=item.id==="maton" ? item.configured : item.status==="connected";
      state.textContent=ok?"Подключён":"Не подключён"; state.classList.add(ok?"ok":"warn");
      card.append(left,state); root.append(card);
    }
  }

  async function loadSecrets() {
    if (!current) return;
    const data=await request(`/v1/hermes/${current.profile}/secrets`);
    const item=(data.items||[]).find(x=>x.name==="MCP_MATON_API_KEY");
    if (item && item.configured) pill($("maton-secret-state"), `••••${item.last4}`, "ok");
    else pill($("maton-secret-state"), "Не подключён", "warn");
  }

  async function refreshHermes() {
    current=await request(`/v1/hermes/${current.profile}`); renderHermes(current);
  }

  document.addEventListener("click", async (event) => {
    const tab=event.target.closest(".tab");
    if (tab) { selectTab(tab.dataset.tab); if (tab.dataset.tab === "costs") loadCostsAnalytics("month"); return; }
    const kitchenAgentButton=event.target.closest("button[data-kitchen-agent]");
    if (kitchenAgentButton) { openKitchen(kitchenAgentButton.dataset.kitchenAgent); return; }
    const kitchenOption=event.target.closest("button[data-kitchen-capability]");
    if (kitchenOption) {
      const id=kitchenOption.dataset.kitchenCapability;
      if (kitchenOptional.has(id)) kitchenOptional.delete(id); else kitchenOptional.add(id);
      const selected=kitchenOptional.has(id); kitchenOption.setAttribute("aria-pressed",selected?"true":"false");
      kitchenOption.classList.toggle("selected",selected); return;
    }
    const costsBtn=event.target.closest("[data-costs-period]");
    if (costsBtn) { await loadCostsAnalytics(costsBtn.dataset.costsPeriod); return; }
    const kitchenPreviewButton=event.target.closest("#kitchen-preview-button");
    if (kitchenPreviewButton) {
      kitchenPreviewButton.disabled=true;
      try { await loadKitchenPreview(); } catch (err) { result("kitchen-result",String(err&&err.message||err),true); }
      finally { kitchenPreviewButton.disabled=!kitchenAgent; }
      return;
    }
    if (!current) return;
    const button=event.target.closest("button"); if (!button) return;
    if(button.id==="copy-invite"){await navigator.clipboard.writeText($("invite-url").value);result("team-result","Ссылка скопирована");return;}
    if (!current) return;
    if (button.dataset.capabilitySettings === "maton") { selectTab("secrets"); return; }
    button.disabled=true;
    try {
      const prof=encodeURIComponent(current.profile);
      if(button.id==="create-invite"){const d=await request(`/v1/hermes/${prof}/members/invite`,{method:"POST",body:"{}"});$("invite-url").value=d.invite_url;$("invite-box").classList.remove("hidden");result("team-result","Приглашение создано");await loadMembers();}
      else if(button.dataset.revokeInvite){await request(`/v1/hermes/${prof}/invites/${encodeURIComponent(button.dataset.revokeInvite)}`,{method:"DELETE",body:"{}"});result("team-result","Приглашение отозвано");await loadMembers();}
      else if(button.dataset.removeMember){
        const mid=String(button.dataset.removeMember);
        if(!ID_RE.test(mid)) throw new Error("Неверный ID участника");
        await request(`/v1/hermes/${prof}/members/${encodeURIComponent(mid)}`,{method:"DELETE",body:"{}"});
        await loadMembers();
      }
      else if(button.dataset.grantMember){
        const mid=String(button.dataset.grantMember);
        if(!ID_RE.test(mid)) throw new Error("Неверный ID участника");
        await request(`/v1/hermes/${prof}/members/${encodeURIComponent(mid)}/grants`,{method:"POST",body:JSON.stringify({tool_name:button.dataset.grantTool,ttl_days:Number(button.dataset.grantDays)})});
        await loadMembers();
      }
      else if(button.dataset.revokeMember){
        const mid=String(button.dataset.revokeMember);
        if(!ID_RE.test(mid)) throw new Error("Неверный ID участника");
        await request(`/v1/hermes/${prof}/members/${encodeURIComponent(mid)}/grants`,{method:"DELETE",body:JSON.stringify({tool_name:button.dataset.revokeTool})});
        await loadMembers();
      }
      else if (button.dataset.capabilityId && button.dataset.capabilityAction) {
        const id=button.dataset.capabilityId; const action=button.dataset.capabilityAction;
        result("tools-result", action==="enable"?"Включаю и проверяю Hermes…":"Выключаю и проверяю Hermes…");
        const data=await request(`/v1/hermes/${current.profile}/capabilities/${id}/${action}`,{method:"POST",body:"{}"});
        result("tools-result",data.outcome==="unchanged"?"Состояние уже было применено":(action==="enable"?"Инструмент включён":"Инструмент выключен"));
        await Promise.all([refreshHermes(),loadCapabilityStates()]);
      } else if (button.id==="health-button") {
        result("hermes-result","Проверяю…");
        const h=await request(`/v1/hermes/${current.profile}/health-check`,{method:"POST",body:"{}"});
        result("hermes-result",h.healthy?"Все базовые проверки пройдены":"Есть компонент, требующий внимания",!h.healthy); await refreshHermes(); await loadCapabilityStates();
      } else if (button.id==="pay-subscription-button") {
        result("billing-result","Формирую защищённую ссылку Prodamus (5 000 ₽)…");
        const data=await request(`/v1/hermes/${current.profile}/billing/link`,{method:"POST",body:"{}"});
        if(data.payment_url){
          result("billing-result","Открываю страницу оплаты…");
          if(tg && tg.openLink) tg.openLink(data.payment_url); else window.open(data.payment_url,"_blank");
        }
      } else if (button.id==="buy-trial-button") {
        result("trial-result","Формирую ссылку на пробный месяц (1 490 ₽)…");
        const data=await request("/v1/trial-link",{method:"POST",body:"{}"});
        if(data.payment_url){
          result("trial-result","Открываю страницу оплаты…");
          if(tg && tg.openLink) tg.openLink(data.payment_url); else window.open(data.payment_url,"_blank");
        }
      } else if (button.id==="restart-button") {
        result("hermes-result","Перезапускаю только idle Hermes…");
        await request(`/v1/hermes/${current.profile}/restart`,{method:"POST",body:"{}"}); result("hermes-result","Hermes снова онлайн"); await refreshHermes(); await loadCapabilityStates();
      } else if (button.id==="save-maton") {
        const value=$("maton-key").value.trim(); if(!value) throw new Error("Вставь Maton API key");
        result("secret-result","Проверяю ключ Maton…");
        await request(`/v1/hermes/${current.profile}/secrets/MCP_MATON_API_KEY`,{method:"PUT",body:JSON.stringify({value})});
        $("maton-key").value=""; result("secret-result","Ключ проверен и сохранён. Перезапусти Hermes для применения."); await Promise.all([loadSecrets(),loadConnections(),loadCapabilityStates()]);
      } else if (button.id==="test-maton") {
        result("secret-result","Проверяю Maton…");
        const data=await request(`/v1/hermes/${current.profile}/connections/maton/test`,{method:"POST",body:"{}"});
        result("secret-result",data.check==="valid"?"Maton отвечает, ключ валиден":`Статус Maton: ${data.check}`,data.check!=="valid"); await loadCapabilityStates();
      } else if (button.id==="delete-maton") {
        await request(`/v1/hermes/${current.profile}/secrets/MCP_MATON_API_KEY`,{method:"DELETE",body:"{}"});
        result("secret-result","Ключ удалён. Перезапусти Hermes для применения."); await Promise.all([loadSecrets(),loadConnections(),loadCapabilityStates()]);
      }
    } catch (err) {
      const message=String(err && err.message || err);
      const isTeamBtn = button.id==="create-invite" || button.dataset.revokeInvite || button.dataset.removeMember || button.dataset.grantMember || button.dataset.revokeMember;
      const target=button.dataset.capabilityId?"tools-result":(button.id.includes("maton")?"secret-result":(isTeamBtn?"team-result":"hermes-result"));
      result(target,message,true);
    } finally { button.disabled=false; }
  });

  authenticate().catch(err => { text("auth-state", String(err && err.message || err)); $("empty-state").classList.remove("hidden"); });
})();
