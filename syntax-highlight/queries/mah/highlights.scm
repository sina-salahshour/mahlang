; Keywords
;
; Most keywords are anonymous tokens embedded in a multi-element rule
; (e.g. `while_stmt: seq("while", ...)`) and are queried as string
; literals below. A few (`continue`, `none`, `_`, `true`,
; `false`) are each a rule whose ENTIRE body is a single bare string --
; tree-sitter doesn't expose a separate anonymous token for those (the
; named node itself IS the leaf), so they must be queried by node type
; instead; referencing them as string literals is a query compile error.
"let" @keyword
"struct" @keyword
"enum" @keyword
"trait" @keyword
"impl" @keyword
"for" @keyword
"return" @keyword
"while" @keyword
"in" @keyword
"break" @keyword
"fn" @keyword
"if" @keyword
"elif" @keyword
"else" @keyword
"match" @keyword
"some" @keyword
"import" @keyword
"export" @keyword
"from" @keyword
"defer" @keyword
"detach" @keyword
"atomic" @keyword
"throw" @keyword
"try" @keyword
"catch" @keyword
"throws" @keyword
"never" @keyword
"extern" @keyword
(continue_stmt) @keyword
(none_expr) @keyword
(none_pattern) @keyword

; Booleans
(true) @boolean
(false) @boolean

