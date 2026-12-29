import {runtimeModelSupported} from "./conversation-runtime.js";
// Standard embedded Gateway only. Use the public media SDK hook for the final
// request. The general runtime completion API accepts string content only.
import {createHash} from "node:crypto";

const hash = x => createHash("sha256").update(x).digest("hex");
function requireValid(ok) {
  if (!ok) throw new Error("Unverified shared page");
}

export function capability(api, pinned) {
  if (!pinned) return null;
  const [provider,model]=pinned.split("/");
  const config=(api.runtime?.config?.current?.() || api.config)?.models?.providers?.[provider];
  const explicit=config?.models?.find(m=>m.id===model);
  // Only OpenAI's reviewed route and configured local loopback providers.
  const supported=runtimeModelSupported(pinned) || /^http:\/\/(?:127\.0\.0\.1|localhost):[0-9]+(?:\/|$)/u.test(config?.baseUrl || "");
  if (!supported) return null;
  return {version:1, model:pinned, protocol:"gateway",images:(!explicit || explicit.input?.includes("image")===true)};
}

export function validatePage(page, allowed) {
  const {proof,prompt,content}=page;
  const expected = proof.format==="image" ? "content,height,mime,prompt,proof,width" : "prompt,proof";
  requireValid(Object.keys(page).sort().join()===expected);
  requireValid(allowed && proof.version===1 && proof.model===allowed.model && proof.protocol==="gateway"
    && typeof prompt==="string" && prompt.trim() && Buffer.byteLength(prompt)<=15000 && hash(prompt)===proof.promptHash
    && Number.isSafeInteger(proof.number) && proof.number>0 && Number.isSafeInteger(proof.page)
    && proof.page>=1 && proof.page<=60 && proof.attempts===1);
  let raw;
  if (proof.format==="image") {
    requireValid(allowed.images && proof.order==="text,image" && page.mime==="image/jpeg"
      && typeof content==="string" && page.width>=1 && page.width<=1600 && page.height>=1 && page.height<=1600);
    raw=Buffer.from(content,"base64");
    requireValid(raw.length<=700000 && raw.toString("base64")===content &&
      raw[0]===255 && raw[1]===216 && raw[2]===255 && raw.at(-2)===255 && raw.at(-1)===217);
  } else {
    requireValid(proof.format==="text" && proof.order==="text" && content===undefined &&
      Number.isSafeInteger(proof.bytes) && proof.bytes>0 && proof.bytes<=12000);
    raw=Buffer.from(prompt).subarray(-proof.bytes);
  }
  requireValid(raw.length===proof.bytes && hash(raw)===proof.sha256);
  return proof;
}

export async function describePage(api,pinned,ticket,active,load=()=>import("openclaw/plugin-sdk/media-understanding")) {
  const page=ticket.media, proof=validatePage(page,capability(api,pinned));
  const [provider,model]=pinned.split("/");
  requireValid(active() && !ticket.history.length && proof.format==="image" && ticket.skillSystem);
  const sdk=await load();
  const url="data:image/jpeg;base64,"+page.content;
  let checked=false;
  const result=await sdk.describeImageWithModelPayloadTransform({
    provider,model,prompt:ticket.skillSystem,buffer:Buffer.from(page.content,"base64"),fileName:"page.jpg",
    mime:page.mime, maxTokens:2048,timeoutMs:85000, cfg:api.runtime?.config?.current?.() || api.config
  }, async (payload,selected) => {
    requireValid(!checked && active() && selected.provider===provider && selected.id===model &&
      selected.input?.includes("image") && payload.model===model && !payload.tools?.length &&
      !payload.previous_response_id && !payload.conversation && payload.store!==true);
    const chat=selected.api==="openai-completions";
    // The embedded SDK names its OAuth transport separately from the API-key
    // transport. Accept that route only for the reviewed model and origin.
    const oauth=selected.api==="openai-chatgpt-responses" && runtimeModelSupported(pinned) &&
      selected.baseUrl==="https://chatgpt.com/backend-api/codex";
    const responses=oauth || ["openai-responses","openai-codex-responses"].includes(selected.api);
    requireValid(chat || responses);
    const input=chat ? payload.messages : payload.input;
    requireValid(Array.isArray(input));
    const users=input.filter(x=>x.role==="user");
    requireValid(users.length===1 && Array.isArray(users[0].content));
    const images=users[0].content.filter(x=>x.type==="input_image" || x.type==="image_url");
    requireValid(images.length===1 && (chat
      ? images[0].type==="image_url" && images[0].image_url?.url===url
      : images[0].type==="input_image" && images[0].image_url===url));
    const user={role:"user",content:chat
      ? [{type:"text",text:page.prompt},{type:"image_url",image_url:{url}}]
      : [{type:"input_text",text:page.prompt},{type:"input_image",image_url:url,detail:"auto"}]};
    const projected=chat
      ? {model,stream:true,messages:[{role:"system",content:ticket.skillSystem},user],max_tokens:2048}
      : {model,stream:true,store:false,instructions:ticket.skillSystem,input:[user]};
    checked=true;
    requireValid(await ticket.check(1,hash(ticket.skillSystem)) && active());
    return projected;
  });
  requireValid(checked && result.model===model && active());
  return result.text;
}
