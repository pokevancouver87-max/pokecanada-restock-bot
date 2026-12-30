import json,re,gzip,sys,urllib.request as u
from concurrent.futures import ThreadPoolExecutor as T
def g(x):
    r=u.urlopen(u.Request(x,headers={'User-Agent':'PokeCanadaRestockBot/1.0','Accept-Encoding':'gzip'}),timeout=20);b=r.read()
    if r.headers.get('Content-Encoding')=='gzip':b=gzip.decompress(b)
    return json.loads(b)
def f(d):
    h=d if d.count('.')>1 else d
    for b in (['https://'+h,'https://www.'+h] if not h.startswith(('www.','store.')) else ['https://'+h]):
        try:
            if 'products' not in g(b+'/products.json?limit=1'):continue
            try:m=g(b+'/meta.json')
            except Exception:m={}
            c=[]
            for p in range(1,9):
                q=g(b+f'/collections.json?limit=250&page={p}')['collections'];c+=q
                if len(q)<250:break
            k=[(x['handle'],x.get('products_count',0)) for x in c if re.search('pok[eé]|sealed|scell',x['handle']+x['title'],re.I) and not re.search('single|graded|slab|japan|chinese|korean|sleeve|binder|plush|psa|one-piece|magic|mtg|lorcana|yugioh|yu-gi',x['handle'],re.I) and x.get('products_count',0)>3]
            k.sort(key=lambda x:(-('seal' in x[0])-('pok' in x[0]),-x[1]))
            return f"{b[8:]} | {m.get('city','?')},{m.get('province','?')},{m.get('currency','?')} | "+' '.join(f'{a}:{n}' for a,n in k[:7])
        except Exception as e:r=type(e).__name__+str(getattr(e,'code',''))
    return '- '+d+' '+locals().get('r','no')
D=sys.stdin.read().split()
o=list(T(8).map(f,D));ok=[x for x in o if x[0]!='-']
open('/tmp/probe.txt','w').write('\n'.join(ok)+'\n\n'+', '.join(x[2:] for x in o if x[0]=='-')+'\n')
print(len(ok),'of',len(D),'readable')
