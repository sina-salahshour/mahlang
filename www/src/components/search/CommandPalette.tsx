import { useNavigate } from "@tanstack/react-router";
import { AnimatePresence, motion } from "motion/react";
import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import type { SearchHit } from "~/content/types";
import { cn } from "~/lib/cn";
import { findRanges } from "~/lib/highlight";
import { useDebounced, useMediaQuery } from "~/lib/hooks";
import { fade, pop, spring } from "~/lib/motion";
import { palette, usePaletteOpen } from "~/lib/palette";
import { revealOption } from "~/lib/scroll-option";
import { clearPalettePreview, previewColorPalette, setColorPalette, useTheme } from "~/lib/theme";
import { site } from "~/site.config";
import { PrivateBadge } from "../ui/Badge";
import { Kbd } from "../ui/Badge";
import { CornerEnter, FileText, Layers, SearchIcon } from "../ui/icons";
import { Overlay } from "../ui/Overlay";
import { Highlight } from "./Highlight";

export type SearchFn = (q: string) => Promise<SearchHit[]>;

type Item =
  | { kind: "hit"; hit: SearchHit }
  | {
      kind: "link";
      id: string;
      label: string;
      hint: string;
      icon: React.ReactNode;
      paletteId?: string;
      go: () => void;
    };

function isEditable(el: EventTarget | null) {
  return (
    el instanceof HTMLElement &&
    (el.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(el.tagName))
  );
}

/** Global shortcuts: ⌘K / Ctrl+K toggles, "/" opens (unless typing somewhere). */
function useShortcuts() {
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        palette.toggle();
      } else if (e.key === "/" && !e.metaKey && !e.ctrlKey && !e.altKey && !isEditable(e.target)) {
        e.preventDefault();
        palette.open();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);
}

/**
 * ⌘K search. Results come from `search` (the searchPosts server fn), debounced; stale
 * responses are dropped. Combobox semantics: focus stays in the input, arrows move the
 * active option (aria-activedescendant), Enter opens it.
 */
export function CommandPalette({ search }: { search: SearchFn }) {
  useShortcuts();
  const open = usePaletteOpen();
  const close = useCallback(() => {
    clearPalettePreview();
    palette.close();
  }, []);
  useEffect(() => {
    if (!open) clearPalettePreview();
  }, [open]);
  return (
    <Overlay
      open={open}
      onClose={close}
      label="Search notes"
      className="flex items-start justify-center px-3 pt-[min(14vh,7rem)] perspective-origin-top motion-safe:perspective-[1000px] sm:px-6"
    >
      <Panel search={search} onClose={close} />
    </Overlay>
  );
}

