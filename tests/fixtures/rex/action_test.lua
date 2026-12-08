-- The action cairn_resume, run by the real Lua of rex with stand-ins for the Rex calls.
-- "rex config check" runs this file, and an error() here is a diagnostic there.
-- tests/test_rex_addon.py puts the path of the module in place of the marker below.
local path = "@MODULE@"
local file = assert(io.open(path))
local source = file:read("*a")
file:close()

local ID = "11111111-2222-4333-8444-555555555555"
local OTHER = "99999999-2222-4333-8444-555555555555"
local RECALL = '[{"source":"claude","session_id":"' .. ID .. '","reference":"claude:' .. ID
  .. '","time":"2026-12-06T20:45:22+00:00","title":"the title","project":"demo","cwd":"/tmp/demo","parent":null}]'

local function same(got, want, what)
  if got ~= want then
    error(what .. ": got " .. tostring(got) .. ", want " .. tostring(want), 0)
  end
end

-- One world per case: what the stand-ins answer, and what the action did.
local function run(world, ctx, args)
  local seen = { exec = {}, focused = nil, opened = nil, queued = nil, picked = false, attached = false }
  local action
  local fake = {
    json = rex.json,
    layout = { block = function(node) return node end },
    action = function(spec) action = spec end,
    exec = function(argv)
      seen.exec[#seen.exec + 1] = table.concat(argv, " ")
      if argv[2] == "recall" then return { ok = true, code = 0, stdout = RECALL, stderr = "" } end
      if world.resume_fails then
        return { ok = false, code = 1, stdout = "", stderr = "Error: no session found\n" }
      end
      return { ok = true, code = 0, stderr = "",
        stdout = '{"argv":["claude","--resume","' .. ID .. '"],"cwd":"/tmp/demo"}' }
    end,
    call = function(method, a)
      if method == "session.attach_all" then seen.attached = true; return {} end
      if method == "session.list" then
        return { sessions = {
          { session_id = "session:closed" }, { session_id = "session:a" }, { session_id = "session:b" },
        } }
      end
      if method == "block.method" then
        if not seen.attached then return nil, "stream is not attached" end
        if a.block_id == "block:a1" then
          -- The pane closed after it was listed, or (another world) it cannot be asked.
          return nil, world.pane_error or "block not found: block:a1 (status=404 code=not_found)"
        end
        return { records = world.records[a.block_id] or {} }
      end
      return nil, "unexpected call " .. method
    end,
    session = {
      list_blocks = function(a)
        if a.session_id == "session:closed" then
          -- The session closed after it was listed, or (another world) cannot be asked.
          return nil, world.session_error or "session not found: session:closed (status=404 code=not_found)"
        end
        if a.session_id == "session:a" then
          return { blocks = { { block_id = "block:a1", window_id = "window:a",
            creator_name = "com.superlogical.terminal", placement = "placed" } } }
        end
        return { blocks = {
          { block_id = "block:b1", window_id = "window:b",
            creator_name = "com.superlogical.terminal", placement = "placed" },
          { block_id = "block:b2", window_id = "window:b",
            creator_name = "com.example.other", placement = "placed" },
        } }
      end,
      focus_block = function(a) seen.focused = a.session_id .. " " .. a.block_id; return {} end,
      new_window = function(a) seen.opened = a; return { window_id = "window:new" } end,
    },
    ui = { pick = function(options)
      seen.picked = options.items
      if world.cancel then return nil, "cancelled" end
      return options.items[1].id
    end },
    client = { queue = function(name, a) seen.queued = name .. " " .. a.session_id .. " " .. tostring(a.window_id) end },
  }
  local chunk = assert(loadstring(source, "cairn.lua"))
  setfenv(chunk, setmetatable({ rex = fake }, { __index = _G }))
  chunk().setup{ cairn = "/tmp/cairn" }
  local ok, result = pcall(action.run, ctx, args)
  return ok, result, seen
end

local key = { session_id = "session:a", client_id = "client:1", origin = "key" }
local cli = { session_id = "session:a", client_id = "client:1", origin = "cli" }

-- 1. The session runs in a pane of another Rex session: focus it, open nothing.
local live = { ["block:b1"] = { { command = { "claude", "--resume", ID, "--permission-mode", "auto" } } } }
local ok, result, seen = run({ records = live }, key, {})
same(ok, true, "live: runs")
same(seen.exec[1], "/tmp/cairn recall list last week --all-projects --json", "the picker lists every project")
same(seen.picked[1].id, "claude:" .. ID, "the picker shows the session")
same(seen.exec[2], "/tmp/cairn resume claude:" .. ID .. " --json", "cairn names the session first")
same(result.focused, "block:b1", "live: the pane is the result")
same(seen.focused, "session:b block:b1", "live: the pane is focused in its own session")
same(seen.opened, nil, "live: no second tab")
same(seen.queued, "session.select session:b window:b", "live: the app goes to that tab")

-- 2. Another session's command holds the id in a later argument: that is not a match.
local decoy = { ["block:b1"] = { { command = { "claude", "--resume", OTHER, "--append-system-prompt", ID } } } }
ok, result, seen = run({ records = decoy }, key, { window = "today" })
same(ok, true, "new tab: runs")
same(seen.exec[1], "/tmp/cairn recall list today --all-projects --json", "the window argument is used")
same(seen.focused, nil, "new tab: no pane is focused")
same(result.window_id, "window:new", "new tab: the tab is the result")
same(seen.opened.window_label, "the title", "new tab: labelled with the title")
same(seen.opened.session_id, "session:a", "new tab: in the session of the action")
same(table.concat(seen.opened.layout.options.command, " "), "claude --resume " .. ID, "new tab: the command of cairn")
same(seen.opened.layout.options.cwd, "/tmp/demo", "new tab: the folder of the session")
same(seen.opened.layout.options.exit.on_completion, false, "new tab: stays open when the agent exits")
same(seen.queued, "session.select session:a window:new", "new tab: the app goes to it")

-- 3. A run from the command line passes ref: no picker, and no app to switch.
ok, result, seen = run({ records = {} }, cli, { ref = "claude:" .. ID })
same(ok, true, "ref: runs")
same(seen.picked, false, "ref: no picker")
same(#seen.exec, 1, "ref: one cairn call")
same(seen.opened.window_label, "claude:" .. ID, "ref: labelled with the reference")
same(seen.queued, nil, "ref: nothing is queued for an app")

-- 4. cairn refuses the reference: the error names the command and what it said, and
-- no pane is asked.
ok, result, seen = run({ records = live, resume_fails = true }, cli, { ref = "nope:" .. ID })
same(ok, false, "refused: fails")
same(result, "cairn resume nope:" .. ID .. " --json: exit 1: Error: no session found", "refused: the message")
same(seen.attached, false, "refused: no pane is asked")
same(seen.focused, nil, "refused: nothing is focused")

-- 5. A pane cannot be asked, for a reason other than "it closed": the action stops.
-- That pane could run the session, and a second copy must not start beside it.
ok, result, seen = run({ records = live, pane_error = "permission denied (status=403 code=forbidden)" }, cli, { ref = "claude:" .. ID })
same(ok, false, "unreadable pane: fails")
same(result, "program_resume_records of block:a1: permission denied (status=403 code=forbidden)", "unreadable pane: the message")
same(seen.opened, nil, "unreadable pane: no tab is opened")

-- An error code that only starts like "not_found" is not "the pane is gone".
ok, result, seen = run({ records = live, pane_error = "no such method (status=404 code=not_found_method)" }, cli, { ref = "claude:" .. ID })
same(ok, false, "other code: fails")
same(seen.opened, nil, "other code: no tab is opened")

-- A session that cannot be listed, for a reason other than "it closed", stops the action too.
ok, result, seen = run({ records = live, session_error = "permission denied (status=403 code=forbidden)" }, cli, { ref = "claude:" .. ID })
same(ok, false, "unreadable session: fails")
same(result, "session.list_blocks of session:closed: permission denied (status=403 code=forbidden)", "unreadable session: the message")

-- 6. The program was started by its full path: it is the same program.
local by_path = { ["block:b1"] = { { command = { "/opt/tools/bin/claude", "--resume", ID } } } }
ok, result, seen = run({ records = by_path }, cli, { ref = "claude:" .. ID })
same(result.focused, "block:b1", "full path: the pane is found")

-- 7. The picker is cancelled: nothing happens, and that is not an error.
ok, result, seen = run({ records = live, cancel = true }, key, {})
same(ok, true, "cancel: no error")
same(result, nil, "cancel: no result")
same(#seen.exec, 1, "cancel: cairn resume is not run")
