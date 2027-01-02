// The tracker's provider contract: the shape every session provider must have, and a check
// that a provider's declared capabilities agree with the methods it implements.

/** Version tag every provider declares in its `contract` field. */
export const PROVIDER_CONTRACT = "tracker/provider@1";

/** Capabilities that must be plain booleans. */
const BOOLEAN_CAPABILITIES = ["list", "get", "agentMetadata", "liveness", "scopeAuthority"];

/** Allowed values of `capabilities.readEvents`. */
const READ_EVENTS_LEVELS = [false, "metadata", "content"];

/** Allowed backends of `capabilities.createSession` when it is `{backend}`. */
const CREATE_BACKENDS = ["app", "cli"];

/**
 * Checks that `provider` follows the provider contract: identity fields, lifecycle methods,
 * well-formed capabilities, and a method present exactly when its capability says so.
 * @param {object} provider the provider to check
 * @returns {object} the same provider, when it is consistent
 * @throws {Error} listing every problem found, when it is not
 */
export function assertProvider(provider) {
  const problems = [];
  if (provider === null || typeof provider !== "object") {
    throw new Error("provider contract violated: provider is not an object");
  }
  for (const field of ["id", "label"]) {
    if (typeof provider[field] !== "string" || provider[field] === "") {
      problems.push(`${field} must be a non-empty string`);
    }
  }
  if (provider.contract !== PROVIDER_CONTRACT) {
    problems.push(`contract must be ${PROVIDER_CONTRACT}`);
  }
  for (const method of ["start", "stop"]) {
    if (typeof provider[method] !== "function") {
      problems.push(`${method} must be a function`);
    }
  }

  const caps = provider.capabilities;
  if (caps === null || typeof caps !== "object") {
    problems.push("capabilities must be an object");
  } else {
    for (const name of BOOLEAN_CAPABILITIES) {
      if (typeof caps[name] !== "boolean") {
        problems.push(`capabilities.${name} must be a boolean`);
      }
    }
    if (!READ_EVENTS_LEVELS.includes(caps.readEvents)) {
      problems.push('capabilities.readEvents must be false, "metadata" or "content"');
    }
    const create = caps.createSession;
    const createIsBackend =
      create !== null && typeof create === "object" && CREATE_BACKENDS.includes(create.backend);
    const createIsDeferred =
      create !== null && typeof create === "object" && typeof create.deferred === "string";
    if (create !== false && !createIsBackend && !createIsDeferred) {
      problems.push('capabilities.createSession must be false, {backend: "app"|"cli"} or {deferred}');
    }

    // A method must exist exactly when its capability is on; false or deferred createSession
    // means the method is absent.
    const pairs = [
      ["list", caps.list === true, "listSessions"],
      ["get", caps.get === true, "getSession"],
      ["readEvents", Boolean(caps.readEvents), "readEvents"],
      ["createSession", createIsBackend, "createSession"],
    ];
    for (const [capability, enabled, method] of pairs) {
      const present = typeof provider[method] === "function";
      if (enabled && !present) {
        problems.push(`capability ${capability} is declared but ${method} is missing`);
      } else if (!enabled && provider[method] !== undefined) {
        problems.push(`${method} is present but capability ${capability} is off`);
      }
    }
  }

  if (problems.length > 0) {
    throw new Error(`provider contract violated: ${problems.join("; ")}`);
  }
  return provider;
}
