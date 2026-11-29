#!/usr/bin/env python3
"""Checks that docs quote evidence/central_findings_registry.csv consistently. Run from docs/engineering-takeover:
    python3 evidence/check_registry_consistency.py
Checks: (1) registry row/distinct counts and tier counts; (2) doc 18 section 1 tier lists equal the registry tier members;
(3) every 'F-NN (SEVERITY' or 'F-NN SEVERITY' in docs 00,01,12,13,14,17,18 (doc 15 is a dated work log and doc 19 describes the changes; both are excluded) equals the registry severity, except lines that
describe a change ('was', 'كان', arrow) and the F-53/F-55 merged rows. Exit 1 on any mismatch. It is a regex check, not a semantic review."""
import csv, re, glob, sys
reg = {r['id']: r for r in csv.DictReader(open('evidence/central_findings_registry.csv'))}
bad = 0
merged = {'F-53', 'F-55'}
distinct = [i for i in reg if i not in merged]
print('registry rows', len(reg), 'distinct items', len(distinct))
if len(distinct) != 82: bad += 1; print('MISMATCH distinct != 82')
SEV = r'(HIGH ?/ ?STRATEGIC|MEDIUM-HIGH|MEDIUM-LOW|LOW-MEDIUM|HIGH|MEDIUM|LOW|INFO|STRATEGIC)'
norm = lambda s: s.replace(' ', '')
pat = re.compile(r'(F-\d+b?)[^\n|;,.]{0,6}?\(?\s*' + SEV + r'\b')
skip = re.compile(r'\bwas\b|كان|→|\bearlier\b|السابق|from HIGH|من HIGH|LOW-MEDIUM F-32|MEDIUM F-41')
docs = sorted(glob.glob('1[2-4]-*.md') + glob.glob('17-*.md') + glob.glob('18-*.md') + ['01-Executive-Summary.md', '00-ملخص-تنفيذي.md'])
for d in docs:
    for ln, line in enumerate(open(d).read().split('\n'), 1):
        if skip.search(line): continue
        for m in pat.finditer(line):
            i, s = m.group(1), norm(m.group(2))
            if i in reg and i not in merged and norm(reg[i]['severity']) != s:
                bad += 1; print(f'MISMATCH {d}:{ln} {i} doc={s} registry={reg[i]["severity"]}')
t = open('18-Final-Synthesis.md').read()
for m in re.finditer(r'\*\*(T\d) [^*]+\*\* \((\d+)\): (.*)', t):
    ids = set(re.findall(r'(F-\d+b?) ', m.group(3) + ' '))
    exp = {i for i, r in reg.items() if r['tier'] == m.group(1)}
    ok = ids == exp and int(m.group(2)) == len(exp)
    print(m.group(1), 'doc', m.group(2), 'registry', len(exp), 'OK' if ok else 'MISMATCH')
    bad += (not ok)
print('RESULT', 'FAIL' if bad else 'PASS', bad)
sys.exit(1 if bad else 0)