function Panel({ search, onClose }: { search: SearchFn; onClose: () => void }) {
  const navigate = useNavigate();
  const reducedMotion = useMediaQuery("(prefers-reduced-motion: reduce)");
  const { savedPalette: currentPalette, theme } = useTheme();
  const [choosingPalette, setChoosingPalette] = useState(false);
  const [q, setQ] = useState("");
  const dq = useDebounced(choosingPalette ? "" : q.trim(), 110);
  const [hits, setHits] = useState<Item[]>([]);
  const [loading, setLoading] = useState(false);
  // the query `hits` belong to; until it matches `dq` the results are still pending
  const [resultsFor, setResultsFor] = useState("");
  const [active, setActive] = useState(0);
  const listId = useId();
  const inputRef = useRef<HTMLInputElement>(null);
  const resultsRef = useRef<HTMLDivElement>(null);
  const req = useRef(0);

  useEffect(() => {
    if (!dq || choosingPalette) {
      req.current++;
      setHits([]);
      setLoading(false);
      return;
    }
    const id = ++req.current;
    setLoading(true);
    search(dq)
      .then((res) => {
        if (id !== req.current) return;
        setHits(res.map((hit) => ({ kind: "hit", hit })));
        setResultsFor(dq);
        setActive(0);
      })
      .catch(() => {
        if (id !== req.current) return;
        setHits([]);
        setResultsFor(dq);
      })
      .finally(() => id === req.current && setLoading(false));
  }, [choosingPalette, dq, search]);

  const go = (fn: () => void) => {
    onClose();
    fn();
  };
  const savedPaletteIndex = Math.max(
    0,
    site.colorPalettes.findIndex(({ id }) => id === currentPalette?.id),
  );
  const showPalettes = (show: boolean) => {
    if (!show) clearPalettePreview();
    setChoosingPalette(show);
    setQ("");
    setActive(show ? savedPaletteIndex : 0);
    inputRef.current?.focus({ preventScroll: true });
  };
  const paletteCommand: Item = {
    kind: "link",
    id: "change-color-palette",
    label: "Change color palette",
    hint: currentPalette?.name ?? "",
    icon: <span className="size-3.5 rounded-full bg-accent" aria-hidden="true" />,
    go: () => showPalettes(true),
  };
  const canChoosePalette = site.colorPalettes.length > 1;

  const quick: Item[] = [
    {
      kind: "link",
      id: "docs",
      label: "Documentation",
      hint: "Language and tooling guides",
      icon: <FileText size={16} />,
      go: () => go(() => void navigate({ to: "/docs" })),
    },
    {
      kind: "link",
      id: "home",
      label: "Home",
      hint: "Mahlang home",
      icon: <Layers size={16} />,
      go: () => go(() => void navigate({ to: "/" })),
    },
    ...(canChoosePalette ? [paletteCommand] : []),
  ];
  const query = q
    .trim()
    .toLowerCase()
    .normalize("NFD")
    .replace(/\p{Mark}/gu, "");
  const choices: Item[] = choosingPalette
    ? site.colorPalettes.flatMap((entry) => {
        if (
          ![entry.id, entry.name].some((name) =>
            name
              .toLowerCase()
              .normalize("NFD")
              .replace(/\p{Mark}/gu, "")
              .includes(query),
          )
        )
          return [];
        const colors = entry[theme ?? "light"] ?? entry.light ?? entry.dark;
        const mode =
          entry.light && entry.dark ? "Light and dark" : entry.light ? "Light only" : "Dark only";
        return [
          {
            kind: "link",
            id: `color-palette-${entry.id}`,
            paletteId: entry.id,
            label: entry.name,
            hint: entry.id === currentPalette?.id ? `Current · ${mode}` : mode,
            icon: (
              <span
                className="size-3.5 rounded-full"
                style={{ backgroundColor: colors?.accent }}
                aria-hidden="true"
              />
            ),
            go: () => {
              setColorPalette(entry.id);
              onClose();
            },
          },
        ];
      })
    : [];
  const matchesCommand =
    canChoosePalette &&
    query.length > 0 &&
    ["change color palette", "color palette", "theme"].some((label) => label.includes(query));
  const items = choosingPalette
    ? choices
    : dq || matchesCommand
      ? [...(matchesCommand ? [paletteCommand] : []), ...(resultsFor === dq ? hits : [])]
      : quick;
  const activeIndex = Math.min(active, Math.max(0, items.length - 1));

  const revealActive = useCallback(
    (index: number) => {
      const results = resultsRef.current;
      if (!results) return;
      if (index === 0) {
        results.scrollTop = 0;
        return;
      }
      const option = document.getElementById(`${listId}-opt-${index}`);
      if (option) revealOption(results, option);
    },
    [listId],
  );

  const activate = (index: number, keyboard = false) => {
    setActive(index);
    if (keyboard) revealActive(index);
    const item = items[index];
    if (item?.kind === "link" && item.paletteId) previewColorPalette(item.paletteId);
  };

  const openItem = (item: Item | undefined) => {
    if (!item) return;
    if (item.kind === "link") item.go();
    else
      go(() => {
        const hit = item.hit;
        window.location.href =
          hit.section === "docs"
            ? `/docs/${hit.slug.replace(/^docs\//, "")}`
            : hit.section === "std"
              ? `/stdlib/${hit.slug.replace(/^std\//, "")}`
              : `/blog/${hit.slug.replace(/^blog\//, "")}`;
      });
  };

  useLayoutEffect(() => {
    revealActive(choosingPalette ? savedPaletteIndex : 0);
  }, [choosingPalette, revealActive, savedPaletteIndex]);

  const onKeyDown = (e: React.KeyboardEvent) => {
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      const step = e.key === "ArrowDown" ? 1 : -1;
      if (items.length) activate((activeIndex + step + items.length) % items.length, true);
    } else if (e.key === "Enter") {
      e.preventDefault();
      if (!choosingPalette && (e.metaKey || e.ctrlKey)) {
        go(() => void navigate({ to: "/search", search: { q: q.trim() } }));
      } else openItem(items[activeIndex]);
    } else if ((e.key === "Home" || e.key === "End") && e.altKey && items.length) {
      e.preventDefault();
      activate(e.key === "Home" ? 0 : items.length - 1, true);
    } else if (choosingPalette && e.key === "Backspace" && !q) {
      e.preventDefault();
      showPalettes(false);
    }
  };

  const optionId = (i: number) => `${listId}-opt-${i}`;
  const settled = !!dq && !loading && resultsFor === dq;
  const hasList = items.length > 0;
  const status =
    choosingPalette || !dq
      ? ""
      : !settled
        ? "Searching…"
        : hits.length === 0
          ? "No results"
          : `${hits.length} ${hits.length === 1 ? "result" : "results"}`;

  return (
    <motion.div
      variants={reducedMotion ? fade : pop}
      initial="hidden"
      animate="show"
      exit="exit"
      onKeyDown={(event) => {
        if (
          choosingPalette &&
          event.key === "ArrowLeft" &&
          !event.altKey &&
          !event.ctrlKey &&
          !event.metaKey &&
          !event.shiftKey
        ) {
          event.preventDefault();
          showPalettes(false);
        }
      }}
      className="pointer-events-auto flex max-h-[min(36rem,calc(100dvh-8rem))] w-full max-w-xl origin-[40%_50%] flex-col overflow-hidden rounded-2xl border border-line bg-surface shadow-[var(--shadow-lg)]"
    >
      {/* the row's accent underline (has-[input:focus]) is the input's focus indicator */}
      <div className="flex items-center gap-3 border-b border-line px-4 transition-shadow has-[input:focus]:shadow-[inset_0_-2px_0_var(--ring)]">
        <SearchIcon size={18} className="shrink-0 text-subtle" />
        <input
          ref={inputRef}
          autoFocus
          value={q}
          onChange={(e) => {
            if (choosingPalette) clearPalettePreview();
            if (resultsRef.current) resultsRef.current.scrollTop = 0;
            setQ(e.target.value);
            setActive(0);
          }}
          onKeyDown={onKeyDown}
          placeholder={choosingPalette ? "Filter color palettes…" : "Search notes…"}
          aria-label={choosingPalette ? "Filter color palettes" : "Search notes"}
          role="combobox"
          aria-expanded={hasList}
          aria-controls={hasList ? listId : undefined}
          aria-autocomplete="list"
          aria-activedescendant={items.length ? optionId(activeIndex) : undefined}
          spellCheck={false}
          autoComplete="off"
          enterKeyHint="go"
          className="h-14 min-w-0 flex-1 bg-transparent text-base text-fg outline-none placeholder:text-subtle"
        />
        <AnimatePresence>
          {loading && !choosingPalette && (
            <motion.span
              initial={{ opacity: 0 }}
              animate={{ opacity: 1, rotate: 360 }}
              exit={{ opacity: 0 }}
              transition={{
                rotate: { duration: 0.8, repeat: Infinity, ease: "linear" },
                opacity: { duration: 0.15 },
              }}
              className="size-4 shrink-0 rounded-full border-2 border-line-strong border-t-accent"
              aria-hidden="true"
            />
          )}
        </AnimatePresence>
        <button
          type="button"
          onClick={onClose}
          className="inline-flex min-h-6 min-w-6 shrink-0 items-center justify-center rounded-md"
          aria-label="Close search"
        >
          <Kbd>Esc</Kbd>
        </button>
      </div>

      <motion.div
        ref={resultsRef}
        layoutScroll
        className="themed-scrollbar min-h-0 flex-1 overflow-y-auto overscroll-contain p-2"
      >
        {(choosingPalette || !dq) && (
          <p className="px-3 pt-2 pb-1.5 text-xs font-medium text-subtle">
            {choosingPalette ? "Color palettes" : "Jump to"}
          </p>
        )}
        <p role="status" aria-live="polite" className="sr-only">
          {status}
        </p>
        {choosingPalette && !hasList && (
          <p className="px-3 py-4 text-sm text-muted">No matching palettes.</p>
        )}
        {!choosingPalette && settled && !hasList && (
          <motion.div
            initial={{ opacity: 0, y: 4 }}
            animate={{ opacity: 1, y: 0 }}
            className="px-4 py-10 text-center text-sm text-muted"
          >
            No notes match <span className="font-medium text-fg">“{dq}”</span>.
            <br />
            <span className="text-subtle">Try fewer or different words.</span>
          </motion.div>
        )}
        {hasList && (
          <ul
            key={choosingPalette ? "color-palettes" : "notes"}
            id={listId}
            role="listbox"
            aria-label="Results"
            onPointerLeave={choosingPalette ? clearPalettePreview : undefined}
            className="relative isolate"
          >
            <AnimatePresence initial={false} mode="popLayout" key={choosingPalette ? query : ""}>
              {items.map((item, i) => {
                const isActive = i === activeIndex;
                const key = item.kind === "hit" ? item.hit.slug : item.id;
                return (
                  <motion.li
                    key={key}
                    initial={{ opacity: 0 }}
                    animate={{ opacity: 1, transition: { delay: Math.min(i, 8) * 0.02 } }}
                    exit={{ opacity: 0, transition: { duration: 0.1 } }}
                    id={optionId(i)}
                    role="option"
                    aria-selected={isActive}
                    onPointerMove={(event) => {
                      if (event.pointerType !== "mouse") return;
                      activate(i);
                    }}
                    onClick={() => openItem(item)}
                    className="relative cursor-pointer rounded-xl"
                  >
                    {isActive && (
                      <motion.span
                        layoutId="palette-active"
                        transition={spring.layout}
                        className="absolute inset-0 z-0 rounded-xl bg-sunken"
                        aria-hidden="true"
                      />
                    )}
                    {item.kind === "hit" ? (
                      <HitRow hit={item.hit} q={dq} active={isActive} />
                    ) : (
                      <LinkRow item={item} active={isActive} />
                    )}
                  </motion.li>
                );
              })}
            </AnimatePresence>
          </ul>
        )}
      </motion.div>

      <div
        className={cn(
          "items-center gap-4 border-t border-line px-4 py-1 text-xs text-subtle sm:py-2.5",
          choosingPalette || dq ? "flex" : "hidden sm:flex",
        )}
      >
        <span className="hidden items-center gap-1.5 sm:flex">
          <Kbd>↑</Kbd>
          <Kbd>↓</Kbd> navigate
        </span>
        <span className="hidden items-center gap-1.5 sm:flex">
          <Kbd>↵</Kbd> open
        </span>
        {choosingPalette ? (
          <button
            type="button"
            onClick={() => showPalettes(false)}
            aria-keyshortcuts="ArrowLeft"
            className="ml-auto inline-flex min-h-10 items-center gap-1.5 rounded-md px-2 hover:text-fg sm:-my-1 sm:min-h-7"
          >
            Back to search <Kbd>←</Kbd>
          </button>
        ) : (
          dq && (
            <button
              type="button"
              onClick={() => go(() => void navigate({ to: "/search", search: { q: dq } }))}
              className="-mr-2 ml-auto inline-flex min-h-10 items-center gap-1.5 rounded-md px-2 transition-colors hover:text-fg sm:-my-1 sm:min-h-7"
            >
              All results <Kbd className="hidden sm:inline-flex">⌘↵</Kbd>
            </button>
          )
        )}
      </div>
    </motion.div>
  );
}

