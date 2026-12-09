-- cairn:rex-addon v1 (written by "cairn rex install", which replaces any edit to this file)
--
-- Adds the action "cairn_resume" to Rex: pick a recent agent session from cairn, then
-- focus the pane that already runs it, or resume it in a new tab.
--
-- Load it from init.lua, which sits beside this file, and bind a key of your choice:
--   require("cairn").setup{ cairn = "/absolute/path/to/cairn" }
--   rex.bind("ctrl+cmd+r", "cairn_resume")
-- "cairn rex install" prints these lines with the path of your cairn command. A binding
-- can pass a time window: rex.bind("ctrl+cmd+r", "cairn_resume", { window = "today" }).

local M = {}

local TERMINAL = "com.superlogical.terminal"
local SHELL = TERMINAL .. ".shell"
local WINDOW = "last week"   -- any date expression that "cairn recall list" takes
local COMMAND_TIMEOUT_S = 10 -- for each cairn command; a Rex action has 30 s in all
local PICKER_LIMIT = 2000    -- the most items that rex.ui.pick takes
local LABEL_LIMIT = 128      -- the longest tab label that Rex takes, counted here in bytes

-- Sources whose sessions "cairn resume" can start again. Other rows are documents.
local RESUMABLE = { claude = true, codex = true, antigravity = true }

