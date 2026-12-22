-- The other machines' agents, as the T3 Code desktop app last saw them. cached-environments.py
-- decodes the app's cache, which costs too much CPU to do on every pill poll.
local CachedEnvironments = {}

local REFRESH_INTERVAL_SECONDS = 10
-- The first run downloads the decoder.
local HELPER_TIMEOUT_MS = 60000

local HELPER_COMMAND = { "uv", "run", "--quiet", "--script", noctalia.pluginDir() .. "/cached-environments.py" }

local latestAgents = {}
local latestFailure = nil
local refreshedAt = nil
local refreshInFlight = false

local function keepResult(result)
  refreshInFlight = false
  local agents = result.exitCode == 0 and not result.timedOut and noctalia.json.decode(result.stdout)
  if agents then
    latestAgents, latestFailure = agents, nil
    return
  end
  local reason = noctalia.string.trim(result.stderr)
  latestAgents, latestFailure = {}, reason ~= "" and reason or "could not read other machines"
end

local function refreshWhenDue()
  if refreshInFlight or (refreshedAt and os.time() - refreshedAt < REFRESH_INTERVAL_SECONDS) then
    return
  end
  refreshedAt = os.time()
  refreshInFlight = noctalia.runAsync(HELPER_COMMAND, keepResult, HELPER_TIMEOUT_MS)
  if not refreshInFlight then
    latestAgents, latestFailure = {}, "uv not found"
  end
end

-- Returns the last read agents and why that read failed, without waiting for a new one.
function CachedEnvironments.activeAgents()
  refreshWhenDue()
  return latestAgents, latestFailure
end

return CachedEnvironments
