import { createHash } from "node:crypto";
import { unlink } from "node:fs/promises";
import path from "node:path";
import { checkedReceipt, singleAttemptConfig } from "./workspace-query-delivery.js";

const MAX_BYTES = 25 * 1024 * 1024;
const TYPES = new Map([[".pdf","application/pdf"], [".jpg","image/jpeg"], [".jpeg","image/jpeg"],
  [".png","image/png"], [".webp","image/webp"], [".csv","text/csv"], [".json","application/json"]]);

function checkedFile(file) {
  const contentType = file?.contentType === "text/csv; charset=utf-8" ? "text/csv" : file?.contentType;
  if (typeof contentType !== "string" || typeof file.id !== "string" || !/^[\w-]{1,128}$/.test(file.id) ||
      typeof file.filename !== "string" || !file.filename.isWellFormed() || !file.filename.trim() ||
      [...file.filename].length > 255 || /[/\\\p{Cc}\p{Cf}]/u.test(file.filename) ||
      TYPES.get(path.extname(file.filename).toLowerCase()) !== contentType || typeof file.contentBase64 !== "string" ||
      file.contentBase64.length > 4 * Math.ceil(MAX_BYTES / 3)) return;
  const body = Buffer.from(file.contentBase64, "base64");
  if (!body.length || body.length > MAX_BYTES || body.toString("base64") !== file.contentBase64 ||
      createHash("sha256").update(body).digest("hex") !== file.sha256) return;
  return {body,contentType};
}

// Central reserves each file exactly once. Stop the batch on any ambiguous
// outcome, including a lost ACK after a successful upload.
export async function sendSharedFiles({files, source, sourceId, textReceipt, current, adapter, coordinator, api}) {
  const receipts = new Set([Number(sourceId), textReceipt]), seen = new Set();
  for (let i = 0; i < files.count && current(); i++) {
    const claim = await files.claim();
    if (claim?.allowed !== true || !current()) return;
    const file = claim.file, material = checkedFile(file);
    if (!material || seen.has(file.id)) return;
    seen.add(file.id);
    const {body,contentType} = material;
    const saved = await coordinator.saveMediaBufferImpl(body, contentType, "inbound", MAX_BYTES, file.filename);
    if (typeof saved?.path !== "string" || !path.isAbsolute(saved.path)) return;
    let receipt, invalid = false;
    const capture = result => {
      const id = checkedReceipt(result, source.route);
      if (!id || receipts.has(id) || receipt && receipt !== id) invalid = true;
      else receipt = id;
    };
    try {
      if (!current() || saved.size !== body.length) return;
      const result = await coordinator.withNativeDirectDelivery(source.sessionKey, () => {
        if (!current()) return;
        return adapter.sendPayload({
          cfg:singleAttemptConfig(api.config), ...source.route, replyToId:sourceId, forceDocument:true,
          text:"", payload:{text:"",mediaUrl:saved.path}, mediaLocalRoots:[path.dirname(saved.path)],
          mediaReadFile:async requested => {
            if (!current() || typeof requested !== "string" || path.resolve(requested) !== path.resolve(saved.path))
              throw Error("SHARED_DOCUMENT_UNAVAILABLE");
            return Buffer.from(body);
          },
          onDeliveryResult:capture,
        });
      });
      if (!receipt || result?.messageId != null) capture(result);
    } catch {
      // A verified delivery callback remains authoritative after an SDK error.
    } finally {
      await unlink(saved.path).catch(() => {});
    }
    if (invalid || !receipt || !current()) return;
    receipts.add(receipt);
    const ack = await files.ack({fileId:file.id, sha256:file.sha256, messageId:receipt});
    if (ack?.allowed !== true) return;
  }
}
