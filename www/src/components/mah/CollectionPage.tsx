import { useState } from "react";
import type { PostMeta } from "~/content/types";
import { PostBody } from "~/components/post/PostBody";
import { MobileToc } from "~/components/post/Toc";
import { Close, ListIcon } from "~/components/ui/icons";
import { Overlay } from "~/components/ui/Overlay";
import { useActiveHeading } from "~/lib/hooks";

const config = {
  docs: {
    title: "Mahlang documentation",
    eyebrow: "THE LANGUAGE",
    intro: "Learn the language, tools, and runtime from first principles.",
  },
  std: {
    title: "Standard library",
    eyebrow: "REFERENCE",
    intro: "Modules and APIs included with Mah.",
  },
  blog: {
    title: "Mahlang blog",
    eyebrow: "WRITING",
    intro: "Engineering notes, announcements, and release history.",
  },
} as const;
type Section = keyof typeof config;
const sectionSlug = (section: Section, slug: string) =>
  slug.replace(new RegExp(`^${section}/`), "");
const hrefFor = (section: Section, slug: string) =>
  `/${section === "std" ? "stdlib" : section}/${sectionSlug(section, slug)}`;

export function CollectionIndex({
  section,
  entries,
  title,
  intro,
}: {
  section: Section;
  entries: PostMeta[];
  title?: string;
  intro?: string;
}) {
  const c = config[section];
  const groups: [string, PostMeta[]][] =
    section === "blog"
      ? [["", entries]]
      : [...new Set(entries.map((e) => e.sectionName || "Reference"))].map((name) => [
          name,
          entries.filter((e) => (e.sectionName || "Reference") === name),
        ]);
  return (
    <main id="main" className="container-page py-10 sm:py-16">
      <header className="max-w-3xl">
        <p className="text-xs font-semibold tracking-[.16em] text-accent uppercase">{c.eyebrow}</p>
        <h1 className="mt-3 font-serif text-4xl tracking-tight sm:text-5xl">{title ?? c.title}</h1>
        <p className="mt-4 max-w-2xl text-lg leading-8 text-muted">{intro ?? c.intro}</p>
      </header>
      <div className="mt-12 grid gap-12 lg:grid-cols-[minmax(0,1fr)_16rem]">
        <div className="space-y-12">
          {groups.map(([name, list]) => (
            <section key={name}>
              <h2 className="border-b border-line pb-3 font-serif text-2xl">
                {name || "Articles"}
              </h2>
              <ul className="mt-2 divide-y divide-line">
                {list.map((entry) => (
                  <li key={entry.slug}>
                    <a href={hrefFor(section, entry.slug)} className="group block py-5">
                      <div className="flex items-baseline justify-between gap-4">
                        <h3 className="font-medium text-fg group-hover:text-accent">
                          {entry.title}
                        </h3>
                        {entry.sectionOrder != null && (
                          <span className="font-mono text-xs text-subtle">
                            {entry.sectionOrder}
                          </span>
                        )}
                      </div>
                      <p className="mt-2 max-w-2xl text-sm leading-6 text-muted">
                        {entry.summary ?? entry.description}
                      </p>
                    </a>
                  </li>
                ))}
              </ul>
            </section>
          ))}
        </div>
        <aside className="hidden lg:block">
          <div className="sticky top-24 rounded-2xl border border-line bg-surface p-5">
            <p className="text-xs font-semibold tracking-wider text-subtle uppercase">Explore</p>
            <p className="mt-3 text-sm leading-6 text-muted">
              Browse by topic, or use search to find a keyword across the language guides and
              library reference.
            </p>
            <div className="mt-5 flex flex-wrap gap-2">
              {(
                [
                  ["/docs", "Docs"],
                  ["/stdlib", "stdlib"],
                  ["/blog", "Blog"],
                  ["/changelog", "Changelog"],
                ] as const
              )
                .filter(([to]) => to !== (section === "std" ? "/stdlib" : `/${section}`))
                .map(([to, label]) => (
                  <a
                    key={to}
                    href={to}
                    className="rounded-full border border-line px-3 py-1.5 text-xs text-muted hover:border-accent hover:text-fg"
                  >
                    {label}
                  </a>
                ))}
            </div>
          </div>
        </aside>
      </div>
    </main>
  );
}

