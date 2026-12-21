-- Reads the threads running on T3 Code environments linked to this one. Each link holds an access
-- token for the linked environment's MCP endpoint, the same one this environment's agents use there.
local LinkedEnvironments = {}

local MCP_PROTOCOL_VERSION = "2025-06-18"
local REQUEST_TIMEOUT_SECONDS = 5
local HTTP_OK = 200
local HTTP_MULTIPLE_CHOICES = 300
local HTTP_SESSION_UNKNOWN = 404
local MAX_THREADS_PER_ENVIRONMENT = 100

-- Matches the run statuses the local query counts as active. A thread with only background work
-- left reports waiting, which the local query also counts.
local ACTIVE_THREAD_STATUSES = { "preparing", "starting", "running", "waiting" }

local INITIALIZE_MESSAGE = string.format(
  '{"jsonrpc":"2.0","id":0,"method":"initialize","params":{"protocolVersion":"%s","capabilities":{},"clientInfo":{"name":"agent-pill","version":"1"}}}',
  MCP_PROTOCOL_VERSION
)
local INITIALIZED_NOTIFICATION = '{"jsonrpc":"2.0","method":"notifications/initialized"}'

LinkedEnvironments.LINKS_QUERY = [[
  SELECT
    environment_id AS environmentId,
    secret_name AS secretName,
    label,
    urls_json AS urlsJson,
    expires_at <= strftime('%Y-%m-%dT%H:%M:%fZ', 'now') AS expired
  FROM peer_environment_links
  ORDER BY label
]]

local sessionIdByEnvironment = {}
local nextRequestId = 1

-- row: one row of LINKS_QUERY. Returns nil when the link has no address to reach.
function LinkedEnvironments.fromRow(row, secretsDir)
  local urls = noctalia.json.decode(row.urlsJson or "")
  if not urls or not urls[1] then
    return nil
  end
  return {
    environmentId = row.environmentId,
    label = row.label,
    expired = row.expired == 1,
    mcpUrl = urls[1] .. "/mcp",
    tokenPath = string.format("%s/%s.bin", secretsDir, row.secretName),
  }
end

local function mcpRequestCommand(link, sessionId, message)
  -- curl reads the token from the secret file itself, so it never shows in the process list.
  local command = {
    "curl", "--silent", "--max-time", tostring(REQUEST_TIMEOUT_SECONDS),
    "--request", "POST", link.mcpUrl,
    "--variable", "token@" .. link.tokenPath,
    "--expand-header", "Authorization: Bearer {{token:trim}}",
    "--header", "Content-Type: application/json",
    "--header", "Accept: application/json, text/event-stream",
    "--header", "MCP-Protocol-Version: " .. MCP_PROTOCOL_VERSION,
    "--data-binary", message,
    "--write-out", "\n%{http_code} %header{mcp-session-id}",
  }
  if sessionId then
    table.insert(command, "--header")
    table.insert(command, "Mcp-Session-Id: " .. sessionId)
  end
  return command
end

-- Calls onResponse with { status, sessionId, body }; status 0 when the request never got an answer.
local function postMcp(link, sessionId, message, onResponse)
  local started = noctalia.runAsync(mcpRequestCommand(link, sessionId, message), function(result)
    local body, status, responseSessionId = string.match(result.stdout or "", "^(.*)\n(%d+) ?(%S*)%s*$")
    onResponse({ status = tonumber(status) or 0, sessionId = responseSessionId, body = body })
  end)
  if not started then
    onResponse({ status = 0 })
  end
end

local function openSession(link, onOpened)
  postMcp(link, nil, INITIALIZE_MESSAGE, function(response)
    if response.status ~= HTTP_OK or not response.sessionId or response.sessionId == "" then
      onOpened(nil)
      return
    end
    postMcp(link, response.sessionId, INITIALIZED_NOTIFICATION, function(acknowledgement)
      if acknowledgement.status < HTTP_OK or acknowledgement.status >= HTTP_MULTIPLE_CHOICES then
        onOpened(nil)
        return
      end
      sessionIdByEnvironment[link.environmentId] = response.sessionId
      onOpened(response.sessionId)
    end)
  end)
