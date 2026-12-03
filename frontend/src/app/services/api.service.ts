import { Injectable } from '@angular/core';
import { HttpClient, HttpParams } from '@angular/common/http';
import { Observable } from 'rxjs';
import { Product, ApiResponse, ProductCreate, ProductPage, ProductUpdate } from '../models/product.model';

@Injectable({ providedIn: 'root' })
export class ApiService {
  private base = '/api';

  constructor(private http: HttpClient) {}

  getProducts(name?: string, limit = 200, offset = 0): Observable<ApiResponse<ProductPage>> {
    let url = `${this.base}/products?limit=${limit}&offset=${offset}`;
    if (name) url += `&name=${encodeURIComponent(name)}`;
    return this.http.get<ApiResponse<ProductPage>>(url);
  }
  addProduct(product: ProductCreate): Observable<ApiResponse<{ id: number }>> {
    return this.http.post<ApiResponse<{ id: number }>>(`${this.base}/products`, product);
  }
  updateProduct(name: string, fields: ProductUpdate): Observable<ApiResponse<any>> {
    return this.http.put<ApiResponse<any>>(
      `${this.base}/products/${encodeURIComponent(name)}`,
      fields,
    );
  }
  deleteProduct(name: string): Observable<ApiResponse<any>> {
    return this.http.delete<ApiResponse<any>>(
      `${this.base}/products/${encodeURIComponent(name)}`,
    );
  }

  // ---------------- 对话 ----------------
  /** conversationId 省略时后端会新建会话，返回值里带 conversation_id */
  chat(message: string, conversationId?: number | null, requestId?: string): Observable<any> {
    return this.http.post<any>(`${this.base}/chat`, {
      message,
      conversation_id: conversationId ?? null,
      request_id: requestId ?? null,
    });
  }

  /** SSE 流式对话：逐条回调 step，最后 done / error */
  async streamChat(
    message: string,
    conversationId: number | null,
    requestId: string,
    on: { step: (e: any) => void; done: (p: any) => void; error: (m: string) => void },
    signal: AbortSignal,
  ): Promise<void> {
    const res = await fetch(this.base + '/chat/stream', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ message, conversation_id: conversationId, request_id: requestId }),
      signal,
    });
    if (!res.ok || !res.body) throw new Error('HTTP ' + res.status);

    const reader = res.body.getReader();
    const dec = new TextDecoder();
    let buf = '';
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buf += dec.decode(value, { stream: true });
      let i: number;
      while ((i = buf.indexOf('\n\n')) >= 0) {
        const chunk = buf.slice(0, i);
        buf = buf.slice(i + 2);
        let ev = 'message';
        const data: string[] = [];
        for (const line of chunk.split('\n')) {
          if (line.startsWith('event:')) ev = line.slice(6).trim();
          else if (line.startsWith('data:')) data.push(line.slice(5).trim());
        }
        if (!data.length) continue;
        const obj = JSON.parse(data.join('\n'));
        if (ev === 'step') on.step(obj);
        else if (ev === 'done') on.done(obj);
        else if (ev === 'error') on.error(obj.message || 'stream error');
      }
    }
  }
  /** 让后端停止正在跑的这一轮 */
  cancelChat(requestId: string): Observable<any> {
    return this.http.post<any>(`${this.base}/chat/cancel`, { request_id: requestId });
  }

  // ---------------- 语音 ----------------
  asrHealth(): Observable<ApiResponse<any>> {
    return this.http.get<ApiResponse<any>>(`${this.base}/asr/health`);
  }

  transcribe(blob: Blob): Observable<ApiResponse<any>> {
    const fd = new FormData();
    fd.append('audio', blob, 'voice.webm');
    return this.http.post<ApiResponse<any>>(`${this.base}/asr`, fd);
  }

  confirm(action: string, target: string, data: any, conversationId: number | null = null): Observable<any> {
    return this.http.post<any>(`${this.base}/chat/confirm`,
      { action, target, data, conversation_id: conversationId });
  }

  // ---------------- 会话 ----------------
  listConversations(): Observable<ApiResponse<any[]>> {
    return this.http.get<ApiResponse<any[]>>(`${this.base}/conversations`);
  }
  getConversation(id: number): Observable<ApiResponse<any>> {
    return this.http.get<ApiResponse<any>>(`${this.base}/conversations/${id}`);
  }
  deleteConversation(id: number): Observable<ApiResponse<any>> {
    return this.http.delete<ApiResponse<any>>(`${this.base}/conversations/${id}`);
  }

  /** 系统日志：补历史（实时走 EventSource） */
  getLogs(after = 0, limit = 200): Observable<ApiResponse<any>> {
    const params = new HttpParams().set('after', after).set('limit', limit);
    return this.http.get<ApiResponse<any>>(`${this.base}/logs`, { params });
  }

  getSales(name?: string, days?: number): Observable<ApiResponse<any[]>> {
    let params = new HttpParams();
    if (name) params = params.set('name', name);
    if (days != null) params = params.set('days', days.toString());
    return this.http.get<ApiResponse<any[]>>(`${this.base}/sales`, { params });
  }
  getBought(name?: string, days?: number): Observable<ApiResponse<any[]>> {
    let params = new HttpParams();
    if (name) params = params.set('name', name);
    if (days != null) params = params.set('days', days.toString());
    return this.http.get<ApiResponse<any[]>>(`${this.base}/purchases`, { params });
  }
}