export function CollectionArticle({
  section,
  entry,
  all,
}: {
  section: Section;
  entry: PostMeta;
  all: PostMeta[];
}) {
  const slug = sectionSlug(section, entry.slug);
  const isChangelog = section === "blog" && entry.tags.includes("changelog");
  const nav =
    section === "blog"
      ? all.filter((post) => post.tags.includes("changelog") === isChangelog)
      : all.filter((e) => e.sectionName === entry.sectionName);
  const navTitle =
    section === "blog"
      ? isChangelog
        ? "More changelog posts"
        : "More from the blog"
      : (entry.sectionName ?? "Reference");
  const navLabel =
    section === "blog"
      ? isChangelog
        ? "Changelog navigation"
        : "Blog navigation"
      : `${config[section].title} navigation`;
  const headings = entry.headings.filter((h) => h.depth <= 3);
  const activeHeading = useActiveHeading(headings.map((heading) => heading.id));
  const [navOpen, setNavOpen] = useState(false);
  return (
    <main
      id="main"
      className={`container-page py-8 sm:py-12 ${section === "blog" ? "max-w-[48rem] xl:max-w-[83rem]" : ""}`}
    >
      <div className="mb-8 text-sm text-muted">
        <a href={section === "std" ? "/stdlib" : `/${section}`} className="hover:text-fg">
          {config[section].title}
        </a>
        <span className="mx-2">/</span>
        <span>{entry.sectionName ?? "Reference"}</span>
      </div>
      {section === "blog" ? (
        <div className="mb-8 xl:hidden">
          <button
            type="button"
            onClick={() => setNavOpen(true)}
            aria-haspopup="dialog"
            aria-expanded={navOpen}
            className="inline-flex h-10 items-center gap-2 rounded-xl border border-line bg-surface px-3 text-sm font-medium text-muted hover:border-accent hover:text-fg"
          >
            <ListIcon size={16} />
            {isChangelog ? "Browse changelog" : "Browse blog"}
          </button>
          <Overlay
            open={navOpen}
            onClose={() => setNavOpen(false)}
            label={navTitle}
            className="flex items-start justify-center p-4 pt-[calc(var(--header-h)+0.75rem)]"
          >
            <section className="pointer-events-auto flex max-h-[calc(100dvh-var(--header-h)-1.5rem)] w-full max-w-xl flex-col overflow-hidden rounded-2xl border border-line bg-surface shadow-[var(--shadow-lg)]">
              <header className="flex shrink-0 items-center justify-between border-b border-line px-4 py-3">
                <h2 className="font-medium">{navTitle}</h2>
                <button
                  type="button"
                  onClick={() => setNavOpen(false)}
                  aria-label="Close navigation"
                  className="inline-flex size-9 items-center justify-center rounded-full text-muted hover:bg-sunken hover:text-fg"
                >
                  <Close size={18} />
                </button>
              </header>
              <nav aria-label={navLabel} className="scrollbar-thin overflow-y-auto p-2">
                <ul className="space-y-1">
                  {nav.map((item) => (
                    <li key={item.slug}>
                      <a
                        href={hrefFor(section, item.slug)}
                        aria-current={item.slug === entry.slug ? "page" : undefined}
                        className="block rounded-lg px-3 py-2 text-sm text-muted hover:bg-sunken hover:text-fg aria-[current=page]:bg-accent-soft aria-[current=page]:font-medium aria-[current=page]:text-fg"
                      >
                        {item.title}
                      </a>
                    </li>
                  ))}
                </ul>
              </nav>
            </section>
          </Overlay>
        </div>
      ) : (
        <nav
          aria-label={`${config[section].title} pages`}
          className="mb-8 flex gap-2 overflow-x-auto pb-2 xl:hidden"
        >
          {nav.map((item) => (
            <a
              key={item.slug}
              href={hrefFor(section, item.slug)}
              aria-current={item.slug === entry.slug ? "page" : undefined}
              className="shrink-0 rounded-full border border-line px-3 py-2 text-sm text-muted aria-[current=page]:border-accent aria-[current=page]:bg-accent-soft aria-[current=page]:text-fg"
            >
              {item.title}
            </a>
          ))}
        </nav>
      )}
      <div
        className={`grid gap-10 ${
          section === "blog"
            ? "xl:grid-cols-[minmax(0,1fr)_44rem_minmax(0,1fr)]"
            : "xl:grid-cols-[15rem_minmax(0,68ch)_13rem] xl:justify-between"
        }`}
      >
        <aside className="hidden xl:block">
          <nav
            aria-label={navLabel}
            className="sticky top-24 max-h-[calc(100vh-7rem)] overflow-y-auto pr-3"
          >
            <p className="mb-3 text-xs font-semibold tracking-wider text-subtle uppercase">
              {navTitle}
            </p>
            <ul className="space-y-1">
              {nav.map((item) => (
                <li key={item.slug}>
                  <a
                    href={hrefFor(section, item.slug)}
                    aria-current={item.slug === entry.slug ? "page" : undefined}
                    className="block rounded-md px-2 py-1.5 text-sm text-muted hover:bg-sunken hover:text-fg aria-[current=page]:bg-sunken aria-[current=page]:font-medium aria-[current=page]:text-fg"
                  >
                    {item.title}
                  </a>
                </li>
              ))}
            </ul>
          </nav>
        </aside>
        <article className="min-w-0">
          <header className="mb-8 border-b border-line pb-7">
            <p className="text-xs font-semibold tracking-[.14em] text-accent uppercase">
              {entry.sectionName ?? config[section].eyebrow}
            </p>
            <h1
              className={`mt-3 font-serif text-4xl leading-tight tracking-tight sm:text-[2.75rem] ${section === "blog" ? "text-balance" : ""}`}
            >
              {entry.title}
            </h1>
            {entry.summary && <p className="mt-4 text-lg leading-8 text-muted">{entry.summary}</p>}
          </header>
          <PostBody slug={`${section}/${slug}`} />
        </article>
        <aside className="hidden xl:block">
          <nav aria-label="On this page" className="sticky top-24">
            <p className="mb-3 text-xs font-semibold tracking-wider text-subtle uppercase">
              On this page
            </p>
            <div className="scrollbar-thin max-h-[calc(100dvh-var(--header-h)-8rem)] overflow-y-auto overscroll-contain pr-1">
              <ul className="relative space-y-1 border-l border-line">
                {headings.map((h) => (
                  <li key={h.id} className="relative">
                    {h.id === activeHeading && (
                      <span
                        aria-hidden="true"
                        className="absolute inset-y-1 -left-px w-0.5 rounded-full bg-accent"
                      />
                    )}
                    <a
                      href={`#${h.id}`}
                      aria-current={h.id === activeHeading ? "location" : undefined}
                      className={`block rounded-r-md py-1 text-sm leading-5 transition-colors ${h.depth === 2 ? "pl-3" : "pl-6"} ${h.id === activeHeading ? "font-medium text-fg" : "text-muted hover:text-fg"}`}
                    >
                      {h.text}
                    </a>
                  </li>
                ))}
              </ul>
            </div>
          </nav>
        </aside>
      </div>
      <MobileToc headings={headings} className="xl:hidden" />
    </main>
  );
}
