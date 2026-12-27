---
title: Modules & imports
order: 11
section: Language
---

```mah
# mathlib.mh
export fn square(n) { return n ** 2 }
export let answer = 42

fn helper() { return 1 }    # private: not visible to importers
export helper                # ...unless explicitly exported
```

```mah
import math from "mathlib"   # namespaced -- math.square(4), math.answer
# or
import "mathlib"             # flat -- square(4) directly in scope
```

- Only `export`ed names are visible to importers.
- Paths are relative to the importing file; the `.mh` extension is
  optional in the import path.
- Two flat imports that expose the same name in one scope are ambiguous.
  Use distinct namespace aliases to choose which module to access. A nested
  block can shadow an outer import.
- Each module initializes **once per program run**. Dependencies run before
  their importers, in import order. Two paths to the same module share state.
- Imports are live bindings. If the exporting module reassigns a value, both
  flat and namespaced imports see the change. Importers can mutate a shared
  object, but cannot reassign the binding. If you previously assigned to an
  imported name, move the assignment into an exported setter.
- Errors inside an imported file are reported with their real
  `file:line:column`, not the importing file's position.

## Import inside a block

Both import forms work inside functions and blocks. The names are available
from the import to the end of that block. Mah resolves the path at compile
time. If the module is only imported in blocks, its top-level code runs the
first time execution reaches an import. A skipped branch does not initialize
it. A later import reuses the instance or rethrows its initialization error.

```mah
fn magnitude(n) {
    import math from "std:math"
    math.abs(n)
}
print(magnitude(-4))
```

To break an initialization cycle, move the import into the function that
needs it and call that function after the values the other module reads are
ready. An earlier file-level import still initializes the module at startup.

## Types are module-scoped too

`struct`, `enum` and `trait` names behave like `fn` and `let` names: private
to their module unless exported. Two modules (or a module and your program)
can each declare their own `Request` without clashing.

```mah
# geometry.mh
export struct Point { x: Number, y: Number }
export enum Shape { Circle { r: Number }, Empty }
export trait Named { fn name(self) -> String }
```

```mah
# main.mh
import geo from "geometry"
struct Mine { a: Number }                         # your own names never clash
impl geo.Named for Mine { fn name(self) -> String { "mine" } }
let p: geo.Point = geo.Point { x: 1, y: 2 }       # annotation and literal
let s = geo.Shape.Circle { r: 2 }
match s {
    geo.Shape.Circle { r } => { print(r) }        # pattern
    _ => { }
}
print(geo.Point, p)                               # Point Point { x: 1, y: 2 }
```

With a flat import the bare name is in scope (`Point`). A type prints, and
shows in error messages, under the name it was declared with. The built-in
types and the prelude's (`Range`, `Iterator`, `Printable`, `Error`, ...) stay
global. A type a module doesn't export can't be named from outside: it gives
the same "not exported" error as a private function.

## How it works

The preprocessor resolves `import` and `export` directives and records the
dependencies of each module. The parser reads each module separately, so a
missing closing brace in one file cannot consume a brace in another. The
preprocessor tracks original file positions for diagnostics. `mah format`
treats these directives specially (see [Formatter](/docs/formatter)).

```mah
# main.mh
import "mathlib.mh"                  # bring exported names in directly
import m from "mathlib"              # or namespaced (the .mh is optional)
print(square(3), m.answer)
```

## The standard library

`import "std:math"` / `import math from "std:math"` import a module of the
standard library the same way. See [Standard library](/docs/standard-library).

## Packages

Packages from GitHub repositories, declared in `mah-project.toml` and
fetched by `mah install`, are imported the same two ways with the reserved
`pkg:` prefix: `import json5 from "pkg:json5"` for the package's library
file, `import "pkg:json5/src/extra.mh"` for any other file in it. See
[Projects](/docs/projects#packages).
