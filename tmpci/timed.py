import sys,time,unittest,collections,json
class R(unittest.TextTestResult):
    T=[]
    def startTest(s,t): s._t=time.perf_counter(); super().startTest(t)
    def stopTest(s,t): R.T.append((time.perf_counter()-s._t,t.id())); super().stopTest(t)
t0=time.perf_counter()
s=unittest.defaultTestLoader.discover('tests',pattern=sys.argv[2] if len(sys.argv)>2 else 'test*.py'); load=time.perf_counter()-t0
r=unittest.TextTestRunner(resultclass=R,verbosity=0,buffer=True).run(s)
json.dump(dict(load=load,total=time.perf_counter()-t0,T=R.T,bad=[t.id()+' '+e.strip().splitlines()[-1][:300] for t,e in r.failures+r.errors],skip=[t.id()+' '+w for t,w in r.skipped]),open(sys.argv[1],'w'))
c=collections.Counter();n=collections.Counter()
for d,i in R.T: m=i.split('.')[0]; c[m]+=d; n[m]+=1
print('load',round(load,1),'total',round(time.perf_counter()-t0,1),'n',len(R.T),'sum',round(sum(c.values()),1))
for m,d in c.most_common(): print(f'{d:7.2f} {n[m]:4d} {m}')
for d,i in sorted(R.T,reverse=True)[:45]: print(f'{d:6.2f} {i}')
