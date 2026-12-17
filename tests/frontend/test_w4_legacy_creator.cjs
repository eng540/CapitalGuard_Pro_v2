const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const test = require('node:test');
const {createContext, runInContext} = require('node:vm');

const html = readFileSync('src/capitalguard/interfaces/api/static/create_trade.html', 'utf8');
const script = html.match(/<script>\s*(const tg =[\s\S]*?)<\/script>/)[1];
const ref = `preview-v1-${'a'.repeat(64)}`;
const preview = {attempt_ref: ref, preview_token: 'signed-preview', ok: true, preview: {
    asset: 'ETHUSDT', market: 'Futures', side: 'SHORT', order_type: 'STOP_MARKET',
    entry: '100.0001', stop_loss: '105.0002', targets: [{price: '90.0003', close_percent: 100}],
    publication: {channels: [{title: 'Fixture channel'}]}, leverage_x: 4, notes: 'Fixture note',
}};

function mount(request) {
    const dom = Object.fromEntries(['submissionStatus','submitBtn','recoveryRetry'].map(id => [id, {}]));
    const context = createContext({window: {Telegram: {WebApp: {}}, sessionStorage: {getItem: () => ref}},
        document: {getElementById: id => dom[id]}, fetch: request, setTimeout: () => 1, clearTimeout: () => {}});
    runInContext(script, context);
    runInContext(`tg.initData = 'fixture';
        validateLogic = () => true;
        runFullValidation = () => {};
        collectSubmission = () => ({asset: 'ETHUSDT'});`, context);
    return {dom, evaluate: code => runInContext(code, context)};
}

test('mounted legacy composer shows the same Core market, side, type, and exact review values', async () => {
    const calls = [];
    const app = mount(async url => { calls.push(url); return {ok: true, json: async () => preview}; });
    // Exercise the real publish flow, faking only the surrounding form and Core response.
    await app.evaluate('if (typeof w4RecoveryBlocked !== "undefined") w4RecoveryBlocked = false; publish()');
    assert.deepEqual(calls, ['/api/webapp/recommendations/preview']);
    const text = app.dom.submissionStatus.textContent;
    for (const value of ['ETHUSDT', 'Futures', 'SHORT', 'STOP_MARKET', '100.0001', '105.0002', '90.0003', 'Fixture channel', 'Fixture note']) {
        assert.ok(text.includes(value), `missing canonical preview value ${value}`);
    }
});

test('mounted legacy composer blocks preview until the actor-owned previous result is resolved', async () => {
    const calls = [];
    let resolveAttempt;
    const pending = new Promise(resolve => { resolveAttempt = resolve; });
    const app = mount(async url => { calls.push(url); if (url.endsWith('/attempt')) return pending; return {ok: true, json: async () => preview}; });
    const recovering = app.evaluate('w4RecoveryKey = "cg-create-outcome:telegram:123"; recoverPriorAttempt()');
    await app.evaluate('publish()');
    assert.deepEqual(calls, ['/api/webapp/recommendations/attempt']);
    resolveAttempt({ok: true, json: async () => ({ok: true, state: 'SAVED', confirmation: {public_ref: 'REC-FIXTURE'}})});
    await recovering;
    assert.match(app.dom.submissionStatus.textContent, /REC-FIXTURE/);
    await app.evaluate('publish()');
    assert.deepEqual(calls, ['/api/webapp/recommendations/attempt', '/api/webapp/recommendations/preview']);
});


for (const venue of ['SPOT','FUTURES']) {
    test(`Telegram Mini App ${venue} sends signed MARKET entry even when indicative price differs`, async () => {
        const calls = [];
        const response = {...preview, preview: {...preview.preview, market: venue, side:'LONG', order_type:'MARKET',
            entry:'100.01', stop_loss:'90', targets:[{price:'120',close_percent:100}], notes:'', leverage_x:null,
            market_entry_band:{min:'99',max:'101'}, market_review_expires_at:new Date(Date.now()+600_000).toISOString(),
            market_entry_band_width_pct:'1.9998', publication:{eligible_channel_count:1,channels:[{id:5,title:'Fixture channel'}]}}};
        const app = mount(async (url, init) => {
            calls.push({url, body:JSON.parse(init.body)});
            return {ok:true, json:async()=>url.endsWith('/preview') ? response : {ok:true,public_ref:'REC-FIXTURE'}};
        });
        app.evaluate(`w4RecoveryBlocked=false; currentType='MARKET'; currentMarket='${venue}';
            activeVenueQuote=()=>({price:100,priceExact:'100'});
            collectSubmission=()=>({asset:'ETHUSDT', market:'${venue}',side:'LONG',order_type:'MARKET',entry:0,stop_loss:90,
                targets_raw:'120@100',notes:'',channel_ids:[5],market_entry_band:{min:'99',max:'101'}});`);
        await app.evaluate('publish()');
        await app.evaluate('publish()');
        assert.equal(calls[1].url, '/api/webapp/recommendations/confirm');
        assert.equal(calls[1].body.reviewed_market_entry, '100.01');
        assert.deepEqual(calls[1].body.market_entry_band, {min:'99',max:'101'});
    });
}
