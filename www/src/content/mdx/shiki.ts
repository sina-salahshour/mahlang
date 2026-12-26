// Shiki: dual themes through CSS variables (`--shiki-light` / `--shiki-dark`, defaultColor: false),
// `data-language` on every highlighted <pre>. Mermaid figures carry no language class, so Shiki skips them.
import type { RehypeShikiOptions } from "@shikijs/rehype";
import type { LanguageRegistration } from "shiki";
import type { Element, Root } from "hast";
import { visit } from "unist-util-visit";

export const mahLanguage: LanguageRegistration = {
  name: "mah",
  displayName: "Mahlang",
  scopeName: "source.mah",
  aliases: ["mahlang", "mh"],
  patterns: [
    { include: "#comments" },
    { include: "#strings" },
    { include: "#numbers" },
    { include: "#declarations" },
    { include: "#keywords" },
    { include: "#constants" },
    { include: "#types" },
    { include: "#functions" },
    { include: "#operators" },
    { include: "#punctuation" },
  ],
  repository: {
    comments: { name: "comment.line.number-sign.mah", match: "#[^\\n]*" },
    strings: {
      name: "string.quoted.double.mah",
      begin: '"',
      end: '"',
      patterns: [{ name: "constant.character.escape.mah", match: "\\\\." }],
    },
    numbers: { name: "constant.numeric.mah", match: "\\b\\d+(?:\\.\\d+)?\\b" },
    declarations: {
      patterns: [
        {
          name: "meta.function.mah",
          match: "\\bfn\\s+([A-Za-z_$][\\w$]*)",
          captures: { "1": { name: "entity.name.function.mah" } },
        },
        {
          name: "meta.type.mah",
          match: "\\b(?:struct|enum|trait)\\s+([A-Za-z_$][\\w$]*)",
          captures: { "1": { name: "entity.name.type.mah" } },
        },
      ],
    },
    keywords: {
      patterns: [
        {
          name: "keyword.control.mah",
          match:
            "\\b(?:let|print|if|elif|else|while|for|in|break|continue|return|defer|detach|sleep_async|fn|struct|enum|trait|impl|match|try|throw|some|import|export|from|as)\\b",
        },
        { name: "keyword.control.mah", match: "(?<![\\w$])(?:atomic|catch)(?=\\s*\\{)" },
        { name: "keyword.control.mah", match: "(?<![\\w$])throws(?=\\s+(?:never\\b|[A-Z]))" },
        {
          match: "(?:^|(?<=[{;]))[ \\t]*(retry)\\b(?=[ \\t]*(?:;|\\}|#|$))",
          captures: { "1": { name: "keyword.control.mah" } },
        },
      ],
    },
    constants: {
      name: "constant.language.mah",
      match: "\\b(?:true|false|none)\\b",
    },
    types: {
      name: "support.type.mah",
      match: "\\b(?:Number|String|Bool|Vector|Map|Function|Promise|Bytes|Type)\\b",
    },
    functions: {
      patterns: [
        { name: "entity.name.function.mah", match: "\\b[A-Za-z_$][\\w$]*(?=\\s*\\()" },
        { name: "entity.name.type.mah", match: "\\b[A-Z][A-Za-z0-9_$]*\\b" },
      ],
    },
    operators: {
      name: "keyword.operator.mah",
      match: "(?:\\.\\.=|\\.\\.|==|!=|<=|>=|//|\\*\\*|&&|\\|\\||[+*/%<>=!&|\\-])",
    },
    punctuation: {
      name: "punctuation.mah",
      match: "(?:@|\\(|\\)|\\[|\\]|\\{|\\}|\\.|,|:|;|\\?)",
    },
  },
};

export const shikiOptions: RehypeShikiOptions = {
  themes: { light: "github-light", dark: "github-dark-dimmed" },
  defaultColor: false,
  langs: [
    mahLanguage,
    "js",
    "jsx",
    "ts",
    "tsx",
    "json",
    "jsonc",
    "bash",
    "shell",
    "css",
    "html",
    "diff",
    "md",
    "yaml",
  ],
  lazy: true,
  fallbackLanguage: "text",
  // no blanket tabindex="0": CodeBlock makes a <pre> focusable only when it actually scrolls
  tabindex: false,
  transformers: [
    {
      name: "data-language",
      pre(node) {
        node.properties["data-language"] = this.options.lang;
      },
    },
  ],
};

/** Plain ``` blocks (no language) become `text` so every code block gets the same Shiki shape. */
export function rehypeCodeDefaults() {
  return (tree: Root) => {
    visit(tree, "element", (node: Element, _index, parent) => {
      if (node.tagName !== "pre") return;
      if (parent && parent.type === "element" && parent.tagName === "figure") return; // mermaid
      const code = node.children[0];
      if (!code || code.type !== "element" || code.tagName !== "code") return;
      const cls = code.properties.className;
      const list = Array.isArray(cls) ? cls : [];
      if (!list.some((c) => String(c).startsWith("language-")))
        code.properties.className = [...list, "language-text"];
    });
  };
}
