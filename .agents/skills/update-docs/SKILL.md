---
name: update-docs
description: Update Mahlang website documentation, standard-library pages, blog posts, or changelog entries when language or runtime behavior changes.
---

# Updating the Mahlang website

The website lives in `www/` and uses TanStack Start, React, MDX, and Nitro.
Its source content is in `www/content/`; build-time Markdown processing is
configured in `www/src/content/mdx/`. See `www/README.md` for the project
overview. Keep the website consistent with
`mah/project/templates/docs/mah-language.md`, which `mah init` copies into
new projects.

## Content locations

```text
www/content/docs/*.md    -> /docs/<slug>
www/content/std/*.md     -> /stdlib/<slug>
www/content/blog/*.md    -> /blog/<slug>
                           posts tagged `changelog` also appear at /changelog
```

`www/src/content/posts.server.ts` indexes these files at build time. Adding
a Markdown file is enough to add a content page; do not add a route or nav
entry unless the page changes the site structure.

## Updating a documentation page

1. Find the existing topic page in `www/content/docs/` and extend it when
   possible. Docs use frontmatter such as:

   ```yaml
   ---
   title: Async
   order: 10
   section: Language
   ---
   ```

   Match the file's existing section and ordering conventions.
2. Use fenced Mahlang examples with the `mah` language tag. Derive examples
   from working files in `examples/`, `mah/std/`, or the project template;
   do not invent syntax.
3. Run each new example through the compiler/runtime from the repository
   root, for example:

   ```sh
   python3 -m mah run /tmp/check.mh
   ```

   For standard-library behavior, check the equivalent on both reference
   runtimes where applicable.

## Updating the standard-library reference

Each page in `www/content/std/` covers a `std:<module>` module. Check the
exports in `mah/std/<module>.mh`; update the reference when an export is
added, removed, or changes. Keep examples short and runnable, and include
failure behavior when it is part of the public contract.

## Adding a blog post or changelog entry

Create a Markdown file in `www/content/blog/` with frontmatter matching
nearby posts. A changelog entry is a blog post with the `changelog` tag and
a quoted version:

```yaml
---
title: "vX.Y.Z: short summary"
date: 2026-10-01
description: "One sentence describing the release."
tags: [changelog]
version: "X.Y.Z"
---
```

For unreleased work, extend the existing upcoming changelog post if one is
present. Create a new versioned entry only when the project is preparing a
release. Follow existing posts' concise release-note style and verify any
Mahlang examples.

## Verify the website

Run checks from `www/` after editing content or the MDX pipeline:

```sh
vp check
vp test
vp build
```

Add or update MDX pipeline tests under `www/src/content/__tests__/` when a
change affects parsing, metadata, or rendering. Do not copy old instructions
for SvelteKit, mdsvex, or `www/src/lib/markdown/highlight-mah.ts`; this site
uses build-time MDX and Shiki in `www/src/content/mdx/`.

When a language feature changes, also update
`mah/project/templates/docs/mah-language.md` and the relevant compiler and
runtime tests. The website page alone is not the shipped language reference.
