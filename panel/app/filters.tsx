import Link from "next/link";
import { LinkPending } from "./pending";
import { SearchForm } from "./search-form";
import { filterHref } from "@/lib/filter-href";
import { num } from "@/lib/format";
import { languageName } from "@/lib/language";
import { RANGES, type RangeKey } from "@/lib/range";

export type LanguageCount = { language: string; jobs: number };

// Search, date range and language.
//
// The state lives in the URL, which means a filtered view can be bookmarked,
// shared in a message, and reloaded without going stale. The search box is a
// real <form> with a real action for the same reason - see ./search-form, which
// intercepts the submit so it is a client transition instead of a full document
// load, without giving up the form underneath.
//
// The range chips are `Link` rather than `<a>`, so changing a filter is a client
// transition rather than a full document reload. They carry aria-current,
// because "which range am I on" was previously signalled by border colour alone.
//
// prefetch={false} on both, and that is measured rather than cautious. These
// links change only the query string, so they re-render the SAME route segment:
// the prefetched loading shell is never used (the skeleton does not mount for a
// searchParams-only navigation) and the click refetches the page in full
// regardless. What the prefetch DID do was fire one RSC request per chip on
// every page load - six of them - and each one runs middleware, which means a
// getUser() round trip to Supabase Auth apiece. Six auth calls to fill a cache
// nothing reads.
//
// Since there is no loading skeleton for this navigation, LinkPending supplies
// the feedback the browser used to supply for free.

export function Filters({
  action,
  q,
  range,
  lang,
  languages,
}: {
  action: string;
  q: string;
  range: RangeKey;
  lang: string;
  /** Jobs per language in this window and search. Absent while loading. */
  languages?: LanguageCount[];
}) {
  // The chosen language always has a chip, even with no jobs in this window:
  // otherwise the filter is on with nothing on screen saying so.
  const chips: { language: string; jobs?: number }[] = [...(languages ?? [])];
  if (lang && !chips.some((c) => c.language === lang)) {
    chips.push({ language: lang, jobs: languages ? 0 : undefined });
  }
  const all = languages?.reduce((sum, c) => sum + c.jobs, 0);

  return (
    <div className="filters">
      <SearchForm action={action} q={q} range={range} lang={lang} />

      <nav className="ranges" aria-label="Date range">
        {(Object.keys(RANGES) as RangeKey[]).map((key) => (
          <Link
            key={key}
            className="range"
            prefetch={false}
            aria-current={key === range ? "true" : undefined}
            href={filterHref(action, { range: key, q, lang })}
          >
            <LinkPending>{RANGES[key]}</LinkPending>
          </Link>
        ))}
      </nav>

      <nav className="ranges languages" aria-label="Language">
        {[{ language: "", jobs: all }, ...chips].map((c) => (
          <Link
            key={c.language}
            className="range"
            prefetch={false}
            aria-current={c.language === lang ? "true" : undefined}
            href={filterHref(action, { range, q, lang: c.language })}
          >
            <LinkPending>
              {c.language ? languageName(c.language) : "All languages"}
              {c.jobs === undefined ? null : <span className="count">{num(c.jobs)}</span>}
            </LinkPending>
          </Link>
        ))}
      </nav>
    </div>
  );
}
