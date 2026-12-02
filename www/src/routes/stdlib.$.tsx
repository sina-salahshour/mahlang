import { createFileRoute } from "@tanstack/react-router";
import { CollectionArticle } from "~/components/mah/CollectionPage";
import { getSectionPost, getSectionPosts } from "~/content/functions";
import { loadPost } from "~/content/modules";
import { seo, siteUrlFrom } from "~/lib/seo";
export const Route = createFileRoute("/stdlib/$")({
  ssr: true,
  loader: async ({ params }) => {
    const slug = params._splat ?? "";
    const [detail, all] = await Promise.all([
      getSectionPost({ data: { section: "std", slug } }),
      getSectionPosts({ data: { section: "std" } }),
    ]);
    await loadPost(detail.meta.slug);
    return { detail, all };
  },
  head: ({ matches, loaderData }) =>
    seo({
      siteUrl: siteUrlFrom(matches),
      title: loaderData?.detail.meta.title,
      description: loaderData?.detail.meta.description,
      path: `/stdlib/${loaderData?.detail.meta.slug.replace(/^std\//, "")}`,
    }),
  component: () => {
    const { detail, all } = Route.useLoaderData();
    return <CollectionArticle section="std" entry={detail.meta} all={all} />;
  },
});
