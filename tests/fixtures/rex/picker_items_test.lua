-- Checks of cairn.lua that need no Rex server: "rex config check" runs this file, and
-- an error() here is a diagnostic there. tests/test_rex_addon.py puts the path of the
-- module in place of the marker below.
local path = "@MODULE@"
local file = assert(io.open(path))
local source = file:read("*a")
file:close()

-- The module with its last line changed, so that it hands out a local function.
local picker_items = assert(loadstring((source:gsub("return M%s*$", "return picker_items")), "cairn.lua"))()

local function same(got, want, what)
  if got ~= want then
    error(what .. ": got " .. tostring(got) .. ", want " .. tostring(want), 0)
  end
end

local home = os.getenv("HOME")
local rows = assert(rex.json.decode([==[[
  {"source":"claude","session_id":"aaa","reference":"claude:aaa","time":"2026-12-03T11:53:10.083000+00:00","title":"<command-message>x</command-message> fix tests","project":"demo","cwd":"HOME/Code/demo","parent":null},
  {"source":"claude","session_id":"bbb","reference":"claude:bbb","time":"2026-12-06T20:45:22.359000+00:00","title":"newer","project":"demo","cwd":"/tmp/demo","parent":null},
  {"source":"claude","session_id":"ccc","reference":"claude:ccc","time":"2026-12-07T20:45:22+00:00","title":"a subagent","project":"demo","cwd":"/tmp","parent":"claude:bbb"},
  {"source":"granola","session_id":"ddd","reference":"granola:ddd","time":"2026-12-07T20:45:22+00:00","title":"a meeting","parent":null},
  {"source":"codex","session_id":"eee","reference":"codex:eee","time":"2026-12-05T10:00:00+00:00","title":"","cwd":"/tmp/w","parent":null}
]]==]))
rows[1].cwd = rows[1].cwd:gsub("^HOME", home)

local items, titles = picker_items(rows)
same(#items, 3, "subagent and meeting rows are left out")
same(items[1].id, "claude:bbb", "newest first")
same(items[2].id, "codex:eee", "second")
same(items[2].title, "eee", "an empty title shows the session id")
same(items[2].subtitle, "/tmp/w", "no project")
same(items[2].detail, "codex · 2026-12-05 10:00 UTC", "detail")
same(items[3].id, "claude:aaa", "oldest last")
same(items[3].title, "x fix tests", "tags are removed from a title")
same(items[3].subtitle, "demo · ~/Code/demo", "the home directory is shown as ~")
same(titles["claude:bbb"], "newer", "title by reference")

local module = dofile(path)
for _, bad in ipairs({ {}, { cairn = "" }, { cairn = 3 }, { cairn = { "a", 3 } }, { cairn = {} } }) do
  local ok, message = pcall(module.setup, bad)
  same(ok, false, "setup refuses a bad cairn option")
  same(message, "cairn.setup: cairn must be the path of the cairn command, or a list of strings", "message")
end
local ok, message = pcall(module.setup, { cairn = "/tmp/cairn", window = "today" })
same(ok, false, "setup refuses an unknown option")
same(message, "cairn.setup: unknown option window", "unknown option message")
ok, message = pcall(module.setup)
same(message, "cairn.setup: pass a table, { cairn = PATH }", "no table")
module.setup{ cairn = { "/tmp/python", "-m", "cairn" } }
