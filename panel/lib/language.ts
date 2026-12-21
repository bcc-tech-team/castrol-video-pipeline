// Language codes to names, for the Jobs table and the job page.
//
// Intl knows the names, so a language added to the pipeline's registry
// (prep/script.py:LANGUAGES) shows up here by name with no panel change.
const NAMES = new Intl.DisplayNames(["en-IN"], { type: "language" });

// Where Intl's name is not the one the client's own export uses.
const OVERRIDES: Record<string, string> = { bn: "Bengali" }; // Intl: "Bangla"

/** "te" -> "Telugu". A code Intl does not know comes back as the code. */
export function languageName(code: string | null | undefined): string {
  if (!code) return "—";
  return OVERRIDES[code] ?? NAMES.of(code) ?? code;
}

/** A language code out of the URL, or "" for all languages. */
export function parseLang(v: string | undefined): string {
  return v && /^[a-z]{2,3}$/.test(v) ? v : "";
}
