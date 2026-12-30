"use client";
import { useEffect, useState } from "react";
import { motion } from "framer-motion";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { Sparkles, User, Shirt } from "lucide-react";
import { useAuth } from "@/components/AuthProvider";
import { useAppStore } from "@/store/app";
import { apiGet } from "@/lib/api";
import { toast } from "@/components/ui/Toast";

interface SuggestedItem {
  id: string;
  name: string;
  color: string | null;
  category: string;
  image_url: string;
  cutout_url?: string | null;
  role?: string;
}

interface OutfitSuggestion {
  items: SuggestedItem[];
  title?: string;
  caption: string;
  score: number;
  kibbe_note?: string | null;
}

const ROLE_LABELS: Record<string, string> = {
  base: "base",
  shirt: "shirt",
  knit: "knit",
  mid_layer: "layer",
  outer: "outer",
  bottom: "bottom",
  accessory: "bag",
  shoes: "shoes",
  dress: "dress",
};

// Head-to-toe order for the outfit canvas: outer layer at the top, shoes last.
const DISPLAY_ORDER: Record<string, number> = {
  outer: 0,
  mid_layer: 1,
  shirt: 2,
  knit: 3,
  base: 3,
  dress: 3,
  bottom: 4,
  shoes: 5,
  accessory: 6,
};

function byDisplayOrder(items: SuggestedItem[]): SuggestedItem[] {
  return [...items].sort(
    (a, b) => (DISPLAY_ORDER[a.role || ""] ?? 4) - (DISPLAY_ORDER[b.role || ""] ?? 4),
  );
}

function roleLabel(item: SuggestedItem): string {
  if (item.role !== "accessory") return ROLE_LABELS[item.role || ""] || item.role || "";
  const name = item.name.toLowerCase();
  if (/(bag|tote|clutch|backpack|purse|crossbody)/.test(name)) return "bag";
  if (name.includes("scarf")) return "scarf";
  if (name.includes("belt")) return "belt";
  if (/(tights|stocking|leg warmer)/.test(name)) return "leg layer";
  if (/(hat|beanie)/.test(name)) return "hat";
  if (/(necklace|earring|bracelet|jewel|watch|sunglasses)/.test(name)) return "jewellery";
  return "accessory";
}

function pieceWidth(role: string | undefined): string {
  switch (role) {
    case "outer":
      return "78%";
    case "mid_layer":
      return "72%";
    case "shirt":
      return "68%";
    case "dress":
      return "66%";
    case "bottom":
      return "62%";
    case "shoes":
      return "48%";
    default:
      return "64%";
  }
}

/** Vertical share of the canvas per piece: a jacket or a pair of pants
 * occupies more of a worn outfit than the shoes finishing it. */
function pieceFlexGrow(role: string | undefined): number {
  switch (role) {
    case "outer":
      return 1.5;
    case "bottom":
      return 1.35;
    case "mid_layer":
      return 1.3;
    case "dress":
      return 1.6;
    case "shoes":
      return 0.7;
    default:
      return 1.1;
  }
}

// Hex for the palette dots: the longest known fashion colour word appearing
// in the item's colour text (mirrors the backend's name -> hex table).
const COLOR_HEX: Record<string, string> = {
  black: "#111111", white: "#FAFAFA", cream: "#F3E9D2", ivory: "#FFFFF0",
  beige: "#D9C7A7", tan: "#C8A27A", khaki: "#BDB07F", camel: "#C19A6B",
  brown: "#6B4226", chocolate: "#4E2A1E", charcoal: "#36454F",
  grey: "#8E8E8E", gray: "#8E8E8E", navy: "#1F2A44", blue: "#2F5DA8",
  "light blue": "#A9C8E8", denim: "#3B5A80", teal: "#1F7A7A",
  green: "#3A7D44", olive: "#708238", sage: "#9CAF88", mint: "#AAF0D1",
  red: "#C0392B", burgundy: "#6D1A2B", wine: "#5E1A2A", pink: "#F4A6C0",
  blush: "#E8B4B8", purple: "#6A3D9A", yellow: "#F2D13A", mustard: "#D4A017",
  orange: "#E67E22", coral: "#FF7F50", rust: "#B7410E", gold: "#C9A227",
  silver: "#BFC1C2",
};

