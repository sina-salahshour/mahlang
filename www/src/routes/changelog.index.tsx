import { createFileRoute } from "@tanstack/react-router";
import { CollectionIndex } from "~/components/mah/CollectionPage";
import { getSectionPosts } from "~/content/functions";
import { seo, siteUrlFrom } from "~/lib/seo";
export const Route = createFileRoute("/changelog/")({
  ssr: true,
  loader: async () =>
    (await getSectionPosts({ data: { section: "blog" } })).filter((post) =>
      post.tags.includes("changelog"),
    ),
  head: ({ matches }) =>
    seo({
      siteUrl: siteUrlFrom(matches),
      title: "Changelog",
      description: "Mahlang release notes and version history.",
      path: "/changelog",
    }),
  component: () => (
    <CollectionIndex
      section="blog"
      entries={Route.useLoaderData()}
      title="Changelog"
      intro="Mahlang releases, milestones, and runtime updates."
    />
  ),
});
