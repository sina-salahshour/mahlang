import { createFileRoute, redirect } from "@tanstack/react-router";
export const Route = createFileRoute("/std/$")({
  beforeLoad: ({ params }) => {
    throw redirect({ href: `/stdlib/${params._splat ?? ""}`, statusCode: 301 });
  },
});
