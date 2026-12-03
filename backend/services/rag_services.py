import hashlib
import os
import time

import ollama

from services import timing
import chromadb

_client=None
_collections=None
base_dir=os.path.dirname(os.path.abspath(__file__))
rag_path=os.path.join(base_dir,"..","rag_store")

def _get():
    global _client,_collections
    if _collections is None:
        _client=chromadb.PersistentClient(path=rag_path)
        _collections=_client.get_or_create_collection(name="product_v2",
                                                      embedding_function=None,
                                                      metadata={"hnsw:space": "cosine"},)
    return _collections
def _doc(p:dict)->str:
    """商品 → 供 embedding 的文本。空字段自动跳过"""
    tags=(p.get("tags")or"").replace(","," ")
    parts=[p.get("name"),p.get("category"),tags,p.get("description")]
    return  " ".join(str(x).strip() for x in parts if x and str(x).strip())
def _embed(text:str):
    _t0 = time.perf_counter()
    vec = ollama.embeddings(model="bge-m3", prompt=text, keep_alive="30m")["embedding"]
    timing.add("rag_ms", (time.perf_counter() - _t0) * 1000)
    return vec
def _hash(doc:str)->str:
    return hashlib.sha1(doc.encode("utf-8")).hexdigest()[:16]

def init_product(products:list[dict])->int:
    """增量同步向量库：只重嵌「新商品」和「文本变了」的商品。

    返回本次真正更新了多少条；0 表示索引已是最新。
    """
    col=_get()
    if not products:
        return 0

    # 已入库的 id → 文本指纹（老数据没有 hash，会被当成过期重嵌一次）
    known={}
    try:
        rows=col.get(include=["metadatas"])
        for i,m in zip(rows.get("ids") or [], rows.get("metadatas") or []):
            known[str(i)]=(m or {}).get("hash")
    except Exception as e:
        print(f"[RAG] 读取已有索引失败，按全量处理: {e}")

    current={str(p["id"]) for p in products}
    stale=[i for i in known if i not in current]
    if stale:
        try:
            col.delete(ids=stale)
            print(f"[RAG] 清理已删除商品的向量 {len(stale)} 条")
        except Exception as e:
            print(f"[RAG] 清理旧向量失败: {e}")

    todo=[]
    for p in products:
        doc=_doc(p)
        h=_hash(doc)
        if known.get(str(p["id"])) != h:
            todo.append((p, doc, h))
    if not todo:
        return 0

    col.upsert(
        ids=[str(p["id"]) for p,_,_ in todo],
        documents=[d for _,d,_ in todo],
        embeddings=[_embed(d) for _,d,_ in todo],
        metadatas=[{"category": p.get("category") or "", "hash": h} for p,_,h in todo],
    )
    return len(todo)
def search_products(query:str,top_k:int=3):
    col=_get()
    if col.count()==0:
        return[]
    r=col.query(n_results=min(top_k,col.count()),
                     query_embeddings=[_embed(query)],
                     include=["distances"],
    )
    ids, dists = r["ids"][0], r["distances"][0]
    return [(i, d) for i, d in zip(ids, dists)]
def upsert_product(p: dict):
    """单个商品同步（新增/修改后调用）"""
    col = _get()
    doc = _doc(p)
    col.upsert(ids=[str(p["id"])], documents=[doc],
               embeddings=[_embed(doc)],
               metadatas=[{"category": p.get("category") or ""}])
def delete_products(ids: list[int]):
    if not ids:
        return
    _get().delete(ids=[str(i) for i in ids])
def find_similar(product_id: int, top_k: int = 5):
    """找相似商品：用该商品自己的向量做查询"""
    col = _get()
    got = col.get(ids=[str(product_id)], include=["embeddings"])
    if not got["embeddings"]:
        return []
    r = col.query(query_embeddings=[got["embeddings"][0]],
                  n_results=top_k + 1, include=["distances"])
    return [(i, d) for i, d in zip(r["ids"][0], r["distances"][0])
            if i != str(product_id)][:top_k]