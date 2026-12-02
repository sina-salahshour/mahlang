import { createFileRoute } from "@tanstack/react-router";
import { indexFor } from "../content/posts.server.ts";
import { resolveSiteUrl } from "../content/site-url.server.ts";
import { escapeXml } from "../lib/xml.ts";
export const Route = createFileRoute("/sitemap.xml")({
  server: {
    handlers: {
      GET: ({ request }) => {
        const origin = resolveSiteUrl(request);
        const notes = indexFor({ isAdmin: false }).all.filter(
          (m) => m.section && !m.noindex && !m.canonical,
        );
        const paths = [
          "/",
          "/docs",
          "/stdlib",
          "/blog",
          "/changelog",
          ...notes.map(
            (m) =>
              `/${m.section === "std" ? "stdlib" : m.section}/${m.slug.replace(new RegExp(`^${m.section}/`), "")}`,
          ),
        ];
        const body = paths
          .map((path) => `  <url><loc>${escapeXml(origin + path)}</loc></url>`)
          .join("\n");
        return new Response(
          `<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n${body}\n</urlset>`,
          {
            headers: {
              "Content-Type": "application/xml; charset=utf-8",
              "Cache-Control": "public, max-age=600, s-maxage=86400",
            },
          },
        );
      },
    },
  },
});
