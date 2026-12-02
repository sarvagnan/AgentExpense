/** Finding text with ledger IDs replaced by the owner's words ("your hand change", "the balance check"). */
import type { ReviewItem } from "./weekly-api";

const reviewToken = /\b([a-f0-9]{40}|[a-f0-9]{32}|[a-f0-9]{16}|[a-f0-9]{8})\b/gi;

function findingReference(item: ReviewItem, id: string, previous: string) {
  const link = item.links?.find(
    (link) =>
      link.id === id || (link.kind === "change" && id.length === 8 && link.id.startsWith(id)),
  );
  const assertion = link?.balance_check || /\b(?:assertion|balance check)\s*$/i.test(previous);
  if (assertion) return { href: link?.href, label: "the balance check" };
  const handChange =
    link?.kind === "change" || id.length === 40 || /\b(?:change|commit)\s*$/i.test(previous);
  if (handChange) return { href: link?.href, label: "your hand change" };
  if (link)
    return {
      href: link.href,
      label:
        link.kind === "statement" ? "the filed statement" : link.label || "the referenced record",
    };
  const evidence = item.evidence?.find((file) => file.id === id);
  if (evidence) return { href: evidence.href, label: "the evidence file" };
  const source = item.related_sources?.find((record) => record.id === id);
  if (source) return { href: source.href, label: "the related audit line" };
  if (item.source_href?.endsWith("/" + id))
    return { href: item.source_href, label: "the audit line" };
  if (id.length === 8) return { label: id };
  return { label: "the referenced record" };
}

export function findingParts(text: string, item: ReviewItem) {
  const pieces = text.split(reviewToken),
    parts: { text: string; href?: string }[] = [];
  for (let i = 0; i < pieces.length - 1; i += 2) {
    const prefix = pieces[i],
      token = pieces[i + 1];
    const { href, label } = findingReference(item, token.toLowerCase(), prefix);
    if (label === token.toLowerCase()) {
      parts.push({ text: prefix + token });
      continue;
    }
    const words = prefix.trimEnd().split(/\s+/),
      name = label.toLowerCase();
    let start = words.length;
    for (let n = words.length - 1; n >= 0; n--) {
      const suffix = words.slice(n).join(" ").toLowerCase();
      if (name === suffix || (words.length - n > 1 && name.startsWith(suffix + " "))) start = n;
    }
    const adjacent = words.slice(start).join(" ");
    // "User hand change", "the owner's hand change": the actor word goes with the name it is replaced by.
    const named =
      adjacent ||
      /(?:^|\s)(?:(?:the\s+)?(?:user|owner)(?:'s)?\s+|(?:the|your)\s+)?(?:assertion|balance check|(?:hand\s+)?change|commit)\s*$/i
        .exec(prefix)?.[0]
        .trim();
    const sentenceStart = (before: string) => {
      const prior = (parts.map((part) => part.text).join("") + before).trimEnd();
      return !prior || /[.!?]$/.test(prior);
    };
    const sentenceLabel = (before: string, value: string) =>
      sentenceStart(before) ? value[0].toUpperCase() + value.slice(1) : value;
    if (named) {
      const before = prefix.trimEnd().slice(0, -named.length);
      parts.push({ text: before }, { text: adjacent || sentenceLabel(before, label), href });
    } else {
      const resolved = /\b(?:the|your)\s+$/i.test(prefix)
        ? label.replace(/^(the|your) /, "")
        : label;
      parts.push({ text: prefix }, { text: sentenceLabel(prefix, resolved), href });
    }
  }
  return [...parts, { text: pieces.at(-1)! }];
}
