import json,glob,collections,sys
fs=sorted(glob.glob('art/*/new*.json')); D=[json.load(open(f)) for f in fs]
bad=collections.Counter(b for d in D for b in d['bad']); skip=collections.Counter(b for d in D for b in d['skip'])
def tab(D):
    a=collections.defaultdict(list)
    for d in D:
        for t,i in d['T']: a[i].append(t)
    m={i:sum(v)/len(v) for i,v in a.items()}; mod=collections.defaultdict(float)
    for i,v in m.items(): mod[i.split('.')[0]]+=v
    return m,mod,a
m,mod,a=tab(D)
def out(title,lines): print(f'::notice title={title}::'+'%0A'.join(lines))
out('runs',[f"{len(D)} runs total "+' '.join(f"{d['total']:.0f}" for d in D)+f" load {D[0]['load']:.1f} n {len(D[0]['T'])}"]+['BAD']+[f'{n} {b}' for b,n in bad.items()]+['SKIP']+[f'{n} {b}' for b,n in skip.items()])
O=json.load(open(glob.glob('art/*/old.json')[0])); om,omod,_=tab([O])
out('modules',[f"old total {O['total']:.0f} n {len(O['T'])}"]+[f'{v:.2f} old {omod.get(k,0):.2f} {k}' for k,v in sorted(mod.items(),key=lambda x:-x[1])])
out('tests',[f'{v:.2f} max {max(a[i]):.2f} old {om.get(i,-1):.2f} {i}' for i,v in sorted(m.items(),key=lambda x:-x[1])[:110]])
