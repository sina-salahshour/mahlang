import { Link } from "@tanstack/react-router";
import { site } from "~/site.config";

export function SiteFooter() {
  return (
    <footer className="mt-24 border-t border-line">
      <div className="container-page flex flex-col gap-5 py-8 text-sm text-muted sm:flex-row sm:items-center sm:justify-between">
        <p>
          <span className="font-serif text-fg">{site.title}</span>
          <span className="mx-2">·</span>Documentation and notes for the Mah programming language.
        </p>
        <nav aria-label="Footer">
          <ul className="flex flex-wrap gap-x-5 gap-y-2">
            {[
              ["/docs", "Docs"],
              ["/stdlib", "stdlib"],
              ["/blog", "Blog"],
              ["/changelog", "Changelog"],
            ].map(([to, label]) => (
              <li key={to}>
                <Link to={to} className="link-draw hover:text-fg">
                  {label}
                </Link>
              </li>
            ))}
            <li>
              <a href="/blog/rss.xml" className="link-draw hover:text-fg">
                RSS
              </a>
            </li>
          </ul>
        </nav>
      </div>
    </footer>
  );
}
