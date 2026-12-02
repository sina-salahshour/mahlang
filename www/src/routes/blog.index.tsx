import { createFileRoute } from "@tanstack/react-router";
import { CollectionIndex } from "~/components/mah/CollectionPage";
import { getSectionPosts } from "~/content/functions";
import { seo, siteUrlFrom } from "~/lib/seo";
import { z } from "zod";
export const Route = createFileRoute("/blog/")({
  ssr: true,
  validateSearch: z.object({ tag: z.string().optional().catch(undefined) }),
  loaderDeps: ({ search }) => search,
  loader: ({ deps }) => getSectionPosts({ data: { section: "blog", tag: deps.tag } }),
  head: ({ matches, match }) =>
    seo({
      siteUrl: siteUrlFrom(matches),
      title: match.search.tag ? `#${match.search.tag} · Blog` : "Blog",
      path: "/blog",
    }),
  component: () => <CollectionIndex section="blog" entries={Route.useLoaderData()} />,
});
