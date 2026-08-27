export class ApiError extends Error {
  constructor(message, status = 0) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
  }
}

export async function request(path, options = {}) {
  const response = await fetch(path, options);
  const type = response.headers.get('content-type') || '';
  const data = type.includes('application/json') ? await response.json() : await response.text();
  if (!response.ok) throw new ApiError(data?.detail || data?.message || `Request failed (${response.status})`, response.status);
  return data;
}

export function jsonRequest(path, method, body) {
  return request(path, {
    method,
    headers: { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
}

export function destinationQuery(destination) {
  return new URLSearchParams({
    destination_type: destination.destination_type,
    destination_location: destination.destination_location,
  });
}

export function destinationPayload(destination, extra = {}) {
  return {
    destination_type: destination.destination_type,
    destination_location: destination.destination_location,
    ...extra,
  };
}

export async function fetchWithTimeout(path, options = {}, timeoutMs = 120000) {
  const controller = new AbortController();
  const timeout = window.setTimeout(() => controller.abort(), timeoutMs);
  try {
    return await fetch(path, { ...options, signal: controller.signal });
  } catch (error) {
    if (controller.signal.aborted) throw new Error('The server did not respond in time. ShutterSync will retry this transfer.');
    throw error;
  } finally {
    window.clearTimeout(timeout);
  }
}
