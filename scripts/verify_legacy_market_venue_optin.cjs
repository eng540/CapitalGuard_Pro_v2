const vm = require('node:vm');
const fs = require('node:fs');
const assert = require('node:assert/strict');
const page = fs.readFileSync('src/capitalguard/interfaces/api/static/create_trade.html','utf8');
const src = page.split('<script>').at(-1).split('</script>')[0];
const body = src.replace(/^[ \t]*(?:addTargetRow\('', 0\)|fetchPrice\(\)|fetchChannels\(\));[ \t]*$/gm,'');
const el = (value='') => ({value, style:{}, innerText:'', className:'', classList:{add(){},remove(){}}});
const elements = {asset:el('BTCUSDT'), livePrice:el(), priceCaption:el(), reviewQuoteRefresh:el(), entry:el(), sl:el('80'), submitBtn:el(), notes:el(), leverage:el('20'),
  optFutures:el(), optSpot:el(), leverageSection:el()};
const targets = [], sent = [], awaiting = [], errors = [], alerts = [];
const makeTarget = (price, percent, marketQuoteKey) => ({dataset:{marketQuoteKey},classList:{add(){},remove(){}},
  price:el(price), percent:el(percent), querySelector(sel){return sel === '.tp-price' ? this.price : this.percent;}});
let clock = 0, submitResponse = {ok:true};
const timers = new Map(); let timerId=0;
const ctx = {URLSearchParams, performance:{now:()=>clock}, Date:class extends Date { static now(){return clock;} },
  setTimeout:(fn,ms)=>{timers.set(++timerId,{fn,at:clock+ms}); return timerId;}, clearTimeout:id=>timers.delete(id), console:{error:e=>errors.push(e)},
  document:{getElementById:id=>elements[id], querySelectorAll:s=>s==='.target-row'?targets:s==='.tp-pct'?targets.map(r=>r.percent):[]},
  window:{Telegram:{WebApp:{expand(){},ready(){},initData:'fixture',close(){},showAlert:t=>alerts.push(t),
    HapticFeedback:{notificationOccurred(){},impactOccurred(){},selectionChanged(){}}}}},
  fetch:(url,options)=> options ? (sent.push([url,JSON.parse(options.body)]),Promise.resolve({ok:true,json:async()=>submitResponse})):
    new Promise(resolve=>awaiting.push({url,resolve}))};
vm.createContext(ctx);
vm.runInContext(body,ctx);
vm.runInContext('runFullValidation=()=>{}; addTargetRow=(...args)=>collect(...args); currentType="MARKET";',Object.assign(ctx,{collect:(...a)=>targets.push(makeTarget(...a))}));
const deliver = (req, data, ok=true)=>req.resolve({ok,json:async()=>data});
const quote = (symbol,market,price,source='venue_only',remaining_ms=750, observed_at='2026-01-01T00:00:00+00:00')=>({symbol,market,price,price_exact:price===null?null:String(price),source,remaining_ms,observed_at,clock_basis:'venue',status:price===null?'unavailable':'available'});
const advance = (dt, serviceTimers=true) => {
  clock += dt;
  if (!serviceTimers) return;
  for (const [id, task] of timers) if (task.at <= clock) {timers.delete(id); task.fn();}
};