end

local function withSession(link, onSession)
  local sessionId = sessionIdByEnvironment[link.environmentId]
  if sessionId then
    onSession(sessionId)
    return
  end
  openSession(link, onSession)
end

local function toolCallMessage(toolName, arguments)
  nextRequestId += 1
  return noctalia.json.encode({
    jsonrpc = "2.0",
    id = nextRequestId,
    method = "tools/call",
    params = { name = toolName, arguments = arguments },
  })
end

local function toolResult(response)
  if response.status ~= HTTP_OK then
    return nil
  end
  local decoded = noctalia.json.decode(response.body or "")
  local result = decoded and decoded.result
  if not result or result.isError then
    return nil
  end
  return result.structuredContent
end

-- Calls onResult with the tool's structured result, or nil when it could not be read. A session the
-- environment forgot, after a restart say, is reopened once.
local function callTool(link, toolName, arguments, onResult)
  local function callInSession(sessionId, mayReopenSession)
    if not sessionId then
      onResult(nil)
      return
    end
    postMcp(link, sessionId, toolCallMessage(toolName, arguments), function(response)
      if response.status == HTTP_SESSION_UNKNOWN and mayReopenSession then
        sessionIdByEnvironment[link.environmentId] = nil
        openSession(link, function(newSessionId)
          callInSession(newSessionId, false)
        end)
        return
      end
      onResult(toolResult(response))
    end)
  end
  withSession(link, function(sessionId)
    callInSession(sessionId, true)
  end)
end

local function agentRow(link, thread, phase)
  return { title = string.format("%s · %s", thread.title, link.label), phase = phase }
end

-- A waiting thread lists its pending questions; approvals are never listed, so an empty list means
-- the thread waits on an approval.
local function readWaitingPhase(link, thread, onPhase)
  callTool(link, "t3_pending_request", { action = "list", threadId = thread.threadId }, function(pending)
    if pending and pending.requestIds and #pending.requestIds > 0 then
      onPhase("input")
    else
      onPhase("approval")
    end
  end)
end

-- Calls onAgents with the link's active threads as pill rows, or nil when the link cannot be read.
local function readActiveAgents(link, onAgents)
  local listArguments = {
    allProjects = true,
    includeSubagents = false,
    statuses = ACTIVE_THREAD_STATUSES,
    limit = MAX_THREADS_PER_ENVIRONMENT,
  }
  callTool(link, "t3_thread_list", listArguments, function(list)
    if not list or not list.threads then
      onAgents(nil)
      return
    end

    local agents = {}
    local pendingPhaseCount = 0
    for _, thread in list.threads do
      if thread.waitingForInput then
        pendingPhaseCount += 1
      else
        table.insert(agents, agentRow(link, thread, "working"))
      end
    end
    if pendingPhaseCount == 0 then
      onAgents(agents)
      return
    end

    for _, thread in list.threads do
      if thread.waitingForInput then
        readWaitingPhase(link, thread, function(phase)
          table.insert(agents, agentRow(link, thread, phase))
          pendingPhaseCount -= 1
          if pendingPhaseCount == 0 then
            onAgents(agents)
          end
        end)
      end
    end
  end)
end

-- Calls onDone(agents, unreachableLabels) once every link has answered or failed. An expired link
-- counts as unreachable.
function LinkedEnvironments.readActiveAgents(links, onDone)
  local agents = {}
  local unreachableLabels = {}
  local pendingCount = #links
  if pendingCount == 0 then
    onDone(agents, unreachableLabels)
    return
  end

  local function settleLink(link, linkAgents)
    if linkAgents then
      table.move(linkAgents, 1, #linkAgents, #agents + 1, agents)
    else
      table.insert(unreachableLabels, link.label)
    end
    pendingCount -= 1
    if pendingCount == 0 then
      table.sort(unreachableLabels)
      onDone(agents, unreachableLabels)
    end
  end

  for _, link in links do
    if link.expired then
      settleLink(link, nil)
    else
      readActiveAgents(link, function(linkAgents)
        settleLink(link, linkAgents)
      end)
    end
  end
end

return LinkedEnvironments