-- Run cairn with these arguments and decode the JSON it prints. A failure, a timeout
-- or output that is not JSON raises an error that names the command and what it said.
local function cairn_json(cairn, args)
  local argv = {}
  for _, part in ipairs(cairn) do argv[#argv + 1] = part end
  for _, part in ipairs(args) do argv[#argv + 1] = part end
  local name = "cairn " .. table.concat(args, " ")
  local result, err = rex.exec(argv, { timeout = COMMAND_TIMEOUT_S })
  if result == nil then error(name .. ": " .. tostring(err), 0) end
  if not result.ok then
    local why = result.timed_out and "timed out" or ("exit " .. tostring(result.code))
    local said = result.stderr ~= "" and result.stderr or result.stdout
    error(name .. ": " .. why .. ": " .. (said:gsub("%s+$", "")), 0)
  end
  local value, decode_err = rex.json.decode(result.stdout)
  if value == nil then error(name .. ": the output is not JSON: " .. tostring(decode_err), 0) end
  return value
end

-- The result of a Rex API call, or an error that names the call.
local function checked(call, result, err)
  if result == nil then error(call .. ": " .. tostring(err), 0) end
  return result
end

-- The picker items for the rows of "cairn recall list --json", newest first, and the
-- title of each item by its reference. Subagent rows and documents are left out.
local function picker_items(rows)
  local sessions = {}
  for _, row in ipairs(rows) do
    if RESUMABLE[row.source] and row.parent == nil then sessions[#sessions + 1] = row end
  end
  if #sessions > PICKER_LIMIT then
    error("cairn: " .. #sessions .. " sessions, and the picker shows at most "
      .. PICKER_LIMIT .. "; pass a shorter window", 0)
  end
  table.sort(sessions, function(a, b) return (a.time or "") > (b.time or "") end)

  local home = (os.getenv("HOME") or ""):gsub("/+$", "")
  local items, titles = {}, {}
  for _, row in ipairs(sessions) do
    local title = (row.title or ""):gsub("<[^>]+>", ""):gsub("^%s+", "")
    if title == "" then title = row.session_id end
    local where = {}
    if row.project then where[#where + 1] = row.project end
    if row.cwd then
      -- The home directory itself or a path below it, never a sibling directory whose
      -- name only starts the same way.
      local in_home = home ~= "" and (row.cwd == home or row.cwd:sub(1, #home + 1) == home .. "/")
      where[#where + 1] = in_home and ("~" .. row.cwd:sub(#home + 1)) or row.cwd
    end
    local when = row.time and (row.time:sub(1, 10) .. " " .. row.time:sub(12, 16) .. " UTC") or ""
    items[#items + 1] = {
      id       = row.reference,
      title    = title,
      subtitle = table.concat(where, " · "),
      detail   = row.source .. " · " .. when,
      icon     = "terminal",
    }
    titles[row.reference] = title
  end
  return items, titles
end

-- The last part of a path: the name of a program however it was started.
local function basename(path)
  return (tostring(path):match("([^/]+)$")) or path
end

-- Whether the list command is the same program as prefix (by name, with or without
-- its directory) and goes on with every other element of prefix, in order.
local function starts_with(command, prefix)
  if basename(command[1]) ~= basename(prefix[1]) then return false end
  for index = 2, #prefix do
    if command[index] ~= prefix[index] then return false end
  end
  return true
end

-- Whether a Rex API error says that its target is gone: a session or a pane that
-- closed after it was listed. Rex ends such a message with "code=not_found)".
local function gone(err)
  return tostring(err):find("code=not_found)", 1, true) ~= nil
end

-- The pane whose program reported this resume command to Rex, or nil. argv is what
-- "cairn resume" gives (claude --resume ID), and a reported command is that plus the
-- flags Rex keeps, so the match is on the program, the resume word and the whole id.
-- Only a program that reports to Rex is found. Claude Code does; the Rex docs list the
-- others ("Session Restore", "Programs That Resume").
local function live_pane(argv)
  -- An action is attached to its own session only. This opens the others to this one
  -- run of the action, without joining them as a client.
  checked("session.attach_all", rex.call("session.attach_all", { event_scope = "session" }))
  local listed = checked("session.list", rex.call("session.list"))
  for _, session in ipairs(listed.sessions or {}) do
    local held, list_err = rex.session.list_blocks{ session_id = session.session_id }
    if held == nil and not gone(list_err) then
      error("session.list_blocks of " .. session.session_id .. ": " .. tostring(list_err), 0)
    end
    for _, block in ipairs(held and held.blocks or {}) do
      if block.creator_name == TERMINAL and block.placement == "placed" then
        local reported, err = rex.call("block.method", {
          session_id = session.session_id,
          block_id   = block.block_id,
          method     = "program_resume_records",
          args       = {},
        })
        -- A pane or a session that closed after it was listed is not a match, and it
        -- must not stop the search of the others. Any other failure stops the action:
        -- a pane that cannot be asked could be the one that runs the session, and a
        -- second copy must not start beside it.
        if reported == nil and not gone(err) then
          error("program_resume_records of " .. block.block_id .. ": " .. tostring(err), 0)
        end
        for _, record in ipairs(reported and reported.records or {}) do
          if type(record.command) == "table" and starts_with(record.command, argv) then
            return {
              session_id = session.session_id,
              window_id  = block.window_id,
              block_id   = block.block_id,
            }
          end
        end
      end
    end
  end
  return nil
end

-- Bring the app to this tab when a person ran the action there (a key or the palette).
-- A run from the command line or the API has no app to switch, and a queued client
-- action that reaches no app would fail the run.
local function show(ctx, session_id, window_id)
  if ctx.client_id and (ctx.origin == "key" or ctx.origin == "palette") then
    rex.client.queue("session.select", { session_id = session_id, window_id = window_id })
  end
end

-- text cut to at most limit bytes, at the start of a UTF-8 character.
local function clipped(text, limit)
  if #text <= limit then return text end
  local cut = limit
  -- A byte from 0x80 to 0xBF continues a character: step back to the byte before it.
  while cut > 0 and text:byte(cut + 1) >= 0x80 and text:byte(cut + 1) < 0xC0 do
    cut = cut - 1
  end
  return text:sub(1, cut)
end

local function resume(cairn, ctx, reference, title)
  -- cairn checks the reference and names the one session it means. Its command is then
  -- what a live pane is matched on, so a short or a wrong reference cannot focus a pane.
  local target = cairn_json(cairn, { "resume", reference, "--json" })
  if type(target.argv) ~= "table" or #target.argv == 0 or type(target.cwd) ~= "string" then
    error("cairn resume " .. reference .. " --json: no argv and cwd in the output", 0)
  end

  local pane = live_pane(target.argv)
  if pane ~= nil then
    checked("session.focus_block", rex.session.focus_block{
      session_id = pane.session_id, block_id = pane.block_id })
    show(ctx, pane.session_id, pane.window_id)
    return { focused = pane.block_id }
  end

  local window = checked("session.new_window", rex.session.new_window{
    session_id   = ctx.session_id,
    window_label = clipped(title or reference, LABEL_LIMIT),
    layout = rex.layout.block{ flavor = SHELL, options = {
      command = target.argv,
      cwd     = target.cwd,
      -- Keep the tab when the agent exits, so that a failed resume shows its error.
      exit    = { on_completion = false },
    } },
  })
  show(ctx, ctx.session_id, window.window_id)
  return { window_id = window.window_id }
end

-- The cairn command as a list: its path, or the argv that starts it.
local function command_of(value)
  if type(value) == "string" and value ~= "" then return { value } end
  if type(value) == "table" and #value > 0 then
    for _, part in ipairs(value) do
      if type(part) ~= "string" then return nil end
    end
    return value
  end
  return nil
end

-- Define the action. opts.cairn is the absolute path of the cairn command, or the list
-- of strings that starts it. The Rex server does not have the PATH of your shell, so a
-- bare "cairn" is usually not found.
function M.setup(opts)
  if type(opts) ~= "table" then error("cairn.setup: pass a table, { cairn = PATH }", 0) end
  for key in pairs(opts) do
    if key ~= "cairn" then error("cairn.setup: unknown option " .. tostring(key), 0) end
  end
  local cairn = command_of(opts.cairn)
  if cairn == nil then
    error("cairn.setup: cairn must be the path of the cairn command, or a list of strings", 0)
  end

  rex.action{
    name        = "cairn_resume",
    title       = "cairn: Resume Session",
    description = "Pick a recent agent session from cairn. Focus its pane, or resume it in a new tab.",
    keywords    = "cairn resume session claude codex antigravity recall",
    args        = { window = "string?", ref = "string?" },
    run         = function(ctx, args)
      -- ref skips the picker: a script, or a run with no app to show the picker in.
      if args.ref ~= nil then return resume(cairn, ctx, args.ref, nil) end

      local window = args.window or WINDOW
      -- Every project: without the flag cairn lists the sessions of its working directory,
      -- and that is the directory of the Rex server.
      local items, titles = picker_items(
        cairn_json(cairn, { "recall", "list", window, "--all-projects", "--json" }))
      if #items == 0 then error("cairn: no session to resume in " .. window, 0) end

      local reference, why, detail = rex.ui.pick{
        title       = "Resume a cairn session (" .. window .. ")",
        placeholder = "Filter by title, project or folder",
        items       = items,
      }
      if reference == nil then
        if why == "cancelled" then return end
        error("cairn: the picker gave no answer: " .. tostring(why)
          .. (detail and (": " .. tostring(detail)) or ""), 0)
      end
      return resume(cairn, ctx, reference, titles[reference])
    end,
  }
end

return M
