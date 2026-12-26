export const ENV = {
  // This is an issuer label in Web session JWTs, not a Telegram secret and not
  // a browser-facing OAuth client id. It remains stable across Railway deploys.
  appId: process.env.CAPITALGUARD_WEB_APP_ID?.trim() ?? "capitalguard-web",
  cookieSecret: process.env.JWT_SECRET ?? "",
  databaseUrl: process.env.DATABASE_URL ?? "",
  ownerTelegramId: process.env.CAPITALGUARD_OWNER_TELEGRAM_ID?.trim() ?? "",
  isProduction: process.env.NODE_ENV === "production",
  forgeApiUrl: process.env.BUILT_IN_FORGE_API_URL ?? "",
  forgeApiKey: process.env.BUILT_IN_FORGE_API_KEY ?? "",
};

export function requireWebSigningKey(config = ENV) {
  if (!config.appId || config.appId.length > 128) {
    throw new Error("CAPITALGUARD_WEB_APP_ID must be 1 to 128 characters");
  }
  // Length is a floor; operators must generate a unique random secret.
  if (config.cookieSecret.trim().length < 32) {
    throw new Error("JWT_SECRET must contain at least 32 characters");
  }
  return new TextEncoder().encode(config.cookieSecret);
}

/** Fetch-API hosts (Cloudflare Pages) receive configuration as per-request
 * bindings, after module load. Refresh the captured values from
 * process.env once bindings have been applied; Node hosts never call this
 * and keep their startup values. */
export function refreshEnvFromProcess(env: NodeJS.ProcessEnv = process.env) {
  if (env.CAPITALGUARD_WEB_APP_ID !== undefined) ENV.appId = env.CAPITALGUARD_WEB_APP_ID.trim() || "capitalguard-web";
  if (env.JWT_SECRET !== undefined) ENV.cookieSecret = env.JWT_SECRET;
  if (env.DATABASE_URL !== undefined) ENV.databaseUrl = env.DATABASE_URL;
  if (env.CAPITALGUARD_OWNER_TELEGRAM_ID !== undefined) ENV.ownerTelegramId = env.CAPITALGUARD_OWNER_TELEGRAM_ID.trim();
  if (env.BUILT_IN_FORGE_API_URL !== undefined) ENV.forgeApiUrl = env.BUILT_IN_FORGE_API_URL;
  if (env.BUILT_IN_FORGE_API_KEY !== undefined) ENV.forgeApiKey = env.BUILT_IN_FORGE_API_KEY;
  ENV.isProduction = env.NODE_ENV === "production";
}
