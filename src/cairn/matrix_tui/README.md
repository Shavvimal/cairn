# The matrix TUI

The terminal UI of `cairn invoke matrix --tui`: every harness against every model
endpoint, the state of each pair, and the detail of the selected pair. It is a second
reader of `cairn invoke matrix --json` and decides nothing itself.

## Run it

```bash
cairn invoke matrix --tui        # as a user: the engine copies and starts the app
make tui-install                 # in a checkout: the packages, once
node main.ts cairn               # in this folder: the app on the cairn of your PATH
make tui-check                   # the type check and the tests
```

It needs Node.js 24 or later, which runs a TypeScript file as it is. Keys: the arrows or
`hjkl` move, Enter gives the detail of the selected pair the whole screen, `r` asks each
server again, `?` opens the help, `q` ends the screen.

## Modules

| File | Holds | Imports the terminal library |
|---|---|---|
| `schema.ts` | A small runtime schema; types are inferred from it | no |
| `logic.ts` | The schema of the engine's answer, the state of the screen, the key table, the text of the detail panel | no |
| `engine.ts` | Runs `cairn invoke matrix --json` as a child and checks its answer | no |
| `theme.ts` | Each colour, each mark, each line glyph | yes |
| `view.ts` | Draws the screen from the state; the key handlers | yes |
| `program.ts` | Joins the engine, the state and the terminal app; owns the one shutdown | types only |
| `main.ts` | The runner: the terminal check, then the program with the real parts | yes |
| `launcher.py` | The Python side: copies the app into the state directory, installs its packages, starts Node.js | - |
| `*.test.ts` | Tests. `helpers.test.ts` holds the fixture loader and the fake engines | `screen.test.ts` only |

## Packages

`tui` 0.5.3 (Vercel Labs, Apache-2.0) is the one runtime package. It depends on
`scriptc` 0.6.0, whose optional packages hold a native compiler of about 440 MB. The
app does not use it: the launcher installs with `--omit=optional`, and a development
install can do the same. `typescript` and `@types/node` are for the type check only.
Each version is exact, and `.npmrc` turns install scripts off.

There is no schema library: `schema.ts` is about 100 lines, and one more runtime
package would be one more package for each user to install on the first run.
