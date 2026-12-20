'use strict';
(() => {
  const $ = id => document.getElementById(id);
  const baseFields = ['asset', 'side', 'market', 'order_type', 'stop', 'leverage', 'notes', 'market_slippage_pct'];
  const app = window.Telegram?.WebApp;
  const draft = new URLSearchParams(location.search).get('draft');
  const form = $('editor');
  const frameNames = {'1m':'دقيقة','3m':'٣ دقائق','5m':'٥ دقائق','15m':'١٥ دقيقة','30m':'٣٠ دقيقة','1h':'ساعة','2h':'ساعتان','4h':'٤ ساعات','6h':'٦ ساعات','8h':'٨ ساعات','12h':'١٢ ساعة','1d':'يوم'};
  let baseline, busy = false, saved = false, correction = false;
  function message(text) { const el = $('status'); el.textContent = text; el.hidden = !text; }
  function option(select, value, label) {
    if (value && !Array.from(select.options).some(e => e.value === value)) select.add(new Option(label || value, value));
  }
  function setValue(select, value) { if (select.tagName === 'SELECT') option(select, value); select.value = value ?? ''; }
  function inputFor(labelText, name, value) {
    const label = document.createElement('label'); label.textContent = labelText;
    const el = document.createElement('input'); el.dir = 'ltr'; el.inputMode = 'decimal'; el.maxLength = 48;
    el.className = name; el.autocomplete = 'off'; el.value = value || ''; label.append(el); return label;
  }
  function row(container, level, title, removable = false) {
    const el = document.createElement('div'); el.className = `level-row${removable ? ' level-row--removable' : ''}`;
    el.append(inputFor(`سعر ${title}`, 'price', level?.price), inputFor(`نسبة ${title} (%)`, 'share', level?.share));
    if (removable) {
      const button = document.createElement('button'); button.type = 'button'; button.className = 'remove';
      button.textContent = '×'; button.setAttribute('aria-label', `حذف ${title}`);
      button.addEventListener('click', () => { el.remove(); renameTargets(); refresh(); }); el.append(button);
    }
    container.append(el);
  }
  function renameTargets() {
    Array.from($('target-fields').children).forEach((el, i) => {
      el.querySelectorAll('label')[0].firstChild.nodeValue = `سعر الهدف ${i+1}`;
      el.querySelectorAll('label')[1].firstChild.nodeValue = `نسبة الهدف ${i+1} (%)`;
      el.querySelector('button').setAttribute('aria-label', `حذف الهدف ${i+1}`);
    });
    $('add-target').disabled = $('target-fields').children.length >= 12;
  }
  function renderEntry(entry) {
    const el = $('entry-fields'); el.replaceChildren(); $('entry-mode').value = entry.mode;
    if (entry.mode === 'weighted') {
      row(el, entry.rows?.[0], 'الدخول الأول'); row(el, entry.rows?.[1], 'الدخول الثاني');
    } else {
      const wrap = document.createElement('div'); wrap.className = 'grid-entry';
      wrap.append(inputFor(entry.mode === 'range' ? 'الحد الأول' : 'سعر الدخول', 'price', entry.price));
      if (entry.mode === 'range') wrap.append(inputFor('الحد الثاني', 'other', entry.other));
      el.append(wrap);
    }
  }
  const targets = () => Array.from($('target-fields').children).map(el => ({price: el.querySelector('.price').value.trim(), share: el.querySelector('.share').value.trim()}));
  function entryValues() {
    const mode = $('entry-mode').value, el = $('entry-fields');
    if (mode === 'weighted') return {mode, rows: Array.from(el.children).map(item => ({price:item.querySelector('.price').value.trim(), share:item.querySelector('.share').value.trim()}))};
    if (mode === 'range') return {mode, price:el.querySelector('.price').value.trim(), other:el.querySelector('.other').value.trim()};
    return {mode, price:el.querySelector('.price').value.trim()};
  }
  function fields() {
    const keys = correction ? baseFields.filter(k => !['order_type','market_slippage_pct'].includes(k)) : baseFields;
    return {...Object.fromEntries(keys.map(key => [key, key==='market_slippage_pct' ? norm($(key).value.trim()) : $(key).value.trim()])), entry:entryValues(), targets:targets(),
      stop_condition:$('stop-condition').value === 'close' ? $('stop-frame').value : $('stop-condition').value};
  }
  const equal = (a,b) => JSON.stringify(a) === JSON.stringify(b);
  const delta = current => Object.fromEntries(Object.entries(current).filter(([key,val]) => !equal(val, baseline[key]) && (key!=='market_slippage_pct'||(current.order_type==='MARKET' && val))));
  const norm = value => value.replace(/[٠-٩]/g, digit => String(digit.charCodeAt(0)-1632)).replace(/[۰-۹]/g, digit => String(digit.charCodeAt(0)-1776)).replaceAll('٫','.').replaceAll('٬','');
  const scale = 10n ** 24n;
  const percent = value => `\u2066${value}%\u2069`;
  function number(value) {
    const s = norm(value).replace(/%$|٪$/u, '').trim();
    if (!/^(?:\d{1,22}(?:\.\d{0,24})?|\.\d{1,24})$/.test(s)) return null;
    const [whole, frac=''] = s.split('.');
    return BigInt(whole || '0') * scale + BigInt(frac.padEnd(24,'0') || '0');
  }
  function plain(value) { const whole = value/scale; return String(whole) + ((value%scale) ? '.' + String(value%scale).padStart(24,'0').replace(/0+$/,'') : ''); }
  function tally(el, rows, always) {
    const shares = rows.map(item => number(item.share));
    const valid = shares.every(x => x !== null && x >= 0n && x <= 100n*scale);
    const sum = valid ? shares.reduce((a,b) => a+b, 0n) : null;
    el.hidden = !always; el.classList.toggle('bad', sum !== 100n*scale);
    el.textContent = `المجموع: ${sum === null ? 'غير صالح' : percent(plain(sum))}`;
    return sum;
  }
  function issue(item, changes, tSum, eSum) {
    const entry = item.entry.mode === 'weighted' ? item.entry.rows.map(r=>r.price) : [item.entry.price, ...(item.entry.mode === 'range' ? [item.entry.other] : [])];
    const e = entry.filter(Boolean).map(number), t = item.targets.map(r=>number(r.price));
    const s = item.stop ? number(item.stop) : null, lev = item.leverage ? number(item.leverage) : null;
    if ((changes.entry && e.length !== entry.length) || e.some(x=>x===null||x<=0n) || t.some(x=>x===null||x<=0n) || item.stop && (s===null||s<=0n)) return 'اكتب أسعاراً رقمية موجبة لجميع المستويات المعبأة.';
    if (item.targets.length && tSum !== 100n*scale) return `مجموع نسب الأهداف يجب أن يكون ${percent(100)}.`;
    if (changes.targets && !item.targets.length) return 'أضف هدفاً واحداً على الأقل.';
    if (item.entry.mode === 'weighted' && (eSum !== 100n*scale || item.entry.rows.some(r => (number(r.share) || 0n) <= 0n))) return `مجموع وزني الدخول يجب أن يكون ${percent(100)}، وكلاهما موجب.`;
    if (item.entry.mode === 'range' && e.length === 2 && e[0] === e[1]) return 'أدخل حدين مختلفين لنطاق الدخول.';
    if (item.order_type==='MARKET' && item.market_slippage_pct) {
      const pct=number(item.market_slippage_pct);
      if (!/^[0-9]{1,2}(?:\.[0-9]{1,6})?$/.test(item.market_slippage_pct) || pct===null || pct<scale/100n || pct>scale)
        return 'الانزلاق المسموح بين 0.01% و1.00%، حتى ست منازل عشرية.';
    }
    if (changes.stop_condition && !item.stop_condition) return 'اختر شرط الوقف.';
    if (item.leverage && (lev===null || lev<scale || lev>125n*scale || lev%scale!==0n)) return 'الرافعة يجب أن تكون عدداً صحيحاً بين 1 و125.';
    if (item.market === 'Spot' && (item.side === 'SHORT' || item.leverage)) return 'السوق الفوري يدعم الشراء فقط وبدون رافعة.';
    if (!['LONG','SHORT'].includes(item.side)) return '';
    const long = item.side === 'LONG';
    if (t.some((x,i) => i && (long ? t[i-1]>=x : t[i-1]<=x))) return 'رتّب الأهداف حسب الاتجاه، بدءاً بالأقرب للدخول.';
    if (item.entry.mode === 'weighted' && e.length===2 && (long ? e[0]<=e[1] : e[0]>=e[1])) return 'رتّب الدخول الأول ثم الثاني حسب الاتجاه.';
    const useEntry = item.order_type !== 'MARKET' && !(baseline.market_derived_entry && !changes.entry && (changes.asset || changes.market));
    if (useEntry && s!==null && e.some(x=>long?s>=x:s<=x)) return long ? 'سعر الوقف يجب أن يكون أقل من كل دخول.' : 'سعر الوقف يجب أن يكون أعلى من كل دخول.';
    if (useEntry && t.some(p=>e.some(x=>long?p<=x:p>=x))) return long ? 'الأهداف يجب أن تكون أعلى من كل دخول.' : 'الأهداف يجب أن تكون أقل من كل دخول.';
    return '';
  }
  function refresh() {
    if (!baseline) return;
    const current = fields(), changes = delta(current);
    $('slippage-label').hidden=current.order_type!=='MARKET';
    const tSum = tally($('target-sum'), current.targets,true), eSum = tally($('entry-sum'), current.entry.rows || [], current.entry.mode==='weighted');
    const useText = $('fallback').open;
    const error = useText ? '' : issue(current, changes, tSum, eSum);
    const missing = [];
    if (!useText) {
      if (!current.market) missing.push('السوق Market');
      if (!correction && !current.order_type) missing.push('نوع الطلب');
    }
    const hasChanges = useText ? !!$('fallback-text').value.trim() : !!Object.keys(changes).length;
    const gaps = missing.length ? `ينقص قبل الحفظ: ${missing.join('، ')}.` : '';
    $('fallback-text').disabled = !useText;
    $('validation').textContent = [gaps, error].filter(Boolean).join(' ') || (busy ? 'جارٍ الحفظ…' :
      correction ? 'التأكيد يعيد التحقق ويتابع المحاكاة التاريخية.' : hasChanges ? 'الحفظ يحدّث البطاقة دون نشر.' : useText ? 'أدخل التعديل النصي أولاً.' : 'لا توجد تغييرات للحفظ.');
    $('validation').classList.toggle('error', !!error || !!gaps);
    $('save').disabled = busy || saved || !!error || !!gaps || (!correction && !hasChanges);
  }
  async function request(method, payload = {}) {
    const response = await fetch('/api/webapp/preview-values', {method, headers:{'Content-Type':'application/json'}, body:JSON.stringify({draft,initData:app.initData,...payload}), cache:'no-store'});
    const data = await response.json();
    if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : 'تعذّر تحميل المعاينة.');
    return data;
  }
  $('stop-condition').addEventListener('change', () => { $('time-label').hidden = $('stop-condition').value !== 'close'; refresh(); });
  $('entry-mode').addEventListener('change', () => { renderEntry({mode:$('entry-mode').value}); refresh(); });
  $('add-target').addEventListener('click', () => { const el=$('target-fields'); if (el.children.length < 12) { row(el,{},`الهدف ${el.children.length+1}`,true); renameTargets(); el.lastElementChild.querySelector('.price').focus(); refresh(); } });
  $('fallback').addEventListener('toggle', refresh); form.addEventListener('input', refresh); form.addEventListener('change', refresh);
  form.addEventListener('submit', async event => {
    event.preventDefault(); if ($('save').disabled) return;
    const payload = correction ? {fields:delta(fields()), confirm:true} : $('fallback').open ? {fallback:$('fallback-text').value} : {fields:delta(fields())};
    busy=true; message(correction ? 'جارٍ التأكيد ومتابعة المحاكاة…' : 'جارٍ حفظ التغييرات في البطاقة…'); refresh();
    try {
      await request('PUT', payload); saved=true; form.hidden=true;
      message(correction ? 'تم التأكيد وبدأت متابعة المحاكاة في البوت.' : 'تم تحديث بطاقة المعاينة. لم تُنشر توصية.');
      if (typeof app.close === 'function') app.close();
    } catch(error) { message(error.message || (correction ? 'تعذّر التأكيد. المسودة باقية.' : 'تعذّر تحديث البطاقة.')); }
    finally {busy=false; refresh();}
  });
  (async () => {
    if (!app?.initData || !/^[a-f0-9]{12}$/.test(draft || '')) { message('افتح المحرر من زر تعديل القيم في بطاقة تيليجرام.'); return; }
    if (typeof app.ready === 'function') app.ready();
    try {
      const data=await request('POST');
      correction = data.mode === 'correction';
      if (correction) {
        $('page-title').textContent = 'تعديل القيم عبر صفحة Web';
        $('page-note').textContent = 'عدّل كل القيم هنا أو من أزرار البوت، ثم أكّد لمتابعة المحاكاة التاريخية.';
        $('order-type-label').hidden = true; $('fallback').hidden = true;
        $('save').textContent = '✅ تأكيد القيم ومتابعة المحاكاة';
      }
      baseFields.forEach(key=>setValue($(key),data[key]));
      const frame=$('stop-frame'); frame.add(new Option('اختر الإطار','')); Object.entries(frameNames).forEach(([value,label])=>option(frame,value,label));
      const close = data.stop_condition && data.stop_condition!=='touch';
      $('stop-condition').value=close?'close':data.stop_condition||''; $('time-label').hidden=!close; if(close) setValue(frame,data.stop_condition);
      $('stop-note').hidden=!(data.stop_unread||data.stop_direction); $('stop-note').textContent=data.stop_unread?'شرط الوقف غير مقروء. اختر الشرط لتصحيحه.':data.stop_direction==='BELOW'?'الشرط المقروء: إغلاق دون مستوى الوقف.':'الشرط المقروء: إغلاق فوق مستوى الوقف.';
      $('entry-warning').hidden=!(data.entry_unread||data.market_derived_entry); $('entry-warning').textContent=data.entry_unread?'بعض قيم الدخول غير مقروءة. راجعها قبل الحفظ.':'القيمة المعروضة مأخوذة من شمعة السوق وقت المعاينة.';
      renderEntry(data.entry); data.targets.forEach((item,i)=>row($('target-fields'),item,`الهدف ${i+1}`,true)); renameTargets();
      baseline={...fields(), market_derived_entry:data.market_derived_entry};
      form.hidden=false; message(''); refresh();
    } catch(error) { message(error.message || 'تعذّر تحميل المعاينة.'); }
  })();
})();
