-- The other machines' agents, as the T3 Code desktop app last saw them. cached-environments.py
-- stays running and prints them.
local CachedEnvironments = {}

-- The first start downloads the decoder.
local FIRST_REPORT_TIMEOUT_SECONDS = 60
local SILENCE_TIMEOUT_SECONDS = 15

local HELPER_PATH = noctalia.pluginDir() .. "/cached-environments.py"
-- uv only prepares the interpreter. `uv run` would stay resident beside the helper.
local HELPER_COMMAND = string.format(
  [[uv sync --quiet --script '%s' && exec "$(uv python find --script '%s')" -B '%s']],
  HELPER_PATH,
  HELPER_PATH,
  HELPER_PATH
)

local latestAgents = {}
local latestFailure = nil
local startedAt = nil
local reportedAt = nil

local function keepReport(line)
  local report = noctalia.json.decode(line)
  if not report then
    return
  end
  reportedAt = os.time()
  latestAgents, latestFailure = report.agents or {}, report.error
end

local function isHelperSilent()
  if reportedAt then
    return os.time() - reportedAt > SILENCE_TIMEOUT_SECONDS
  end
  return os.time() - startedAt > FIRST_REPORT_TIMEOUT_SECONDS
end

local function startHelper()
  startedAt, reportedAt = os.time(), nil
  if not noctalia.runStream(HELPER_COMMAND, keepReport) then
    latestFailure = "could not start the helper for other machines"
  end
end

-- Returns the last reported agents and why they cannot be trusted. Starts the helper when needed.
function CachedEnvironments.activeAgents()
  if not startedAt then
    startHelper()
  elseif isHelperSilent() then
    latestAgents, latestFailure = {}, "the helper for other machines stopped, is uv installed?"
    startHelper()
  end
  return latestAgents, latestFailure
end

return CachedEnvironments
