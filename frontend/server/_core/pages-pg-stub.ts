/** Pages bundle stand-in for the Node `pg` driver: Workers have no TCP
 * sockets, so the Web database is reached through the Neon HTTP backend
 * in server/db.ts. If the pg path is ever selected on Pages it fails with
 * the same bounded unavailable error instead of a platform crash. */
export class Pool {
  constructor() {
    throw new Error("WEB_IDENTITY_STORE_UNAVAILABLE");
  }
}
export default { Pool };
