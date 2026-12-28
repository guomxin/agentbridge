import { join } from "node:path";
import { conversationCall, digest } from "./conversation-turn.js";
import { readTelegramMedia, supportedTelegramMedia } from "./telegram-media-projection.js";

// Consume only the SDK's matched private reception and its local inbound files.
// Do not run the legacy media publisher, fetch links or stage a native prompt.
export function sharedUpload(event, input, id, replyTo) {
  const meta=event?.metadata || {};
  const paths=meta.mediaPaths?.length ? meta.mediaPaths : meta.mediaPath ? [meta.mediaPath] : [];
  if (!paths.length) return;
  const types=Array.isArray(meta.mediaTypes) ? meta.mediaTypes : [];
  const actual=input.MediaPaths?.length ? input.MediaPaths : input.MediaPath ? [input.MediaPath] : [];
  if (meta.mediaRemoteHost || meta.mediaStagingPending || input.ReplyToIsExternal || input.ExternalReply
      || input.ForwardFrom || input.ForwardedFrom || input.IsForwarded || input.ReplyToForwardedFrom || input.Quote
      || (!replyTo && (input.ReplyToId || input.ReplyToIdFull || event.replyToId || event.replyToIdFull || meta.replyToId))
      || !Array.isArray(paths) || paths.length>4 || !Array.isArray(actual)
      || actual.length !== paths.length || paths.some((p,i)=>typeof p!=="string" || p!==actual[i])) return;
  const files=paths.map((localPath,i)=>({localPath,mimeType:types[i]??meta.mediaType}));
  if (files.some(f=>!supportedTelegramMedia(f.mimeType))) return;
  const extended = files.some(f=>!["application/pdf","image/png","image/jpeg"].includes(f.mimeType));
  // Only a human caption reproduced on both trusted surfaces is eligible.
  const raw=String(input.BodyForCommands || input.RawBody || "").trim();
  const caption=raw && raw===event.content?.trim() && !raw.startsWith("/") && !raw.includes("<media:")
    && !raw.includes("[media attached") && raw.length<=1024 && paths.every(p=>!raw.includes(p)) ? "\n"+raw : "";
  const message="上传共享附件"+caption;
  const group=meta.mediaGroupId || input.MediaGroupId;
  const album=group || files.length>1 ? digest("album:"+(group||id)) : undefined;
  return {message,files,intent:{kind:"media",inputHash:digest(message),count:files.length,...(album?{album}:{}),
    ...(extended?{extendedMedia:true}:{}),...(replyTo?{replyTo}:{})}};
}

export async function appendUpload(api,client,scope,files) {
  const root=join(api.runtime.state.resolveStateDir(),"media","inbound");
  const chunk=192*1024;
  for (const [ordinal,file] of files.entries()) {
    const media=readTelegramMedia(file,root);
    if (media.failure) return;
    const info={...scope,ordinal,mimeType:file.mimeType,fileName:media.fileName,
      size:media.body.length,sha256:media.sha256,parts:Math.ceil(media.body.length/chunk)};
    for (let part=0;part<info.parts;part++) {
      const content=media.body.subarray(part*chunk,(part+1)*chunk).toString("base64");
      const answer=await conversationCall(client,"mediaPart",{...info,part,content});
      if (!answer?.allowed) return;
    }
  }
}
