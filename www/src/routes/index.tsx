import { Link, createFileRoute } from "@tanstack/react-router";
import { getSectionPosts } from "~/content/functions";
import { seo, siteUrlFrom } from "~/lib/seo";

export const Route = createFileRoute("/")({
  ssr: true,
  loader: async () => ({
    docs: await getSectionPosts({ data: { section: "docs" } }),
    std: await getSectionPosts({ data: { section: "std" } }),
    blog: await getSectionPosts({ data: { section: "blog" } }),
  }),
  head: ({ matches }) => seo({ siteUrl: siteUrlFrom(matches), path: "/" }),
  component: Home,
});

function Home() {
  const { docs, std, blog } = Route.useLoaderData();
  return (
    <main id="main" className="container-page pb-16">
      <section className="relative overflow-hidden border-b border-line py-16 sm:py-24">
        <div
          aria-hidden="true"
          className="pointer-events-none absolute -top-32 right-0 size-96 rounded-full bg-accent/10 blur-3xl"
        />
        <p className="text-xs font-semibold tracking-[.18em] text-accent uppercase">
          A language for building
        </p>
        <h1 className="mt-5 max-w-4xl font-serif text-5xl leading-[1.05] tracking-tight sm:text-7xl">
          Mahlang<span className="text-accent">.</span>
        </h1>
        <p className="mt-6 max-w-2xl text-lg leading-8 text-muted">
          A small, expressive programming language with a hand-written compiler, portable bytecode,
          LLVM runtime, and batteries included.
        </p>
        <div className="mt-8 flex flex-wrap gap-3">
          <a
            href="/docs/getting-started"
            className="rounded-full bg-fg px-5 py-3 text-sm font-medium text-bg hover:opacity-85"
          >
            Get started
          </a>
          <Link
            to="/stdlib"
            className="rounded-full border border-line px-5 py-3 text-sm font-medium hover:border-accent"
          >
            Explore stdlib
          </Link>
        </div>
      </section>
      <section className="grid gap-8 py-12 md:grid-cols-3">
        {[
          [
            "Documentation",
            "/docs",
            `${docs.length} guides`,
            "Syntax, types, tooling, runtimes, and project setup.",
          ],
          [
            "Standard library",
            "/stdlib",
            `${std.length} modules`,
            "Reference for the modules that ship with Mah.",
          ],
          [
            "Blog & changelog",
            "/blog",
            `${blog.length} articles`,
            "Release notes and updates from the language project.",
          ],
        ].map(([title, href, count, text]) => (
          <Link
            key={href}
            to={href}
            className="group rounded-2xl border border-line bg-surface p-6 transition-colors hover:border-accent"
          >
            <p className="text-xs font-semibold tracking-wider text-accent uppercase">{count}</p>
            <h2 className="mt-3 font-serif text-2xl group-hover:text-accent">{title}</h2>
            <p className="mt-3 text-sm leading-6 text-muted">{text}</p>
          </Link>
        ))}
      </section>
      <section className="border-t border-line pt-10">
        <div className="flex items-baseline justify-between">
          <div>
            <p className="text-xs font-semibold tracking-wider text-accent uppercase">Start here</p>
            <h2 className="mt-2 font-serif text-3xl">Documentation</h2>
          </div>
          <Link to="/docs" className="text-sm text-muted hover:text-fg">
            All docs →
          </Link>
        </div>
        <ul className="mt-5 grid gap-3 md:grid-cols-2">
          {docs.slice(0, 6).map((entry) => (
            <li key={entry.slug}>
              <a
                href={`/docs/${entry.slug.replace(/^docs\//, "")}`}
                className="block h-full min-h-28 rounded-xl border border-line bg-surface p-4 hover:border-accent"
              >
                <h3 className="font-medium">{entry.title}</h3>
                <p className="mt-1 text-sm leading-6 text-muted">
                  {entry.summary ?? entry.description}
                </p>
              </a>
            </li>
          ))}
        </ul>
      </section>
    </main>
  );
}