function colorHex(color: string | null): string | null {
  if (!color) return null;
  const text = color.trim().toLowerCase();
  if (/^#?[0-9a-f]{6}$/.test(text)) return text.startsWith("#") ? text : `#${text}`;
  const hit = Object.keys(COLOR_HEX)
    .filter((name) => new RegExp(`\\b${name.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}\\b`).test(text))
    .sort((a, b) => b.length - a.length)[0];
  return hit ? COLOR_HEX[hit] : null;
}

interface Props {
  hasItems: boolean;
}

export function OutfitSuggestions({ hasItems }: Props) {
  const { user } = useAuth();
  const router = useRouter();
  const [suggestions, setSuggestions] = useState<OutfitSuggestion[] | null>(null);
  const { ariaImageUrl, ariaName, setAria, setSelected } = useAppStore();

  useEffect(() => {
    if (!user || !hasItems) return;
    apiGet<{ suggestions: OutfitSuggestion[] }>("/api/wardrobe/outfit-suggestions")
      .then((d) => setSuggestions(d.suggestions))
      .catch(() => setSuggestions([]));
  }, [user, hasItems]);

  // Fetch Aria's portrait once if not already cached (e.g. user landed on
  // /wardrobe first, before /dashboard's HeroVideo populated the store).
  useEffect(() => {
    if (!user || ariaImageUrl) return;
    apiGet<{ image_url: string | null; hero_video_url: string | null; name: string | null }>("/api/avatar/stylist")
      .then((d) => setAria(d.hero_video_url, d.image_url, d.name))
      .catch(() => {});
  }, [user, ariaImageUrl, setAria]);

  if (!hasItems) return null;

  const stylistName = ariaName || "Aria";

  if (suggestions === null) {
    return (
      <section className="mb-6" aria-label={`${stylistName} is picking looks from your closet`}>
        <div className="flex items-center gap-3 mb-3">
          <div className="rounded-full shimmer shrink-0" style={{ width: 36, height: 36 }} />
          <div>
            <div className="shimmer rounded mb-1.5" style={{ width: 96, height: 9 }} />
            <div className="shimmer rounded" style={{ width: 180, height: 18 }} />
          </div>
        </div>
        <div className="grid grid-cols-1 sm:grid-cols-2 xl:grid-cols-3 gap-3">
          {Array.from({ length: 3 }).map((_, i) => (
            <div key={i} className="surface p-4">
              <div className="shimmer rounded mb-2" style={{ width: "45%", height: 10 }} />
              <div className="shimmer rounded mb-3" style={{ width: "70%", height: 18 }} />
              <div className="shimmer rounded mb-3" style={{ aspectRatio: "4 / 5", width: "100%" }} />
              <div className="shimmer rounded mb-1.5" style={{ width: "100%", height: 10 }} />
              <div className="shimmer rounded" style={{ width: "78%", height: 10 }} />
            </div>
          ))}
        </div>
      </section>
    );
  }

  if (suggestions.length === 0) {
    return (
      <div className="surface p-4 mb-5 text-sm text-muted flex items-center gap-2">
        <Sparkles size={14} className="shrink-0" />
        Add at least one top and bottom (or a dress) to see outfit pairings from your own closet.
      </div>
    );
  }

  function tryOn(combo: OutfitSuggestion) {
    setSelected(combo.items.map((it) => it.id));
    router.push("/studio");
  }

  function selectItems(combo: OutfitSuggestion) {
    setSelected(combo.items.map((it) => it.id));
    toast.info("Selected these pieces — tweak them in your closet or hit Try on.");
  }

  return (
    <section className="mb-6" aria-label={`${stylistName}'s picks from your closet`}>
      <div className="flex flex-wrap items-start justify-between gap-3 mb-2">
        <div className="flex items-center gap-3 min-w-0">
          {ariaImageUrl ? (
            // eslint-disable-next-line @next/next/no-img-element
            <img
              src={ariaImageUrl}
              alt={stylistName}
              className="rounded-full object-cover shrink-0"
              style={{ width: 36, height: 36, border: "1px solid var(--border)" }}
            />
          ) : (
            <div
              className="flex items-center justify-center rounded-full shrink-0"
              style={{
                width: 36,
                height: 36,
                background: "var(--gold-dim)",
                color: "var(--ink)",
                border: "1px solid var(--border-gold)",
              }}
            >
              <Sparkles size={16} />
            </div>
          )}
          <div className="min-w-0">
            <div className="text-2xs uppercase tracking-wider text-muted">
              {stylistName}&rsquo;s picks
            </div>
            <h2 className="font-display text-xl sm:text-2xl leading-tight text-foreground m-0">
              {suggestions.length} looks from your closet
            </h2>
          </div>
        </div>
        <Link href="/stylist/analysis" className="text-xs text-muted hover:underline shrink-0 mt-1">
          How {stylistName} picks →
        </Link>
      </div>
      <p className="text-xs text-muted mb-3 max-w-2xl">
        Composed head-to-toe from your closet — colour story, proportions and finishing pieces
        first. Try one on, or select the pieces to remix in your closet.
      </p>

      <div className="grid grid-cols-1 sm:grid-cols-2 xl:grid-cols-3 gap-3">
        {suggestions.map((combo, i) => {
          const ordered = byDisplayOrder(combo.items);
          const mainItems = ordered.filter((item) => item.role !== "accessory");
          const accItems = ordered.filter((item) => item.role === "accessory");
          const palette = ordered.flatMap((item) => {
            const hex = colorHex(item.color);
            return hex ? [hex] : [];
          });
          return (
          <motion.article
            key={combo.title ? `${combo.title}-${i}` : i}
            initial={{ opacity: 0, y: 10 }}
            animate={{ opacity: 1, y: 0 }}
            transition={{ delay: i * 0.04 }}
            className="surface surface-hover p-4 flex flex-col"
          >
            <div className="mb-3">
              <div className="text-2xs uppercase tracking-wider text-muted mb-0.5">
                Pick {i + 1}
              </div>
              <h3
                className="font-display text-lg leading-tight text-foreground m-0 truncate"
                title={combo.title || undefined}
              >
                {combo.title || `${stylistName}'s Pick`}
              </h3>
            </div>

            {/* Head-to-toe outfit canvas: pieces stacked like a flat-lay
                mannequin on a studio backdrop, accessories pinned at the
                side. A row of equal thumbnails reads as inventory, not as
                an outfit you can picture wearing. */}
            <div
              className="relative mb-3 overflow-hidden rounded"
              style={{
                aspectRatio: "4 / 5",
                background: "linear-gradient(180deg, var(--surface2) 0%, var(--surface3) 100%)",
                border: "1px solid var(--border)",
              }}
            >
              <div className="absolute inset-0 flex flex-col items-center justify-center px-5 py-4">
                {mainItems.map((item, idx) => (
                  <div
                    key={item.id}
                    className="flex min-h-0 w-full flex-1 items-center justify-center"
                    style={{ marginTop: idx > 0 ? -6 : 0, flexGrow: pieceFlexGrow(item.role) }}
                  >
                    {/* eslint-disable-next-line @next/next/no-img-element */}
                    <img
                      src={item.cutout_url || item.image_url}
                      alt={item.name}
                      title={item.name}
                      loading="lazy"
                      className="max-h-full object-contain"
                      style={{
                        // max-width (not width) so the piece keeps its own
                        // aspect ratio under the row-height cap instead of
                        // letterboxing into a narrow central column.
                        maxWidth: pieceWidth(item.role),
                        // Uncut retailer photos carry a pale grey backdrop:
                        // lift it to white, then multiply it away. A shadow
                        // there would outline the photo, not the garment.
                        ...(item.cutout_url
                          ? { filter: "drop-shadow(0 3px 6px rgba(60, 36, 21, 0.18))" }
                          : { filter: "brightness(1.09)", mixBlendMode: "multiply" as const }),
                      }}
                    />
                  </div>
                ))}
              </div>
              {accItems.length > 0 && (
                <div className="absolute right-2 top-2 flex flex-col gap-1.5">
                  {accItems.map((item) => (
                    <div key={item.id} className="text-center">
                      <div
                        className="flex h-11 w-11 items-center justify-center overflow-hidden rounded"
                        style={{
                          background: "var(--surface)",
                          border: "1px solid var(--border)",
                          padding: 3,
                        }}
                      >
                        {/* eslint-disable-next-line @next/next/no-img-element */}
                        <img
                          src={item.cutout_url || item.image_url}
                          alt={item.name}
                          title={item.name}
                          loading="lazy"
                          className="max-h-full max-w-full object-contain"
                        />
                      </div>
                      <p
                        className="text-2xs uppercase tracking-wider m-0 mt-0.5"
                        style={{ color: "var(--ink)" }}
                      >
                        {roleLabel(item)}
                      </p>
                    </div>
                  ))}
                </div>
              )}
            </div>

            {palette.length > 0 && (
              <div className="flex items-center gap-1.5 mb-3" aria-hidden="true">
                {palette.map((hex, idx) => (
                  <span
                    key={idx}
                    className="inline-block h-3.5 w-3.5 rounded-full"
                    style={{ backgroundColor: hex, border: "1px solid var(--border)" }}
                  />
                ))}
              </div>
            )}

            <ul className="list-none p-0 m-0 mb-3 space-y-1">
              {ordered.map((item) => (
                <li key={item.id} className="flex items-baseline gap-2 text-xs">
                  <span
                    className="text-2xs uppercase tracking-wider text-muted shrink-0"
                    style={{ width: 64 }}
                  >
                    {roleLabel(item)}
                  </span>
                  <span
                    className="truncate text-foreground"
                    title={item.color ? `${item.name} · ${item.color}` : item.name}
                  >
                    {item.name}
                    {item.color ? ` · ${item.color}` : ""}
                  </span>
                </li>
              ))}
            </ul>

            <p className="text-xs text-muted leading-relaxed m-0">{combo.caption}</p>

            {combo.kibbe_note && (
              <p
                className="text-xs leading-snug flex items-start gap-1.5 mt-2.5 pt-2.5 m-0"
                style={{ color: "var(--ink)", borderTop: "1px solid var(--border)" }}
              >
                <User size={12} className="shrink-0 mt-0.5" />
                <span>{combo.kibbe_note}</span>
              </p>
            )}

            <div className="flex gap-2 mt-auto pt-3">
              <button
                type="button"
                className="btn-primary btn-sm flex-1"
                onClick={() => tryOn(combo)}
              >
                <Sparkles size={13} /> Try on
              </button>
              <button
                type="button"
                className="btn-secondary btn-sm"
                onClick={() => selectItems(combo)}
                title="Select these pieces in your closet"
              >
                <Shirt size={13} /> Select
              </button>
            </div>
          </motion.article>
          );
        })}
      </div>
    </section>
  );
}
