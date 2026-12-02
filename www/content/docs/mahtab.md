---
title: Mahtab web framework
order: 21
section: Tooling
---

[Mahtab](https://github.com/sina-salahshour/mahtab) is a backend framework
written in Mah on top of [`std:http`](/stdlib/http). Use decorated controllers
or register routes directly. Mahtab binds path, query, header, and JSON body
values, runs validation and middleware, and can generate an OpenAPI
document from the same route declarations.

## Run the demo

[Night Shelf](https://github.com/sina-salahshour/demo-mahtab) is a
server-rendered book catalog with a JSON API. Its browser forms and API
share the same in-memory catalog. The demo also shows how to publish a
response schema with public field names that differ from the internal
struct fields.

With a current `mah` on your path:

```sh
git clone https://github.com/sina-salahshour/demo-mahtab.git
cd demo-mahtab
mah install --frozen
mah run
```

Open [the catalog](http://127.0.0.1:3001/) or
[Swagger UI](http://127.0.0.1:3001/docs). The demo README also explains
how to embed the HTML templates and build the standalone executable.

Mahtab is installed as a [package](/docs/projects#packages), and the
demo's lock file pins the revision. See the [Mahtab repository](https://github.com/sina-salahshour/mahtab)
for the framework API and a smaller Notes API example.
