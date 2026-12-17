"use strict";
(() => {
  const panel = document.getElementById("ai-panel"), launcher = document.getElementById("ai-launcher");
  const summon = document.getElementById("ai-summon");
  const visibleToggles = document.querySelectorAll("[data-ai-visible-toggle]");
  let visible = true, opening = false, openGeneration = 0;
  try {visible = localStorage.getItem("ibhics-ai-visible") !== "0";} catch {}
  launcher.hidden = !visible;
  summon.hidden = visible;
  const form = document.getElementById("ai-chat-form"), list = document.getElementById("ai-chat");
  const input = form.elements.message, send = document.getElementById("ai-send"), include = form.elements.include_context;
  const statusText = document.getElementById("ai-status"), enable = document.getElementById("ai-enabled");
  let language = "en";
  try {if (localStorage.getItem("ibhics-ai-language") === "th") language = "th";} catch {}
  let copy = AI_LOCALES[language];
  const languageSelect = document.getElementById("ai-language");
  const quotaMessage = "โควตาบัญชี GPT ของน้อง ib หมดแล้วค่ะ รอให้โควตารีเซ็ตตามแพ็กเกจ หรือติดต่อผู้ขายเพื่อออก License ด้วยบัญชีอื่นนะคะ";
  const errorText = err => err.status === 429 && /AI_QUOTA_EXHAUSTED|The GPT account for the AI assistant has run out of credits/.test(err.message) ? quotaMessage : copy.errors[err.message] || copy.unavailable;
  const quotaNotice = document.createElement("div");
  quotaNotice.className = "ai-state";
  quotaNotice.id = "ai-quota-notice";
  quotaNotice.lang = "th";
  quotaNotice.setAttribute("role", "status");
  quotaNotice.textContent = "⚠ " + quotaMessage;
  quotaNotice.hidden = true;
  panel.querySelector("header").after(quotaNotice);
  let history = [], busy = false, available = false, generation = 0, allowance = null;
  let licensed = null, statusRequest = null;
  const licenseNotice = document.createElement("section");
  licenseNotice.className = "ai-license-notice";
  licenseNotice.id = "ai-license-notice";
  licenseNotice.lang = "en";
  licenseNotice.setAttribute("aria-label", "Support license required");
  licenseNotice.hidden = true;
  const noticeClose = document.createElement("button");
  noticeClose.type = "button";
  noticeClose.className = "ai-license-close";
  noticeClose.setAttribute("aria-label", "Dismiss license reminder");
  noticeClose.textContent = "×";
  const noticeTitle = document.createElement("strong");
  noticeTitle.textContent = "Nong ib is sleeping";
  const noticeText = document.createElement("p");
  noticeText.setAttribute("role", "status");
  noticeText.textContent = "Please activate or renew your Support License to wake Nong ib and use AI chat.";
  const licenseLink = document.createElement("a");
  licenseLink.href = "#system";
  licenseLink.dataset.tabLink = "about";
  licenseLink.textContent = "Manage Support License →";
  licenseNotice.append(noticeClose, noticeTitle, noticeText, licenseLink);
  launcher.after(licenseNotice);
  const sleepMarks = document.createElement("span");
  sleepMarks.className = "ai-sleep-marks";
  sleepMarks.setAttribute("aria-hidden", "true");
  ["z", "Z", "Z"].forEach(text => {
    const mark = document.createElement("i"); mark.textContent = text; sleepMarks.append(mark);
  });
  launcher.append(sleepMarks);
  function syncVisibility() {
    const expanded = !panel.hidden || !licenseNotice.hidden;
    const wasHidden = launcher.hidden;
    launcher.hidden = !visible && !expanded && !opening;
    summon.hidden = visible;
    visibleToggles.forEach(toggle => {toggle.checked = visible;});
    [launcher, summon].forEach(button => button.setAttribute("aria-expanded", String(expanded)));
    if (wasHidden && !launcher.hidden) layout();
  }
  function setVisible(value) {
    visible = value;
    syncVisibility();
    if (visible) refreshStatus();
  }
  visibleToggles.forEach(toggle => {
    toggle.addEventListener("change", () => {
      try {localStorage.setItem("ibhics-ai-visible", toggle.checked ? "1" : "0");} catch {}
      setVisible(toggle.checked);
    });
    // Keep the user dropdown open, including clicks on the label's text.
    toggle.closest("label").addEventListener("click", event => event.stopPropagation());
  });
  window.addEventListener("storage", event => {
    if (event.key === "ibhics-ai-visible" || event.key === null) {
      let value = true;
      try {value = localStorage.getItem("ibhics-ai-visible") !== "0";} catch {}
      setVisible(value);
    }
  });
  function collapse(restoreFocus = false) {
    openGeneration++;
    opening = false;
    launcher.classList.remove("ai-summoning");
    panel.hidden = licenseNotice.hidden = true;
    syncVisibility();
    if (restoreFocus) (visible ? launcher : summon).focus();
  }
  function applyLicense(value) {
    const wasLicensed = licensed;
    licensed = value;
    launcher.classList.toggle("is-sleeping", !value);
    const image = launcher.querySelector("img");
    image.src = value ? "ai-elephant.webp" : "ai-elephant-sleeping.webp";
    image.alt = value ? copy.mascotAlt : "Nong ib sleeping — Support License required";
    launcher.setAttribute("aria-label", value ? copy.mascotAlt : "Nong ib is sleeping. Manage Support License");
    launcher.setAttribute("aria-controls", value ? "ai-panel" : licenseNotice.id);
    if (!value) {
      panel.hidden = true;
      launcher.setAttribute("aria-expanded", String(!licenseNotice.hidden));
      if (wasLicensed === true) {generation++; history = []; input.value = ""; welcome();}
    } else if (wasLicensed !== true) {panel.hidden = licenseNotice.hidden = true;}
    syncVisibility();
  }
  function layout() {
    const viewport=window.visualViewport, margin=14, gap=12;
    const width=Math.min(document.documentElement.clientWidth, viewport?.width || innerWidth);
    const height=viewport?.height || document.documentElement.clientHeight;
    const offsetX=viewport?.offsetLeft || 0, offsetY=viewport?.offsetTop || 0;
    const dollWidth=width<600 ? 50 : 64, dollHeight=dollWidth*1.12+10;
    const dollLeft=offsetX+Math.max(margin,width-margin-dollWidth);
    const dollTop=offsetY+Math.max(margin,height-margin-dollHeight);
    Object.assign(launcher.style,{left:`${dollLeft}px`,top:`${dollTop}px`,right:"auto",bottom:"auto",width:`${dollWidth}px`,height:`${dollHeight}px`});
    const panelWidth=Math.min(410,Math.max(0,width-margin*2));
    const panelHeight=Math.min(650,Math.max(220,height-dollHeight-margin*3),height-margin*2);
    const left=offsetX+Math.max(margin,width-margin-panelWidth);
    const top=offsetY+Math.max(margin,dollTop-offsetY-gap-panelHeight);
    Object.assign(panel.style,{left:`${left}px`,top:`${top}px`,right:"auto",bottom:"auto",width:`${panelWidth}px`,height:`${panelHeight}px`});
    Object.assign(licenseNotice.style, {
      left:`${left}px`, bottom:`${Math.max(margin, innerHeight-dollTop+gap)}px`,
      width:`${Math.min(320, Math.max(0, width-margin*2))}px`,
      maxHeight:`${Math.max(80,dollTop-offsetY-margin-gap)}px`
    });
    // Align the narrower reminder with the right edge of the chat panel.
    licenseNotice.style.left = `${offsetX+Math.max(margin,width-margin-Math.min(320,width-margin*2))}px`;
  }
  window.addEventListener("resize",layout);
  window.visualViewport?.addEventListener("resize",layout);
  window.visualViewport?.addEventListener("scroll",layout);
  syncVisibility();
  layout();
  function message(text, kind = "assistant") {
    const el = document.createElement("div"); el.className = `ai-message ${kind}`;
    el.textContent = text; list.append(el); list.scrollTop = list.scrollHeight; return el;
  }
  const operations = createAssistantOperations({list,message,api,post,getLanguage:()=>language,
    onBusy: value => {input.disabled=send.disabled=value; if(!value)refreshStatus();}
  });
  document.getElementById("ai-actions").addEventListener("click", async () => {
    if (busy) return;
    try {await operations.open();} catch (err) {message(err.message || copy.unavailable,"error");}
  });
  function welcome() {
    list.replaceChildren();
    const mascot=document.createElement("img");mascot.src="ai-elephant.webp";mascot.alt=copy.mascotAlt;mascot.className="ai-welcome";list.append(mascot);
    message(copy.welcome);
    const suggestions = document.createElement("div"); suggestions.className = "ai-suggestions";
    copy.questions.forEach(text => {
      const b = document.createElement("button"); b.type = "button"; b.textContent = text;
      b.addEventListener("click", () => {input.value = text; input.focus();}); suggestions.append(b);
    }); list.append(suggestions);
  }
  async function refreshStatus() {
    if (statusRequest) return statusRequest;
    statusRequest = loadStatus();
    try {return await statusRequest;} finally {statusRequest = null;}
  }
  async function loadStatus() {
    try {
      const s = await api("/assistant/status"); available = s.available;
      quotaNotice.hidden = !s.quota_exhausted;
      applyLicense(s.licensed === true);
      statusText.textContent = (copy.status[s.reason_code] || copy.errors[s.reason] || copy.status.ready) + (s.available && allowance ? copy.usage(allowance.used,allowance.limit) : ""); enable.checked = s.enabled;
      if(s.last_failure) {
        const reasons = {
          timeout: "น้อง ib ตอบไม่ทันเวลา ลองใหม่สักครู่ หรือตรวจการเชื่อมต่อค่ะ",
          auth_expired: "สิทธิ์บริการ AI หมดอายุ ติดต่อผู้ขายเพื่อต่ออายุค่ะ",
          quota_exhausted: quotaMessage,
          network: "เชื่อมต่อ AI ไม่ได้ ตรวจ DNS เครือข่ายและ TLS แล้วลองใหม่ค่ะ",
          binary_missing: "ไม่พบโปรแกรม AI ที่พร้อมใช้งาน ติดต่อ Support เพื่อตรวจการติดตั้งค่ะ",
          no_answer: "AI ไม่ได้ส่งคำตอบกลับมา ลองใหม่หรือติดต่อ Support ค่ะ",
          cli_error: "โปรแกรม AI ทำงานไม่สำเร็จ ลองใหม่หรือติดต่อ Support ค่ะ"
        };
        statusText.textContent += " " + (language === "th" ? reasons[s.last_failure.reason] || copy.unavailable : s.last_failure.message);
      }
      if(s.preview_notice)statusText.textContent += " " + s.preview_notice;
      enable.closest("label").hidden = !isAdmin(); enable.disabled = busy || (!s.enabled && (!s.licensed || !s.configured));
      document.getElementById("ai-privacy").textContent = copy.privacy;
      input.disabled = !available || busy; send.disabled = !available || busy;
      return s;
    } catch (err) {available = false; statusText.textContent = errorText(err); input.disabled = send.disabled = true;}
  }
  window.addEventListener("ibhics:explain-error", async event => {
    const {error, help} = event.detail;
    const requestGeneration = ++openGeneration;
    opening = true; syncVisibility();
    await refreshStatus();
    if (requestGeneration !== openGeneration) return;
    opening = false;
    // Catalog guidance remains readable even while the licensed assistant is asleep.
    licenseNotice.hidden = true;
    panel.hidden = false; syncVisibility(); layout();
    // น้อง ib speaks Thai: use the Thai catalog text when the card carries it.
    const said = help.th ? {...help, ...help.th} : help;
    message(`${said.title}\n${said.cause}\n${said.steps.map((step, i) => `${i + 1}. ${step}`).join('\n')}${help.fix ? `\n${help.fix.label}` : ''}`);
    input.value = `ช่วยอธิบาย error นี้และวิธีแก้สั้น ๆ:\n${error}`;
    if (available) input.focus();
  });
  async function toggleChat() {
    if (opening || !panel.hidden || !licenseNotice.hidden) {collapse(true); return;}
    const requestGeneration = ++openGeneration;
    opening = true;
    syncVisibility();
    if (!visible) launcher.classList.add("ai-summoning");
    const status = await refreshStatus();
    if (requestGeneration !== openGeneration) return;
    opening = false;
    if (!status) {collapse(true); toast(copy.unavailable, true); return;}
    if (!licensed) {
      licenseNotice.hidden = false;
      syncVisibility(); layout();
      licenseLink.focus();
      return;
    }
    panel.hidden = false; syncVisibility(); layout();
    if (available) input.focus();
  }
  launcher.addEventListener("animationend", () => launcher.classList.remove("ai-summoning"));
  launcher.addEventListener("click", toggleChat);
  summon.addEventListener("click", toggleChat);
  document.getElementById("ai-open-settings").addEventListener("click", () => {
    if (panel.hidden && licenseNotice.hidden) launcher.click();
  });
  document.getElementById("ai-close").addEventListener("click", () => {collapse(true);});
  noticeClose.addEventListener("click", () => {collapse(true);});
  licenseLink.addEventListener("click", () => {
    collapse();
    // Also select the tab when Settings is already the current page.
    selectTab("system-tabs", "about");
    setTimeout(() => document.getElementById("subscription-cards")?.scrollIntoView({block:"center"}), 0);
  });
  [panel, licenseNotice, launcher, summon].forEach(surface => surface.addEventListener("keydown", e => {
    if(e.key === "Escape"){collapse(true);e.stopPropagation();}
  }));
  function refreshWhenVisible() {
    if (!document.hidden && (visible || opening || !panel.hidden || !licenseNotice.hidden)) refreshStatus();
  }
  window.addEventListener("focus", refreshWhenVisible);
  document.addEventListener("visibilitychange", refreshWhenVisible);
  setInterval(refreshWhenVisible, 60000);
  document.getElementById("ai-clear").addEventListener("click", () => {generation++;history=[];input.value="";welcome();});
  enable.addEventListener("change", async () => {
    enable.disabled = true;
    try {await api("/assistant/config", {method:"PUT",body:JSON.stringify({enabled:enable.checked})});}
    catch(err){statusText.textContent=errorText(err);}
    await refreshStatus();
  });
  document.getElementById("ai-preview-context").addEventListener("click", async () => {
    const el = document.getElementById("ai-context");el.hidden=!el.hidden;
    if (!el.hidden) {
      try {el.textContent=JSON.stringify(await api("/assistant/context"),null,2);}
      catch(err){el.textContent=errorText(err);}
    }
  });
  form.addEventListener("submit", async e => {
    e.preventDefault(); if(busy || operations.isBusy() || !available || !input.value.trim()) return;
    const text=input.value.trim(), requestGeneration=generation;
    busy=true;languageSelect.disabled=true;send.disabled=input.disabled=enable.disabled=true;
    message(text,"user");input.value="";const pending=message(copy.thinking);pending.setAttribute("role","status");
    try {
      const r=await post("/assistant/chat",{message:text,history:history.slice(-8),include_context:include.checked,language});
      pending.remove();
      if(requestGeneration===generation){message(r.reply);if(r.proposal)operations.proposal(r.proposal);history.push({role:"user",content:text},{role:"assistant",content:r.reply.slice(0,3000)});history=history.slice(-8);}
      if(r.allowance?.limit)allowance=r.allowance;
      if(r.allowance?.limit)statusText.textContent=copy.usage(r.allowance.used,r.allowance.limit);
    } catch(err){pending.remove();if(requestGeneration===generation)message(errorText(err),"error");}
    finally{busy=false;languageSelect.disabled=false;await refreshStatus();if(!panel.hidden && available)input.focus();}
  });
  function applyLanguage() {
    copy = AI_LOCALES[language];
    panel.lang = language;
    document.getElementById("ai-visible-label").textContent = language === "th" ? "แสดงน้อง ib บนหน้าจอ" : "Keep Nong ib on screen";
    panel.setAttribute("aria-label", language === "th" ? "น้อง ib ผู้ช่วย AI ของ ibHiCS" : "Nong ib AI Assistant");
    launcher.querySelector(".ai-name").textContent = copy.name;
    panel.querySelector("header strong").textContent = copy.name;
    panel.querySelector("header small").textContent = language === "th" ? "ผู้ช่วย AI ของ ibHiCS · พร้อมดูแลคุณค่ะ" : "ibHiCS AI Assistant · Your support companion";
    enable.closest("label").lastChild.textContent = language === "th" ? " เปิดใช้ผู้ช่วย AI สำหรับระบบนี้" : " AI enabled for this installation";
    include.closest("label").lastChild.textContent = language === "th" ? " แนบสรุปสถานะระบบ" : " Include system summary";
    input.placeholder = language === "th" ? "พิมพ์คำถามให้น้อง ib ช่วยได้เลยค่ะ…" : "Ask Nong ib a question…";
    input.setAttribute("aria-label", language === "th" ? "คำถามของคุณ" : "Your question");
    document.getElementById("ai-preview-context").textContent = language === "th" ? "ดูข้อมูลที่จะแนบ" : "Preview context";
    document.getElementById("ai-clear").textContent = language === "th" ? "เริ่มแชตใหม่" : "New chat";
    document.getElementById("ai-actions").textContent = language === "th" ? "จัดการระบบ" : "Actions";
    send.textContent = language === "th" ? "ส่งข้อความ ↗" : "Send message ↗";
    document.getElementById("ai-close").setAttribute("aria-label", language === "th" ? "ย่อหน้าต่างแชต" : "Close chat");
    document.getElementById("ai-privacy").textContent = copy.privacy;
    languageSelect.value = language;
    if (!history.length && !busy) welcome();
    refreshWhenVisible();
  }
  languageSelect.addEventListener("change", () => {
    language = languageSelect.value === "th" ? "th" : "en";
    try {localStorage.setItem("ibhics-ai-language", language);} catch {}
    applyLanguage();
  });
  window.addEventListener("ibhics-license-changed", () => {refreshStatus();});
  applyLanguage();
})();
