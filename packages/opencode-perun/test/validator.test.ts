import assert from "node:assert/strict";
import { test } from "node:test";

import { validate } from "./validator.ts";

/**
 * The checker that guards the contract is itself code, so it gets one test:
 * a guard that never fails is worse than no guard.
 */
test("the schema checker rejects a missing, extra or mistyped field", () => {
  const schema = {
    type: "object",
    properties: { a: { type: "string" }, n: { type: "number" } },
    required: ["a", "n"],
    additionalProperties: false,
  };

  assert.deepEqual(validate(schema, { a: "x", n: 1 }), []);
  assert.match(validate(schema, { a: "x" }).join(), /n: required/);
  assert.match(validate(schema, { a: "x", n: 1, extra: true }).join(), /extra: not allowed/);
  assert.match(validate(schema, { a: 5, n: 1 }).join(), /a: expected string/);
  assert.match(validate(schema, { a: "x", n: Number.NaN }).join(), /n: expected finite number/);
});

test("the schema checker understands enums, arrays, anyOf and null", () => {
  const enumSchema = { type: "string", enum: ["a", "b"] };
  assert.deepEqual(validate(enumSchema, "a"), []);
  assert.match(validate(enumSchema, "c").join(), /is not one of/);

  const arraySchema = { type: "array", items: { type: "number" } };
  assert.deepEqual(validate(arraySchema, [1, 2]), []);
  assert.match(validate(arraySchema, [1, "x"]).join(), /\[1\]: expected finite number/);

  const nullable = { anyOf: [{ type: "string" }, { type: "null" }] };
  assert.deepEqual(validate(nullable, null), []);
  assert.deepEqual(validate(nullable, "ok"), []);
  assert.match(validate(nullable, 7).join(), /no anyOf branch/);
});
