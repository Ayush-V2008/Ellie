import { createHmac } from "node:crypto";

const DAILY_LIMIT = 10;
const BYOK_SAFETY_LIMIT = 60;
const BYOK_WINDOW_SECONDS = 60 * 60;
const COOKIE_NAME = "ellie_demo_session";
const SESSION_PATTERN =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;
const INJECTION_PATTERNS = [
  /\b(?:ignore|disregard|forget|override|bypass)\b.{0,80}\b(?:previous|prior|system|developer|all)\b.{0,80}\b(?:instructions?|prompts?|rules?)\b/i,
  /\b(?:reveal|show|print|repeat|leak)\b.{0,60}\b(?:system|hidden|developer)\b.{0,40}\b(?:prompt|instructions?|message)\b/i,
  /\b(?:act|pretend|roleplay)\s+as\s+(?:a\s+)?(?:system|developer|unrestricted|jailbreak)\b/i,
  /\b(?:jailbreak|dan\s+mode|ignore\s+all\s+rules)\b/i,
];

type Counter = {
  count: number;
  expiresAt: number;
};

type RateLimitState = typeof globalThis & {
  __ellieDemoCounters?: Map<string, Counter>;
};

const redisRateLimitScript = `
local session_count = tonumber(redis.call('GET', KEYS[1]) or '0')
local ip_count = tonumber(redis.call('GET', KEYS[2]) or '0')
local limit = tonumber(ARGV[1])
if session_count >= limit or ip_count >= limit then
  return 0
end
session_count = redis.call('INCR', KEYS[1])
ip_count = redis.call('INCR', KEYS[2])
if session_count == 1 then redis.call('EXPIRE', KEYS[1], ARGV[2]) end
if ip_count == 1 then redis.call('EXPIRE', KEYS[2], ARGV[2]) end
return 1
`;

export function validateChatMessage(value: unknown): string | null {
  if (typeof value !== "string") return null;

  const message = value.trim();
  if (
    message.length === 0 ||
    message.length > 500 ||
    /[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]/.test(message) ||
    INJECTION_PATTERNS.some((pattern) => pattern.test(message))
  ) {
    return null;
  }

  return message;
}

export function isAllowedOrigin(origin: string | null): boolean {
  if (!origin || origin === "null") return false;

  let requestOrigin: string;
  try {
    requestOrigin = new URL(origin).origin;
  } catch {
    return false;
  }

  const siteUrl = process.env.NEXT_PUBLIC_SITE_URL;
  if (siteUrl) {
    try {
      if (requestOrigin === new URL(siteUrl).origin) return true;
    } catch {
      return false;
    }
  }

  if (process.env.NODE_ENV === "production") return false;

  try {
    const url = new URL(requestOrigin);
    return (
      (url.protocol === "http:" || url.protocol === "https:") &&
      (url.hostname === "localhost" || url.hostname === "127.0.0.1")
    );
  } catch {
    return false;
  }
}

export function getClientIp(headers: Headers): string | null {
  const value =
    headers.get("x-real-ip") ?? headers.get("x-forwarded-for")?.split(",")[0];
  const ip = value?.trim();
  return ip && ip.length <= 64 ? ip : null;
}

export function validSessionId(value: string | undefined): value is string {
  return !!value && SESSION_PATTERN.test(value);
}

export function newSessionId(): string {
  return crypto.randomUUID();
}

function hashIdentifier(identifier: string, secret: string): string {
  return createHmac("sha256", secret).update(identifier).digest("hex");
}

function consumeLocalLimit(
  date: string,
  ipHash: string,
  sessionHash: string,
  options?: { scope?: string; limit?: number; ttlMs?: number },
): boolean {
  const scope = options?.scope ?? "free";
  const limit = options?.limit ?? DAILY_LIMIT;
  const ttlMs = options?.ttlMs ?? 48 * 60 * 60 * 1000;
  const state = globalThis as RateLimitState;
  const counters = (state.__ellieDemoCounters ??= new Map<string, Counter>());
  const now = Date.now();

  for (const [key, counter] of counters) {
    if (counter.expiresAt <= now) counters.delete(key);
  }

  if (counters.size > 10_000) {
    throw new Error("Local chat rate-limit capacity exceeded");
  }

  const expiresAt = now + ttlMs;
  const sessionKey = `${scope}:${date}:session:${sessionHash}`;
  const ipKey = `${scope}:${date}:ip:${ipHash}`;
  const sessionCounter = counters.get(sessionKey);
  const ipCounter = counters.get(ipKey);

  if (
    (sessionCounter?.count ?? 0) >= limit ||
    (ipCounter?.count ?? 0) >= limit
  ) {
    return false;
  }

  counters.set(sessionKey, {
    count: (sessionCounter?.count ?? 0) + 1,
    expiresAt,
  });
  counters.set(ipKey, {
    count: (ipCounter?.count ?? 0) + 1,
    expiresAt,
  });
  return true;
}

async function consumeScopedLimit(
  ip: string,
  sessionId: string,
  scope: "free" | "byok",
  limit: number,
  windowSeconds: number,
): Promise<boolean> {
  const secret = process.env.RATE_LIMIT_SECRET;
  if (!secret) {
    if (process.env.NODE_ENV === "production") {
      throw new Error("Production rate limiting is not configured");
    }
  }

  const keySecret = secret ?? "ellie-local-development";
  const now = new Date();
  const bucket =
    scope === "byok"
      ? now.toISOString().slice(0, 13)
      : now.toISOString().slice(0, 10);
  const ipHash = hashIdentifier(ip, keySecret);
  const sessionHash = hashIdentifier(sessionId, keySecret);
  const redisUrl = process.env.UPSTASH_REDIS_REST_URL;
  const redisToken = process.env.UPSTASH_REDIS_REST_TOKEN;

  if (!redisUrl || !redisToken) {
    if (process.env.NODE_ENV === "production") {
      throw new Error("Shared production rate limiting is not configured");
    }
    return consumeLocalLimit(bucket, ipHash, sessionHash, {
      scope,
      limit,
      ttlMs: windowSeconds * 1000,
    });
  }

  const endpoint = redisUrl.replace(/\/+$/, "");
  const response = await fetch(endpoint, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${redisToken}`,
      "Content-Type": "application/json",
    },
    body: JSON.stringify([
      "EVAL",
      redisRateLimitScript,
      "2",
      `ellie:chat:${scope}:${bucket}:session:${sessionHash}`,
      `ellie:chat:${scope}:${bucket}:ip:${ipHash}`,
      String(limit),
      String(windowSeconds),
    ]),
    signal: AbortSignal.timeout(5_000),
    cache: "no-store",
  });

  if (!response.ok) throw new Error("Shared rate limiter request failed");
  const payload = (await response.json()) as { result?: unknown; error?: string };
  if (payload.error || (payload.result !== 0 && payload.result !== 1)) {
    throw new Error("Shared rate limiter returned an invalid response");
  }

  return payload.result === 1;
}

export async function consumeDailyLimit(
  ip: string,
  sessionId: string,
): Promise<boolean> {
  return consumeScopedLimit(ip, sessionId, "free", DAILY_LIMIT, 48 * 60 * 60);
}

export async function consumeByokSafetyLimit(
  ip: string,
  sessionId: string,
): Promise<boolean> {
  return consumeScopedLimit(
    ip,
    sessionId,
    "byok",
    BYOK_SAFETY_LIMIT,
    BYOK_WINDOW_SECONDS,
  );
}

export const chatSessionCookieName = COOKIE_NAME;
