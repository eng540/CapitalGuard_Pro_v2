import { HISTORICAL_INTAKE_PROCEDURE, MAX_WEB_RPC_BATCH } from "@shared/web-intake";
import express, { type ErrorRequestHandler, type RequestHandler, type Response } from "express";
import {
  clientNetworkKey, INTAKE_JSON_BYTES, ORDINARY_JSON_BYTES,
  type WebResourceLimits, RATE_MESSAGE,
} from "./resource-limits";

const normal = express.json({ limit: ORDINARY_JSON_BYTES, inflate: false });
const intake = express.json({ limit: INTAKE_JSON_BYTES, inflate: false });
export const miniAppJson = normal;

export function rpcRequestBoundary(limits: WebResourceLimits): RequestHandler {
  return (req, res, next) => {
    let calls: string[];
    try { calls = decodeURIComponent(req.path).replace(/^\//, "").split(","); }
    catch { res.sendStatus(400); return; }
    if (calls.length > MAX_WEB_RPC_BATCH || Buffer.byteLength(req.originalUrl) > 24 * 1024) {
      writeRpcBoundaryError(res, 413, -32013, "PAYLOAD_TOO_LARGE", "حجم الطلب أكبر من الحد المسموح. أرسل دفعة أصغر.");
      return;
    }
    if (req.method !== "POST") { next(); return; }
    // tRPC supports other transports, but CapitalGuard mutations only use JSON.
    // Reject unsupported transports here, rather than letting them skip this parser.
    const mediaType = req.get("Content-Type")?.split(";", 1)[0]?.trim().toLowerCase();
    if (mediaType !== "application/json") {
      writeRpcBoundaryError(res, 415, -32015, "UNSUPPORTED_MEDIA_TYPE", "صيغة الطلب غير مدعومة. استخدم JSON.");
      return;
    }

    // Only a standalone intake may use the larger parser. Existing clients
    // that batch it with ordinary mutations keep the ordinary transport cap.
    const isIntake = calls.length === 1 && calls[0] === HISTORICAL_INTAKE_PROCEDURE;
    const permit = limits.enter(isIntake ? "rpcIntake" : "rpcMutation", clientNetworkKey(req));
    if ("retryAfter" in permit) {
      res.setHeader("Retry-After", String(permit.retryAfter));
      writeRpcBoundaryError(res, 429, -32029, "TOO_MANY_REQUESTS", RATE_MESSAGE);
      return;
    }
    res.once("finish", permit.release);
    res.once("close", permit.release);
    // Some hosts pre-parse the request before Express runs. Preserve the same
    // upper bound there, without re-encoding the normal Railway stream.
    if (req.body !== undefined) {
      const cap = isIntake ? INTAKE_JSON_BYTES : ORDINARY_JSON_BYTES;
      let size: number;
      try { size = Buffer.byteLength(JSON.stringify(req.body)); }
      catch { writeRpcBoundaryError(res, 400, -32700, "PARSE_ERROR", "صيغة JSON غير صالحة."); return; }
      if (size > cap) { writeRpcBoundaryError(res, 413, -32013, "PAYLOAD_TOO_LARGE", "حجم الطلب أكبر من الحد المسموح. أرسل دفعة أصغر."); return; }
    }
    const parser = isIntake ? intake : normal;
    parser(req, res, next);
  };
}

function writeRpcBoundaryError(res: Response, httpStatus: number, numeric: number, code: string, message: string) {
  res.setHeader("Cache-Control", "no-store");
  res.status(httpStatus).json({ error: { json: { message, code: numeric, data: { code, httpStatus } } } });
}

/** These errors occur before tRPC parses the request. Never echo the body or provider text. */
export const inputErrorHandler: ErrorRequestHandler = (error, req, res, next) => {
  const known = {
    "entity.too.large": { status: 413, numeric: -32013, code: "PAYLOAD_TOO_LARGE", message: "حجم الطلب أكبر من الحد المسموح. أرسل دفعة أصغر." },
    "encoding.unsupported": { status: 415, numeric: -32015, code: "UNSUPPORTED_MEDIA_TYPE", message: "ترميز الطلب غير مدعوم." },
    "entity.parse.failed": { status: 400, numeric: -32700, code: "PARSE_ERROR", message: "صيغة JSON غير صالحة." },
  } as const;
  const entry = typeof error?.type === "string" && Object.hasOwn(known, error.type) ? known[error.type as keyof typeof known] : undefined;
  if (!entry) { next(error); return; }
  if (req.originalUrl.startsWith("/api/trpc/")) {
    writeRpcBoundaryError(res, entry.status, entry.numeric, entry.code, entry.message);
  } else {
    res.setHeader("Cache-Control", "no-store");
    res.status(entry.status).json({ error: { code: entry.code, message: entry.message } });
  }
};
