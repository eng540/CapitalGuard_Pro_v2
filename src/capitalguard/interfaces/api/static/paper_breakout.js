// The existing Mini App session goes only to its own Core preview/confirm routes.
// No persistent browser storage, alternate transport or implicit submission.
const tg = window.Telegram?.WebApp;
const section = document.getElementById('paper-breakout');
if (tg?.initData && section) {
    const fields = ['paper-entry', 'paper-stop', 'paper-target'].map(id => document.getElementById(id));
    const previewButton = document.getElementById('paper-preview');
    const confirmButton = document.getElementById('paper-confirm');
    const status = document.getElementById('paper-result');
    let version = 0;
    let previewed = null;
    let busy = false;
    let complete = false;
    async function coreArmed() {
        // Armed state is internal: it is read from the initData-authenticated
        // channels route, never from the public /ready summary.
        try {
            const response = await fetch(`/api/webapp/channels?initData=${encodeURIComponent(tg.initData)}`, {cache:'no-store'});
            const state = response.ok ? await response.json() : null;
            return state?.ok === true && state?.paper_breakout_armed === true;
        } catch { return false; }
    }
    void coreArmed().then(armed => { section.hidden = !armed; });
    for (const field of fields) field.addEventListener('input', () => {
        version += 1;
        previewed = null;
        confirmButton.disabled = true;
        status.textContent = 'Preview again after changing the levels.';
    });
    async function post(action, payload) {
        const response = await fetch(`/api/webapp/recommendations/${action}`, {
            method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({...payload, initData: tg.initData}), cache: 'no-store',
        });
        if (!response.ok) throw new Error('Core did not accept this request');
        return response.json();
    }
    function setBusy(value) {
        busy = value;
        for (const field of fields) field.disabled = value || complete;
        previewButton.disabled = value || complete;
        confirmButton.disabled = value || complete || !previewed;
    }
    previewButton.addEventListener('click', async () => {
        if (busy || complete) return;
        const [entry, stop, target] = fields.map(field => Number(field.value));
        previewed = null;
        if (![entry, stop, target].every(Number.isFinite) || !(0 < stop && stop < entry && entry < target)) {
            confirmButton.disabled = true;
            status.textContent = 'Enter positive levels with stop below entry and target above it.';
            return;
        }
        const at = version;
        const payload = Object.freeze({asset:'BTCUSDT', side:'LONG', market:'Spot', order_type:'BREAKOUT',
            entry, stop_loss:stop, targets_raw:`${target}@100`, leverage:null, channel_ids:Object.freeze([])});
        setBusy(true);
        try {
            if (!await coreArmed()) {
                status.textContent = 'Core paper breakout is not available.';
                return;
            }
            const {ok, preview, preview_token} = await post('preview', payload);
            if (at !== version) return;
            if (!ok || !preview_token || preview?.order_type !== 'BREAKOUT' || preview?.asset !== 'BTCUSDT'
                || preview?.market !== 'Spot' || preview?.side !== 'LONG'
                || preview?.mode !== 'PREVIEW' || preview?.paper_only !== true
                || preview?.publication?.state !== 'NOT_QUEUED' || preview?.publication?.eligible_channel_count !== 0
                || Number(preview.entry) !== payload.entry || Number(preview.stop_loss) !== payload.stop_loss
                || !Array.isArray(preview.targets) || preview.targets.length !== 1
                || Number(preview.targets[0]?.price) !== target || Number(preview.targets[0]?.close_percent) !== 100) {
                status.textContent = 'Core did not return a matching paper preview. Nothing was saved.';
                return;
            }
            previewed = {payload, token: preview_token, version: at};
            status.textContent = `Core preview: entry ${preview.entry}, stop ${preview.stop_loss}, target ${target}. Nothing has been saved or sent.`;
        } catch {
            status.textContent = 'Core preview is unavailable. Nothing was saved.';
        } finally { setBusy(false); }
    });
    confirmButton.addEventListener('click', async () => {
        if (busy || complete || !previewed || previewed.version !== version) return;
        const {payload, token} = previewed;
        setBusy(true);
        try {
            if (!await coreArmed()) {
                status.textContent = 'Core paper breakout is not available.';
                return;
            }
            const result = await post('confirm', {...payload, preview_token:token});
            if (!result.ok || result.publication?.state !== 'SAVED' || result.publication.queued_delivery_count !== 0) {
                status.textContent = 'Core did not confirm a save without publication. Check before trying again.';
                return;
            }
            complete = true;
            status.textContent = `Paper case saved: ${result.public_ref || 'confirmed'}. No publication queued.`;
        } catch {
            status.textContent = 'Save not confirmed. Retry this same confirmation to keep the same preview.';
        } finally { setBusy(false); }
    });
}
