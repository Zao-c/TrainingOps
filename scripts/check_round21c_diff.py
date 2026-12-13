
# -*- coding: utf-8 -*-
"""同进程内对比：读回两个 JSON（用正确编码）。"""
import json
def load(p):
    with open(p,encoding="utf-8",errors="replace") as f:
        return json.load(f)
try:
    head=load("C:/Users/Lenovo/AppData/Local/Temp/r21c_head.json")
    cur=load("C:/Users/Lenovo/AppData/Local/Temp/r21c_cur.json")
except Exception as e:
    print("读取失败:",e); raise SystemExit(1)
print("="*70)
print("HEAD vs 新实现（默认 candidate_k=3）")
print("="*70)
same=diff=0
for q in head:
    if head[q]==cur.get(q): same+=1
    else:
        diff+=1
        print("DIFF:",q)
        print("  HEAD:",head[q])
        print("  NEW :",cur.get(q))
print()
print("一致: %d / %d   差异: %d" % (same,len(head),diff))
print("结论:", "默认行为逐字节一致" if diff==0 else "存在差异")
