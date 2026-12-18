import React, { useState, type FormEvent } from "react";
import { channelAuditCopy as copy } from "@shared/arabic-user-copy.generated";
import { inspectTelegramAuditLink, type TelegramAuditLink } from "@/lib/telegram-audit-link";
import { Button } from "@/components/ui/button";

export function ChannelAuditLinkCheck({ sourceUri, onUseAsSource }: { sourceUri: string; onUseAsSource: (uri: string) => void }) {
  const [value, setValue] = useState("");
  const [result, setResult] = useState<TelegramAuditLink | null>(null);
  const supported = result?.kind === "public-profile" || result?.kind === "public-post";
  const sourceAdded = supported && result.uri === sourceUri;
  const feedback = result?.kind === "invalid" ? copy.invalidLink : result?.kind === "private" ? copy.privateLink : null;

  const check = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const inspected = inspectTelegramAuditLink(value);
    setResult(inspected);
    // Do not transfer invite tokens or private post identifiers into the intake form.
    if (inspected.kind === "private") setValue("");
  };

  return (
    <section aria-labelledby="channel-link-heading" className="rounded-3xl border border-white/10 bg-card/70 p-5">
      <h2 id="channel-link-heading" className="text-lg font-semibold">{copy.heading}</h2>
      <p className="mt-2 max-w-3xl text-sm leading-6 text-muted-foreground">{copy.intro}</p>
      <form onSubmit={check} className="mt-4 flex flex-col gap-3 sm:flex-row sm:items-end">
        <label className="min-w-0 flex-1 text-sm text-muted-foreground">
          {copy.inputLabel}
          <input
            type="text"
            inputMode="url"
            dir="ltr"
            autoComplete="off"
            spellCheck={false}
            aria-describedby={result ? "channel-link-result" : undefined}
            aria-invalid={result?.kind === "invalid" || undefined}
            maxLength={250}
            placeholder="https://t.me/…"
            value={value}
            onChange={event => { setValue(event.target.value); setResult(null); }}
            className="mt-2 w-full rounded-xl border border-white/10 bg-slate-950/70 px-3 py-2 text-sm text-foreground"
          />
        </label>
        <Button type="submit" variant="outline" disabled={!value.trim()}>{copy.checkLabel}</Button>
      </form>
      <div id="channel-link-result" role="status" className={result ? "mt-4 space-y-3 rounded-xl border border-white/10 bg-white/[.025] px-4 py-3 text-sm leading-6" : undefined}>
        {feedback && <p>{feedback}</p>}
        {supported && <>
          <p className="font-medium">{copy.linkShapeOnly.title}</p>
          <p>{copy.linkShapeOnly.detail}</p>
          {result.kind === "public-post" && <p>{copy.messageLink}</p>}
          <p><bdi dir="ltr" className="break-all font-mono text-xs text-cyan-200">{result.uri}</bdi></p>
        </>}
        {result && result.kind !== "invalid" && <>
          <p>{copy.noAuditedMessages}</p>
          <p className="text-muted-foreground">{copy.notFullChannel}</p>
        </>}
        {sourceAdded && <p className="text-cyan-200">{copy.sourceAdded}</p>}
      </div>
      {supported && <Button type="button" size="sm" variant="secondary" className="mt-3" onClick={() => onUseAsSource(result.uri)}>
        {copy.useAsSource}
      </Button>}
    </section>
  );
}
