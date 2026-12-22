const assert = require('node:assert/strict');
const test = require('node:test');
const {readFileSync} = require('node:fs');
const {runInNewContext} = require('node:vm');
const script = readFileSync('src/capitalguard/interfaces/api/static/paper_breakout.js', 'utf8');
function fixture({init = 'synthetic-signed-envelope', armed = true, allow = true, previewChanges = {}}={}) {
    const ids = ['paper-breakout','paper-entry','paper-stop','paper-target','paper-preview','paper-confirm','paper-result'];
    const dom = Object.fromEntries(ids.map(id => [id,{hidden:true,disabled:id==='paper-confirm',listeners:{},addEventListener(k,fn){this.listeners[k]=fn;}}]));
    dom['paper-entry'].value='100'; dom['paper-stop'].value='90'; dom['paper-target'].value='120';
    const requests=[];
    let currentArmed=armed, rejectNext=false;
    runInNewContext(script,{window:{Telegram:{WebApp:{initData:init}}},document:{getElementById:id=>dom[id]},crypto:{randomUUID:()=> 'synthetic-stable-request-key'},fetch:async (url, options) => {
        // Stage 4: armed state comes only from the initData-authenticated
        // channels route (paper_breakout_armed), never the public /ready.
        if(url.startsWith('/api/webapp/channels?initData=')) return {ok:true,json:async()=>({ok:true,paper_breakout_armed:currentArmed,channels:[]})};
        if(url==='/ready') return {ok:false,json:async()=>({status:'ok'})};
        const payload=JSON.parse(options.body); requests.push({url,payload});
        if(url.endsWith('/preview')) return {ok:allow,json:async()=>({ok:true,preview_token:"synthetic-core-preview",preview:{order_type:'BREAKOUT',asset:'BTCUSDT',market:'Spot',side:'LONG',mode:'PREVIEW',paper_only:true,entry:String(payload.entry),stop_loss:String(payload.stop_loss),targets:[{price:payload.targets_raw.split('@')[0],close_percent:100}],publication:{state:'NOT_QUEUED',eligible_channel_count:0},...previewChanges}})};
        if(rejectNext){rejectNext=false;throw Error('synthetic network failure');}
        return {ok:true,json:async()=>({ok:true,public_ref:'PAPER-FIXTURE',publication:{state:'SAVED',queued_delivery_count:0}})};
    }});
    return {dom,requests, ready:()=>new Promise(resolve=>setImmediate(resolve)), halt:()=>{currentArmed=false;}, fail:()=>{rejectNext=true;}};
}
test('no stored auth or route exposed without the current session and armed Core',async()=>{
    const absent=fixture({init:''}); await absent.ready(); assert.ok(absent.dom['paper-breakout'].hidden); assert.equal(absent.requests.length,0);
    const off=fixture({armed:false}); await off.ready(); assert.ok(off.dom['paper-breakout'].hidden);
    await off.dom['paper-preview'].listeners.click(); assert.equal(off.requests.length,0);
});
test('Core denial cannot unlock confirmation',async()=>{
    const x=fixture({allow:false}); await x.ready(); await x.dom['paper-preview'].listeners.click();
    assert.ok(x.dom['paper-confirm'].disabled); await x.dom['paper-confirm'].listeners.click(); assert.equal(x.requests.length,1);
});
test('only frozen approved paper payload on explicit confirm, retries stable, no audience',async()=>{
    const x=fixture(); await x.ready(); assert.ok(!x.dom['paper-breakout'].hidden);
    await x.dom['paper-preview'].listeners.click(); assert.equal(x.requests.length,1);
    x.dom['paper-entry'].value='101'; x.dom['paper-entry'].listeners.input(); await x.dom['paper-confirm'].listeners.click();
    assert.equal(x.requests.length,1); await x.dom['paper-preview'].listeners.click(); x.fail();
    await x.dom['paper-confirm'].listeners.click(); await x.dom['paper-confirm'].listeners.click();
    const [a,b]=x.requests.filter(r=>r.url.endsWith('/confirm')); assert.deepEqual(a,b);
    assert.deepEqual(a.payload.channel_ids,[]); assert.equal(a.payload.entry,101); assert.equal(a.payload.order_type,'BREAKOUT');
    assert.equal(a.payload.initData,'synthetic-signed-envelope'); assert.equal(a.payload.preview_token,'synthetic-core-preview'); assert.ok(x.dom['paper-confirm'].disabled);
});


test('different Core entry, stop, target, allocation, or publication cannot unlock confirm',async()=>{
    for (const previewChanges of [{entry:'101'},{stop_loss:'91'},{targets:[{price:'121',close_percent:100}]},
        {targets:[{price:'120',close_percent:50}]},{paper_only:false},{publication:{state:'NOT_QUEUED',eligible_channel_count:1}},{publication:{state:'QUEUED'}}]) {
        const x=fixture({previewChanges}); await x.ready(); await x.dom['paper-preview'].listeners.click();
        assert.ok(x.dom['paper-confirm'].disabled); await x.dom['paper-confirm'].listeners.click();
        assert.equal(x.requests.length,1);
    }
});
