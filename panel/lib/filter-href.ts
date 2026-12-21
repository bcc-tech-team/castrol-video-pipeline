import type { RangeKey } from "./range";

/** What the Jobs page is narrowed to. "" means that filter is off. */
export type JobFilters = { range: RangeKey; q: string; lang: string };

/** The filters as query params. */
export function filterParams({ range, q, lang }: JobFilters): Record<string, string> {
  return { range, ...(lang && { lang }), ...(q && { q }) };
}

/**
 * The url for a set of filters. Every chip, the search and Clear build theirs
 * here, so changing one filter cannot drop another. `page` is left out on
 * purpose: a new filter has its own pages, and the old number may be past them.
 */
export function filterHref(action: string, filters: JobFilters): string {
  return `${action}?${new URLSearchParams(filterParams(filters))}`;
}
