
import os, sys
sys.path.insert(0, os.getcwd())
from src.authz import MaterialScope
from src.contracts import TrustedContext
from src.rag.library_service import RealLibraryRAGService, _scoped_sql
s = RealLibraryRAGService(TrustedContext.from_session("u","student","TENANT-SYN",["C1-SYN"],"T","R"),
                          db_path="assets/real/library.db",
                          material_scope=MaterialScope(course_codes=("ELEC","RAG-V1","ROB-OP","PLAN-918","ROB-OFL")),
                          query_mode="multipath")
sql, params = _scoped_sql(s.material_scope)
print("FRAG_SQL:", repr(sql[sql.find("and d.sensitive_status"):]))
print("PARAMS:", params)
con = s._connect()
try:
    n = con.execute(sql.replace("order by bm25(assets_fts) limit ?","").replace("bm25(assets_fts) as rank","0 as rank"), ("\"液氮\"", *__import__("src.library.authz", fromlist=["AUTHORIZED_ROOTS"]).AUTHORIZED_ROOTS, *params)).fetchone()
    print("count sample:", n)
except Exception as e:
    print("ERR:", e)
