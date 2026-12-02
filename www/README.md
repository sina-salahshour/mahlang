# Mahlang website

The public Mahlang website, rendered with the TanStack Start and React runner adapted from Obsidian Garden. Mahlang documentation, standard library reference, blog posts, and changelogs are stored as Markdown under `content/`.

Live site: <https://mahlang.drhexe.ir>.

## Development

```sh
pnpm install
pnpm dev
```

## Build

```sh
pnpm check
pnpm test
pnpm build
```

The site uses build-time MDX compilation and deploys through Nitro. Public routes are `/docs`, `/stdlib`, `/blog`, and `/changelog`.
