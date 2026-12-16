export const ENV = {
  // This is an issuer label in Web session JWTs, not a Telegram secret and not
  // a browser-facing OAuth client id. It remains stable across Railway deploys.
  appId: process.env.CAPITALGUARD_WEB_APP_ID?.trim() ?? "capitalguard-web",
  cookieSecret: process.env.JWT_SECRET ?? "",
  databaseUrl: process.env.DATABASE_URL ?? "",
  oAuthServerUrl: process.env.OAUTH_SERVER_URL ?? "",
  legacyOAuthEnabled: process.env.CAPITALGUARD_ENABLE_LEGACY_OAUTH === "true",
  ownerOpenId: process.env.OWNER_OPEN_ID ?? "",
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
