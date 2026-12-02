import { createFileRoute } from "@tanstack/react-router";
import { CollectionIndex } from "~/components/mah/CollectionPage";
import { getSectionPosts } from "~/content/functions";
import { seo, siteUrlFrom } from "~/lib/seo";
export const Route = createFileRoute("/docs/")({
  ssr: true,
  loader: () => getSectionPosts({ data: { section: "docs" } }),
  head: ({ matches }) =>
    seo({ siteUrl: siteUrlFrom(matches), title: "Documentation", path: "/docs" }),
  component: () => <CollectionIndex section="docs" entries={Route.useLoaderData()} />,
});
