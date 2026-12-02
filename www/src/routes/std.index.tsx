import { createFileRoute, redirect } from "@tanstack/react-router";
export const Route = createFileRoute("/std/")({
  beforeLoad: () => {
    throw redirect({ href: "/stdlib", statusCode: 301 });
  },
});