function HitRow({ hit, q, active }: { hit: SearchHit; q: string; active: boolean }) {
  return (
    <div className="relative z-10 flex gap-3 px-3 py-2.5">
      <FileText
        size={16}
        className={cn("mt-0.5 shrink-0 transition-colors", active ? "text-accent" : "text-subtle")}
      />
      <div className="min-w-0 flex-1">
        <div className="flex items-center gap-2">
          <Highlight
            text={hit.title}
            ranges={findRanges(hit.title, q)}
            className="truncate text-sm font-medium"
          />
          {hit.visibility === "private" && <PrivateBadge compact />}
        </div>
        {hit.excerpt && (
          <Highlight
            text={hit.excerpt}
            ranges={hit.ranges}
            className="mt-0.5 line-clamp-2 text-[0.8125rem] leading-relaxed text-muted"
          />
        )}
      </div>
      <CornerEnter
        size={14}
        className={cn(
          "mt-1 shrink-0 text-subtle transition-opacity",
          active ? "opacity-100" : "opacity-0",
        )}
      />
    </div>
  );
}

function LinkRow({ item, active }: { item: Extract<Item, { kind: "link" }>; active: boolean }) {
  return (
    <div className="relative z-10 flex items-center gap-3 px-3 py-2.5">
      <span
        className={cn(
          "grid size-8 place-items-center rounded-lg border border-line bg-surface transition-colors",
          active ? "text-accent" : "text-muted",
        )}
      >
        {item.icon}
      </span>
      <span className="flex-1">
        <span className="block text-sm font-medium">{item.label}</span>
        <span className="block text-xs text-subtle">{item.hint}</span>
      </span>
      <CornerEnter
        size={14}
        className={cn(
          "shrink-0 text-subtle transition-opacity",
          active ? "opacity-100" : "opacity-0",
        )}
      />
    </div>
  );
}
