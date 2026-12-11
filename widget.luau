--!nonstrict
-- Restic status bar widget for Noctalia.
-- Monitors the user systemd service and reads ~/.local/state/noctalia-restic/status.json
-- for instant, zero-network status reporting with native hover tooltips.

local serviceName = noctalia.getConfig("service_name") or "noctalia-restic.service"
local showText = noctalia.getConfig("show_status_text") == true
local pollSeconds = tonumber(noctalia.getConfig("poll_interval_seconds")) or 6
local pollMs = math.max(pollSeconds, 3) * 1000
local staleHours = math.max(tonumber(noctalia.getConfig("stale_hours")) or 48, 1)

local currentState = "unknown"
local lastBackupHuman = "Never"
local lastBackupEpoch = 0
local repoTarget = "Not configured"
local isFailed = false
local isWarning = false
local lastError = ""

local function shellQuote(s)
  return "'" .. tostring(s):gsub("'", "'\\''") .. "'"
end

local function formatRelativeTime(epoch)
  if not epoch or epoch == 0 then
    return "Never"
  end
  local now = os.time()
  local diff = math.max(0, now - epoch)
  if diff < 60 then
    return "Just now"
  elseif diff < 3600 then
    local mins = math.floor(diff / 60)
    return string.format("%d min%s ago", mins, mins == 1 and "" or "s")
  elseif diff < 86400 then
    local hours = math.floor(diff / 3600)
    return string.format("%d hour%s ago", hours, hours == 1 and "" or "s")
  else
    local days = math.floor(diff / 86400)
    return string.format("%d day%s ago", days, days == 1 and "" or "s")
  end
end

local function formatRepoTarget(repo)
  if not repo or repo == "" then
    return "Not configured"
  end
  if repo:find("GoogleDrive") then
    return "Google Drive (Cloud)"
  end
  return repo:match("([^/:]+)$") or repo
end

local function loadRepoFromConfig()
  local cfgPath = noctalia.expandPath("~/.config/noctalia-restic/config.json")
  local raw = noctalia.readFile(cfgPath)
  if raw and raw ~= "" then
    local ok, data = pcall(noctalia.json.decode, raw)
    if ok and type(data) == "table" and data.repository then
      return data.repository
    end
  end
  return nil
end

local function loadStatusJson()
  lastBackupHuman = "Never"
  lastBackupEpoch = 0
  repoTarget = formatRepoTarget(loadRepoFromConfig())
  isFailed = false
  isWarning = false
  lastError = ""

  local path = noctalia.expandPath("~/.local/state/noctalia-restic/status.json")
  local raw = noctalia.readFile(path)
  if raw and raw ~= "" then
    local ok, data = pcall(noctalia.json.decode, raw)
    if ok and type(data) == "table" then
      if data.last_backup_time then
        lastBackupHuman = data.last_backup_time
      end
      if data.last_backup_epoch then
        lastBackupEpoch = tonumber(data.last_backup_epoch) or 0
      end
      if data.repository then
        repoTarget = formatRepoTarget(data.repository)
      end
      if type(data.last_error) == "string" and data.last_error ~= "" then
        lastError = data.last_error
      end
      if data.status == "failed" then
        isFailed = true
      elseif data.status == "warning" then
        isWarning = true
      end
    end
  end
end

local function isBackupStale()
  return lastBackupEpoch > 0 and (os.time() - lastBackupEpoch) >= (staleHours * 3600)
end

local function updatePresentation()
  loadStatusJson()

  local relTime = formatRelativeTime(lastBackupEpoch)
  local stale = isBackupStale()

  if currentState == "active" or currentState == "activating" then
    barWidget.setGlyph("loader")
    barWidget.setGlyphColor("primary")
    barWidget.setText(showText and noctalia.tr("widget.text_running") or "")
    barWidget.setTooltip({
      { key = "Status", value = noctalia.tr("widget.status_running") },
      { key = "Target", value = repoTarget },
      { key = "Last Backup", value = relTime },
      { key = "Left-click", value = "Open live dashboard" },
    })
  elseif currentState == "failed" or isFailed then
    barWidget.setGlyph("alert-triangle")
    barWidget.setGlyphColor("error")
    barWidget.setText(showText and noctalia.tr("widget.text_failed") or "")
    local failedTooltip = {
      { key = "Status", value = noctalia.tr("widget.status_failed") },
      { key = "Last Run", value = lastBackupHuman .. " (" .. relTime .. ")" },
      { key = "Target", value = repoTarget },
    }
    if lastError ~= "" then
      table.insert(failedTooltip, { key = "Reason", value = lastError })
    end
    table.insert(failedTooltip, { key = "Left-click", value = "Inspect logs & unlock" })
    barWidget.setTooltip(failedTooltip)
  elseif stale then
    barWidget.setGlyph("alert-triangle")
    barWidget.setGlyphColor("error")
    barWidget.setText(showText and noctalia.tr("widget.text_stale") or "")
    barWidget.setTooltip({
      { key = "Status", value = noctalia.tr("widget.status_stale") },
      { key = "Last Backup", value = relTime .. " (" .. lastBackupHuman .. ")" },
      { key = "Target", value = repoTarget },
      { key = "Left-click", value = "Open Dashboard" },
      { key = "Right-click", value = "Start Backup Now" },
    })
  elseif isWarning then
    barWidget.setGlyph("alert-triangle")
    barWidget.setGlyphColor("primary")
    barWidget.setText(showText and noctalia.tr("widget.text_warning") or "")
    barWidget.setTooltip({
      { key = "Status", value = noctalia.tr("widget.status_warning") },
      { key = "Last Backup", value = relTime .. " (" .. lastBackupHuman .. ")" },
      { key = "Target", value = repoTarget },
      { key = "Left-click", value = "Inspect logs" },
      { key = "Right-click", value = "Start Backup Now" },
    })
  else
    barWidget.setGlyph("cloud-check")
    barWidget.setGlyphColor("on_surface")
    barWidget.setText("")
    barWidget.setTooltip({
      { key = "Status", value = noctalia.tr("widget.status_healthy") },
      { key = "Last Backup", value = relTime .. " (" .. lastBackupHuman .. ")" },
      { key = "Target", value = repoTarget },
      { key = "Left-click", value = "Open Dashboard" },
      { key = "Right-click", value = "Start Backup Now" },
    })
  end
end

function checkStatus()
  noctalia.runAsync("systemctl --user is-active " .. shellQuote(serviceName), function(res)
    local out = (res and res.stdout) or ""
    local nextState = out:gsub("%s+", "")
    currentState = nextState ~= "" and nextState or "unknown"
    updatePresentation()
  end)
end

function update()
  noctalia.setUpdateInterval(pollMs)
  checkStatus()
end

function onClick()
  noctalia.togglePanel("firo1919/restic:panel")
end

-- Initial render
loadStatusJson()
barWidget.setGlyph("cloud")
barWidget.setGlyphColor("on_surface")
barWidget.setText("")
barWidget.setTooltip(noctalia.tr("widget.status_initializing"))
checkStatus()
