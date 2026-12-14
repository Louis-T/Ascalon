// Calls to the HTTP API. Addresses are relative, so a proxy may add a path prefix.

export class ApiError extends Error {
  constructor(status, code, message) {
    super(message);
    this.status = status;
    this.code = code;
  }
}

// JavaScript rounds integers above 2^53, and int64 keys can be larger: keep those
// as BigInt, read from the original text and written back digit by digit.
export const parse = (text) =>
  JSON.parse(text, (_, value, context) =>
    typeof value === "number" && !Number.isSafeInteger(value) && /^-?\d+$/.test(context?.source)
      ? BigInt(context.source)
      : value,
  );

export const stringify = (value) =>
  JSON.stringify(value, (_, item) => (typeof item === "bigint" ? JSON.rawJSON(String(item)) : item));

async function call(method, path, body) {
  const options = { method };
  if (body !== undefined) {
    options.body = stringify(body);
    options.headers = { "content-type": "application/json" };
  }
  let response, answer;
  try {
    response = await fetch(path, options);
    answer = parse(await response.text());
  } catch {
    const status = response?.status ?? 0;
    const reason = status && status !== 200 ? ` (HTTP ${status})` : "";
    throw new ApiError(status, "unreachable", `Ascalon is not answering${reason}`);
  }
  if (!response.ok) {
    const { code, message } = answer?.error ?? {};
    throw new ApiError(response.status, code, message ?? `HTTP ${response.status}`);
  }
  return answer;
}

export const get = (path) => call("GET", path);
export const post = (path, body) => call("POST", path, body);
export const put = (path, body) => call("PUT", path, body);
export const patch = (path, body) => call("PATCH", path, body);
export const del = (path) => call("DELETE", path);

export const tablePath = (name, ...rest) =>
  ["tables", name, ...rest].map(encodeURIComponent).join("/");
