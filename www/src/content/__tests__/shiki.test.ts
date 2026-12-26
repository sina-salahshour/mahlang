import { bundledThemes, createOnigurumaEngine } from "shiki";
import { createHighlighterCore } from "shiki/core";
import wasm from "shiki/wasm";
import { expect, test } from "vite-plus/test";
import { mahLanguage } from "../mdx/shiki";

test("Mah scopes contextual keywords, identifiers, strings and comments", async () => {
  const theme = "github-light";
  const highlighter = await createHighlighterCore({
    langs: [mahLanguage],
    themes: [bundledThemes[theme]],
    engine: createOnigurumaEngine(wasm),
  });
  try {
    const source = [
      "atomic { retry }",
      "lock shared retrying",
      "let atomic = retry",
      '"atomic retry"',
      "# atomic retry",
      "fn f() throws Error { try {} catch {} }",
      "a && b || c & d | e",
    ];
    const { tokens } = highlighter.codeToTokens(source.join("\n"), {
      lang: "mah",
      theme,
      includeExplanation: "scopeName",
    });
    const textWithScope = (line: number, scope: string) =>
      tokens[line]
        .flatMap((token) => token.explanation ?? [])
        .filter((part) => part.scopes.some((entry) => entry.scopeName === scope))
        .map((part) => part.content)
        .join(" ");

    const keyword = "keyword.control.mah";
    expect(textWithScope(0, keyword)).toBe("atomic retry");
    expect(textWithScope(1, keyword)).toBe("");
    expect(textWithScope(2, keyword)).toBe("let");
    expect(textWithScope(3, keyword)).toBe("");
    expect(textWithScope(4, keyword)).toBe("");
    expect(textWithScope(3, "string.quoted.double.mah")).toContain("atomic retry");
    expect(textWithScope(4, "comment.line.number-sign.mah")).toBe(source[4]);
    expect(textWithScope(5, keyword)).toBe("throws try catch");
    expect(textWithScope(6, "keyword.operator.mah")).toBe("&& || & |");
  } finally {
    highlighter.dispose();
  }
});
