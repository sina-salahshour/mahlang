import { createFileRoute } from "@tanstack/react-router";
import { indexFor } from "../content/posts.server.ts";
import { resolveSiteUrl } from "../content/site-url.server.ts";
import { escapeXml } from "../lib/xml.ts";
import { site } from "../site.config.ts";
export const Route = createFileRoute("/blog/rss.xml")({
  server: {
    handlers: {
      GET: ({ request }) => {
        const origin = resolveSiteUrl(request);
        const posts = indexFor({ isAdmin: false })
          .all.filter((m) => m.section === "blog" && !m.noindex && !m.canonical)
          .slice(0, 30);
        const items = posts
          .map((p) => {
            const url = `${origin}/blog/${p.slug.replace(/^blog\//, "")}`;
            return `<item><title>${escapeXml(p.title)}</title><link>${escapeXml(url)}</link><guid>${escapeXml(url)}</guid><pubDate>${new Date(p.date).toUTCString()}</pubDate><description>${escapeXml(p.description)}</description></item>`;
          })
          .join("\n");
        return new Response(
          `<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel><title>${escapeXml(site.title)} blog</title><link>${origin}/blog</link><description>${escapeXml(site.description)}</description>${items}</channel></rss>`,
          {
            headers: {
              "Content-Type": "application/rss+xml; charset=utf-8",
              "Cache-Control": "public, max-age=600, s-maxage=86400",
            },
          },
        );
      },
    },
  },
});
