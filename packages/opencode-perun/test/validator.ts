/**
 * A tiny JSON-Schema subset checker, used only by the tests.
 *
 * The contract in `src/rpc.ts` is the one place the server half and the window
 * half agree, and nothing about writing that file proves the implementation
 * honours it. This turns "the schema says `dropped` is required" into a failing
 * test instead of a runtime `rpc.invalid_output` in a user's window.
 *
 * Supported: type (object/array/string/number/boolean/null), properties,
 * required, additionalProperties: false, items, enum, anyOf.
 */

type Schema = Record<string, unknown>;

export function validate(schema: Schema | undefined, value: unknown, path = "$"): string[] {
  if (!schema) return [];

  if (Array.isArray(schema.anyOf)) {
    const branches = schema.anyOf as Schema[];
    const matched = branches.some((branch) => validate(branch, value, path).length === 0);
    return matched ? [] : [`${path}: matches no anyOf branch (${describe(value)})`];
  }

  const type = schema.type;
  const errors: string[] = [];

  if (type === "object") {
    if (typeof value !== "object" || value === null || Array.isArray(value)) {
      return [`${path}: expected object, got ${describe(value)}`];
    }
    const record = value as Record<string, unknown>;
    const properties = (schema.properties ?? {}) as Record<string, Schema>;
    for (const key of (schema.required ?? []) as string[]) {
      if (!(key in record)) errors.push(`${path}.${key}: required but missing`);
    }
    for (const [key, child] of Object.entries(properties)) {
      if (key in record) errors.push(...validate(child, record[key], `${path}.${key}`));
    }
    if (schema.additionalProperties === false) {
      for (const key of Object.keys(record)) {
        if (!(key in properties)) errors.push(`${path}.${key}: not allowed by the schema`);
      }
    }
    return errors;
  }

  if (type === "array") {
    if (!Array.isArray(value)) return [`${path}: expected array, got ${describe(value)}`];
    const items = schema.items as Schema | undefined;
    value.forEach((entry, index) => errors.push(...validate(items, entry, `${path}[${index}]`)));
    return errors;
  }

  if (type === "string" && typeof value !== "string") errors.push(`${path}: expected string, got ${describe(value)}`);
  if (type === "number" && (typeof value !== "number" || !Number.isFinite(value))) {
    errors.push(`${path}: expected finite number, got ${describe(value)}`);
  }
  if (type === "boolean" && typeof value !== "boolean") errors.push(`${path}: expected boolean, got ${describe(value)}`);
  if (type === "null" && value !== null) errors.push(`${path}: expected null, got ${describe(value)}`);

  if (Array.isArray(schema.enum) && !schema.enum.includes(value as never)) {
    errors.push(`${path}: ${describe(value)} is not one of ${JSON.stringify(schema.enum)}`);
  }
  return errors;
}

function describe(value: unknown): string {
  if (value === null) return "null";
  if (Array.isArray(value)) return "array";
  if (typeof value === "number" && !Number.isFinite(value)) return String(value);
  if (typeof value === "object") return "object";
  return `${typeof value} ${JSON.stringify(value)?.slice(0, 60)}`;
}
