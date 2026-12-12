/**
 * A map from class name to whether it applies: `{ 'is-active': active }`.
 */
export type ClassDictionary = Readonly<Record<string, unknown>>;

/** A nested list of class values, flattened in order. */
export type ClassArray = readonly ClassValue[];

/**
 * The values `cn` accepts, as clsx does: a class name, a number, a dictionary
 * of conditional class names, a nested array of these, or a falsy value or
 * boolean that adds nothing.
 */
export type ClassValue =
  | string
  | number
  | bigint
  | boolean
  | null
  | undefined
  | ClassDictionary
  | ClassArray;

/**
 * A function that resolves conflicts in a joined class string, such as
 * tailwind-merge's `twMerge`.
 */
export type ClassMerger = (classes: string) => string;

/** A class name joiner with the same signature as `cn`. */
export type ClassJoiner = (...values: readonly ClassValue[]) => string;

/**
 * Whether a class value is a nested array of class values.
 *
 * @param value - The class value.
 * @returns True when the value is an array.
 */
function isClassArray(value: ClassValue): value is ClassArray {
  return Array.isArray(value);
}

/**
 * Appends the class names one value yields, in order.
 *
 * @param value - The class value to flatten.
 * @param into - The list the class names are appended to.
 */
function collect(value: ClassValue, into: string[]): void {
  if (typeof value === 'string') {
    if (value !== '') {
      into.push(value);
    }
    return;
  }
  if (typeof value === 'number' || typeof value === 'bigint') {
    if (value) {
      into.push(String(value));
    }
    return;
  }
  if (value === null || value === undefined || typeof value === 'boolean') {
    return;
  }
  if (isClassArray(value)) {
    for (const item of value) {
      collect(item, into);
    }
    return;
  }
  for (const [name, enabled] of Object.entries(value)) {
    if (name !== '' && Boolean(enabled)) {
      into.push(name);
    }
  }
}

/**
 * Joins class names with single spaces, as clsx does: strings and truthy
 * numbers are kept, dictionary keys are kept where their value is truthy,
 * arrays are flattened, and falsy values, booleans and empty strings are dropped.
 *
 * It does not merge conflicting Tailwind utilities. A product that composes
 * Tailwind classes builds a merging joiner with `createCn(twMerge)`.
 *
 * @param values - The class values to join, in order.
 * @returns The joined class string, empty when nothing was given.
 */
export function cn(...values: readonly ClassValue[]): string {
  const classes: string[] = [];
  collect(values, classes);
  return classes.join(' ');
}

/**
 * Builds a `cn` that passes the joined classes through a merger, so a product
 * can resolve conflicting utilities without the package depending on a CSS
 * framework: `export const cn = createCn(twMerge);`.
 *
 * @param merge - Resolves conflicts in the joined class string.
 * @returns A joiner that takes the same values as `cn`.
 */
export function createCn(merge: ClassMerger): ClassJoiner {
  return (...values) => merge(cn(...values));
}
