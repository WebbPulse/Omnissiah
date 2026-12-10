/**
 * The values `cn` accepts: a class name, or a falsy value that adds nothing.
 */
export type ClassValue = string | false | null | undefined | 0 | 0n;

/**
 * Joins class names with single spaces, dropping falsy values and empty strings.
 *
 * Unlike the Tailwind `cn` helpers, it does not merge conflicting utilities: a
 * later class only wins where the stylesheet gives it the higher precedence.
 *
 * @param values - The class names to join, in order.
 * @returns The joined class string, empty when nothing was given.
 */
export function cn(...values: readonly ClassValue[]): string {
  return values.filter((value): value is string => Boolean(value)).join(' ');
}
