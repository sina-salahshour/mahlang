import { createFileRoute } from "@tanstack/react-router";
import { CollectionIndex } from "~/components/mah/CollectionPage";
import { getSectionPosts } from "~/content/functions";
import { seo, siteUrlFrom } from "~/lib/seo";
export const Route = createFileRoute("/stdlib/")({
  ssr: true,
  loader: () => getSectionPosts({ data: { section: "std" } }),
  head: ({ matches }) =>
    seo({ siteUrl: siteUrlFrom(matches), title: "Standard library", path: "/stdlib" }),
  component: () => <CollectionIndex section="std" entries={Route.useLoaderData()} />,
});