(async()=>{
  let poll=ctx.fetchPrice();
  assert.match(awaiting[0].url,/^\/api\/webapp\/price\?symbol=BTCUSDT&market=Futures&quote_scope=venue$/);
  deliver(awaiting.shift(),quote('BTCUSDT','Futures',88,'aggregate'));
  await poll;
  assert.equal(elements.livePrice.innerText,'N/A');
  assert.equal(ctx.getBasePrice(),0);
  ctx.calcRR(2);
  assert.equal(targets.length,0);
  await ctx.publish();
  assert.equal(sent.length,0);

  let old=ctx.fetchPrice();
  ctx.setMarket('SPOT');
  let fresh=ctx.fetchPrice();
  assert.match(awaiting[1].url,/BTCUSDT.*Spot/);
  deliver(awaiting.splice(1,1)[0],quote('BTCUSDT','Spot',104));
  await fresh;
  deliver(awaiting.shift(),quote('BTCUSDT','Futures',99));
  await old;
  assert.equal(ctx.getBasePrice(),104);
  ctx.calcRR(2);
  assert.equal(targets[0].price.value,'152.00');
  assert.match(targets[0].dataset.marketQuoteKey,/BTCUSDT:Spot:LONG/);
  assert.equal(ctx.validateLogic(),true);
  await ctx.publish();
  assert.equal(sent[0][0],'/api/webapp/create');
  assert.equal(sent[0][1].entry,0);
  assert.equal(sent[0][1].reviewed_market_entry,'104');
  assert.equal(sent[0][1].targets_raw,'152.00@100');
  advance(751);
  assert.equal(elements.livePrice.innerText,'N/A');
  assert.equal(ctx.getBasePrice(),0);
  ctx.calcRR(2);
  assert.equal(targets.length,1);
  await ctx.publish();
  assert.equal(sent.length,1);
  assert.equal(awaiting.length,0); // expiration never polls
  poll=ctx.fetchPrice();
  deliver(awaiting.shift(),quote('BTCUSDT','Spot',104,'venue_only',750,'2026-01-01T00:00:01+00:00'));
  await poll;
  assert.equal(ctx.getBasePrice(),104);
  assert.equal(ctx.validateLogic(),false); // old calculated targets are not carried to the new observation


  elements.asset.value='ETHUSDT';
  ctx.debounceFetchPrice();
  assert.equal(ctx.getBasePrice(),0);
  poll=ctx.fetchPrice();
  deliver(awaiting.shift(),quote('ETHUSDT','Spot',110));
  await poll;
  assert.equal(ctx.validateLogic(),false);
  assert.equal(targets[0].price.value,'152.00');
  await ctx.publish();
  assert.equal(sent.length,1);

  poll=ctx.fetchPrice();
  advance(400,false);
  deliver(awaiting.shift(),quote('ETHUSDT','Spot',110,'venue_only',200));
  await poll;
  assert.equal(ctx.getBasePrice(),0); // delay consumes allowance even if callback timer hasn't fired
  poll=ctx.fetchPrice();
  deliver(awaiting.shift(),{symbol:'ETHUSDT',market:'Spot',price:110,status:'available',source:'venue_only'});
  await poll;
  assert.equal(ctx.getBasePrice(),0); // untimed scalar is not tradable
  poll=ctx.fetchPrice();
  deliver(awaiting.shift(),{symbol:'ETHUSDT',market:'Spot',price:null,display_price:109,status:'display_only',source:'venue_only',
    clock_basis:'local_receipt',received_at:'2026-01-01T00:00:00Z',remaining_ms:500});
  await poll;
  assert.match(elements.livePrice.innerText,/109.*display only\)\nReceived.*UTC/);
  assert.equal(elements.priceCaption.innerText,'PRICE OBSERVATION');
  assert.equal(ctx.getBasePrice(),0);
  ctx.calcRR(2);
  assert.equal(targets.length,1);
  await ctx.publish();
  assert.equal(sent.length,1);
  vm.runInContext('clearTimeout(fetchTimeout)', ctx); // direct fixture requests replace the scheduled fetch
  advance(501);
  assert.equal(elements.livePrice.innerText,'N/A');
  assert.equal(awaiting.length,0);
  poll=ctx.fetchPrice();
  deliver(awaiting.shift(),null,false);
  await poll;
  assert.equal(elements.livePrice.innerText,'N/A');
  assert.equal(ctx.getBasePrice(),0);
  targets.length=0;
  poll=ctx.fetchPrice();
  deliver(awaiting.shift(),quote('ETHUSDT','Spot',110));
  await poll;
  ctx.calcRR(2);
  submitResponse={ok:false,error:{code:'MARKET_REVIEW_CHANGED',message:'Review again. Nothing was saved.'}};
  await ctx.publish();
  assert.equal(sent[1][1].reviewed_market_entry,'110');
  assert.equal(elements.livePrice.innerText,'N/A');
  assert.equal(elements.reviewQuoteRefresh.hidden,false);
  assert.equal(awaiting.length,0); // no automatic new price fetch on mismatch
  assert.equal(alerts.at(-1),'Review again. Nothing was saved.');
  await ctx.publish();
  assert.equal(sent.length,2); // can't resubmit the stale review
  poll=ctx.fetchPrice();
  const exact='0.0001234500';
  deliver(awaiting.shift(),{...quote('ETHUSDT','Spot',Number(exact)),price_exact:exact});
  await poll;
  assert.equal(elements.livePrice.innerText,exact);
  assert.equal(ctx.getBasePrice(),0.00012345);
  assert.equal(errors.length,0);
  console.log('Legacy JS isolated: timed observation expiry, no retry/poll, generation-bound calculations, untimed rejection and guarded MARKET POST.');
})().catch(e=>{console.error(e);process.exitCode=1;});
