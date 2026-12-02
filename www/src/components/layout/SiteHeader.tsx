import { Link, useRouterState } from "@tanstack/react-router";
import { SearchIcon, SettingsIcon } from "../ui/icons";
import { usePaletteOpen, palette } from "~/lib/palette";
import { site } from "~/site.config";
import { ThemeToggle } from "./ThemeToggle";

const links = [
  ["/docs", "Docs"],
  ["/stdlib", "stdlib"],
  ["/blog", "Blog"],
  ["/changelog", "Changelog"],
] as const;

export function Logo({ className = "" }: { className?: string }) {
  return (
    <span aria-hidden="true" className={`font-mono font-bold text-accent ${className}`}>
      λ
    </span>
  );
}

export function SiteHeader() {
  const pathname = useRouterState({ select: (s) => s.location.pathname });
  usePaletteOpen();
  return (
    <header className="sticky top-0 z-40 border-b border-line bg-bg/90 backdrop-blur-xl">
      <div className="container-page flex min-h-[var(--header-h)] items-center gap-5">
        <Link
          to="/"
          className="flex shrink-0 items-center gap-2 font-serif text-lg font-medium text-fg"
        >
          <Logo />
          {site.title}
        </Link>
        <nav aria-label="Main" className="ml-auto hidden md:block">
          <ul className="flex items-center gap-1">
            {links.map(([to, label]) => {
              const active = pathname === to || pathname.startsWith(`${to}/`);
              return (
                <li key={to}>
                  <Link
                    to={to}
                    aria-current={active ? "page" : undefined}
                    className={`rounded-full px-3 py-2 text-sm transition-colors ${active ? "bg-sunken text-fg" : "text-muted hover:text-fg"}`}
                  >
                    {label}
                  </Link>
                </li>
              );
            })}
          </ul>
        </nav>
        <div className="flex items-center gap-1">
          <button
            type="button"
            onClick={() => palette.open()}
            aria-label="Search Mahlang content"
            className="inline-flex size-10 items-center justify-center rounded-full text-muted hover:bg-sunken hover:text-fg"
          >
            <SearchIcon size={17} />
          </button>
          <Link
            to="/settings"
            aria-label="Settings"
            className="inline-flex size-10 items-center justify-center rounded-full text-muted hover:bg-sunken hover:text-fg"
          >
            <SettingsIcon size={17} />
          </Link>
          <ThemeToggle />
        </div>
      </div>
      <nav aria-label="Sections" className="container-page pb-2 md:hidden">
        <ul className="flex gap-1 overflow-x-auto">
          {links.map(([to, label]) => (
            <li key={to}>
              <Link
                to={to}
                aria-current={pathname === to || pathname.startsWith(`${to}/`) ? "page" : undefined}
                className="inline-flex h-8 items-center rounded-full px-3 text-sm text-muted aria-[current=page]:bg-sunken aria-[current=page]:text-fg"
              >
                {label}
              </Link>
            </li>
          ))}
        </ul>
      </nav>
    </header>
  );
}
