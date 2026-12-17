/** Native, server-rendered controls shared by the generic and dated public verifier. */
export const evidenceControlStyles = `
.cg-evidence-form{--cg-evidence-surface:#101d30;--cg-evidence-input:#071020;--cg-evidence-ink:#ecf2fc;--cg-evidence-border:#70869f;--cg-evidence-accent:#a8f1fd;--cg-evidence-radius:.55rem;--cg-evidence-gap:.75rem;--cg-evidence-target:44px;background:var(--cg-evidence-surface);padding:clamp(.75rem,4vw,1.25rem)}
.cg-evidence-field+ .cg-evidence-field{margin-block-start:var(--cg-evidence-gap)}
.cg-evidence-label{font-weight:650;margin-block:0 .35rem}
.cg-evidence-input,.cg-evidence-action,.cg-evidence-input::file-selector-button{min-block-size:var(--cg-evidence-target);border-radius:var(--cg-evidence-radius);font:inherit}
.cg-evidence-input{min-inline-size:0;max-inline-size:100%;background:var(--cg-evidence-input);color:var(--cg-evidence-ink);border:1px solid var(--cg-evidence-border);padding:.5rem .65rem}
.cg-evidence-input[type=file]{padding:.25rem;overflow:hidden;text-overflow:ellipsis}
.cg-evidence-input::file-selector-button{background:var(--cg-evidence-surface);color:var(--cg-evidence-ink);border:1px solid var(--cg-evidence-border);margin-inline-end:var(--cg-evidence-gap);padding-inline:.65rem;cursor:pointer}
.cg-evidence-action{margin-block-start:1rem;background:var(--cg-evidence-accent);color:var(--cg-evidence-input);font-weight:750}
.cg-evidence-input:focus-visible,.cg-evidence-action:focus-visible{outline:3px solid var(--cg-evidence-accent);outline-offset:3px}
.cg-evidence-result:not(:empty){border:1px solid var(--cg-evidence-border);border-inline-start:.25rem solid var(--cg-evidence-border);border-radius:var(--cg-evidence-radius);padding:.55rem .75rem;color:var(--cg-evidence-ink)}
.cg-evidence-result[data-state=checking]:not(:empty){border-inline-start-color:var(--cg-evidence-accent)}
.cg-evidence-result[data-state=match]:not(:empty){border-inline-start-color:#76e6b3}
.cg-evidence-result[data-state=invalid]:not(:empty),.cg-evidence-result[data-state=mismatch]:not(:empty),.cg-evidence-result[data-state=unavailable]:not(:empty){border-inline-start-color:#f6bb79}
@media(max-width:32rem){.cg-evidence-action{inline-size:100%}}
`;

const escapeText = (text: string) => text.replace(/[&<>"']/g, char => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"})[char]!);

type EvidenceField = {id: "artifact"; type: "file"} | {id: "expected"; type: "digest"};

export function evidenceField(field: EvidenceField, label: string) {
  const attrs = field.type === "file"
    ? 'type="file" required'
    : 'type="text" dir="ltr" required minlength="64" maxlength="64" inputmode="text" autocomplete="off" spellcheck="false"';
  return `<div class="cg-evidence-field"><label class="cg-evidence-label" for="${field.id}">${escapeText(label)}</label><input id="${field.id}" ${attrs} class="cg-evidence-input"></div>`;
}

export function evidenceSubmit(label: string) {
  return `<button type="submit" class="cg-evidence-action">${escapeText(label)}</button>`;
}

export function evidenceResult() {
  // An output gives results a stable live region across generic and dated forms.
  return '<output id="result" class="cg-evidence-result" data-state="idle" aria-live="polite" dir="auto"></output>';
}