; Built-in functions
"print" @function.builtin
"sleep_async" @function.builtin
; M27: `sin`/`cos` are ordinary names now (so `std:math` can export them);
; a bare call to one is the built-in. M33: so is `input`.
(call_expr
  function: (identifier) @function.builtin
  (#any-of? @function.builtin "sin" "cos" "input"))

; M10 (async): `.await` is not its own grammar rule (an ordinary
; `field_access` with field name "await" covers it structurally -- see
; grammar.js's `detach_expr` comment) so it can't be targeted by node type
; the way `none`/`_`/`true`/`false` are above; a query anchored on the
; literal field text isn't straightforward without a grammar change, so
; `.await` is left highlighted the same as any other field access rather
; than forcing one just for coloring.

; Operators
"+" @operator
"-" @operator
"*" @operator
"/" @operator
"//" @operator
"%" @operator
"**" @operator
"==" @operator
"!=" @operator
"!" @operator
"=>" @operator
"<" @operator
">" @operator
"<=" @operator
">=" @operator
"&" @operator
"|" @operator
"&&" @operator
"||" @operator
"=" @operator
".." @operator
"..=" @operator
; M41a: spread arguments, `f(...xs, **m)`
"..." @operator

; Punctuation
;
; `;` (a statement separator, purely optional/no-op in Mah -- see
; compiler/parser.py's `_parse_block_items`) is declared as an `extras`
; token, not a grammar-rule token, so it produces no node the tree
; exposes at all and can't be queried/highlighted distinctly.
"." @punctuation.delimiter
":" @punctuation.delimiter
"," @punctuation.delimiter
"{" @punctuation.bracket
"}" @punctuation.bracket
"(" @punctuation.bracket
")" @punctuation.bracket
"[" @punctuation.bracket
"]" @punctuation.bracket

; Wildcard pattern
(wildcard_pattern) @variable.builtin

; Identifiers and literals -- the generic fallback. Deliberately listed
; BEFORE the more specific overrides below: per tree-sitter highlight
; query convention, when two patterns match the same node, the one that
; appears LATER in the file wins, so the specific captures (type,
; property, function) that follow correctly take precedence over this
; catch-all for the same identifier.
(identifier) @variable
(number) @number
(string) @string
(comment) @comment
; M41a: `##` comments are doc comments (docs/REFLECTION.md); listed after the
; generic capture above, so they win.
((comment) @comment.documentation
  (#match? @comment.documentation "^##"))

; M41b: decorators, `@get("/x")` / `@lib.route` (docs/REFLECTION.md). The whole
; node first (so the strings/numbers/names inside its arguments, captured
; above and below, keep their own colors), then its `@` and name path, which
; the generic `(identifier) @variable` would otherwise win.
(decorator) @attribute
(decorator "@" @attribute)
(decorator name: (identifier) @attribute)
(decorator member: (identifier) @attribute)

; Type names -- struct/enum/trait declarations and any reference to a
; struct/enum/trait/impl-target type name in a literal, pattern, or impl
; header.
(struct_decl name: (identifier) @type)
(enum_decl name: (identifier) @type)
(trait_decl name: (identifier) @type)
(struct_literal type: (identifier) @type)
(enum_literal type: (identifier) @type)
(struct_pattern type: (identifier) @type)
(enum_pattern type: (identifier) @type)
(enum_variant name: (identifier) @type)

; `impl Rect { ... }` -- `name` is the target type.
; `impl Shape for Rect { ... }` -- `name` is the trait, `target` the type.
; Both are ordinary type references, same as `struct_decl name` above.
(impl_decl name: (identifier) @type)
(impl_decl target: (identifier) @type)

; M21: type annotations and generic parameter lists.
(named_type name: (identifier) @type)
(type_parameter name: (identifier) @type)
(field_decl name: (identifier) @property)
"->" @operator

; Enum/struct member (variant/field) names.
;
; `_field_init`/`_pattern_field` are hidden rules (leading `_`), so their
; own `name`/`value` fields are hoisted directly onto the enclosing
; struct_literal/struct_pattern/enum_literal/enum_pattern node rather than
; appearing on a node of their own -- query them there.
(enum_literal variant: (identifier) @property)
(enum_pattern variant: (identifier) @property)
(field_access field: (identifier) @property)
(struct_literal name: (identifier) @property)
(enum_literal name: (identifier) @property)
(struct_pattern name: (identifier) @property)
(enum_pattern name: (identifier) @property)

; Keyword arguments at call sites: `name: value` (`area(w: 2, h: 5)`,
; `r.scaled(k: 3, add: 1)`, `print("a", sep: ", ")`,
; `detach slow(ms: 1, v: 7)`). Named like a parameter, not a property --
; it's naming a callee's formal parameter from the caller's side, the
; mirror image of `param`'s own `name` field below.
(keyword_argument name: (identifier) @variable.parameter)

; Declared parameter names (`fn area(w, h = 1, scale = 1) { ... }`) -- every
; `param`, whether or not it carries a default value, so a defaulted
; parameter's name highlights identically to an ordinary one (the `default`
; field, when present, is an ordinary `$.expr` and highlights generically
; through the rules already above/below, same as any other expression).
(param name: (identifier) @variable.parameter)

; Function names -- declarations and call sites.
(fn_stmt name: (identifier) @function)
(fn_expr name: (identifier) @function)
(call_expr function: (identifier) @function)

; Method definitions -- trait items (both the required, signature-only form
; and the default form with a body) and impl items (body always present).
(trait_item name: (identifier) @function.method)
(impl_item name: (identifier) @function.method)

; Method call sites: `obj.name(...)`, chainable (`a.b().c()`), including on
; literals (`5.to_string()`, `"ab".double()`, `none.to_string()`).
(call_expr function: (field_access field: (identifier) @function.method.call))

; `self`/`Self` are ordinary identifiers syntactically (see grammar.js --
; `self` is just another parameter/identifier, `Self` just another type
; identifier), so they're special-cased here by literal text rather than by
; a dedicated grammar rule, the same way the TextMate grammar does it.
; Placed at the end of the file so they win over every more-generic capture
; above (@variable, @type, @property, ...) per tree-sitter's
; last-pattern-wins convention.
((identifier) @variable.builtin
  (#eq? @variable.builtin "self"))

((identifier) @type.builtin
  (#eq? @type.builtin "Self"))

; Built-in type names / built-in trait name, at minimum where they appear
; in impl headers (`impl Number { ... }`, `impl Printable for Rect { ... }`)
; -- also matched generically by text wherever else they appear.
((identifier) @type.builtin
  (#any-of? @type.builtin
    "Number" "String" "Bool" "Function" "Option" "Promise" "Vector" "Map" "Bytes" "Type" "RuntimeError"
    "Printable" "Index" "IndexAssign" "Unknown" "Never" "None"))

; M28: the contextual `test` of a test block -- last, so it wins over the
; generic identifier captures above.
(test_block keyword: (identifier) @keyword)

; M45: the contextual `retry` (it ends this run of an `atomic { }` block and
; waits for a shared cell it read to change). It is an identifier in the
; grammar, so only statement position is colored -- alone as a statement,
; including a block's last statement (`if c { retry }`; a `match` arm body is
; always a block, so `none => { retry }` is covered too). `retry` as an
; argument, list item or field value is not colored. Last, so it wins over the
; generic identifier captures above.
((expr_stmt (expr (identifier) @keyword)) (#eq? @keyword "retry"))
