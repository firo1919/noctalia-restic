--!nonstrict
-- Restic control panel for Noctalia.
-- Features:
-- 1. Multi-tab dashboard: Overview (with dynamic stats & size trend graph), Snapshots, Logs, and Settings.
-- 2. Instant status reporting from ~/.local/state/noctalia-restic/status.json.
-- 3. Cached snapshot browser with non-destructive restore into ~/Restored/.
-- 4. Dynamic Systemd Generator: configure repository, sources, schedule, and generate units.
-- 5. Two-step safety armed confirmation on Prune.
-- 6. Dynamic Unlock Button: visible ONLY when repository is locked.

local DEFAULT_EXCLUDES = {
  "**/.cache",
  "**/node_modules",
  "**/target",
  "**/.venv",
  "**/.git/objects",
}

local serviceName = "noctalia-restic.service"
local repository = "rclone:EncryptedGoogleDrive:Backups"
local passwordCommand = "rbw get restic-pass"
local enablePrune = false
local staleHours = 48

local activeTab = "overview" -- "overview" | "snapshots" | "logs" | "settings"
local serviceState = "unknown"
local statusMessage = ""
local statusData = nil
local snapshotsList = {}
local repoStatsData = nil
local logLines = {}
local configData = nil

-- Lock detection state
local isLocked = false

-- Editable settings inputs
local cfgRepo = ""
local cfgPwdCmd = ""
local cfgSources = ""
local cfgExcludes = table.concat(DEFAULT_EXCLUDES, ", ")
local cfgPreset = "daily_03"
local cfgKeepDaily = "7"
local cfgKeepWeekly = "4"
local cfgKeepMonthly = "6"
local cfgAutoPrune = false
local restoreIncludePath = ""

local isWorking = false
local isFetchingSnapshots = false
local pruneArmed = false
local pruneArmedTicks = 0

local render

local function tr(key, args)
  return noctalia.tr(key, args)
end

local function shellQuote(s)
  return "'" .. tostring(s):gsub("'", "'\\''") .. "'"
end

local function getHelperScriptPath()
  return noctalia.pluginDir() .. "/manage_restic.py"
end

local function notify(title, msg, isError)
  if isError then
    noctalia.notifyError(title, msg)
    noctalia.runAsync(
      "notify-send "
        .. shellQuote(title)
        .. " "
        .. shellQuote(msg)
        .. ' -u critical -a "Noctalia" 2>/dev/null || true'
    )
  else
    noctalia.notify(title, msg)
    noctalia.runAsync(
      "notify-send "
        .. shellQuote(title)
        .. " "
        .. shellQuote(msg)
        .. ' -a "Noctalia" 2>/dev/null || true'
    )
  end
end

local function formatBytes(bytes)
  if not bytes or bytes <= 0 then
    return "0 B"
  end
  local units = { "B", "KiB", "MiB", "GiB", "TiB" }
  local b = bytes
  local uIdx = 1
  while b >= 1024 and uIdx < #units do
    b = b / 1024
    uIdx += 1
  end
  if uIdx == 1 then
    return string.format("%d B", math.floor(b))
  else
    return string.format("%.2f %s", b, units[uIdx])
  end
end

local function cleanLogLine(raw)
  local time, msg = raw:match("^%a+%s+%d+%s+([%d:]+)%s+[%w_-]+%s+[^:]+:%s*(.*)$")
  if time and msg then
    return string.format("[%s] %s", time, msg)
  end
  return raw
end

local function loadStatusFile()
  statusData = nil
  local path = noctalia.expandPath("~/.local/state/noctalia-restic/status.json")
  local raw = noctalia.readFile(path)
  if raw and raw ~= "" then
    local ok, data = pcall(noctalia.json.decode, raw)
    if ok and type(data) == "table" then
      statusData = data
    end
  end
end

local function loadConfigFile()
  configData = nil
  cfgRepo = repository
  cfgPwdCmd = passwordCommand
  cfgSources = "~/Personal"
  cfgExcludes = table.concat(DEFAULT_EXCLUDES, ", ")
  cfgPreset = "daily_03"
  cfgKeepDaily = "7"
  cfgKeepWeekly = "4"
  cfgKeepMonthly = "6"
  cfgAutoPrune = false

  local path = noctalia.expandPath("~/.config/noctalia-restic/config.json")
  local raw = noctalia.readFile(path)
  if raw and raw ~= "" then
    local ok, data = pcall(noctalia.json.decode, raw)
    if ok and type(data) == "table" then
      configData = data
      cfgRepo = data.repository or repository
      cfgPwdCmd = data.password_command or passwordCommand
      if data.sources and type(data.sources) == "table" and #data.sources > 0 then
        cfgSources = table.concat(data.sources, ", ")
      end
      if data.excludes and type(data.excludes) == "table" then
        cfgExcludes = table.concat(data.excludes, ", ")
      end
      if data.schedule and type(data.schedule) == "table" then
        cfgPreset = data.schedule.preset or "daily_03"
      end
      if data.retention and type(data.retention) == "table" then
        cfgKeepDaily = tostring(tonumber(data.retention.keep_daily) or 7)
        cfgKeepWeekly = tostring(tonumber(data.retention.keep_weekly) or 4)
        cfgKeepMonthly = tostring(tonumber(data.retention.keep_monthly) or 6)
        cfgAutoPrune = data.retention.auto_prune == true
      end
    end
  end
