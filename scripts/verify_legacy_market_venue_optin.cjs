const vm = require('node:vm');
const fs = require('node:fs');
const assert = require('node:assert/strict');
const page = fs.readFileSync('src/capitalguard/interfaces/api/static/create_trade.html','utf8');
const src = page.split('<script>').at(-1).split('</script>')[0];
const body = src.replace(/^[ \t]*(?:addTargetRow\('', 0\)|fetchPrice\(\)|fetchChannels\(\));[ \t]*$/gm,'');
const el = (value='') => ({value, style:{}, innerText:'', className:'', classList:{add(){},remove(){}}});
const elements = {asset:el('BTCUSDT'), livePrice:el(), entry:el(), sl:el('80'), submitBtn:el(), notes:el(), leverage:el('20'),
  optFutures:el(), optSpot:el(), leverageSection:el()};
const targets = [], sent = [], awaiting = [], errors = [], alerts = [];
const makeTarget = (price, percent, marketQuoteKey) => ({dataset:{marketQuoteKey},classList:{add(){},remove(){}},
  price:el(price), percent:el(percent), querySelector(sel){return sel === '.tp-price' ? this.price : this.percent;}});
const ctx = {URLSearchParams, setTimeout:()=>1, clearTimeout(){}, console:{error:e=>errors.push(e)},
  document:{getElementById:id=>elements[id], querySelectorAll:s=>s==='.target-row'?targets:s==='.tp-pct'?targets.map(r=>r.percent):[]},
  window:{Telegram:{WebApp:{expand(){},ready(){},initData:'fixture',close(){},showAlert:t=>alerts.push(t),
    HapticFeedback:{notificationOccurred(){},impactOccurred(){},selectionChanged(){}}}}},
  fetch:(url,options)=> options ? (sent.push([url,JSON.parse(options.body)]),Promise.resolve({ok:true,json:async()=>({ok:true})})):
    new Promise(resolve=>awaiting.push({url,resolve}))};
vm.createContext(ctx);
vm.runInContext(body,ctx);
vm.runInContext('runFullValidation=()=>{}; addTargetRow=(...args)=>collect(...args); currentType="MARKET";',Object.assign(ctx,{collect:(...a)=>targets.push(makeTarget(...a))}));
const deliver = (req, data, ok=true)=>req.resolve({ok,json:async()=>data});
const quote = (symbol,market,price,source='venue_only')=>({symbol,market,price,source,status:price===null?'unavailable':'available'});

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
  assert.equal(sent[0][1].targets_raw,'152.00@100');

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
  deliver(awaiting.shift(),null,false);
  await poll;
  assert.equal(elements.livePrice.innerText,'N/A');
  assert.equal(ctx.getBasePrice(),0);
  assert.equal(errors.length,0);
  console.log('Legacy JS isolated: reject aggregate/unavailable; honor market and request order; protect computed targets and keep original POST entry.');
})().catch(e=>{console.error(e);process.exitCode=1;});
