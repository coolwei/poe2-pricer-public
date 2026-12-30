"use strict";

// 所有請求只由頁面載入（聯盟、歷史各一次）或使用者操作觸發；不得加入輪詢或自動重試。
// 所有外部文字一律經 textContent 寫入 DOM。
(() => {
  const $ = (id) => document.getElementById(id);
  const ui = {
    composer: $("composer"), text: $("text"), thumbs: $("thumbs"), files: $("files"),
    submit: $("submit"), submitLabel: $("submit-label"), message: $("message"),
    league: $("league"), refreshLeagues: $("refresh-leagues"), rate: $("rate"),
    batches: $("batches"), reloadHistory: $("reload-history"), historyMessage: $("history-message"),
    dropOverlay: $("drop-overlay"), toast: $("toast"),
    cropDialog: $("crop-dialog"), cropStage: $("crop-stage"), cropImage: $("crop-image"),
    cropSelection: $("crop-selection"), cropApply: $("crop-apply"),
  };

  const REALMS = { intl: "國際服", tw: "台服" };
  const CURRENCIES = { divine: "神聖石", exalted: "崇高石", chaos: "混沌石" };
  const RARITIES = {
    unique: ["unique", "傳奇"], rare: ["rare", "稀有"], magic: ["magic", "魔法"],
    normal: ["normal", "普通", "一般"], currency: ["currency", "通貨"], gem: ["gem", "寶石"],
  };
  const OK_STATUSES = new Set(["ok", "success", "completed", "done"]);

  // 與後端 web/app.py 的上限一致。
  const MAX_IMAGES = 10;
  const MAX_IMAGE_BYTES = 30 * 1024 * 1024;
  const MAX_TOTAL_BYTES = 60 * 1024 * 1024;
  // 原檔可以大於上傳上限，因為會先壓縮；再大則連讀取與解碼都可能耗盡分頁的記憶體。
  const MAX_SOURCE_BYTES = 100 * 1024 * 1024;

  // file 為原檔、blob 為實際送出的內容；autoCrop 為自動偵測到的範圍，crop 為目前採用的範圍。
  // problem 為 "crop"（裁切失敗）或 "pixels"（解析度過大）時，該圖片未經使用者處理前不得送出。
  let images = [];
  let submitting = false;
  let leagueRequest = 0;
  const deletedIds = new Set(); // 避免刪除前送出的歷史請求把已刪除的批次帶回畫面
  let toastTimer;

  // ---------- 共用工具 ----------
  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function setMessage(node, text = "", level = "info") {
    node.textContent = text;
    node.dataset.level = level;
    delete node.dataset.source;
  }

  function toast(text) {
    ui.toast.textContent = text;
    ui.toast.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { ui.toast.hidden = true; }, 3000);
  }

  function remember(key, value) {
    try { localStorage.setItem(`poe2-pricer.${key}`, value); } catch { /* 儲存空間不可用時不影響功能 */ }
  }

  function recall(key) {
    try { return localStorage.getItem(`poe2-pricer.${key}`) || ""; } catch { return ""; }
  }

  const isObject = (value) => value !== null && typeof value === "object" && !Array.isArray(value);
  const asArray = (value) => (Array.isArray(value) ? value : []);

  function errorText(body, status) {
    const detail = isObject(body) ? body.detail ?? body.message ?? body.error : null;
    if (typeof detail === "string" && detail) return detail;
    if (Array.isArray(detail)) {
      const lines = detail.map((d) => (isObject(d) ? [asArray(d.loc).join("."), d.msg].filter(Boolean).join("：") : String(d)));
      if (lines.length) return lines.join("\n");
    }
    if (isObject(detail) && typeof detail.message === "string") return detail.message;
    if (status === 429) return "查詢過於頻繁，請稍後再試";
    return `伺服器回應錯誤（HTTP ${status}）`;
  }

  async function api(path, options) {
    let response;
    try {
      response = await fetch(path, options);
    } catch {
      throw new Error("無法連線到伺服器，請確認服務是否執行中");
    }
    const raw = await response.text();
    let body = null;
    let valid = true;
    try { body = raw ? JSON.parse(raw) : null; } catch { valid = false; }
    if (!response.ok || !valid) {
      const error = new Error(response.ok ? "伺服器回應格式不正確" : errorText(body, response.status));
      error.status = response.status;
      error.body = body;
      error.retryAfter = response.headers.get("Retry-After");
      throw error;
    }
    return body;
  }

  // ---------- 工具列 ----------
  const currentRealm = () => document.querySelector('input[name="realm"]:checked').value;

  function showLeagueOption(label) {
    const option = el("option", "", label);
    option.value = "";
    ui.league.replaceChildren(option);
    ui.league.disabled = true;
  }

  function normalizeLeagues(body) {
    const list = Array.isArray(body) ? body : asArray(body?.leagues ?? body?.result);
    return list.map((entry) => {
      if (typeof entry === "string") return { id: entry, label: entry };
      const id = entry?.id ?? entry?.name;
      return id ? { id: String(id), label: String(entry.text ?? entry.name ?? id) } : null;
    }).filter(Boolean);
  }

  async function loadLeagues() {
    const realm = currentRealm();
    const request = ++leagueRequest;
    const previous = ui.league.value || recall(`league.${realm}`);
    showLeagueOption("載入中…");
    ui.refreshLeagues.disabled = true;
    try {
      const leagues = normalizeLeagues(await api(`/api/leagues?realm=${encodeURIComponent(realm)}`));
      if (request !== leagueRequest) return;
      if (!leagues.length) throw new Error("伺服器沒有回傳任何聯盟");
      ui.league.replaceChildren(...leagues.map(({ id, label }) => {
        const option = el("option", "", label);
        option.value = id;
        return option;
      }));
      if (leagues.some(({ id }) => id === previous)) ui.league.value = previous;
      ui.league.disabled = false;
      if (ui.message.dataset.source === "league") setMessage(ui.message);
    } catch (error) {
      if (request !== leagueRequest) return;
      if (previous) {
        // 取得清單失敗時仍可沿用這個伺服器上次使用的聯盟。
        showLeagueOption(`${previous}（上次使用）`);
        ui.league.options[0].value = previous;
        ui.league.disabled = false;
      } else {
        showLeagueOption("無法取得聯盟");
      }
      setMessage(ui.message, `聯盟載入失敗：${error.message}`, "error");
      ui.message.dataset.source = "league";
    } finally {
      if (request === leagueRequest) ui.refreshLeagues.disabled = false;
    }
  }

  function updateRate(body, error) {
    const status = body?.rate_limit_status ?? body?.detail?.rate_limit_status;
    let level = "ok";
    let text = "";
    let retry = error?.retryAfter;
    if (typeof status === "string") {
      text = status;
    } else if (isObject(status)) {
      const { remaining, limit } = status;
      text = String(status.message ?? status.status ?? status.state ?? "");
      if (remaining !== undefined && remaining !== null) {
        text += `${text ? "，" : ""}剩餘 ${remaining}${limit !== undefined && limit !== null ? `/${limit}` : ""}`;
        if (Number(remaining) <= 0) level = "warn";
      }
      retry = status.retry_after ?? retry;
      if (status.limited === true || status.is_limited === true) level = "error";
    }
    if (/^(ok|normal|available)$/i.test(text)) text = "正常";
    else if (/limited|throttl|blocked|exceeded|限流中|受限/i.test(text) && !/not[ _-]?limited|unlimited/i.test(text)) level = "error";
    if (error?.status === 429) {
      level = "error";
      text ||= "已達上限";
    }
    if (Number(retry) > 0) {
      text += `${text ? "，" : ""}${retry} 秒後可再查詢`;
      if (level === "ok") level = "warn";
    }
    ui.rate.dataset.level = text ? level : "unknown";
    ui.rate.textContent = `限流：${text || "上次回應未提供"}`;
  }

  // ---------- 輸入區 ----------
  let imageQueue = Promise.resolve(); // 逐張處理，避免同時解碼多張 4K 截圖

  function addImages(files) {
    const pictures = files.filter((file) => file.type.startsWith("image/"));
    const readable = pictures.filter((file) => file.size <= MAX_SOURCE_BYTES);
    const accepted = readable.slice(0, Math.max(0, MAX_IMAGES - images.length));
    const added = accepted.map((file) => {
      const url = URL.createObjectURL(file);
      return {
        file, blob: file, originalUrl: url, url, crop: null, autoCrop: null, manual: false, note: "", revision: 0,
        problem: "", inspected: false, inspection: ImageTools.withinPixelLimit(file).catch(() => true),
      };
    });
    images.push(...added);
    const skipped = [
      pictures.length < files.length && "已略過非圖片檔案",
      readable.length < pictures.length && `已略過超過 ${MAX_SOURCE_BYTES / 1024 / 1024} MB 的圖片`,
      accepted.length < readable.length && `一次最多 ${MAX_IMAGES} 張截圖，已略過 ${readable.length - accepted.length} 張`,
    ].filter(Boolean);
    if (skipped.length) setMessage(ui.message, skipped.join("；"), "error");
    else if (accepted.length) setMessage(ui.message);
    added.forEach((image) => processImage(image));
    renderThumbs();
  }

  // `crop` 的意義同 ImageTools.process；同一張圖只採用最後一次操作的結果。
  function processImage(image, crop) {
    const revision = ++image.revision;
    image.busy = true;
    image.ready = imageQueue = imageQueue.then(async () => {
      const outdated = () => revision !== image.revision || !images.includes(image);
      if (outdated()) return;
      let result = null;
      let tooLarge = !(await image.inspection);
      if (!tooLarge) {
        if (!image.inspected) {
          image.inspected = true; // 確認解析度合理後才讓瀏覽器解碼縮圖
          renderThumbs();
        }
        try {
          result = await ImageTools.process(image.file, crop);
        } catch (error) {
          tooLarge = error?.name === "ImageTooLargeError"; // 檔頭無法判讀的格式在解碼後才知道
        }
      }
      if (outdated()) return;
      image.busy = false;
      image.problem = "";
      if (tooLarge) {
        image.inspected = false;
        image.problem = "pixels";
        image.note = "解析度過大（上限 5,000 萬像素），請移除";
        renderThumbs();
        return;
      }
      // 已有明確的裁切範圍時，原圖可能含框外的私人畫面：保留上次的結果並等使用者決定，不得改送原圖。
      if (!result && (crop || (crop === undefined && image.autoCrop))) {
        image.problem = "crop";
        image.note = "裁切失敗，尚不能送出。請重試手動裁切，或改用原圖";
        renderThumbs();
        return;
      }
      // 從未裁切過、或使用者明確選擇原圖時，瀏覽器無法處理就送出原檔，由伺服器壓縮。
      image.blob = result?.blob ?? image.file;
      image.crop = result?.crop ?? null;
      image.manual = Boolean(crop);
      if (crop === undefined) image.autoCrop = image.crop;
      image.note = describeImage(image, result);
      if (image.url !== image.originalUrl) URL.revokeObjectURL(image.url);
      image.url = image.blob === image.file ? image.originalUrl : URL.createObjectURL(image.blob);
      renderThumbs();
    });
  }

  const SEND_ORIGINAL = "改用原圖（僅壓縮）";

  function describeImage({ file, blob, crop, manual }, result) {
    const before = ImageTools.formatBytes(file.size);
    if (!result) return `瀏覽器無法處理，將送出原檔 · ${before}`;
    if (!result.processed) return `原圖 · ${before}`;
    const action = crop ? (manual ? "手動裁切" : "自動裁切") : "已壓縮";
    return `${action} · ${before} → ${ImageTools.formatBytes(blob.size)}`;
  }

  function removeImages(targets) {
    targets.forEach(({ url, originalUrl }) => {
      URL.revokeObjectURL(originalUrl);
      if (url !== originalUrl) URL.revokeObjectURL(url);
    });
    images = images.filter((image) => !targets.includes(image));
    if (targets.includes(cropTarget)) ui.cropDialog.close();
    renderThumbs();
  }

  function button(label, ariaLabel, onClick) {
    const node = el("button", "", label);
    node.type = "button";
    node.setAttribute("aria-label", ariaLabel);
    node.addEventListener("click", onClick);
    return node;
  }

  function renderThumbs() {
    // 處理完成時會重畫清單，須把鍵盤焦點還給同一個按鈕。
    const focusKey = document.activeElement?.dataset?.focusKey;
    ui.thumbs.hidden = images.length === 0;
    ui.thumbs.replaceChildren(...images.map((image, index) => {
      const name = `截圖 ${index + 1}`;
      const item = el("li");
      const img = el("img");
      if (image.inspected) img.src = image.url;
      img.alt = name;
      const action = (kind, label, ariaLabel, onClick) => {
        const node = button(label, ariaLabel, onClick);
        node.dataset.focusKey = `${image.originalUrl} ${kind}`;
        return node;
      };
      const preview = action("preview", "", `手動裁切${name}`, () => openCrop(image));
      preview.className = "thumb-preview";
      preview.title = "點擊以手動框選裝備區";
      preview.append(img);
      const note = el("p", "thumb-note", image.busy ? "處理中…" : image.note);
      if (image.problem && !image.busy) note.dataset.level = "error";
      item.append(preview, note);
      const cropFailed = image.problem === "crop";
      if (cropFailed) item.append(action("retry", "重試手動裁切", `${name}：重試手動裁切`, () => openCrop(image)));
      if (cropFailed || (!image.problem && (image.crop || image.autoCrop))) {
        const useOriginal = cropFailed || image.crop;
        const label = useOriginal ? SEND_ORIGINAL : "改用自動裁切";
        const toggle = action("toggle", label, `${name}：${label}`, () => {
          if (image.busy) return;
          processImage(image, useOriginal ? null : undefined);
          renderThumbs();
        });
        toggle.setAttribute("aria-disabled", String(Boolean(image.busy)));
        item.append(toggle);
      }
      item.append(action("remove", "移除", `移除${name}`, () => {
        removeImages([image]);
        (ui.thumbs.children[Math.min(index, images.length - 1)]?.lastElementChild ?? ui.text).focus();
      }));
      return item;
    }));
    if (focusKey) {
      Array.from(ui.thumbs.querySelectorAll("button")).find((node) => node.dataset.focusKey === focusKey)?.focus();
    }
  }

  // ---------- 手動裁切 ----------
  let cropTarget = null;
  let selection = null; // 相對於圖片的比例座標（0–1）
  let dragStart = null;

  function showSelection() {
    ui.cropSelection.hidden = !selection;
    ui.cropApply.disabled = !selection;
    if (!selection) return;
    for (const [side, value] of Object.entries({
      left: selection.x, top: selection.y, width: selection.width, height: selection.height,
    })) ui.cropSelection.style[side] = `${value * 100}%`;
  }

  function openCrop(image) {
    if (!image.inspected) return;
    cropTarget = image;
    selection = null;
    dragStart = null;
    ui.cropImage.src = image.originalUrl;
    showSelection();
    ui.cropDialog.showModal();
  }

  function pointerPosition(event) {
    const box = ui.cropImage.getBoundingClientRect();
    const clamp = (value) => Math.min(1, Math.max(0, value));
    return { x: clamp((event.clientX - box.left) / box.width), y: clamp((event.clientY - box.top) / box.height) };
  }

  ui.cropStage.addEventListener("pointerdown", (event) => {
    if (event.button !== 0 || !ui.cropImage.naturalWidth) return;
    event.preventDefault();
    ui.cropStage.setPointerCapture(event.pointerId);
    dragStart = pointerPosition(event);
    selection = null;
    showSelection();
  });
  ui.cropStage.addEventListener("pointermove", (event) => {
    if (!dragStart) return;
    const end = pointerPosition(event);
    const area = {
      x: Math.min(dragStart.x, end.x), y: Math.min(dragStart.y, end.y),
      width: Math.abs(end.x - dragStart.x), height: Math.abs(end.y - dragStart.y),
    };
    // 小於 16 像素視為誤觸
    const { naturalWidth, naturalHeight } = ui.cropImage;
    selection = area.width * naturalWidth >= 16 && area.height * naturalHeight >= 16 ? area : null;
    showSelection();
  });
  for (const type of ["pointerup", "pointercancel"]) {
    ui.cropStage.addEventListener(type, () => { dragStart = null; });
  }
  ui.cropApply.addEventListener("click", () => {
    const { naturalWidth, naturalHeight } = ui.cropImage;
    const x = Math.floor(selection.x * naturalWidth);
    const y = Math.floor(selection.y * naturalHeight);
    processImage(cropTarget, {
      x, y,
      width: Math.min(naturalWidth - x, Math.ceil(selection.width * naturalWidth)),
      height: Math.min(naturalHeight - y, Math.ceil(selection.height * naturalHeight)),
    });
    ui.cropDialog.close();
    renderThumbs();
  });
  $("crop-cancel").addEventListener("click", () => ui.cropDialog.close());
  ui.cropDialog.addEventListener("close", () => {
    cropTarget = null;
    ui.cropImage.removeAttribute("src");
  });

  function clipboardImages(data) {
    const fromItems = Array.from(data.items ?? [])
      .filter((item) => item.kind === "file" && item.type.startsWith("image/"))
      .map((item) => item.getAsFile())
      .filter(Boolean);
    const fromFiles = Array.from(data.files ?? []).filter((file) => file.type.startsWith("image/"));
    // 兩者是同一批資料的不同介面，取較完整者以免重複。
    return fromItems.length >= fromFiles.length ? fromItems : fromFiles;
  }

  document.addEventListener("paste", (event) => {
    const data = event.clipboardData;
    if (!data) return;
    const pasted = clipboardImages(data);
    const text = data.getData("text/plain");
    if (pasted.length) addImages(pasted);
    if (event.target === ui.text) {
      if (pasted.length && !text) event.preventDefault();
      return;
    }
    if (!pasted.length && !text) return;
    event.preventDefault();
    if (text) {
      ui.text.value += (ui.text.value && !ui.text.value.endsWith("\n") ? "\n" : "") + text;
      ui.text.focus();
    }
  });

  const hasFiles = (event) => Array.from(event.dataTransfer?.types ?? []).includes("Files");
  document.addEventListener("dragover", (event) => {
    if (!hasFiles(event)) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = "copy";
    ui.dropOverlay.hidden = false;
  });
  document.addEventListener("dragleave", (event) => {
    if (!event.relatedTarget) ui.dropOverlay.hidden = true;
  });
  document.addEventListener("drop", (event) => {
    ui.dropOverlay.hidden = true;
    if (!hasFiles(event)) return;
    event.preventDefault();
    addImages(Array.from(event.dataTransfer.files));
  });

  $("pick-files").addEventListener("click", () => ui.files.click());
  ui.files.addEventListener("change", () => {
    addImages(Array.from(ui.files.files));
    ui.files.value = ""; // 允許移除後再次選擇同一檔案
  });

  function setSubmitting(value) {
    submitting = value;
    ui.submit.disabled = value;
    ui.submit.setAttribute("aria-busy", String(value));
    ui.submitLabel.textContent = value ? "鑑價中…" : "開始鑑價";
  }

  function uploadProblem(targets) {
    const blocked = targets.findIndex(({ problem }) => problem);
    if (blocked !== -1) {
      return targets[blocked].problem === "crop"
        ? `截圖 ${blocked + 1} 裁切失敗，尚未送出；請按「重試手動裁切」或「${SEND_ORIGINAL}」後再鑑價`
        : `截圖 ${blocked + 1} 解析度過大，請移除後再鑑價`;
    }
    const index = targets.findIndex(({ blob }) => blob.size > MAX_IMAGE_BYTES);
    if (index !== -1) return `截圖 ${index + 1} 超過 30 MB，且瀏覽器無法壓縮，請先裁切`;
    const total = targets.reduce((sum, { blob }) => sum + blob.size, 0);
    return total > MAX_TOTAL_BYTES ? "截圖總計超過 60 MB，請分批鑑價" : "";
  }

  async function submit() {
    if (submitting) return;
    const text = ui.text.value;
    let sentImages = [...images];
    const league = ui.league.value;
    if (!text.trim() && !sentImages.length) {
      setMessage(ui.message, "請先貼上裝備文字或截圖", "error");
      ui.text.focus();
      return;
    }
    if (!league) {
      setMessage(ui.message, "請先選擇聯盟；若清單沒有載入，請按「重新整理聯盟」", "error");
      return;
    }

    remember(`league.${currentRealm()}`, league);
    const realm = currentRealm();
    setSubmitting(true);
    while (sentImages.some((image) => image.busy)) {
      setMessage(ui.message, "正在處理截圖，請稍候");
      await Promise.all(sentImages.map((image) => image.ready));
      sentImages = sentImages.filter((image) => images.includes(image)); // 等待期間可能被移除
    }
    const problem = uploadProblem(sentImages);
    if (problem || (!text.trim() && !sentImages.length)) {
      setMessage(ui.message, problem || "截圖已移除，沒有可鑑價的內容", "error");
      setSubmitting(false);
      return;
    }

    const form = new FormData();
    form.append("realm", realm);
    form.append("league", league);
    form.append("text", text);
    sentImages.forEach(({ blob }, index) => form.append("images", blob, `screenshot-${index + 1}`));

    setMessage(ui.message, "正在查詢市集，請稍候");
    try {
      const body = await api("/api/appraise", { method: "POST", body: form });
      updateRate(body);
      const batch = isObject(body?.batch) ? body.batch : body;
      if (!Array.isArray(batch?.results)) throw new Error("伺服器回應格式不正確");
      const batchId = String(batch.batch_id ?? "");
      // 歷史請求可能比這個回應更早取得同一批次，使用者甚至已經把它刪除。
      if (!deletedIds.has(batchId)) {
        if (batchId) removeBatch(batchId);
        ui.batches.prepend(renderBatch(batch, true));
        setMessage(ui.historyMessage);
      }
      if (batch.results.length) {
        // 只清掉已送出的內容，保留等待期間新加入的輸入。
        if (ui.text.value === text) ui.text.value = "";
        removeImages(sentImages);
        setMessage(ui.message, `完成，共 ${batch.results.length} 件`);
      } else {
        setMessage(ui.message, "沒有辨識到裝備，請檢查輸入內容", "error");
      }
    } catch (error) {
      if (error.status) updateRate(error.body, error);
      setMessage(ui.message, `鑑價失敗：${error.message}`, "error");
    } finally {
      setSubmitting(false);
    }
  }

  ui.composer.addEventListener("submit", (event) => {
    event.preventDefault();
    submit();
  });
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Enter" || !(event.ctrlKey || event.metaKey) || event.repeat || event.isComposing || ui.cropDialog.open) return;
    if (event.target.closest?.("a, summary, button:not(#submit)")) return;
    event.preventDefault();
    submit();
  });

  // ---------- 結果 ----------
  function removeBatch(id) {
    Array.from(ui.batches.children)
      .filter((node) => node.dataset.batchId === id)
      .forEach((node) => node.remove());
  }

  function formatNumber(value) {
    if (typeof value !== "number" || !Number.isFinite(value)) return "—";
    const options = value !== 0 && Math.abs(value) < 0.1 ? { maximumSignificantDigits: 2 } : { maximumFractionDigits: 2 };
    return value.toLocaleString("zh-TW", options);
  }

  function currencyLabel(currency) {
    const key = String(currency ?? "").toLowerCase();
    return Object.hasOwn(CURRENCIES, key) ? CURRENCIES[key] : String(currency ?? "");
  }

  function formatPrice(value, currency) {
    const number = formatNumber(value);
    return number === "—" ? number : `${number} ${currencyLabel(currency)}`.trim();
  }

  function formatRange({ p25, p75, currency }) {
    const low = formatNumber(p25);
    const high = formatNumber(p75);
    return low === "—" && high === "—" ? "無法估價" : `${low} – ${high} ${currencyLabel(currency)}`.trim();
  }

  function rarityKey(rarity) {
    const value = String(rarity ?? "").trim().toLowerCase();
    return Object.keys(RARITIES).find((key) => RARITIES[key].includes(value)) ?? "unknown";
  }

  function safeTradeUrl(value) {
    if (typeof value !== "string" || !value.startsWith("https://")) return null;
    try {
      const url = new URL(value);
      return url.protocol === "https:" ? url.href : null;
    } catch {
      return null;
    }
  }

  async function copyText(text) {
    if (navigator.clipboard && window.isSecureContext) {
      try {
        await navigator.clipboard.writeText(text);
        return true;
      } catch { /* 權限被拒時改用下方備援 */ }
    }
    const focused = document.activeElement;
    const area = el("textarea", "sr-only");
    area.value = text;
    area.readOnly = true;
    document.body.append(area);
    area.select();
    let copied = false;
    try { copied = document.execCommand("copy"); } catch { /* 回傳 false 由呼叫端提示 */ }
    area.remove();
    focused?.focus?.({ preventScroll: true });
    return copied;
  }

  function definition(className, term, value) {
    const group = el("div", className);
    group.append(el("dt", "", term), el("dd", "", value));
    return group;
  }

  function list(items) {
    const node = el("ul");
    node.append(...items.map((item) => el("li", "", item)));
    return node;
  }

  function renderCard(estimate, createdAt) {
    const item = isObject(estimate.item) ? estimate.item : {};
    const card = el("article", `card rarity-${rarityKey(item.rarity)}`);

    const tags = el("p", "card-tags");
    tags.append(el("span", "source", item.source_label || "未標示來源"));
    if (item.rarity) tags.append(el("span", "", item.rarity));
    if (item.item_level !== null && item.item_level !== undefined) tags.append(el("span", "", `物品等級 ${item.item_level}`));
    if (item.corrupted) tags.append(el("span", "corrupted", "已汙染"));

    const heading = el("div");
    heading.append(el("h3", "", item.name || item.base_type || "未知物品"));
    if (item.name && item.base_type && item.base_type !== item.name) heading.append(el("p", "base", item.base_type));
    card.append(tags, heading);

    const status = String(estimate.status ?? "").trim();
    const abnormal = !OK_STATUSES.has(status.toLowerCase());
    if (abnormal) {
      const failed = /error|fail|invalid|timeout|錯誤|失敗/i.test(status);
      const alert = el("div", "alert");
      alert.dataset.level = failed ? "error" : "warn";
      alert.append(el("strong", "", `${failed ? "鑑價失敗" : "結果僅供參考"}（${status || "未提供狀態"}）`));
      if (estimate.note) alert.append(el("p", "", estimate.note));
      card.append(alert);
    }

    const range = el("dl", "range");
    range.append(definition("", "價格區間（P25–P75）", formatRange(estimate)));
    const prices = el("dl", "prices");
    prices.append(
      definition("quick", "建議速賣價", formatPrice(estimate.quick_sell, estimate.currency)),
      definition("ideal", "理想價", formatPrice(estimate.ideal_price, estimate.currency)),
    );
    card.append(range, prices);
    if (!abnormal && estimate.note) card.append(el("p", "note", estimate.note));

    const selected = asArray(estimate.selected_mods);
    const mods = el("div", "mods");
    mods.append(el("h4", "", "選用核心詞綴"), selected.length ? list(selected) : el("p", "stats", "未選用詞綴"));
    card.append(mods);

    const allMods = asArray(item.mods).map((mod) => mod?.text).filter(Boolean);
    if (allMods.length) {
      const details = el("details", "all-mods");
      details.append(el("summary", "", `全部詞綴（${allMods.length}）`), list(allMods));
      card.append(details);
    }

    const stats = el("div", "stats");
    stats.append(
      el("p", "", `樣本 ${estimate.sample_count ?? "—"} 筆，剔除釣魚單 ${estimate.filtered_outliers ?? "—"} 筆`),
      el("p", "", `查詢時間 ${createdAt || "—"}（GMT+8）`),
    );
    card.append(stats);

    const actions = el("div", "card-actions");
    const url = safeTradeUrl(estimate.trade_url);
    if (url) {
      const link = el("a", "button", "新分頁開啟官方市集");
      link.href = url;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      const copy = el("button", "", "複製連結");
      copy.type = "button";
      copy.addEventListener("click", async () => {
        toast(await copyText(url) ? "已複製市集連結" : "複製失敗，請在市集按鈕上按右鍵複製連結");
      });
      actions.append(link, copy);
    } else {
      actions.append(el("p", "stats", "沒有可用的市集連結"));
    }
    card.append(actions);
    return card;
  }

  function renderBatch(batch, expanded) {
    const results = asArray(batch.results).filter(isObject);
    const section = el("section", "batch");
    section.dataset.batchId = String(batch.batch_id ?? "");

    const cards = el("div", "cards");
    const toggle = el("button", "batch-toggle");
    toggle.type = "button";
    const realm = Object.hasOwn(REALMS, batch.realm) ? REALMS[batch.realm] : batch.realm;
    const names = results.map(({ item }) => item?.name || item?.base_type).filter(Boolean);
    const preview = names.slice(0, 3).join("、") + (names.length > 3 ? "…" : "");
    toggle.append(
      el("strong", "", batch.created_at_tw || "時間不明"),
      el("span", "batch-meta", `　${realm ?? ""}　${batch.league ?? ""}　${results.length} 件${preview ? `　${preview}` : ""}`),
    );

    const setExpanded = (value) => {
      if (value && !cards.childElementCount) {
        cards.append(...(results.length
          ? results.map((estimate) => renderCard(estimate, batch.created_at_tw))
          : [el("p", "stats", "這個批次沒有辨識到裝備")]));
      }
      cards.hidden = !value;
      toggle.setAttribute("aria-expanded", String(value));
    };
    toggle.addEventListener("click", () => setExpanded(cards.hidden));
    setExpanded(expanded);

    const remove = el("button", "", "刪除");
    remove.type = "button";
    remove.setAttribute("aria-label", `刪除 ${batch.created_at_tw || ""} 的鑑價紀錄`);
    remove.addEventListener("click", async () => {
      if (!window.confirm("要刪除這筆鑑價紀錄嗎？刪除後無法復原。")) return;
      remove.disabled = true;
      try {
        await api(`/api/history/${encodeURIComponent(section.dataset.batchId)}`, { method: "DELETE" });
      } catch (error) {
        if (error.status !== 404) {
          remove.disabled = false;
          toast(`刪除失敗：${error.message}`);
          return;
        }
      }
      deletedIds.add(section.dataset.batchId);
      // 刪除期間若重新載入過紀錄，畫面上會是同一批次的新節點。
      removeBatch(section.dataset.batchId);
      if (!ui.batches.childElementCount) setMessage(ui.historyMessage, "還沒有鑑價紀錄");
      toast("已刪除紀錄");
    });

    const head = el("div", "batch-head");
    head.append(toggle, remove);
    section.append(head, cards);
    return section;
  }

  function timeKey(batch) {
    const match = /(\d{4})[-/](\d{1,2})[-/](\d{1,2})[T\s]+(\d{1,2}):(\d{2})(?::(\d{2}(?:\.\d+)?))?/.exec(batch.created_at_tw ?? "");
    return match ? Date.UTC(match[1], match[2] - 1, match[3], match[4], match[5]) + Number(match[6] ?? 0) * 1000 : null;
  }

  function newestFirst(batches) {
    // 時間格式無法辨識時保留伺服器順序。
    if (batches.some((batch) => timeKey(batch) === null)) return batches;
    return [...batches].sort((a, b) => timeKey(b) - timeKey(a));
  }

  async function loadHistory() {
    ui.reloadHistory.disabled = true;
    setMessage(ui.historyMessage, "正在載入紀錄…");
    // 請求期間新完成的批次不在回應內，必須保留在最上方。
    const before = new Set(ui.batches.children);
    try {
      const body = await api("/api/history");
      const history = Array.isArray(body) ? body : body?.batches ?? body?.history ?? body?.items;
      if (!Array.isArray(history)) throw new Error("伺服器回應格式不正確");
      const added = Array.from(ui.batches.children).filter((node) => !before.has(node));
      const addedIds = new Set(added.map((node) => node.dataset.batchId));
      const batches = newestFirst(history.filter(isObject)).filter((batch) => {
        const id = String(batch.batch_id);
        return !addedIds.has(id) && !deletedIds.has(id);
      });
      ui.batches.replaceChildren(
        ...added,
        ...batches.map((batch, index) => renderBatch(batch, !added.length && index === 0)),
      );
      setMessage(ui.historyMessage, ui.batches.childElementCount ? "" : "還沒有鑑價紀錄");
    } catch (error) {
      setMessage(ui.historyMessage, `紀錄載入失敗：${error.message}`, "error");
    } finally {
      ui.reloadHistory.disabled = false;
    }
  }

  // ---------- 啟動 ----------
  const savedRealm = recall("realm");
  if (Object.hasOwn(REALMS, savedRealm)) document.querySelector(`input[name="realm"][value="${savedRealm}"]`).checked = true;
  $("realm").addEventListener("change", () => {
    remember("realm", currentRealm());
    showLeagueOption("載入中…"); // 先清空，避免把另一個伺服器的聯盟帶過去
    loadLeagues();
  });
  ui.league.addEventListener("change", () => remember(`league.${currentRealm()}`, ui.league.value));
  ui.refreshLeagues.addEventListener("click", loadLeagues);
  ui.reloadHistory.addEventListener("click", loadHistory);
  loadLeagues();
  loadHistory();
})();
