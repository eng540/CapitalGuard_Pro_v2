import os,re,csv,subprocess,collections
root='src/capitalguard'
mods={}
for dp,_,fs in os.walk('src'):
    for f in fs:
        if f.endswith('.py'):
            p=os.path.join(dp,f); mods[p]=open(p,encoding='utf-8',errors='ignore').read()
def modname(p):
    m=p[len('src/'):-3].replace('/','.')
    return m[:-9] if m.endswith('.__init__') else m
alltext={p:t for p,t in mods.items()}
for dp,_,fs in os.walk('.'):
    if dp.startswith(('./.git','./frontend/node_modules')): continue
    for f in fs:
        if f.endswith('.py') and not dp.startswith('./src'):
            p=os.path.join(dp,f)[2:]; alltext[p]=open(p,encoding='utf-8',errors='ignore').read()
rows=[]
for p,t in sorted(mods.items()):
    if p.endswith('__init__.py') or p.endswith('__main__.py'): continue
    m=modname(p); leaf=m.split('.')[-1]; parent='.'.join(m.split('.')[:-1])
    pat=re.compile(r'(\b'+re.escape(m)+r'\b)|(from\s+'+re.escape(parent)+r'\s+import[^\n]*\b'+re.escape(leaf)+r'\b)|(from\s+\.+\s*import[^\n]*\b'+re.escape(leaf)+r'\b)|(from\s+\.'+re.escape(leaf)+r'\b)')
    src_imp=[q for q,tt in mods.items() if q!=p and pat.search(tt)]
    test_imp=[q for q,tt in alltext.items() if q.startswith(('tests/','scripts/')) and pat.search(tt)]
    rows.append((p,t.count('\n')+1,len(src_imp),len(test_imp)))
with open('/tmp/ledger_src.csv','w',newline='') as f:
    w=csv.writer(f); w.writerow(['file','loc','src_importers','test_or_script_importers']); w.writerows(rows)
print(len(rows),'modules; LOC',sum(r[1] for r in rows))
print('NO importers in src (orphan candidates):')
for r in rows:
    if r[2]==0: print(' ',r[0],r[1],'tests:',r[3])
