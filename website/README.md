# Ellie Website

A standalone Next.js landing page and chat-only demo for the Ellie Windows AI
assistant. It lives in `website/`; it does not change or run the desktop app.

## Requirements

- Node.js 20.9 or newer
- npm
- A Gemini API key to use the live chat demo

## Run locally

From this directory:

```powershell
npm install
Copy-Item .env.example .env.local
```

Add your Gemini API key to `.env.local`, then start the dev server:

```powershell
npm run dev
```

Open <http://localhost:3000>. Without a Gemini key, the landing page still
works, but the live chat API returns a setup error.

## Environment variables

| Variable | Required | Purpose |
|---|---|---|
| `GEMINI_API_KEY` | For chat | Server-only Gemini API key. Never prefix it with `NEXT_PUBLIC_`. |
| `GEMINI_MODEL` | No | Gemini model name; defaults to `gemini-3.5-flash-lite`. |
| `NEXT_PUBLIC_SITE_URL` | Production | Canonical site origin, used to reject cross-origin chat requests. |
| `UPSTASH_REDIS_REST_URL` | Production | Upstash Redis REST endpoint for shared atomic rate limits. |
| `UPSTASH_REDIS_REST_TOKEN` | Production | Upstash Redis REST token. |
| `RATE_LIMIT_SECRET` | Production | Random secret used to hash session and IP identifiers in Redis keys. |

The demo allows at most 10 accepted messages per UTC day for both the browser
session and the client IP address. Visitors can also supply their own Gemini
API key (**BYOK**), which is stored only in browser `sessionStorage` and sent
via the `x-gemini-api-key` header (never logged or persisted on the server).
BYOK requests skip the shared free daily quota while still enforcing an hourly
per-IP/session safety rate limit (60/hour). Local development uses an in-memory
limiter.
For production, configure a free Upstash Redis database and all three
`UPSTASH_*` / `RATE_LIMIT_SECRET` values in Vercel. The API fails closed with
`503` if production rate limiting is not configured; it never falls back to a
per-instance counter that could be bypassed across serverless instances.

`NEXT_PUBLIC_SITE_URL` should be the exact deployed origin, for example
`https://ellie.example.com` (no path). Vercel supplies the client IP headers
used by the limiter. Do not expose the function through a proxy that allows
users to forge those headers.

## Deploy to Vercel

1. Import the repository in Vercel and set the project **Root Directory** to
   `website`.
2. Add the environment variables above in the Vercel project settings. Use a
   Gemini key from <https://aistudio.google.com/app/apikey>; keep it server-only.
3. Set `NEXT_PUBLIC_SITE_URL` to the final HTTPS site origin.
4. Deploy. The production API stays unavailable until shared Upstash rate-limit
   credentials and a `RATE_LIMIT_SECRET` are configured.

No database is needed for the site itself; Upstash is used only for the
production chat quota. The demo does not connect to the Windows application,
read files, or perform PC actions.
