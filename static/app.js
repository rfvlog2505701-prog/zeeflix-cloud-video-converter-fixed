(() => {
  "use strict";

  const byId = (id) => document.getElementById(id);
  const requiredIds = [
    "appStatus", "appStatusText", "dropZone", "fileInput", "browseBtn",
    "removeFileBtn", "fileInfo", "fileName", "fileSize", "qualitySelect",
    "watermarkCheck", "watermarkPositionRow", "watermarkPositionSelect",
    "multiResCheck", "subtitlesCheck", "apiKeyInput", "saveKeyBtn",
    "toggleKeyBtn", "keyHelp", "convertBtn", "progressSection", "stageLabel",
    "progressFill", "progressPct", "progressHint", "errorSection",
    "errorText", "resultSection", "renditionsList", "subtitlesList",
    "previewVideo"
  ];

  const el = {};
  const missing = requiredIds.filter((id) => {
    el[id] = byId(id);
    return !el[id];
  });

  if (missing.length) {
    const message = `Converter interface is incomplete. Missing: ${missing.join(", ")}`;
    console.error(message);
    const statusText = byId("appStatusText");
    const status = byId("appStatus");
    if (statusText) statusText.textContent = message;
    if (status) status.classList.add("error");
    return;
  }

  const KEY_STORAGE_NAME = "zeeflix_converter_access_key";
  const STAGE_LABELS = {
    queued: "Waiting in conversion queue…",
    validating: "Checking the uploaded video…",
    preparing: "Preparing conversion…",
    processing: "Converting video on CPU…",
    video_encoding: "Encoding video…",
    packaging: "Preparing output files…",
    uploading: "Uploading converted files…",
    completed: "Conversion completed"
  };

  let selectedFile = null;
  let activeJobId = null;
  let pollTimer = null;
  let pollFailures = 0;
  let isBusy = false;
  const renderedRenditionUrls = new Set();
  const renderedSubtitleUrls = new Set();

  function setAppStatus(message, isError = false) {
    el.appStatusText.textContent = message;
    el.appStatus.classList.toggle("error", Boolean(isError));
  }

  function currentApiKey() {
    return el.apiKeyInput.value.trim();
  }

  function apiHeaders() {
    const headers = { Accept: "application/json" };
    const key = currentApiKey();
    if (key) headers["X-API-Key"] = key;
    return headers;
  }

  function humanSize(bytes) {
    if (!Number.isFinite(bytes) || bytes < 0) return "Unknown size";
    if (bytes < 1024) return `${bytes} B`;
    const units = ["KB", "MB", "GB", "TB"];
    let value = bytes;
    let index = -1;
    do {
      value /= 1024;
      index += 1;
    } while (value >= 1024 && index < units.length - 1);
    return `${value.toFixed(1)} ${units[index]}`;
  }

  function parseResponse(text) {
    try {
      return text ? JSON.parse(text) : {};
    } catch (error) {
      return { detail: String(text || "Server returned an unreadable response.").slice(0, 700) };
    }
  }

  function responseMessage(data) {
    return data?.detail || data?.error || data?.message || "No additional details were returned.";
  }

  function explainHttpError(status, details) {
    if (status === 401 || status === 403) {
      return `Access denied (HTTP ${status}). Check that the key in this page exactly matches the Hugging Face Space Secret named CONVERTER_API_KEY. Save the key and try again. Server message: ${details}`;
    }
    if (status === 413) return `The uploaded video exceeds MAX_UPLOAD_SIZE_MB. ${details}`;
    if (status === 429) return `The Space is receiving too many requests. Wait a little and retry. ${details}`;
    if (status >= 500) return `The converter server returned HTTP ${status}. Open your Space Logs to see the backend error. ${details}`;
    return `Request failed with HTTP ${status}. ${details}`;
  }

  function setProgress(label, percent) {
    const parsed = Number(percent);
    const safePercent = Number.isFinite(parsed) ? Math.max(0, Math.min(100, parsed)) : 0;
    el.stageLabel.textContent = label || "Working…";
    el.progressFill.style.width = `${safePercent}%`;
    el.progressPct.textContent = `${Math.round(safePercent)}%`;
  }

  function stopPolling() {
    if (pollTimer !== null) window.clearTimeout(pollTimer);
    pollTimer = null;
    activeJobId = null;
  }

  function clearOutputLists() {
    el.renditionsList.innerHTML = "";
    el.subtitlesList.innerHTML = "";
    renderedRenditionUrls.clear();
    renderedSubtitleUrls.clear();
  }

  function resetOutput() {
    stopPolling();
    el.progressSection.classList.add("hidden");
    el.resultSection.classList.add("hidden");
    el.errorSection.classList.add("hidden");
    el.previewVideo.pause();
    el.previewVideo.removeAttribute("src");
    el.previewVideo.load();
    el.previewVideo.classList.add("hidden");
    el.progressHint.textContent = "Keep this tab open while your video is processing.";
    setProgress("Waiting to start…", 0);
    clearOutputLists();
  }

  function showError(message) {
    if (pollTimer !== null) window.clearTimeout(pollTimer);
    pollTimer = null;
    activeJobId = null;
    isBusy = false;
    el.errorText.textContent = message || "An unknown error occurred.";
    el.errorSection.classList.remove("hidden");
    el.convertBtn.disabled = !selectedFile;
    el.convertBtn.querySelector("span").textContent = "Try again";
    setAppStatus("The last request failed. See the error below.", true);
  }

  function finishJob() {
    if (pollTimer !== null) window.clearTimeout(pollTimer);
    pollTimer = null;
    activeJobId = null;
    isBusy = false;
    el.convertBtn.disabled = !selectedFile;
    el.convertBtn.querySelector("span").textContent = "Convert another video";
    el.progressHint.textContent = "Your output links are ready below.";
    setAppStatus("Conversion completed successfully.");
  }

  function safeUrl(rawValue) {
    if (typeof rawValue !== "string" || !rawValue.trim()) return null;
    try {
      const url = new URL(rawValue, window.location.href);
      return url.protocol === "http:" || url.protocol === "https:" ? url.href : null;
    } catch (error) {
      return null;
    }
  }

  function createOutputRow(label, rawUrl) {
    const url = safeUrl(rawUrl);
    if (!url) return null;

    const row = document.createElement("div");
    row.className = "link-row";

    const name = document.createElement("span");
    name.className = "link-label";
    name.textContent = label;

    const actions = document.createElement("div");
    actions.className = "link-actions";

    const openLink = document.createElement("a");
    openLink.href = url;
    openLink.target = "_blank";
    openLink.rel = "noopener noreferrer";
    openLink.textContent = "Open";

    const copyButton = document.createElement("button");
    copyButton.type = "button";
    copyButton.textContent = "Copy link";
    copyButton.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(url);
        copyButton.textContent = "Copied";
      } catch (error) {
        const temporary = document.createElement("textarea");
        temporary.value = url;
        temporary.setAttribute("readonly", "");
        temporary.style.position = "fixed";
        temporary.style.opacity = "0";
        document.body.appendChild(temporary);
        temporary.select();
        let copied = false;
        try { copied = document.execCommand("copy"); } catch (copyError) { copied = false; }
        temporary.remove();
        copyButton.textContent = copied ? "Copied" : "Copy failed";
      }
      window.setTimeout(() => { copyButton.textContent = "Copy link"; }, 1500);
    });

    actions.append(openLink, copyButton);
    row.append(name, actions);
    return row;
  }

  function renderOutputLinks(data) {
    const renditions = Array.isArray(data.renditions) ? data.renditions : [];
    const subtitles = Array.isArray(data.subtitles) ? data.subtitles : [];

    renditions.forEach((item) => {
      if (!item?.url || renderedRenditionUrls.has(item.url)) return;
      const temporary = item.storage === "space_temp";
      const label = temporary
        ? `${item.resolution || "Video"} · MP4 · Temporary Space download`
        : `${item.resolution || "Video"} · ${String(item.type || "file").toUpperCase()}`;
      const row = createOutputRow(label, item.url);
      if (!row) return;

      renderedRenditionUrls.add(item.url);
      el.renditionsList.appendChild(row);
      el.resultSection.classList.remove("hidden");

      if (!el.previewVideo.getAttribute("src") && String(item.type).toLowerCase() === "mp4") {
        const previewUrl = safeUrl(item.url);
        if (previewUrl) {
          el.previewVideo.src = previewUrl;
          el.previewVideo.classList.remove("hidden");
        }
      }
    });

    if (renditions.some((item) => item.storage === "space_temp") ||
        subtitles.some((item) => item.storage === "space_temp")) {
      el.progressHint.textContent =
        "DropLink was unavailable. Download the temporary Space-hosted files before this Space restarts or the job expires.";
    }

    subtitles.forEach((item) => {
      if (!item?.url || renderedSubtitleUrls.has(item.url)) return;
      const subtitleLabel = item.storage === "space_temp"
        ? `Subtitle · ${item.language || "Language"} · Temporary Space download`
        : `Subtitle · ${item.language || "Language"}`;
      const row = createOutputRow(subtitleLabel, item.url);
      if (!row) return;
      renderedSubtitleUrls.add(item.url);
      el.subtitlesList.appendChild(row);
      el.resultSection.classList.remove("hidden");
    });
  }

  function selectFile(file) {
    if (!file) return;
    if (isBusy) {
      showError("A conversion is already running. Wait for it to finish before selecting another video.");
      return;
    }
    selectedFile = file;
    el.fileName.textContent = file.name;
    el.fileSize.textContent = humanSize(file.size);
    el.fileInfo.classList.remove("hidden");
    el.convertBtn.disabled = false;
    el.convertBtn.querySelector("span").textContent = "Convert video";
    el.errorSection.classList.add("hidden");
    resetOutput();
    setAppStatus("Video selected. Review settings and press Convert video.");
  }

  function schedulePoll(jobId, delay = 1400) {
    if (activeJobId !== jobId) return;
    if (pollTimer !== null) window.clearTimeout(pollTimer);
    pollTimer = window.setTimeout(() => pollJob(jobId), delay);
  }

  async function pollJob(jobId) {
    if (activeJobId !== jobId) return;

    try {
      const response = await fetch(`/api/v1/jobs/${encodeURIComponent(jobId)}`, {
        method: "GET",
        headers: apiHeaders(),
        cache: "no-store",
        credentials: "same-origin"
      });
      const data = parseResponse(await response.text());

      if (!response.ok) {
        throw new Error(explainHttpError(response.status, responseMessage(data)));
      }

      pollFailures = 0;
      setProgress(STAGE_LABELS[data.stage] || data.message || "Converting video…", data.progress);
      renderOutputLinks(data);

      if (data.status === "completed") {
        setProgress("Conversion completed", 100);
        finishJob();
        return;
      }
      if (data.status === "failed") {
        showError(data.error || data.message || "The conversion failed. Check the Space Logs.");
        return;
      }
      if (data.status === "cancelled") {
        showError("The conversion was cancelled.");
        return;
      }

      schedulePoll(jobId, 1400);
    } catch (error) {
      if (activeJobId !== jobId) return;
      pollFailures += 1;
      if (/HTTP 401|HTTP 403/.test(error.message) || pollFailures >= 6) {
        showError(error.message);
      } else {
        el.progressHint.textContent = "Connection interrupted. Trying to reconnect…";
        schedulePoll(jobId, 2500);
      }
    }
  }

  function startUpload() {
    if (isBusy) return;
    if (!selectedFile) {
      showError("First choose a video file, then press Convert video.");
      return;
    }

    resetOutput();
    isBusy = true;
    pollFailures = 0;
    el.errorSection.classList.add("hidden");
    el.progressSection.classList.remove("hidden");
    el.convertBtn.disabled = true;
    el.convertBtn.querySelector("span").textContent = "Uploading video…";
    setProgress("Uploading video to the Space…", 0);
    setAppStatus("Upload started. Keep this tab open.");

    const formData = new FormData();
    formData.append("file", selectedFile, selectedFile.name);
    formData.append("quality", el.qualitySelect.value);
    formData.append("output_format", "mp4");
    formData.append("watermark", el.watermarkCheck.checked ? "true" : "false");
    formData.append("watermark_position", el.watermarkPositionSelect.value);
    formData.append("multi_resolution", el.multiResCheck.checked ? "true" : "false");
    formData.append("subtitles", el.subtitlesCheck.checked ? "true" : "false");

    const xhr = new XMLHttpRequest();
    xhr.open("POST", "/api/v1/jobs", true);
    xhr.timeout = 60 * 60 * 1000;
    xhr.setRequestHeader("Accept", "application/json");

    const key = currentApiKey();
    if (key) xhr.setRequestHeader("X-API-Key", key);

    xhr.upload.addEventListener("progress", (event) => {
      if (event.lengthComputable) {
        const uploadPercent = (event.loaded / event.total) * 5;
        setProgress("Uploading video to the Space…", uploadPercent);
      }
    });

    xhr.addEventListener("load", () => {
      const data = parseResponse(xhr.responseText);
      if (xhr.status !== 202 && xhr.status !== 200) {
        showError(explainHttpError(xhr.status, responseMessage(data)));
        return;
      }
      if (!data.job_id) {
        showError("The server accepted the request but did not return a job_id. Check the Space Logs.");
        return;
      }

      activeJobId = String(data.job_id);
      el.convertBtn.querySelector("span").textContent = "Converting on CPU…";
      setProgress("Job accepted. Preparing conversion…", Math.max(1, Number(data.progress) || 1));
      setAppStatus("Conversion job created. Tracking progress…");
      pollJob(activeJobId);
    });

    xhr.addEventListener("error", () => {
      showError("Network error while uploading. Check that the Hugging Face Space is running and try again.");
    });

    xhr.addEventListener("timeout", () => {
      showError("The upload timed out. Try a smaller video or increase the Space/proxy upload limit.");
    });

    xhr.addEventListener("abort", () => {
      showError("The upload was cancelled.");
    });

    try {
      xhr.send(formData);
    } catch (error) {
      showError(`Could not send the upload request: ${error.message}`);
    }
  }

  function saveAccessKey() {
    const key = currentApiKey();
    try {
      if (key) {
        sessionStorage.setItem(KEY_STORAGE_NAME, key);
        el.keyHelp.textContent = "Access key saved for this browser tab. It will be sent in the X-API-Key request header.";
      } else {
        sessionStorage.removeItem(KEY_STORAGE_NAME);
        el.keyHelp.textContent = "No key saved. This is okay only when CONVERTER_API_KEY is not configured on the Space.";
      }
      setAppStatus(key ? "Access key saved for this tab." : "Saved access key cleared.");
    } catch (error) {
      el.keyHelp.textContent = "Browser session storage is unavailable. The key will still be used until this page is refreshed.";
      setAppStatus("Key can be used for this page session.");
    }
  }

  function boot() {
    try {
      const rememberedKey = sessionStorage.getItem(KEY_STORAGE_NAME);
      if (rememberedKey) el.apiKeyInput.value = rememberedKey;
    } catch (error) {
      // The input remains available even when session storage is blocked.
    }

    el.browseBtn.addEventListener("click", (event) => {
      event.preventDefault();
      event.stopPropagation();
      el.fileInput.click();
    });

    el.dropZone.addEventListener("click", (event) => {
      if (event.target === el.browseBtn || el.browseBtn.contains(event.target)) return;
      el.fileInput.click();
    });

    el.dropZone.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        el.fileInput.click();
      }
    });

    el.fileInput.addEventListener("change", () => {
      selectFile(el.fileInput.files?.[0]);
      el.fileInput.value = "";
    });

    ["dragenter", "dragover"].forEach((eventName) => {
      el.dropZone.addEventListener(eventName, (event) => {
        event.preventDefault();
        el.dropZone.classList.add("dragover");
      });
    });

    ["dragleave", "drop"].forEach((eventName) => {
      el.dropZone.addEventListener(eventName, (event) => {
        event.preventDefault();
        el.dropZone.classList.remove("dragover");
      });
    });

    el.dropZone.addEventListener("drop", (event) => {
      const file = event.dataTransfer?.files?.[0];
      if (file) selectFile(file);
    });

    el.removeFileBtn.addEventListener("click", () => {
      if (isBusy) return;
      selectedFile = null;
      el.fileInfo.classList.add("hidden");
      el.fileInput.value = "";
      el.convertBtn.disabled = true;
      el.convertBtn.querySelector("span").textContent = "Convert video";
      resetOutput();
      setAppStatus("Choose a video to begin.");
    });

    el.watermarkCheck.addEventListener("change", () => {
      el.watermarkPositionRow.classList.toggle("hidden", !el.watermarkCheck.checked);
    });
    el.watermarkPositionRow.classList.toggle("hidden", !el.watermarkCheck.checked);

    el.saveKeyBtn.addEventListener("click", saveAccessKey);
    el.apiKeyInput.addEventListener("keydown", (event) => {
      if (event.key === "Enter") {
        event.preventDefault();
        saveAccessKey();
      }
    });

    el.toggleKeyBtn.addEventListener("click", () => {
      const show = el.apiKeyInput.type === "password";
      el.apiKeyInput.type = show ? "text" : "password";
      el.toggleKeyBtn.textContent = show ? "Hide" : "Show";
    });

    el.convertBtn.addEventListener("click", (event) => {
      event.preventDefault();
      if (isBusy) return;
      startUpload();
    });

    setAppStatus("Converter ready. Choose a video to begin.");
    el.convertBtn.disabled = true;
  }

  window.addEventListener("error", (event) => {
    if (!event.filename || event.filename.includes("app.js")) {
      console.error("ZeeFlix frontend error:", event.message);
      setAppStatus(`Frontend error: ${event.message || "Unknown JavaScript error"}`, true);
    }
  });

  window.addEventListener("unhandledrejection", (event) => {
    console.error("ZeeFlix rejected promise:", event.reason);
    setAppStatus("A frontend operation failed. Check the browser console.", true);
  });

  boot();
})();
