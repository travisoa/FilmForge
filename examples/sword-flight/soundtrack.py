"""在项目根目录运行。使用项目作曲库，为筝和笛尾音单独配器，输出纯配乐和波形。"""
import sys,json
from pathlib import Path
import numpy as np
sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'scripts'))
import music as m
base=Path(__file__).resolve().parent
score=json.loads((base/'score.json').read_text())
out=base.parents[1]/'output'/'sword-flight'
out.mkdir(parents=True,exist_ok=True)
sr=m.SR
rng=np.random.default_rng(2712)
freq=lambda s:m.freq(m.note_midi(s))
sec=lambda s:np.arange(round(sr*s))/sr
t=sec(26)
fade=np.cos(np.clip((t-24.85)/1.11,0,1)*np.pi/2)
def save(name,x):
    p=m.versioned(out/(name+'_v1.wav'))
    print(p,'peak, rms dB',20*np.log10([abs(x).max(),np.mean(x*x)**.5]))
    m.write_wav(p,x)
def zheng(name,bend):
    f=freq(name)
    q=sec(2.8)
    pitch=0.064*np.exp(-q*38)+bend*np.interp(q,[0,.14,.28,.48,.68],[0,0,1,.85,0])+.065*np.sin(32*q)*np.clip((q-.22)*4,0,1)
    phase=np.cumsum(2*np.pi*f/sr*2**(pitch/12))
    a=np.zeros_like(q)
    for h,g in enumerate([1,.61,.35,.12,.11,.075,.045,.03,.026,.024,.015],1):
        a+=g*np.sin(h*phase*(1+.000038*h*h))*np.exp(-q*(1.45+.71*(h-1)))
    a+=.08*rng.standard_normal(len(q))*np.exp(-q*210)
    return a*m.adsr(len(a),.002,.15)
bed,_=m.render(score)
strum=m.Track(26)
for bar,line in enumerate(score['zheng_bars']):
    for j,event in enumerate(line.split()):
        b,note=event.split(':')
        st=(4*bar+float(b))*60/score['bpm']
        gain=(.19 if j==0 else .135)*rng.uniform(.82,1.12)*[1,1,1.03,1,.84,.68,.66,.72,.81,.81][bar]
        strum.add(st,zheng(note,.82 if (bar,j) in [(0,2),(1,2),(2,4),(4,2),(6,2)] else 0),gain,-.20+rng.uniform(-.15,.10))
strum.add(23.75,m.flute(freq('D5'),2.25),.246,.1)
theme=.42*bed+(strum.buf+.23*m.reverb(strum.buf,2.1,.5))*fade[:,None]
theme*=.76/abs(theme).max()
save('乘风过金顶',theme)
m.preview(m.versioned(out/'配乐波形_v1.png'),theme,score)
