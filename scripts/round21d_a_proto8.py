# -*- coding: utf-8 -*-
"""原型 v8：需求覆盖硬闸门（实体/属性/数值/单位）对召回的真实代价。"""
import json, os, re, sys, math
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from src.rag import dimensions as DIMS
from src.rag import retrieval as RET

D = os.path.join("reports", "phase-01", "round21d-a-candidates.json")
subs = json.load(open(D, encoding="utf-8"))["subs"]
CJK = re.compile(r"[\u4e00-\u9fff]")
ASCIIW = re.compile(r"[A-Za-z][A-Za-z0-9_\-]{1,}")
NUM = re.compile(r"\d+(?:\.\d+)?\s*(?:[a-zA-Z%°℃]{1,6}|[个条根点次米秒分时天年欧伏安瓦牛转])?")
STOP = set("的了和与及是在有对为把被从到对于把将如何什么怎么哪些哪个一般可以需要应该")
TALK = ("我们","你们","大家","课堂","学生","教师","同学","教学","建议")

def norm(s):
    s=re.sub(r"\s+","",(s or "").lower()); return re.sub(r"\s+","",s)
def bigrams(s): return [s[i:i+2] for i in range(len(s)-1) if CJK.fullmatch(s[i]) and CJK.fullmatch(s[i+1])]
def clean(q): return re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]","",q or "")
def body_of(c): return (c.get("context_text") or "")+" "+(c.get("body_text") or "")
def fulltext(c): return (c.get("heading") or "")+" "+body_of(c)+" "+(c.get("notes_text") or "")
def qterms(q): return [b for b in bigrams(clean(q)) if not (set(b)&STOP)]
def talk(c):
    t=norm(fulltext(c)); n=len(t) or 1
    return sum(t.count(w) for w in TALK)/float(n)

def requirement_gate(q, c):
    """返回 (passed, why)。失败 = 不满足问句的具体要求（不是主题相关就放行）。"""
    t = norm(body_of(c)) + norm(c.get("notes_text") or "")
    ft = t
    # 1) 问句里的 ASCII 专名（MoveL/LM317/RobotStudio）必须出现在候选里
    names = set(ASCIIW.findall(q or ""))
    if names:
        low = ft.lower()
        miss = [n for n in names if n.lower() not in low]
        if miss and len(miss) == len(names):
            return False, "ENTITY_NOT_IN_CANDIDATE"
    # 2) 问句里的具体数值（9V/220V/0.3V）必须出现
    nums = [n for n in NUM.findall(q or "") if re.search(r"\d", n)]
    nums = [n for n in nums if not re.fullmatch(r"\d{1,2}", n.strip())]
    if nums:
        if not any(re.sub(r"\s+","",n).lower() in ft.lower() for n in nums):
            return False, "NUMBER_NOT_IN_CANDIDATE"
    # 3) 问值型 + 属性维度：候选必须覆盖至少一个核心维度
    dims = DIMS.extract_dimensions(q)
    if dims and DIMS.is_value_question(q) and not DIMS.is_concept_question(q) and not DIMS.is_calculation_question(q):
        core, mod = DIMS.split_dimensions(dims)
        check = core if core else mod
        if check:
            covd = [d for d in check if DIMS.dimension_covered(d, t)]
            if not covd:
                return False, "DIMENSION_NOT_COVERED"
    return True, "OK"

def idf_map(cands):
    N=len(cands); df={}
    for c in cands:
        for b in set(bigrams(norm(body_of(c)))):
            df[b]=df.get(b,0)+1
    return {b: math.log((N+1.0)/(v+1.0))+1.0 for b,v in df.items()}

def cov_w(q,c,idf):
    terms=qterms(q); tn=norm(body_of(c))
    if not terms: return 0.0
    tw=got=0.0
    for b in terms:
        w=idf.get(b,1.0); tw+=w
        if b in tn: got+=w
    return got/tw if tw else 0.0

def run(name, k=3, gate=False, requires=None):
    ans=[r for r in subs if r["answerable"]]
    hit=resc=lost=0; gated=0
    for r in ans:
        c=r["candidates"]; exp=set(r["expected"])
        idf=idf_map(c)
        pool=list(range(len(c)))
        if gate:
            keep=[]
            for i in pool:
                ok,_=requirement_gate(r["sub_query"], c[i])
                if ok: keep.append(i)
            if keep:   # 至少保留 1 条，避免把整个池清空（fail-open 兜底）
                gated += len(pool)-len(keep); pool=keep
        old=any(p<k for p in r["gt_positions"])
        order=sorted(pool,key=lambda i:(-(cov_w(r["sub_query"],c[i],idf)-2.0*talk(c[i])),i))[:k]
        got=any(c[i]["chunk_id"] in exp for i in order)
        hit+=got
        if got and not old: resc+=1
        if old and not got: lost+=1
    print("%-46s k=%d = %d/69 = %.4f 救回%d 丢失%d 闸门剔除%d"
          % (name,k,hit,hit/69.0,resc,lost,gated))
    return hit

run("G IDF 无闸门", 3, False)
run("H IDF + 需求闸门", 3, True)
run("H IDF + 需求闸门", 5, True)

# 反例验证：闸门必须真的拦住"只有相关概念、没有具体答案"
print("\n=== 硬闸门反例验证（构造，与评测集无关）===")
cases = [
    ("EtherCAT 从站数量上限是多少？", "本系统采用 EtherCAT 总线，支持多种从站设备，通信稳定可靠。"),
    ("LM317 最大输出电流是多少？", "LM317 是一种三端可调稳压器，应用广泛，外围电路简单。"),
    ("示教器是什么？", "示教器是操作人员手持的编程与操作装置。"),
]
for q, t in cases:
    ok, why = requirement_gate(q, {"body_text": t, "context_text": t, "notes_text": "", "heading": ""})
    print("  q=%s\n    -> passed=%s why=%s" % (q, ok, why))