end

local function loadCachedSnapshots()
  snapshotsList = {}
  local path = noctalia.expandPath("~/.cache/noctalia-restic/snapshots.json")
  local raw = noctalia.readFile(path)
  if raw and raw ~= "" then
    local ok, data = pcall(noctalia.json.decode, raw)
    if ok and type(data) == "table" then
      for i = #data, 1, -1 do
        table.insert(snapshotsList, data[i])
      end
    end
  end
end

local function loadCachedStats()
  repoStatsData = nil
  local path = noctalia.expandPath("~/.cache/noctalia-restic/stats.json")
  local raw = noctalia.readFile(path)
  if raw and raw ~= "" then
    local ok, data = pcall(noctalia.json.decode, raw)
    if ok and type(data) == "table" then
      repoStatsData = data
    end
  end
end

local function getBackupStats()
  local totalBytes = 0
  local totalFiles = 0
  local graphPoints = {}
  local minBytes = math.huge
  local maxBytes = 0

  if #snapshotsList > 0 then
    local rawSizes = {}
    -- snapshotsList is ordered newest-first; iterate in reverse for chronological timeline
    for i = #snapshotsList, 1, -1 do
      local s = snapshotsList[i]
      local b = 0
      local f = 0
      if s.summary and type(s.summary) == "table" then
        b = tonumber(s.summary.total_bytes_processed) or 0
        f = tonumber(s.summary.total_files_processed) or 0
      end
      if b > 0 then
        table.insert(rawSizes, b)
        if b < minBytes then
          minBytes = b
        end
        if b > maxBytes then
          maxBytes = b
        end
      end
      if i == 1 then
        totalBytes = b
        totalFiles = f
      end
    end

    -- Scale size values between 0.15 and 0.95 for clean graph padding
    if #rawSizes > 1 and maxBytes > minBytes then
      for _, sz in ipairs(rawSizes) do
        local norm = 0.15 + ((sz - minBytes) / (maxBytes - minBytes)) * 0.8
        table.insert(graphPoints, norm)
      end
    elseif #rawSizes > 0 then
      for _, _ in ipairs(rawSizes) do
        table.insert(graphPoints, 0.5)
      end
    end
  end

  local minStr = (minBytes < math.huge and maxBytes > 0) and formatBytes(minBytes) or "0 B"
  local maxStr = (maxBytes > 0) and formatBytes(maxBytes) or "0 B"
  local repoBytes = (repoStatsData and tonumber(repoStatsData.total_size)) or totalBytes

  return {
    sizeStr = formatBytes(repoBytes),
    totalFiles = totalFiles > 0 and tostring(totalFiles) or "—",
    snapshotCount = tostring(#snapshotsList),
    graphPoints = graphPoints,
    minStr = minStr,
    maxStr = maxStr,
  }
end

local function checkLockStatus()
  local scriptPath = getHelperScriptPath()
  local cmd = "python3 " .. shellQuote(scriptPath) .. " check-lock"
  noctalia.runAsync(cmd, function(res)
    if res and res.stdout and res.stdout ~= "" then
      local ok, data = pcall(noctalia.json.decode, res.stdout)
      if ok and type(data) == "table" and data.ok then
        isLocked = data.locked == true
        render()
      end
    end
  end, 25000)
end

local function refreshLogs(forceRender)
  noctalia.runAsync("journalctl --user -u " .. shellQuote(serviceName) .. " -n 30 --no-pager", function(res)
    local nextLines = {}
    local out = (res and res.stdout) or ""
    if out ~= "" then
      for line in out:gmatch("[^\r\n]+") do
        if not line:match("^%-%-%s+Boot") and not line:match("^%s*$") then
          table.insert(nextLines, cleanLogLine(line))
        end
      end
    end
    local changed = table.concat(logLines, "\n") ~= table.concat(nextLines, "\n")
    logLines = nextLines
    if forceRender or changed then
      render()
    end
  end, 15000)
end

local function refreshStatus(forceRender)
  local prevEpoch = statusData and statusData.last_backup_epoch or nil
  local prevStatus = statusData and statusData.status or nil
  local prevState = serviceState
  local wasActive = (prevState == "active" or prevState == "activating")

  loadStatusFile()

  local newEpoch = statusData and statusData.last_backup_epoch or nil
  local newStatus = statusData and statusData.status or nil
  local statusChanged = (prevEpoch ~= newEpoch) or (prevStatus ~= newStatus)

  noctalia.runAsync("systemctl --user is-active " .. shellQuote(serviceName), function(res)
    local out = (res and res.stdout) or ""
    local nextState = out:gsub("%s+", "")
    if nextState == "" then
      nextState = "unknown"
    end
    serviceState = nextState
    local nowActive = (serviceState == "active" or serviceState == "activating")
    if wasActive and not nowActive then
      loadCachedSnapshots()
      loadCachedStats()
      refreshLogs(false)
      checkLockStatus()
    end
    if forceRender or statusChanged or (prevState ~= serviceState) then
      render()
    end
  end, 10000)
end

local function refreshAll()
  loadConfigFile()
  loadCachedSnapshots()
  loadCachedStats()
  refreshStatus(true)
  refreshLogs(true)
  checkLockStatus()
end

local function fetchCloudSnapshots()
  if isFetchingSnapshots then
    return
  end
  isFetchingSnapshots = true
  statusMessage = tr("panel.fetching_snapshots")
  render()

  local scriptPath = getHelperScriptPath()
  local cmd = "python3 " .. shellQuote(scriptPath) .. " fetch-snapshots"

  noctalia.runAsync(cmd, function(res)
    isFetchingSnapshots = false
    if res and res.stdout and res.stdout ~= "" then
      local ok, data = pcall(noctalia.json.decode, res.stdout)
      if ok and type(data) == "table" and data.ok then
        statusMessage = string.format("Fetched %d snapshots.", data.count or 0)
        loadCachedSnapshots()
        loadCachedStats()
      else
        statusMessage = (ok and type(data) == "table" and data.error) or tr("panel.fetch_snapshots_failed")
      end
    else
      statusMessage = tr("panel.fetch_snapshots_timeout")
    end
    render()
  end, 90000)
end

local function openRestoredFolder()
  noctalia.runAsync('mkdir -p "$HOME/Restored" && xdg-open "$HOME/Restored" >/dev/null 2>&1 &')
end

local function restoreSnapshot(snapshotId)
  if isWorking then
    return
  end
  isWorking = true
  statusMessage = tr("panel.restoring")
  render()

  local scriptPath = getHelperScriptPath()
  local trimmedInclude = noctalia.string.trim(restoreIncludePath or "")
  local cmd = "python3 " .. shellQuote(scriptPath) .. " restore " .. shellQuote(snapshotId)
  if trimmedInclude ~= "" then
    cmd = cmd .. " " .. shellQuote(trimmedInclude)
  end

  noctalia.runAsync(cmd, function(res)
    isWorking = false
    if res and res.stdout and res.stdout ~= "" then
      local ok, data = pcall(noctalia.json.decode, res.stdout)
      if ok and type(data) == "table" and data.ok then
        statusMessage = data.message or tr("panel.restore_ok")
        notify("Restic Restore", statusMessage, false)
      else
        local err = (ok and type(data) == "table" and data.error) or tr("panel.restore_failed")
        statusMessage = err
        notify("Restic Restore", err, true)
      end
    else
      statusMessage = tr("panel.restore_timeout")
      notify("Restic Restore", statusMessage, true)
    end
    render()
  end, 240000)
end

local function saveAndApplySettings()
  if isWorking then
    return
  end
  isWorking = true

  local scriptPath = getHelperScriptPath()

  local sourcesList = {}
  for item in cfgSources:gmatch("[^,]+") do
    local s = noctalia.string.trim(item)
    if s ~= "" then
      table.insert(sourcesList, s)
    end
  end
  if #sourcesList == 0 then
    sourcesList = { "~/Personal" }
  end

  local excludesList = {}
  for item in cfgExcludes:gmatch("[^,]+") do
    local e = noctalia.string.trim(item)
    if e ~= "" then
      table.insert(excludesList, e)
    end
  end

  local function parseNonNegInt(rawVal)
    local trimmed = noctalia.string.trim(tostring(rawVal or ""))
    if not trimmed:match("^%d+$") then
      return nil
    end
    return tonumber(trimmed)
  end

  local keepDaily = parseNonNegInt(cfgKeepDaily)
  local keepWeekly = parseNonNegInt(cfgKeepWeekly)
  local keepMonthly = parseNonNegInt(cfgKeepMonthly)
  if not keepDaily or not keepWeekly or not keepMonthly then
    isWorking = false
    statusMessage = tr("panel.retention_invalid")
    notify("Restic Settings", statusMessage, true)
    render()
    return
  end

  local onCal = (configData and configData.schedule and configData.schedule.on_calendar) or "*-*-* 03:00:00"
  if cfgPreset == "daily_03" then
    onCal = "*-*-* 03:00:00"
  elseif cfgPreset == "daily_22" then
    onCal = "*-*-* 22:00:00"
  elseif cfgPreset == "every_6h" then
    onCal = "00/6:00:00"
  elseif cfgPreset == "twice_daily" then
    onCal = "*-*-* 03,15:00:00"
  elseif cfgPreset == "manual" then
    onCal = ""
  end

  local newCfg = {
    version = 1,
    repository = cfgRepo ~= "" and cfgRepo or repository,
    password_command = cfgPwdCmd ~= "" and cfgPwdCmd or passwordCommand,
    sources = sourcesList,
    excludes = excludesList,
    schedule = {
      preset = cfgPreset,
      on_calendar = onCal,
      persistent = true,
    },
    retention = {
      keep_daily = keepDaily,
      keep_weekly = keepWeekly,
      keep_monthly = keepMonthly,
      auto_prune = cfgAutoPrune,
    },
  }

  local payload = noctalia.json.encode(newCfg)
  local cmd = "python3 " .. shellQuote(scriptPath) .. " set-config " .. shellQuote(payload)

  statusMessage = tr("panel.saving_config")
  render()

  noctalia.runAsync(cmd, function(res)
    isWorking = false
    if res and res.stdout and res.stdout ~= "" then
      local ok, data = pcall(noctalia.json.decode, res.stdout)
      if ok and type(data) == "table" and data.ok then
        statusMessage = tr("panel.config_saved")
        notify("Restic Settings", statusMessage, false)
        loadConfigFile()
        checkLockStatus()
      else
        local err = (ok and type(data) == "table" and data.error) or tr("panel.config_save_failed")
        statusMessage = err
        notify("Restic Settings", err, true)
      end
    else
      statusMessage = tr("panel.config_save_timeout")
      notify("Restic Settings", statusMessage, true)
    end
    render()
  end, 15000)
end

local function triggerBackup()
  statusMessage = tr("panel.backup_started")
  render()
  noctalia.runAsync("systemctl --user start --no-block " .. shellQuote(serviceName), function(res)
    if res and res.exitCode == 0 then
      notify(tr("panel.title"), tr("panel.backup_started"), false)
    else
      local err = (res and res.stderr ~= "") and res.stderr or tr("panel.backup_start_failed")
      statusMessage = err
      notify(tr("panel.title"), err, true)
    end
    refreshAll()
  end, 5000)
end

local function isServiceActive()
  return serviceState == "active" or serviceState == "activating"
end

local function stopBackup()
  if not isServiceActive() then
    return
  end
  statusMessage = tr("panel.backup_stopping")
  render()
  noctalia.runAsync("systemctl --user stop " .. shellQuote(serviceName), function(res)
    if res and res.exitCode == 0 then
      statusMessage = tr("panel.backup_stopped")
      notify(tr("panel.title"), statusMessage, false)
    else
      local err = (res and res.stderr ~= "") and res.stderr or tr("panel.backup_stop_failed")
      statusMessage = err
      notify(tr("panel.title"), err, true)
    end
    refreshAll()
  end, 15000)
end

local function unlockRepo()
  if isWorking then
    return
  end
  if isServiceActive() then
    statusMessage = tr("panel.backup_active_guard")
    notify(tr("panel.title"), statusMessage, true)
    render()
    return
  end
  isWorking = true
  statusMessage = tr("panel.unlocking")
  render()

  local scriptPath = getHelperScriptPath()
  local cmd = "python3 " .. shellQuote(scriptPath) .. " unlock"

  noctalia.runAsync(cmd, function(res)
    isWorking = false
    if res and res.stdout and res.stdout ~= "" then
      local ok, data = pcall(noctalia.json.decode, res.stdout)
      if ok and type(data) == "table" and data.ok then
        isLocked = false
        statusMessage = tr("panel.unlocked_ok")
        notify(tr("panel.title"), statusMessage, false)
      else
        local err = (ok and type(data) == "table" and data.error) or tr("panel.unlock_failed")
        statusMessage = err
        notify(tr("panel.title"), err, true)
      end
    else
      statusMessage = tr("panel.unlock_timeout")
      notify(tr("panel.title"), statusMessage, true)
    end
    refreshAll()
  end, 65000)
end

local function pruneRepo()
  if isWorking then
    return
  end
  if isServiceActive() then
    statusMessage = tr("panel.backup_active_guard")
    notify(tr("panel.title"), statusMessage, true)
    render()
    return
  end

  if not pruneArmed then
    pruneArmed = true
    pruneArmedTicks = 0
    statusMessage = tr("panel.prune_confirm_prompt")
    render()
    return
  end

  pruneArmed = false
  isWorking = true
  statusMessage = tr("panel.prune_started")
  render()

  local scriptPath = getHelperScriptPath()
  local cmd = "python3 " .. shellQuote(scriptPath) .. " prune"

  noctalia.runAsync(cmd, function(res)
    isWorking = false
    if res and res.stdout and res.stdout ~= "" then
      local ok, data = pcall(noctalia.json.decode, res.stdout)
      if ok and type(data) == "table" and data.ok then
        statusMessage = tr("panel.prune_done")
        notify(tr("panel.title"), statusMessage, false)
      else
        local err = (ok and type(data) == "table" and data.error) or tr("panel.prune_failed")
        statusMessage = err
        notify(tr("panel.title"), err, true)
      end
    else
      statusMessage = tr("panel.prune_timeout")
      notify(tr("panel.title"), statusMessage, true)
    end
    refreshAll()
  end, 185000)
end

local function cancelPrune()
  pruneArmed = false
  statusMessage = ""
  render()
end

local function isBackupStale()
  local epoch = statusData and tonumber(statusData.last_backup_epoch) or 0
  return epoch > 0 and (os.time() - epoch) >= (staleHours * 3600)
end

function render()
  local stateText = tr("panel.status_idle")
  local stateColor = "on_surface_variant"
  local stateGlyph = "cloud-check"
  local stale = isBackupStale()

  if serviceState == "active" or serviceState == "activating" then
    stateText = tr("panel.status_running")
    stateColor = "primary"
    stateGlyph = "loader"
  elseif serviceState == "failed" or (statusData and statusData.status == "failed") or isLocked then
    stateText = tr("panel.status_failed")
    stateColor = "error"
    stateGlyph = "alert-triangle"
  elseif stale then
    stateText = tr("panel.status_stale")
    stateColor = "error"
    stateGlyph = "alert-triangle"
  elseif statusData and statusData.status == "warning" then
    stateText = tr("panel.status_warning")
    stateColor = "primary"
    stateGlyph = "alert-triangle"
  elseif serviceState == "unknown" then
    stateText = tr("panel.status_unknown")
  end

  local children = {}

  -- Top Header
  table.insert(
    children,
    ui.row({ gap = 8, align = "center" }, {
      ui.glyph({ name = stateGlyph, size = 20, color = stateColor }),
      ui.label({
        text = tr("panel.title"),
        fontSize = 15,
        fontWeight = "bold",
        color = "on_surface",
        flexGrow = 1,
      }),
      ui.label({
        text = stateText,
        fontSize = 11,
        fontWeight = "bold",
        color = stateColor,
      }),
    })
  )

  -- Navigation Tabs
  local tabButtons = {
    ui.button({
      text = tr("panel.tab_overview"),
      variant = (activeTab == "overview") and "primary" or "ghost",
      fontSize = 11,
      onClick = function()
        activeTab = "overview"
        render()
      end,
      flexGrow = 1,
    }),
    ui.button({
      text = string.format("%s (%d)", tr("panel.tab_snapshots"), #snapshotsList),
      variant = (activeTab == "snapshots") and "primary" or "ghost",
      fontSize = 11,
      onClick = function()
        activeTab = "snapshots"
        render()
      end,
      flexGrow = 1,
    }),
    ui.button({
      text = tr("panel.tab_logs"),
      variant = (activeTab == "logs") and "primary" or "ghost",
      fontSize = 11,
      onClick = function()
        activeTab = "logs"
        refreshLogs(true)
      end,
      flexGrow = 1,
    }),
    ui.button({
      text = tr("panel.tab_settings"),
      glyph = "settings",
      variant = (activeTab == "settings") and "primary" or "ghost",
      fontSize = 11,
      onClick = function()
        activeTab = "settings"
        render()
      end,
      flexGrow = 1,
    }),
  }
  table.insert(children, ui.row({ gap = 4, align = "center" }, tabButtons))

  -- Status / Alert banner
  if isLocked then
    table.insert(
      children,
      ui.row({ paddingH = 8, paddingV = 4, align = "center", gap = 6 }, {
        ui.glyph({ name = "lock", size = 14, color = "error" }),
        ui.label({
          text = tr("panel.repo_locked_banner"),
          fontSize = 11,
          color = "error",
          flexGrow = 1,
        }),
      })
    )
  elseif statusMessage ~= "" then
    table.insert(
      children,
      ui.row({ paddingH = 8, paddingV = 4 }, {
        ui.label({
          text = statusMessage,
          fontSize = 11,
          color = pruneArmed and "error" or "primary",
          flexGrow = 1,
        }),
      })
    )
  elseif statusData and statusData.status == "failed" and type(statusData.last_error) == "string" and statusData.last_error ~= "" then
    table.insert(
      children,
      ui.row({ paddingH = 8, paddingV = 4, align = "center", gap = 6 }, {
        ui.glyph({ name = "alert-triangle", size = 14, color = "error" }),
        ui.label({
          text = statusData.last_error,
          fontSize = 11,
          color = "error",
          flexGrow = 1,
        }),
      })
    )
  elseif stale then
    table.insert(
      children,
      ui.row({ paddingH = 8, paddingV = 4, align = "center", gap = 6 }, {
        ui.glyph({ name = "alert-triangle", size = 14, color = "error" }),
        ui.label({
          text = string.format(tr("panel.stale_banner"), staleHours),
          fontSize = 11,
          color = "error",
          flexGrow = 1,
        }),
      })
    )
  elseif statusData and statusData.status == "warning" then
    table.insert(
      children,
      ui.row({ paddingH = 8, paddingV = 4, align = "center", gap = 6 }, {
        ui.glyph({ name = "alert-triangle", size = 14, color = "primary" }),
        ui.label({
          text = tr("panel.warning_banner"),
          fontSize = 11,
          color = "primary",
          flexGrow = 1,
        }),
      })
    )
  end

  -- Tab Contents
  if activeTab == "overview" then
    local overviewItems = {}
    local stats = getBackupStats()

    -- 2x2 Visual Stat Cards Grid (dynamic from snapshots)
    local statCard1 = ui.column({ gap = 2, flexGrow = 1 }, {
      ui.row({ gap = 4, align = "center" }, {
        ui.glyph({ name = "database", size = 12, color = "primary" }),
        ui.label({ text = tr("panel.stats_size"), fontSize = 10, color = "on_surface_variant" }),
      }),
      ui.label({ text = stats.sizeStr, fontSize = 14, fontWeight = "bold", color = "on_surface" }),
    })

    local statCard2 = ui.column({ gap = 2, flexGrow = 1 }, {
      ui.row({ gap = 4, align = "center" }, {
        ui.glyph({ name = "folder", size = 12, color = "primary" }),
        ui.label({ text = tr("panel.stats_files"), fontSize = 10, color = "on_surface_variant" }),
      }),
      ui.label({ text = stats.totalFiles, fontSize = 14, fontWeight = "bold", color = "on_surface" }),
    })

    local statCard3 = ui.column({ gap = 2, flexGrow = 1 }, {
      ui.row({ gap = 4, align = "center" }, {
        ui.glyph({ name = "history", size = 12, color = "primary" }),
        ui.label({ text = tr("panel.stats_snapshots"), fontSize = 10, color = "on_surface_variant" }),
      }),
      ui.label({ text = stats.snapshotCount, fontSize = 14, fontWeight = "bold", color = "on_surface" }),
    })

    local statCard4 = ui.column({ gap = 2, flexGrow = 1 }, {
      ui.row({ gap = 4, align = "center" }, {
        ui.glyph({ name = "shield-lock", size = 12, color = "primary" }),
        ui.label({ text = tr("panel.stats_encryption"), fontSize = 10, color = "on_surface_variant" }),
      }),
      ui.label({ text = "AES-256", fontSize = 14, fontWeight = "bold", color = "on_surface" }),
    })

    table.insert(overviewItems, ui.row({ gap = 8, align = "center" }, { statCard1, statCard2 }))
    table.insert(overviewItems, ui.row({ gap = 8, align = "center" }, { statCard3, statCard4 }))

    table.insert(overviewItems, ui.separator())

    -- Graphical Growth Curve (ui.graph)
    if #stats.graphPoints > 1 then
      table.insert(
        overviewItems,
        ui.row({ align = "center", justify = "between" }, {
          ui.label({ text = tr("panel.graph_title"), fontSize = 11, fontWeight = "bold", color = "on_surface" }),
          ui.label({ text = stats.minStr .. " → " .. stats.maxStr, fontSize = 10, color = "on_surface_variant" }),
        })
      )

      table.insert(
        overviewItems,
        ui.graph({
          values = stats.graphPoints,
          height = 55,
          color = "primary",
          fillOpacity = 0.25,
          lineWidth = 2,
        })
      )

      table.insert(overviewItems, ui.separator())
    end

    -- Target & Last Backup Info (prefer authoritative config.json repository)
    local displayRepo = (configData and configData.repository) or repository
    table.insert(
      overviewItems,
      ui.row({ gap = 6, align = "center" }, {
        ui.glyph({ name = "cloud", size = 13, color = "on_surface_variant" }),
        ui.label({
          text = displayRepo,
          fontSize = 11,
          color = "on_surface_variant",
          flexGrow = 1,
          maxLines = 1,
        }),
      })
    )

    local lastRunStr = (statusData and statusData.last_backup_time) or tr("panel.never_recorded")
    table.insert(
      overviewItems,
      ui.row({ gap = 6, align = "center" }, {
        ui.glyph({ name = "clock", size = 13, color = "on_surface_variant" }),
        ui.label({
          text = string.format("%s: %s", tr("panel.last_backup_label"), lastRunStr),
          fontSize = 11,
          color = "on_surface",
          fontWeight = "bold",
        }),
      })
    )

    table.insert(overviewItems, ui.separator())

    -- Action Buttons Row
    local actionButtons = {}
    if isServiceActive() then
      table.insert(
        actionButtons,
        ui.button({
          text = tr("panel.btn_stop_backup"),
          glyph = "player-stop",
          variant = "destructive",
          onClick = stopBackup,
          flexGrow = 1,
        })
      )
    else
      table.insert(
        actionButtons,
        ui.button({
          text = tr("panel.btn_backup_now"),
          glyph = "player-play",
          variant = "primary",
          onClick = triggerBackup,
          flexGrow = 1,
        })
      )
    end

    if isLocked then
      table.insert(
        actionButtons,
        ui.button({
          text = tr("panel.btn_unlock"),
          glyph = "lock-open",
          variant = "destructive",
          onClick = unlockRepo,
          flexGrow = 1,
        })
      )
    end

    if enablePrune then
      if pruneArmed then
        table.insert(
          actionButtons,
          ui.button({
            text = tr("panel.btn_confirm_prune"),
            glyph = "alert-triangle",
            variant = "destructive",
            onClick = pruneRepo,
            flexGrow = 1,
          })
        )
        table.insert(
          actionButtons,
          ui.button({
            text = tr("panel.btn_cancel"),
            glyph = "x",
            variant = "ghost",
            onClick = cancelPrune,
          })
        )
      else
        table.insert(
          actionButtons,
          ui.button({
            text = tr("panel.btn_prune"),
            glyph = "trash",
            variant = "ghost",
            onClick = pruneRepo,
            flexGrow = 1,
          })
        )
      end
    end

    table.insert(
      actionButtons,
      ui.button({
        glyph = "refresh",
        variant = "ghost",
        onClick = refreshAll,
      })
    )

    table.insert(overviewItems, ui.row({ gap = 6, align = "center" }, actionButtons))

    table.insert(
      children,
      ui.scroll({ flexGrow = 1, gap = 8 }, overviewItems)
    )

  elseif activeTab == "snapshots" then
    local snapItems = {}

    table.insert(
      snapItems,
      ui.row({ align = "center", justify = "between", gap = 4 }, {
        ui.label({
          text = string.format("%s (%d)", tr("panel.snapshots_title"), #snapshotsList),
          fontSize = 12,
          fontWeight = "bold",
          color = "on_surface",
          flexGrow = 1,
        }),
        ui.button({
          text = tr("panel.btn_open_restored"),
          glyph = "folder-open",
          variant = "ghost",
          fontSize = 10,
          onClick = openRestoredFolder,
        }),
        ui.button({
          text = isFetchingSnapshots and tr("panel.fetching_short") or tr("panel.btn_fetch_snapshots"),
          glyph = "refresh",
          variant = "ghost",
          fontSize = 10,
          onClick = fetchCloudSnapshots,
        }),
      })
    )

    table.insert(
      snapItems,
      ui.input({
        value = restoreIncludePath,
        placeholder = tr("panel.restore_filter_placeholder"),
        onChange = function(val)
          restoreIncludePath = val
        end,
      })
    )

    if #snapshotsList == 0 then
      table.insert(
        snapItems,
        ui.label({
          text = tr("panel.no_snapshots"),
          fontSize = 11,
          color = "on_surface_variant",
        })
      )
    else
      for _, snap in ipairs(snapshotsList) do
        local sid = snap.short_id or (snap.id and snap.id:sub(1, 8)) or "unknown"
        local timeStr = snap.time and snap.time:sub(1, 19):gsub("T", " ") or ""
        local pathStr = (snap.paths and table.concat(snap.paths, ", ")) or ""

        local rowChildren = {
          ui.column({ flexGrow = 1, gap = 2 }, {
            ui.row({ gap = 6, align = "center" }, {
              ui.label({ text = "#" .. sid, fontSize = 11, fontWeight = "bold", color = "primary" }),
              ui.label({ text = timeStr, fontSize = 10, color = "on_surface" }),
            }),
            ui.label({ text = pathStr, fontSize = 9, color = "on_surface_variant", maxLines = 1 }),
          }),
          ui.button({
            text = tr("panel.btn_restore"),
            glyph = "rotate-2",
            variant = "ghost",
            fontSize = 10,
            onClick = function()
              restoreSnapshot(snap.id or sid)
            end,
          }),
        }

        table.insert(
          snapItems,
          ui.row({ gap = 8, align = "center", paddingV = 4 }, rowChildren)
        )
        table.insert(snapItems, ui.separator())
      end
    end

    table.insert(
      children,
      ui.scroll({ flexGrow = 1, gap = 6 }, snapItems)
    )

  elseif activeTab == "logs" then
    local logItems = {}
    table.insert(
      logItems,
      ui.row({ align = "center", justify = "between" }, {
        ui.label({
          text = tr("panel.logs_title"),
          fontSize = 12,
          fontWeight = "bold",
          color = "on_surface",
          flexGrow = 1,
        }),
        ui.button({
          text = tr("panel.btn_refresh"),
          glyph = "refresh",
          variant = "ghost",
          fontSize = 11,
          onClick = function()
            refreshLogs(true)
          end,
        }),
      })
    )
    if #logLines == 0 then
      table.insert(
        logItems,
        ui.label({
          text = tr("panel.no_logs"),
          fontSize = 11,
          color = "on_surface_variant",
        })
      )
    else
      for _, line in ipairs(logLines) do
        table.insert(
          logItems,
          ui.label({
            text = line,
            fontSize = 10,
            color = "on_surface_variant",
          })
        )
      end
    end

    table.insert(
      children,
      ui.scroll({ flexGrow = 1, gap = 3 }, logItems)
    )

  elseif activeTab == "settings" then
    local settingsItems = {}

    table.insert(
      settingsItems,
      ui.label({
        text = tr("panel.settings_title"),
        fontSize = 13,
        fontWeight = "bold",
        color = "on_surface",
      })
    )

    -- Repository input
    table.insert(settingsItems, ui.label({ text = tr("panel.repo_label"), fontSize = 11, color = "on_surface_variant" }))
    table.insert(
      settingsItems,
      ui.input({
        value = cfgRepo,
        placeholder = "e.g. rclone:EncryptedGoogleDrive:Backups",
        onChange = function(val)
          cfgRepo = val
        end,
      })
    )

    -- Password Command input
    table.insert(
      settingsItems,
      ui.label({ text = tr("panel.password_cmd_label"), fontSize = 11, color = "on_surface_variant" })
    )
    table.insert(
      settingsItems,
      ui.input({
        value = cfgPwdCmd,
        placeholder = "e.g. rbw get restic-pass",
        onChange = function(val)
          cfgPwdCmd = val
        end,
      })
    )

    -- Sources input
    table.insert(
      settingsItems,
      ui.label({ text = tr("panel.settings_sources"), fontSize = 11, color = "on_surface_variant" })
    )
    table.insert(
      settingsItems,
      ui.input({
        value = cfgSources,
        placeholder = "e.g. ~/Personal, ~/Documents",
        onChange = function(val)
          cfgSources = val
        end,
      })
    )

    -- Excludes input
    table.insert(
      settingsItems,
      ui.label({ text = tr("panel.settings_excludes"), fontSize = 11, color = "on_surface_variant" })
    )
    table.insert(
      settingsItems,
      ui.input({
        value = cfgExcludes,
        placeholder = "e.g. **/.cache, **/node_modules",
        onChange = function(val)
          cfgExcludes = val
        end,
      })
    )

    -- Schedule presets
    table.insert(
      settingsItems,
      ui.label({ text = tr("panel.settings_schedule"), fontSize = 11, color = "on_surface_variant" })
    )
    local schedRow1 = {
      ui.button({
        text = tr("panel.schedule_daily_03"),
        variant = (cfgPreset == "daily_03") and "primary" or "ghost",
        fontSize = 10,
        onClick = function()
          cfgPreset = "daily_03"
          render()
        end,
        flexGrow = 1,
      }),
      ui.button({
        text = tr("panel.schedule_daily_22"),
        variant = (cfgPreset == "daily_22") and "primary" or "ghost",
        fontSize = 10,
        onClick = function()
          cfgPreset = "daily_22"
          render()
        end,
        flexGrow = 1,
      }),
      ui.button({
        text = tr("panel.schedule_twice_daily"),
        variant = (cfgPreset == "twice_daily") and "primary" or "ghost",
        fontSize = 10,
        onClick = function()
          cfgPreset = "twice_daily"
          render()
        end,
        flexGrow = 1,
      }),
    }
    local schedRow2 = {
      ui.button({
        text = tr("panel.schedule_every_6h"),
        variant = (cfgPreset == "every_6h") and "primary" or "ghost",
        fontSize = 10,
        onClick = function()
          cfgPreset = "every_6h"
          render()
        end,
        flexGrow = 1,
      }),
      ui.button({
        text = tr("panel.schedule_manual"),
        variant = (cfgPreset == "manual") and "primary" or "ghost",
        fontSize = 10,
        onClick = function()
          cfgPreset = "manual"
          render()
        end,
        flexGrow = 1,
      }),
    }
    table.insert(settingsItems, ui.row({ gap = 4, align = "center" }, schedRow1))
    table.insert(settingsItems, ui.row({ gap = 4, align = "center" }, schedRow2))

    -- Retention & auto-prune
    table.insert(
      settingsItems,
      ui.label({ text = tr("panel.settings_retention"), fontSize = 11, color = "on_surface_variant" })
    )
    table.insert(
      settingsItems,
      ui.row({ gap = 6, align = "center" }, {
        ui.column({ gap = 2, flexGrow = 1 }, {
          ui.label({ text = tr("panel.retention_daily"), fontSize = 9, color = "on_surface_variant" }),
          ui.input({
            value = cfgKeepDaily,
            placeholder = "7",
            onChange = function(val)
              cfgKeepDaily = val
            end,
          }),
        }),
        ui.column({ gap = 2, flexGrow = 1 }, {
          ui.label({ text = tr("panel.retention_weekly"), fontSize = 9, color = "on_surface_variant" }),
          ui.input({
            value = cfgKeepWeekly,
            placeholder = "4",
            onChange = function(val)
              cfgKeepWeekly = val
            end,
          }),
        }),
        ui.column({ gap = 2, flexGrow = 1 }, {
          ui.label({ text = tr("panel.retention_monthly"), fontSize = 9, color = "on_surface_variant" }),
          ui.input({
            value = cfgKeepMonthly,
            placeholder = "6",
            onChange = function(val)
              cfgKeepMonthly = val
            end,
          }),
        }),
      })
    )
    table.insert(
      settingsItems,
      ui.button({
        text = tr("panel.retention_auto_prune") .. (cfgAutoPrune and ": ON" or ": OFF"),
        glyph = cfgAutoPrune and "check" or "x",
        variant = cfgAutoPrune and "primary" or "ghost",
        fontSize = 10,
        onClick = function()
          cfgAutoPrune = not cfgAutoPrune
          render()
        end,
      })
    )

    table.insert(settingsItems, ui.separator())

    -- Save Button
    table.insert(
      settingsItems,
      ui.button({
        text = tr("panel.btn_save_config"),
        glyph = "device-floppy",
        variant = "primary",
        onClick = saveAndApplySettings,
      })
    )

    table.insert(
      children,
      ui.scroll({ flexGrow = 1, gap = 8 }, settingsItems)
    )
  end

  panel.render(ui.column({ flexGrow = 1, gap = 10, align = "stretch" }, children))
end

function onOpen(_context)
  serviceName = noctalia.getConfig("service_name") or "noctalia-restic.service"
  repository = noctalia.getConfig("repository") or "rclone:EncryptedGoogleDrive:Backups"
  passwordCommand = noctalia.getConfig("password_command") or "rbw get restic-pass"
  enablePrune = noctalia.getConfig("enable_prune_action") == true
  staleHours = math.max(tonumber(noctalia.getConfig("stale_hours")) or 48, 1)

  statusMessage = ""
  pruneArmed = false
  refreshAll()
end

function onClose()
  statusMessage = ""
  pruneArmed = false
end

function update()
  noctalia.setUpdateInterval(2500)
  local disarmed = false
  if pruneArmed then
    pruneArmedTicks += 1
    if pruneArmedTicks >= 4 then
      pruneArmed = false
      statusMessage = ""
      disarmed = true
    end
  end
  refreshStatus(disarmed)
  if activeTab == "logs" or isServiceActive() then
    refreshLogs(false)
  end
end
