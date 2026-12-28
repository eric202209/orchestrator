/**
 * A time from the API as a Date. The API sends UTC, often without a zone, and
 * the browser would read such a time as local. Unusable input gives an Invalid
 * Date, as `new Date` does.
 */
export function apiDate(value: string): Date {
  const withoutZone =
    /\d{2}:\d{2}/.test(value) && !/(?:Z|[+-]\d{2}:?\d{2})$/i.test(value);
  return new Date(withoutZone ? `${value}Z` : value);
}
